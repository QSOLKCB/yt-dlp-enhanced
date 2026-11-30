#!/usr/bin/env python3

# Allow direct execution
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


import http.server
import tempfile
import pathlib
import re
import threading

from test.helper import http_server_port, try_rm
from yt_dlp import YoutubeDL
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
                    responses = []
                    for body in (b'FG' if boundary == 'retry-open' else b'FGHIJ', b'FGHIJ'):
                        headers = email.message.Message()
                        headers['Content-Range'] = 'bytes 5-9/10'
                        headers['Content-Length'] = '5'
                        response = Mock(status=206, headers=headers)
                        response.read.side_effect = [body, b'']
                        responses.append(response)

                    def handoff():
                        stage.rename(root / 'original')
                        other.rename(stage)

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
                        self.assertEqual(owner.read(), b'OTHER-JOB')
                    self.assertFalse(path.exists())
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

                    def read(_):
                        block = next(blocks)
                        if mode == 'changed' and block == b'BC':
                            stage.rename(original)
                            stage.write_bytes(b'PRESERVE')
                        return block

                    response.read.side_effect = read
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


if __name__ == '__main__':
    unittest.main()
