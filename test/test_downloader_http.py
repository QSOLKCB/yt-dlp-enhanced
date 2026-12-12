#!/usr/bin/env python3

# Allow direct execution
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


import http.server
import pathlib
import re
import tempfile
import threading
import xml.etree.ElementTree

from test.helper import http_server_port, try_rm
from yt_dlp import YoutubeDL
from yt_dlp.downloader import get_suitable_downloader
from yt_dlp.downloader.dash import DashSegmentsFD
from yt_dlp.downloader.http import HttpFD
from yt_dlp.networking.exceptions import HTTPError
from yt_dlp.utils import DownloadError
from yt_dlp.utils._utils import _YDLLogger as FakeLogger

TEST_DIR = os.path.dirname(os.path.abspath(__file__))


TEST_SIZE = 10 * 1024


class HTTPTestRequestHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def send_content_range(self, total=None):
        range_header = self.headers.get('Range')
        start = end = None
        if range_header:
            mobj = re.search(r'^bytes=(\d+)-(\d+)', range_header)
            if mobj:
                start = int(mobj.group(1))
                end = int(mobj.group(2))
        valid_range = start is not None and end is not None
        if valid_range:
            content_range = f'bytes {start}-{end}'
            if total:
                content_range += f'/{total}'
            self.send_header('Content-Range', content_range)
        return (end - start + 1) if valid_range else total

    def serve(self, range=True, content_length=True):
        self.send_response(200)
        self.send_header('Content-Type', 'video/mp4')
        size = TEST_SIZE
        if range:
            size = self.send_content_range(TEST_SIZE)
        if content_length:
            self.send_header('Content-Length', size)
        self.end_headers()
        self.wfile.write(b'#' * size)

    def do_GET(self):
        if self.path.startswith('/chunks-'):
            mode = self.path.removeprefix('/chunks-')
            selection = self.headers.get('Range')
            requests = self.server.chunk_requests
            data = b'0123456789abcdef'
            if requests and mode != 'stable':
                data = b'new complete replacement payload' if mode == 'regrown' and not selection else b'NEW'
            content_range = None
            if not selection or (requests and mode == 'ignores'):
                status = 200
            else:
                start, end = map(int, selection.removeprefix('bytes=').split('-'))
                if start >= len(data):
                    status, content_range, data = 416, f'bytes */{len(data)}', b''
                else:
                    end = min(end, len(data) - 1)
                    status, content_range = 206, f'bytes {start}-{end}/{len(data)}'
                    data = data[start:end + 1]
            requests.append((selection, status, data))
            self.send_response(status)
            if content_range:
                self.send_header('Content-Range', content_range)
            self.send_header('Content-Length', len(data))
            self.end_headers()
            self.wfile.write(data)
        elif self.path.startswith('/fallback-'):
            mode = self.path.removeprefix('/fallback-')
            selection = self.headers.get('Range')
            self.server.fallback_requests.append(selection)
            payload = b'A' * 160 + b'B' * 360 if mode == 'grows' else b'NEW'
            if len(self.server.fallback_requests) == 1:
                self.send_response(416)
                self.send_header('Content-Range', 'bytes */3')
                payload = b''
            elif selection and mode != 'ignores':
                self.send_response(206 if mode == 'grows' else 416)
                self.send_header('Content-Range', 'bytes 160-519/520' if mode == 'grows' else 'bytes */3')
                payload = payload[160:]
            elif mode == 'partial':
                self.send_response(206)
                self.send_header('Content-Range', 'bytes 1-2/3')
                payload = b'EW'
            else:
                self.send_response(200)
            self.send_header('Content-Length', len(payload))
            self.end_headers()
            self.wfile.write(payload)
        elif self.path == '/retry-selection':
            self.server.attempts += 1
            self.send_response(206)
            self.send_header('Content-Range', 'bytes 5-9/10')
            self.send_header('Content-Length', '5')
            self.end_headers()
            self.wfile.write(b'FG' if self.server.attempts == 1 and getattr(self.server, 'interrupt', True) else b'FGHIJ')
        elif self.path == '/regular':
            self.serve()
        elif self.path == '/no-content-length':
            self.serve(content_length=False)
        elif self.path == '/no-range':
            self.serve(range=False)
        elif self.path == '/no-range-no-content-length':
            self.serve(range=False, content_length=False)
        elif self.path in ('/selection', '/ignore', '/unsatisfiable'):
            data = b'ABCDEFGHIJ'
            requested = self.headers.get('Range')
            if self.path == '/unsatisfiable':
                self.send_response(416)
                self.send_header('Content-Range', 'bytes */10')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            if self.path == '/ignore':
                self.send_response(200)
                selected = data
            elif requested == 'bytes=-3':
                self.send_response(206)
                self.send_header('Content-Range', 'bytes 7-9/10')
                selected = data[-3:]
            else:
                match = re.fullmatch(r'bytes=(\d+)-(\d+)', requested or '')
                assert match
                start, end = map(int, match.groups())
                self.send_response(206)
                self.send_header('Content-Range', f'bytes {start}-{end}/10')
                selected = data[start:end + 1]
            self.send_header('Content-Length', len(selected))
            self.end_headers()
            self.wfile.write(selected)
        else:
            assert False


class TestHttpFD(unittest.TestCase):
    def setUp(self):
        self.httpd = http.server.HTTPServer(
            ('127.0.0.1', 0), HTTPTestRequestHandler)
        self.port = http_server_port(self.httpd)
        self.server_thread = threading.Thread(target=self.httpd.serve_forever)
        self.server_thread.daemon = True
        self.server_thread.start()

    def download(self, params, ep):
        params['logger'] = FakeLogger()
        ydl = YoutubeDL(params)
        downloader = HttpFD(ydl, params)
        filename = 'testfile.mp4'
        try_rm(filename)
        self.assertTrue(downloader.real_download(filename, {
            'url': f'http://127.0.0.1:{self.port}/{ep}',
        }), ep)
        self.assertEqual(os.path.getsize(filename), TEST_SIZE, ep)
        try_rm(filename)

    def download_all(self, params):
        for ep in ('regular', 'no-content-length', 'no-range', 'no-range-no-content-length'):
            self.download(params, ep)

    def test_explicit_selection_retry_restarts_output(self):
        for selection in ('bytes=5-9', 'bytes=-5'):
            with self.subTest(selection=selection), tempfile.TemporaryDirectory() as directory:
                self.httpd.attempts = 0
                path = pathlib.Path(directory) / 'selected'
                params = {'logger': FakeLogger(), 'retries': 1, 'buffersize': 1, 'noresizebuffer': True}
                with YoutubeDL(params) as ydl:
                    self.assertTrue(HttpFD(ydl, params).real_download(str(path), {
                        'url': f'http://127.0.0.1:{self.port}/retry-selection',
                        'http_headers': {'Range': selection},
                    }))
                self.assertEqual(path.read_bytes(), b'FGHIJ')
                self.assertEqual(self.httpd.attempts, 2)

    def test_stdout_selection_refuses_irreversible_retry(self):
        import email.message
        import io
        from unittest.mock import Mock

        from yt_dlp.networking.exceptions import TransportError
        from yt_dlp.utils import DownloadError

        for selection in ('bytes=5-9', 'bytes=-5'):
            for interrupted in (False, True):
                with self.subTest(selection=selection, interrupted=interrupted):
                    headers = email.message.Message()
                    headers['Content-Range'] = 'bytes 5-9/10'
                    headers['Content-Length'] = '5'
                    response = Mock(status=206, headers=headers)
                    response.read.side_effect = ([b'FG', TransportError('interrupted')]
                                                 if interrupted else [b'FGHIJ', b''])
                    output = io.BytesIO()
                    params = {'logger': FakeLogger(), 'retries': 1, 'noprogress': True}
                    with YoutubeDL(params, auto_init=False) as ydl:
                        ydl.urlopen = Mock(return_value=response)
                        fd = HttpFD(ydl, params)
                        fd.sanitize_open = lambda *args: (output, '-')
                        info = {'url': 'http://fixture.invalid/selected', 'http_headers': {'Range': selection}}
                        if interrupted:
                            with self.assertRaisesRegex(DownloadError, 'Cannot replay'):
                                fd.real_download('-', info)
                        else:
                            self.assertTrue(fd.real_download('-', info))
                    self.assertEqual(output.getvalue(), b'FG' if interrupted else b'FGHIJ')
                    ydl.urlopen.assert_called_once()
                    response.close.assert_called_once()

    @unittest.skipUnless(hasattr(os, 'mkfifo') and os.path.isdir('/proc/self/fd'), 'POSIX pipes required')
    def test_selected_output_capabilities(self):
        for mode in ('fifo', 'stdout-path', 'regular'):
            for selection in ('bytes=5-9', 'bytes=-5'):
                for interrupted in (False, True):
                    with self.subTest(mode=mode, selection=selection, interrupted=interrupted), \
                            tempfile.TemporaryDirectory() as directory:
                        path = pathlib.Path(directory) / 'out'
                        reader = writer = None
                        if mode == 'fifo':
                            os.mkfifo(path)
                            reader = os.open(path, os.O_RDWR | os.O_NONBLOCK)
                        elif mode == 'stdout-path':
                            reader, writer = os.pipe()
                            path.symlink_to(f'/proc/self/fd/{writer}')
                        self.httpd.attempts = 0
                        self.httpd.interrupt = interrupted
                        options = {'logger': FakeLogger(), 'retries': 1, 'buffersize': 1, 'noresizebuffer': True}
                        try:
                            with YoutubeDL(options, auto_init=False) as ydl:
                                fd = HttpFD(ydl, options)
                                info = {'url': f'http://127.0.0.1:{self.port}/retry-selection',
                                        'http_headers': {'Range': selection}}
                                if interrupted and mode != 'regular':
                                    with self.assertRaisesRegex(DownloadError, 'Cannot replay'):
                                        fd.real_download(str(path), info)
                                else:
                                    self.assertTrue(fd.real_download(str(path), info))
                            if writer is not None:
                                os.close(writer)
                                writer = None
                            actual = os.read(reader, 1024) if reader is not None else path.read_bytes()
                            self.assertEqual(actual, b'FG' if interrupted and mode != 'regular' else b'FGHIJ')
                            self.assertEqual(self.httpd.attempts, 2 if interrupted and mode == 'regular' else 1)
                        finally:
                            if reader is not None:
                                os.close(reader)
                            if writer is not None:
                                os.close(writer)

    @unittest.skipUnless(hasattr(os, 'pipe'), 'Pipes required')
    def test_replay_checks_actual_opened_destination(self):
        # The requested path is regular, but the actual opened writer is a pipe.
        reader, writer = os.pipe()
        self.httpd.attempts = 0
        self.httpd.interrupt = True
        options = {'logger': FakeLogger(), 'retries': 1, 'buffersize': 1, 'noresizebuffer': True}
        try:
            with tempfile.TemporaryDirectory() as directory, YoutubeDL(options, auto_init=False) as ydl:
                path = pathlib.Path(directory) / 'regular'
                pathlib.Path(f'{path}.part').write_bytes(b'old')
                fd = HttpFD(ydl, options)
                fd.sanitize_open = lambda name, mode: (os.fdopen(os.dup(writer), 'wb'), name)
                with self.assertRaisesRegex(DownloadError, 'Cannot replay'):
                    fd.real_download(str(path), {'url': f'http://127.0.0.1:{self.port}/retry-selection',
                                                 'http_headers': {'Range': 'bytes=-5'}})
                self.assertFalse(path.exists())
            os.close(writer)
            writer = None
            self.assertEqual(os.read(reader, 1024), b'FG')
            self.assertEqual(self.httpd.attempts, 1)
        finally:
            os.close(reader)
            if writer is not None:
                os.close(writer)

    def test_416_fallback_uses_an_unselected_whole_request(self):
        from yt_dlp.utils.networking import HTTPHeaderDict

        for mode in ('stable', 'grows', 'ignores', 'partial'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                path = pathlib.Path(directory) / 'out'
                pathlib.Path(f'{path}.part').write_bytes(b'O' * 160)
                self.httpd.fallback_requests = []
                headers = HTTPHeaderDict({'X-Fixture': 'unchanged'})
                options = {'logger': FakeLogger(), 'retries': 0}
                with YoutubeDL(options, auto_init=False) as ydl:
                    fd = HttpFD(ydl, options)
                    info = {'url': f'http://127.0.0.1:{self.port}/fallback-{mode}', 'http_headers': headers}
                    if mode == 'partial':
                        with self.assertRaises(DownloadError):
                            fd.real_download(str(path), info)
                        self.assertFalse(path.exists())
                        self.assertEqual(pathlib.Path(f'{path}.part').read_bytes(), b'O' * 160)
                    else:
                        self.assertTrue(fd.real_download(str(path), info))
                        self.assertEqual(path.read_bytes(), b'A' * 160 + b'B' * 360 if mode == 'grows' else b'NEW')
                self.assertEqual(self.httpd.fallback_requests, ['bytes=160-', None])
                self.assertEqual(dict(headers), {'X-Fixture': 'unchanged'})

    def test_selected_retry_preserves_borrowed_regular_stdout(self):
        from unittest.mock import patch

        for selection in ('bytes=5-9', 'bytes=-5'):
            for interrupted in (False, True):
                with self.subTest(selection=selection, interrupted=interrupted), tempfile.TemporaryDirectory() as directory:
                    target = pathlib.Path(directory) / 'stdout'
                    target.write_bytes(b'PREFIX|')
                    self.httpd.attempts = 0
                    self.httpd.interrupt = interrupted
                    options = {'logger': FakeLogger(), 'retries': 1, 'buffersize': 1, 'noresizebuffer': True}
                    with target.open('ab') as stdout, YoutubeDL(options, auto_init=False) as ydl:
                        fd = HttpFD(ydl, options)
                        fd.sanitize_open = lambda *args: (stdout, '-')
                        info = {'url': f'http://127.0.0.1:{self.port}/retry-selection',
                                'http_headers': {'Range': selection}}
                        # The borrowed handle is regular and appendable. No reset
                        # operation should even be attempted.
                        with patch.object(stdout, 'truncate', side_effect=AssertionError('borrowed truncation')):
                            if interrupted:
                                with self.assertRaisesRegex(DownloadError, 'Cannot replay'):
                                    fd.real_download('-', info)
                            else:
                                self.assertTrue(fd.real_download('-', info))
                        self.assertFalse(stdout.closed)
                    self.assertEqual(target.read_bytes(), b'PREFIX|FG' if interrupted else b'PREFIX|FGHIJ')
                    self.assertEqual(self.httpd.attempts, 1)

    @unittest.skipUnless(os.path.isdir('/proc/self/fd'), 'Descriptor paths required')
    def test_selected_output_does_not_truncate_borrowed_descriptor_alias(self):
        with tempfile.TemporaryDirectory() as directory:
            target = pathlib.Path(directory) / 'caller'
            alias = pathlib.Path(directory) / 'alias'
            target.write_bytes(b'PREFIX|')
            self.httpd.attempts = 0
            self.httpd.interrupt = False
            options = {'logger': FakeLogger(), 'retries': 1, 'nopart': True}
            with target.open('ab') as borrowed, YoutubeDL(options, auto_init=False) as ydl:
                alias.symlink_to(f'/proc/self/fd/{borrowed.fileno()}')
                with self.assertRaisesRegex(DownloadError, 'borrowed regular file'):
                    HttpFD(ydl, options).real_download(str(alias), {
                        'url': f'http://127.0.0.1:{self.port}/retry-selection',
                        'http_headers': {'Range': 'bytes=-5'},
                    })
                self.assertFalse(borrowed.closed)
            self.assertEqual(target.read_bytes(), b'PREFIX|')
            self.assertEqual(self.httpd.attempts, 1)

    def test_open_chunk_stream_replacement_discards_previous_extent(self):
        for mode in ('stable', 'shrunk', 'regrown', 'ignores'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                path = pathlib.Path(directory) / 'result'
                self.httpd.chunk_requests = []
                options = {'logger': FakeLogger(), 'http_chunk_size': 8, 'retries': 0}
                with YoutubeDL(options, auto_init=False) as ydl:
                    self.assertTrue(HttpFD(ydl, options).real_download(str(path), {
                        'url': f'http://127.0.0.1:{self.port}/chunks-{mode}',
                    }))
                requests = self.httpd.chunk_requests
                first_range, status, first = requests[0]
                self.assertEqual(status, 206)
                self.assertIn(len(first), (7, 8))
                self.assertEqual(first_range, f'bytes=0-{len(first) - 1}')
                self.assertTrue(requests[1][0].startswith(f'bytes={len(first)}-'))
                if mode == 'stable':
                    self.assertTrue(all(status == 206 for _, status, _ in requests))
                    expected = b'0123456789abcdef'
                else:
                    expected = b'new complete replacement payload' if mode == 'regrown' else b'NEW'
                    if mode == 'ignores':
                        self.assertEqual(len(requests), 2)
                        self.assertEqual(requests[1][1:], (200, expected))
                    else:
                        self.assertEqual([status for _, status, _ in requests], [206, 416, 200])
                        self.assertEqual(requests[2], (None, 200, expected))
                self.assertEqual(path.read_bytes(), expected)

    def test_whole_replacement_refuses_unresettable_open_stream_before_read(self):
        import email.message
        from unittest.mock import Mock, patch

        for borrowed in (False, True):
            for ignoreerrors in (False, True):
                with self.subTest(borrowed=borrowed, ignoreerrors=ignoreerrors), tempfile.TemporaryDirectory() as directory:
                    responses = []
                    for status, body, content_range in ((206, b'0123456', 'bytes 0-6/16'),
                                                        (416, b'', 'bytes */3'), (200, b'NEW', None)):
                        headers = email.message.Message()
                        if content_range:
                            headers['Content-Range'] = content_range
                        headers['Content-Length'] = str(len(body))
                        response = Mock(status=status, reason='fixture', headers=headers)
                        response.read.side_effect = [body, b'']
                        responses.append(response)
                    path = pathlib.Path(directory) / 'result'
                    stage = path if borrowed else path.with_suffix('.part')
                    stage.write_bytes(b'PREFIX|' if borrowed else b'')
                    options = {'logger': FakeLogger(), 'http_chunk_size': 8, 'retries': 0, 'ignoreerrors': ignoreerrors}
                    with patch('yt_dlp.downloader.http.random.randint', return_value=7), \
                            stage.open('ab') as stream, YoutubeDL(options, auto_init=False) as ydl:
                        ydl.urlopen = Mock(side_effect=[responses[0], HTTPError(responses[1]), responses[2]])
                        fd = HttpFD(ydl, options)
                        fd.sanitize_open = lambda *args: (stream, '-' if borrowed else str(stage))
                        failure = AssertionError('borrowed truncation') if borrowed else OSError('injected reset failure')
                        with patch.object(stream, 'truncate', side_effect=failure):
                            with self.assertRaisesRegex(DownloadError, 'Cannot replace'):
                                fd.real_download('-' if borrowed else str(path), {'url': 'http://fixture.invalid/data'})
                        self.assertEqual([c.args[0].headers.get('Range') for c in ydl.urlopen.call_args_list],
                                         ['bytes=0-6', 'bytes=7-13', None])
                    responses[2].read.assert_not_called()
                    for response in responses:
                        response.close.assert_called_once()
                    self.assertEqual(stage.read_bytes(), b'PREFIX|0123456' if borrowed else b'0123456')
                    if not borrowed:
                        self.assertFalse(path.exists())

    def test_staging_identity_survives_retry_and_publication(self):
        import email.message
        from unittest.mock import Mock

        for boundary in ('retry-open', 'publication'):
            for ignoreerrors in (False, True):
                with self.subTest(boundary=boundary, ignoreerrors=ignoreerrors), tempfile.TemporaryDirectory() as directory:
                    root = pathlib.Path(directory)
                    path, other = root / 'out', root / 'other'
                    stage = path.with_suffix('.part')
                    other.write_bytes(b'OTHER-JOB')
                    foreign_stat = other.stat()
                    handoff_completed = False
                    responses = []
                    for body in (b'FG' if boundary == 'retry-open' else b'FGHIJ', b'FGHIJ'):
                        headers = email.message.Message()
                        headers['Content-Range'] = 'bytes 5-9/10'
                        headers['Content-Length'] = '5'
                        response = Mock(status=206, headers=headers)
                        response.read.side_effect = [body, b'']
                        responses.append(response)

                    def handoff():
                        nonlocal handoff_completed
                        # Windows does not allow renaming the normally opened foreign file.
                        if os.name == 'nt':
                            owner.close()
                        stage.rename(root / 'original')
                        other.rename(stage)
                        handoff_completed = True

                    options = {'logger': FakeLogger(), 'retries': 1, 'ignoreerrors': ignoreerrors}
                    events = []
                    with other.open('rb') as owner, YoutubeDL(options, auto_init=False) as ydl:
                        ydl.urlopen = Mock(side_effect=responses)
                        fd = HttpFD(ydl, options)
                        fd.add_progress_hook(lambda event: events.append(event['status']))
                        original_open = fd.sanitize_open

                        def open_output(name, mode):
                            if ydl.urlopen.call_count == 2:
                                handoff()
                            return original_open(name, mode)

                        if boundary == 'retry-open':
                            fd.sanitize_open = open_output
                        else:
                            responses[0].close.side_effect = handoff
                        info = {'url': 'http://fixture.invalid/media', 'http_headers': {'Range': 'bytes=-5'}}
                        if ignoreerrors:
                            self.assertFalse(fd.download(str(path), info)[0])
                        else:
                            with self.assertRaises(DownloadError):
                                fd.download(str(path), info)
                        self.assertEqual(ydl._download_retcode, int(ignoreerrors))
                        if not owner.closed:
                            self.assertEqual(owner.read(), b'OTHER-JOB')
                    self.assertTrue(handoff_completed)
                    self.assertFalse(path.exists())
                    self.assertTrue(os.path.samestat(foreign_stat, stage.stat()))
                    self.assertEqual(stage.read_bytes(), b'OTHER-JOB')
                    self.assertNotIn('finished', events)
                    self.assertEqual(ydl.urlopen.call_count, 2 if boundary == 'retry-open' else 1)
                    responses[0].close.assert_called_once()
                    if boundary == 'retry-open':
                        responses[1].close.assert_called_once()

    def test_identity_length_is_authoritative_at_premature_eof(self):
        import email.message
        from unittest.mock import Mock

        for resume in (False, True):
            for complete in (False, True):
                with self.subTest(resume=resume, complete=complete), tempfile.TemporaryDirectory() as directory:
                    path = pathlib.Path(directory) / 'out'
                    headers = email.message.Message()
                    headers['Content-Length'] = '4'
                    headers['Content-Encoding'] = 'identity'
                    response = Mock(status=200, headers=headers)
                    response.read.side_effect = [b'WXYZ' if complete else b'WX', b'']
                    responses = [response]
                    if resume:
                        path.with_suffix('.part').write_bytes(b'OLD' * 60)
                        failed = Mock(status=416, reason='fixture', headers=email.message.Message())
                        responses.insert(0, HTTPError(failed))
                    options = {'logger': FakeLogger(), 'retries': 0}
                    with YoutubeDL(options, auto_init=False) as ydl:
                        ydl.urlopen = Mock(side_effect=responses)
                        fd = HttpFD(ydl, options)
                        info = {'url': 'http://fixture.invalid/media'}
                        if complete:
                            self.assertTrue(fd.real_download(str(path), info))
                            self.assertEqual(path.read_bytes(), b'WXYZ')
                        else:
                            with self.assertRaises(DownloadError):
                                fd.real_download(str(path), info)
                            self.assertFalse(path.exists())
                            self.assertEqual(path.with_suffix('.part').read_bytes(), b'WX')
                            self.assertEqual(response.read.call_count, 2)
                    response.close.assert_called_once()

    def test_completion_requires_successful_publication(self):
        import email.message
        import errno
        from unittest.mock import Mock, patch

        for mode in ('normal', 'replacement', 'exact-size'):
            for ignoreerrors in (False, True):
                for denied in (False, True):
                    with self.subTest(mode=mode, ignoreerrors=ignoreerrors, denied=denied), \
                            tempfile.TemporaryDirectory() as directory:
                        path = pathlib.Path(directory) / 'out'
                        stage = path.with_suffix('.part')
                        headers = email.message.Message()
                        headers['Content-Length'] = '3'
                        response = Mock(status=200, headers=headers)
                        response.read.side_effect = [b'NEW', b'']
                        responses = [response]
                        expected = b'OLD' if mode == 'exact-size' else b'NEW'
                        if mode != 'normal':
                            stage.write_bytes(expected if mode == 'exact-size' else b'O' * 160)
                            failed = Mock(status=416, reason='fixture', headers=email.message.Message())
                            responses.insert(0, HTTPError(failed))
                        options = {'logger': FakeLogger(), 'retries': 0, 'ignoreerrors': ignoreerrors,
                                   'file_access_retries': 0}
                        events = []
                        with YoutubeDL(options, auto_init=False) as ydl:
                            ydl.urlopen = Mock(side_effect=responses)
                            fd = HttpFD(ydl, options)
                            fd.add_progress_hook(lambda event: events.append(event['status']))
                            error = PermissionError(errno.EACCES, 'denied publication') if denied else None
                            with patch('os.replace', wraps=os.replace, side_effect=error) as replace:
                                if denied and not ignoreerrors:
                                    with self.assertRaises(DownloadError):
                                        fd.download(str(path), {'url': 'http://fixture.invalid/media'})
                                else:
                                    self.assertEqual(fd.download(str(path), {'url': 'http://fixture.invalid/media'})[0],
                                                     not denied)
                                replace.assert_called_once()
                            self.assertEqual(ydl._download_retcode, int(denied and ignoreerrors))
                        self.assertEqual(events.count('finished'), int(not denied))
                        self.assertEqual(path.exists(), not denied)
                        self.assertEqual((stage if denied else path).read_bytes(), expected)
                        if mode == 'exact-size':
                            response.read.assert_not_called()

    def test_oversized_selection_only_removes_verified_owned_output(self):
        import email.message
        import io
        from unittest.mock import Mock, patch

        for mode in ('unopened', 'owned', 'borrowed', 'changed', 'exact'):
            for ignoreerrors in (False, True):
                with self.subTest(mode=mode, ignoreerrors=ignoreerrors), tempfile.TemporaryDirectory() as directory:
                    path = pathlib.Path(directory) / 'result'
                    stage = path.with_suffix('.part')
                    original = pathlib.Path(directory) / 'original.part'
                    if mode == 'unopened':
                        stage.write_bytes(b'PRESERVE')
                    stdout = io.BytesIO(b'PREFIX|')
                    stdout.seek(0, os.SEEK_END)
                    headers = email.message.Message()
                    headers['Content-Range'] = 'bytes 0-1/2'
                    response = Mock(status=206, headers=headers)
                    if mode == 'unopened':
                        blocks = iter((b'ABC',))
                    elif mode == 'exact':
                        blocks = iter((b'AB',))
                    else:
                        blocks = iter((b'A', b'BC'))

                    def handoff():
                        stage.rename(original)
                        stage.write_bytes(b'PRESERVE')

                    def read(_):
                        block = next(blocks)
                        if mode == 'changed' and block == b'BC' and os.name != 'nt':
                            handoff()
                        return block

                    response.read.side_effect = read
                    if mode == 'changed' and os.name == 'nt':
                        # Substitute after the stream closes, but before overflow cleanup.
                        response.close.side_effect = handoff
                    options = {'logger': FakeLogger(), 'ignoreerrors': ignoreerrors, 'retries': 0}
                    with YoutubeDL(options, auto_init=False) as ydl:
                        ydl.urlopen = Mock(return_value=response)
                        fd = HttpFD(ydl, options)
                        if mode == 'borrowed':
                            fd.sanitize_open = lambda *_: (stdout, '-')
                        fd.sanitize_open = Mock(wraps=fd.sanitize_open)
                        destination = '-' if mode == 'borrowed' else str(path)
                        info = {'url': 'http://fixture.invalid/media', 'http_headers': {'Range': 'bytes=0-1'}}
                        with patch('os.remove', wraps=os.remove) as remove:
                            if not ignoreerrors and mode != 'exact':
                                with self.assertRaisesRegex(DownloadError, 'exceeds its requested byte range'):
                                    fd.real_download(destination, info)
                            else:
                                self.assertEqual(fd.real_download(destination, info), mode == 'exact')
                            if mode == 'owned':
                                remove.assert_called_once_with(str(stage))
                            else:
                                remove.assert_not_called()
                        self.assertEqual(fd.sanitize_open.call_count, int(mode != 'unopened'))
                    response.close.assert_called_once()
                    self.assertEqual(path.exists(), mode == 'exact')
                    if mode in ('unopened', 'changed'):
                        self.assertEqual(stage.read_bytes(), b'PRESERVE')
                    else:
                        self.assertFalse(stage.exists())
                    if mode == 'changed':
                        self.assertEqual(original.read_bytes(), b'A')
                    if mode == 'borrowed':
                        self.assertEqual(stdout.getvalue(), b'PREFIX|A')
                    if mode == 'exact':
                        self.assertEqual(path.read_bytes(), b'AB')

    def test_regular(self):
        self.download_all({})

    def test_chunked(self):
        self.download_all({
            'http_chunk_size': 1000,
        })

    def test_explicit_selection_is_exact_and_does_not_resume(self):
        for selection, endpoint, expected in (
                ('bytes=2-5', 'selection', b'CDEF'),
                ('bytes=-3', 'selection', b'HIJ')):
            with self.subTest(selection=selection):
                filename = 'selection-test.bin'
                part = f'{filename}.part'
                try_rm(filename)
                try_rm(part)
                self.addCleanup(try_rm, filename)
                self.addCleanup(try_rm, part)
                with open(part, 'wb') as stream:
                    stream.write(b'stale')
                params = {'logger': FakeLogger(), 'http_chunk_size': 1}
                with YoutubeDL(params) as ydl:
                    self.assertTrue(HttpFD(ydl, params).real_download(filename, {
                        'url': f'http://127.0.0.1:{self.port}/{endpoint}',
                        'http_headers': {'Range': selection},
                    }))
                with open(filename, 'rb') as stream:
                    self.assertEqual(stream.read(), expected)

    def test_explicit_selection_refuses_widening_and_416_fallback(self):
        for endpoint in ('ignore', 'unsatisfiable'):
            with self.subTest(endpoint=endpoint):
                filename = f'selection-{endpoint}.bin'
                try_rm(filename)
                try_rm(f'{filename}.part')
                self.addCleanup(try_rm, filename)
                self.addCleanup(try_rm, f'{filename}.part')
                params = {'logger': FakeLogger()}
                with YoutubeDL(params) as ydl:
                    with self.assertRaises((DownloadError, HTTPError)):
                        HttpFD(ydl, params).real_download(filename, {
                            'url': f'http://127.0.0.1:{self.port}/{endpoint}',
                            'http_headers': {'Range': 'bytes=2-5'},
                        })

    def test_explicit_selection_obeys_test_sample_limit(self):
        filename = 'selection-sample.bin'
        try_rm(filename)
        self.addCleanup(try_rm, filename)
        params = {'logger': FakeLogger(), 'test': True}
        with YoutubeDL(params) as ydl:
            downloader = HttpFD(ydl, params)
            downloader._TEST_FILE_SIZE = 2
            self.assertTrue(downloader.real_download(filename, {
                'url': f'http://127.0.0.1:{self.port}/selection',
                'http_headers': {'Range': 'bytes=2-5'},
            }))
        with open(filename, 'rb') as stream:
            self.assertEqual(stream.read(), b'CD')


class DASHRangeHandler(http.server.BaseHTTPRequestHandler):
    data = b'ABCDEFGHIJ'

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        requested = self.headers.get('Range')
        self.server.requests.append((self.path, requested))
        match = re.fullmatch(r'bytes=(\d+)-(\d+)', requested or '')
        if self.path == '/ignore' or not match:
            tag = self.server.tags.pop(0) if self.server.tags else self.server.etag
            self.send_response(200)
            if tag is not None:
                self.send_header('ETag', tag)
            self.send_header('Content-Length', len(self.data))
            self.end_headers()
            self.wfile.write(self.data)
            return
        start, end = map(int, match.groups())
        if self.path == '/unsatisfiable' or not 0 <= start <= end < len(self.data):
            self.send_response(416)
            self.send_header('Content-Range', f'bytes */{len(self.data)}')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        tag = self.server.tags.pop(0) if self.server.tags else self.server.etag
        source = self.data if self.path != '/other' else self.data.lower()
        selected = source[start:end + 1]
        self.send_response(206)
        range_start, range_end = (start + 1, end + 1) if self.path == '/wrong' else (start, end)
        self.send_header('Content-Range', f'bytes {range_start}-{range_end}/{len(source)}')
        self.send_header('Content-Length', len(selected))
        if tag is not None:
            self.send_header('ETag', tag)
        self.end_headers()
        self.wfile.write(selected)


class TestNativeDASHActivation(unittest.TestCase):
    def setUp(self):
        self.server = http.server.HTTPServer(('127.0.0.1', 0), DASHRangeHandler)
        self.server.requests = []
        self.server.etag = '"fixture-v1"'
        self.server.tags = []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.shutdown)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = pathlib.Path(self.directory.name)
        self.url = f'http://127.0.0.1:{http_server_port(self.server)}'
        self.params = {
            'quiet': True,
            'noprogress': True,
            'cachedir': False,
            'logger': FakeLogger(),
            'proxy': '',
            'retries': 0,
            'fragment_retries': 0,
            'skip_unavailable_fragments': False,
        }

    def info(self, fragments):
        return {
            'url': f'{self.url}/manifest.mpd',
            'protocol': 'http_dash_segments',
            'fragment_base_url': f'{self.url}/',
            'fragments': fragments,
            'ext': 'mp4',
        }

    def download(self, info, name, **params):
        options = {**self.params, **params}
        path = self.root / name
        with YoutubeDL(options, auto_init=False) as ydl:
            fd = get_suitable_downloader(info, options)
            self.assertIs(fd, DashSegmentsFD)
            return fd(ydl, options).download(str(path), info)[0]

    def test_exact_ranges_are_native_ordered_and_restart_from_zero(self):
        info = self.info([
            {'path': 'data', 'byte_range': {'start': 0, 'end': 1}},
            {'path': 'data', 'byte_range': {'start': 4, 'end': 6}},
            {'path': 'data', 'byte_range': {'start': 2, 'end': 4}},
        ])
        path = self.root / 'ordered'
        path.with_suffix('.part').write_bytes(b'STALE')
        self.assertTrue(self.download(info, path.name, external_downloader='ffmpeg'))
        self.assertEqual(path.read_bytes(), b'AEFCD')
        self.assertEqual(self.server.requests, [
            ('/data', 'bytes=0-0'), ('/data', 'bytes=4-5'), ('/data', 'bytes=2-3')])

    def test_nested_lazy_and_sectioned_ranges_cannot_escape_native_dispatch(self):
        ranged = self.info([{'path': 'data', 'byte_range': {'start': 0, 'end': 1}}])
        cases = [
            ('sectioned', {**ranged, 'section_start': 1}),
            ('lazy', {**ranged, 'fragments': 'needs re-extraction'}),
            ('nested', {
                'url': ranged['url'],
                'protocol': 'http_dash_segments',
                'requested_formats': [ranged],
                'fragments': [],
            }),
        ]
        for case, info in cases:
            with self.subTest(case=case):
                self.assertIs(get_suitable_downloader(
                    info, {'external_downloader': 'ffmpeg'}), DashSegmentsFD)

    def test_failure_preserves_existing_destination(self):
        path = self.root / 'staged'
        path.write_bytes(b'OLD')
        info = self.info([
            {'path': 'data', 'byte_range': {'start': 0, 'end': 1}},
            {'path': 'wrong', 'byte_range': {'start': 1, 'end': 2}},
        ])
        with self.assertRaises(DownloadError):
            self.download(info, path.name, continuedl=False)
        self.assertEqual(path.read_bytes(), b'OLD')

    def test_repeated_untagged_and_changed_resources_are_refused(self):
        info = self.info([
            {'path': 'data', 'byte_range': {'start': 0, 'end': 1}},
            {'path': 'data', 'byte_range': {'start': 1, 'end': 2}},
        ])
        for name, tags in (('untagged', [None, None]), ('changed', ['"v1"', '"v2"'])):
            with self.subTest(name=name):
                self.server.tags = tags
                with self.assertRaises(DownloadError):
                    self.download(info, name)
                self.assertFalse((self.root / name).exists())

    def test_distinct_untagged_resources_are_allowed(self):
        self.server.etag = None
        info = self.info([
            {'path': 'data', 'byte_range': {'start': 0, 'end': 1}},
            {'path': 'other', 'byte_range': {'start': 1, 'end': 3}},
        ])
        self.assertTrue(self.download(info, 'distinct'))
        self.assertEqual((self.root / 'distinct').read_bytes(), b'Abc')

    def test_fragment_aliases_preserve_resource_continuity(self):
        info = self.info([
            {'path': 'data#0', 'byte_range': {'start': 0, 'end': 1}},
            {'path': 'data#1', 'byte_range': {'start': 1, 'end': 2}},
        ])
        self.server.tags = ['"v1"', '"v2"']
        with self.assertRaises(DownloadError):
            self.download(info, 'aliases')
        self.assertFalse((self.root / 'aliases').exists())
        self.server.tags = ['"v1"', '"v1"']
        self.assertTrue(self.download(info, 'equivalent'))
        self.assertEqual((self.root / 'equivalent').read_bytes(), b'AB')

    def test_guarded_whole_response_observations(self):
        for reverse in (False, True):
            fragments = [
                {'path': 'data'},
                {'path': 'other', 'byte_range': {'start': 0, 'end': 1}},
            ]
            if reverse:
                fragments.reverse()
            name = f'mixed-{reverse}'
            self.assertTrue(self.download(self.info(fragments), name))
            self.assertEqual((self.root / name).read_bytes(),
                             b'aABCDEFGHIJ' if reverse else b'ABCDEFGHIJa')
        self.server.tags = ['"v1"', '"v2"']
        with self.assertRaises(DownloadError):
            self.download(self.info([
                {'path': 'data'},
                {'path': 'data', 'byte_range': {'start': 0, 'end': 1}},
            ]), 'whole-changed')
        self.assertFalse((self.root / 'whole-changed').exists())

    def test_failed_guarded_reset_never_publishes(self):
        from unittest.mock import patch

        info = self.info([{'path': 'data', 'byte_range': {'start': 0, 'end': 2}}])
        for ignoreerrors in (False, True):
            path = self.root / f'reset-{ignoreerrors}'
            part = pathlib.Path(f'{path}.part')
            part.write_bytes(b'OLD')
            remove = os.remove

            def denied(filename, *args, **kwargs):
                if str(filename) == str(part):
                    raise PermissionError('injected aggregate removal failure')
                return remove(filename, *args, **kwargs)

            with patch('os.remove', denied), self.assertRaises(DownloadError):
                self.download(info, path.name, ignoreerrors=ignoreerrors)
            self.assertFalse(path.exists())
            self.assertEqual(part.read_bytes(), b'OLD')
        self.assertTrue(self.download(info, 'healthy'))
        self.assertEqual((self.root / 'healthy').read_bytes(), b'AB')

    def test_identity_whole_short_read_never_receives_observation(self):
        import email.message
        from unittest.mock import Mock

        for healthy in (False, True):
            with self.subTest(healthy=healthy):
                headers = email.message.Message()
                headers['Content-Length'] = '2'
                headers['Content-Encoding'] = 'identity'
                headers['ETag'] = '"whole"'
                response = Mock(status=200, url=f'{self.url}/whole', headers=headers)
                response.read.side_effect = [b'AB' if healthy else b'A', b'']
                path = self.root / f'whole-{healthy}'
                info = {'url': response.url, '_dash_guarded': True, '_dash_observation': {'stale': True}}
                with YoutubeDL(self.params, auto_init=False) as ydl:
                    ydl.urlopen = Mock(return_value=response)
                    fd = HttpFD(ydl, self.params)
                    if healthy:
                        self.assertTrue(fd.real_download(str(path), info))
                        self.assertEqual(path.read_bytes(), b'AB')
                        self.assertEqual(info['_dash_observation']['total'], 2)
                    else:
                        with self.assertRaises(DownloadError):
                            fd.real_download(str(path), info)
                        self.assertNotIn('_dash_observation', info)
                        self.assertFalse(path.exists())
                response.close.assert_called_once()

    def test_rejected_retry_cannot_read_or_publish(self):
        import email.message
        from unittest.mock import Mock

        for exact, ignoreerrors in ((True, False), (False, False), (False, True)):
            with self.subTest(exact=exact, ignoreerrors=ignoreerrors):
                responses = []
                for interval, body, tag in (
                        ('2-3', b'C', '"first"'),
                        ('2-3' if exact else '0-1', b'CD' if exact else b'AB', '"retry"')):
                    headers = email.message.Message()
                    headers['Content-Range'] = f'bytes {interval}/4'
                    headers['Content-Length'] = '2'
                    headers['ETag'] = tag
                    response = Mock(status=206, url=f'{self.url}/clip', headers=headers)
                    response.read.side_effect = [body, b'']
                    responses.append(response)
                options = {**self.params, 'retries': 1, 'ignoreerrors': ignoreerrors}
                path = self.root / f'validated-{exact}-{ignoreerrors}'
                info = {'url': responses[0].url, '_strict_byte_range': True,
                        '_dash_observation': {'stale': True}, 'http_headers': {'Range': 'bytes=2-3'}}
                with YoutubeDL(options, auto_init=False) as ydl:
                    ydl.urlopen = Mock(side_effect=responses)
                    try:
                        result = HttpFD(ydl, options).real_download(str(path), info)
                    except DownloadError:
                        result = False
                    self.assertEqual(result, exact)
                    self.assertEqual(ydl.urlopen.call_count, 2)
                if exact:
                    self.assertEqual(path.read_bytes(), b'CD')
                    self.assertEqual(info['_dash_observation']['start'], 2)
                    self.assertEqual(info['_dash_observation']['end'], 4)
                    self.assertEqual(info['_dash_observation']['validator'], '"retry"')
                else:
                    responses[1].read.assert_not_called()
                    self.assertFalse(path.exists())
                    self.assertNotIn('_dash_observation', info)
                for response in responses:
                    response.close.assert_called_once()

    def test_ordinary_416_fallback_still_restarts(self):
        import email.message
        from unittest.mock import Mock

        rejected = Mock(status=416, reason='Range Not Satisfiable')
        headers = email.message.Message()
        headers['Content-Length'] = '200'
        response = Mock(status=200, headers=headers)
        response.read.side_effect = [b'x' * 200, b'']
        path = self.root / 'fallback'
        pathlib.Path(f'{path}.part').write_bytes(b'OLD')
        with YoutubeDL(self.params, auto_init=False) as ydl:
            ydl.urlopen = Mock(side_effect=[HTTPError(rejected), response])
            self.assertTrue(HttpFD(ydl, self.params).real_download(str(path), {'url': f'{self.url}/fallback'}))
            self.assertEqual(ydl.urlopen.call_count, 2)
        self.assertEqual(path.read_bytes(), b'x' * 200)
        rejected.close.assert_called_once()
        response.close.assert_called_once()

    def test_ordinary_compressed_response_ignores_encoded_length(self):
        import email.message
        from unittest.mock import Mock

        headers = email.message.Message()
        headers['Content-Length'] = '2'
        headers['Content-Encoding'] = 'gzip'
        response = Mock(status=200, headers=headers)
        response.read.side_effect = [b'ABCD', b'']
        path = self.root / 'ordinary-decoded'
        with YoutubeDL(self.params, auto_init=False) as ydl:
            ydl.urlopen = Mock(return_value=response)
            self.assertTrue(HttpFD(ydl, self.params).real_download(str(path), {'url': f'{self.url}/compressed'}))
        self.assertEqual(path.read_bytes(), b'ABCD')

    def test_guarded_416_refuses_before_fallback_or_sidefile_publication(self):
        import email.message
        from unittest.mock import Mock

        for strict in (False, True):
            for ignoreerrors in (False, True):
                with self.subTest(strict=strict, ignoreerrors=ignoreerrors):
                    headers = email.message.Message()
                    headers['Content-Range'] = 'bytes */3'
                    response = Mock(status=416, reason='fixture', headers=headers)
                    options = {**self.params, 'ignoreerrors': ignoreerrors}
                    path = self.root / f'guard-416-{strict}-{ignoreerrors}'
                    pathlib.Path(f'{path}.part').write_bytes(b'OLD')
                    info = {'url': f'{self.url}/guarded', '_dash_guarded': True,
                            '_dash_observation': {'stale': True}}
                    if strict:
                        info.update(_strict_byte_range=True, http_headers={'Range': 'bytes=0-2'})
                    with YoutubeDL(options, auto_init=False) as ydl:
                        ydl.urlopen = Mock(side_effect=HTTPError(response))
                        with self.assertRaises(HTTPError):
                            HttpFD(ydl, options).real_download(str(path), info)
                        ydl.urlopen.assert_called_once()
                    response.read.assert_not_called()
                    response.close.assert_called_once()
                    self.assertNotIn('_dash_observation', info)
                    self.assertFalse(path.exists())
                    self.assertEqual(pathlib.Path(f'{path}.part').read_bytes(), b'OLD')

    def test_mismatched_range_responses_are_refused(self):
        for endpoint in ('ignore', 'wrong', 'unsatisfiable'):
            with self.subTest(endpoint=endpoint):
                info = self.info([{'path': endpoint, 'byte_range': {'start': 2, 'end': 5}}])
                with self.assertRaises(DownloadError):
                    self.download(info, endpoint)
                self.assertFalse((self.root / endpoint).exists())

    def test_fragment_query_preserves_empty_fields(self):
        info = self.info([
            {'path': 'data?a=1', 'byte_range': {'start': 0, 'end': 4}},
            {'path': 'data?a=1', 'byte_range': {'start': 4, 'end': 8}},
        ])
        info['extra_param_to_segment_url'] = 'b=2&&c=3'
        self.assertTrue(self.download(info, 'query-fields'))
        self.assertEqual((self.root / 'query-fields').read_bytes(), b'ABCDEFGH')
        self.assertEqual(self.server.requests, [
            ('/data?a=1&b=2&&c=3', 'bytes=0-3'),
            ('/data?a=1&b=2&&c=3', 'bytes=4-7'),
        ])

    def test_parser_to_wire_inclusive_conversion(self):
        doc = xml.etree.ElementTree.fromstring(
            '<MPD mediaPresentationDuration="PT1S"><Period><AdaptationSet mimeType="video/mp4">'
            '<Representation id="v"><BaseURL>data</BaseURL><SegmentList>'
            '<Initialization range="0-0"/><SegmentURL mediaRange="2-4"/>'
            '</SegmentList></Representation></AdaptationSet></Period></MPD>')
        from yt_dlp.extractor.common import InfoExtractor

        with YoutubeDL(self.params, auto_init=False) as ydl:
            fmt, = InfoExtractor(ydl)._parse_mpd_formats(
                doc, mpd_url=f'{self.url}/manifest.mpd')
        self.assertTrue(self.download(fmt, 'converted'))
        self.assertEqual((self.root / 'converted').read_bytes(), b'ACDE')
        self.assertEqual(self.server.requests[-2:], [('/data', 'bytes=0-0'), ('/data', 'bytes=2-4')])


if __name__ == '__main__':
    unittest.main()
