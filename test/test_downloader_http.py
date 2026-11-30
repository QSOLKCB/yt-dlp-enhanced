#!/usr/bin/env python3

# Allow direct execution
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


import contextlib
import errno
import http.server
import itertools
import json
import pathlib
import re
import tempfile
import threading
import xml.etree.ElementTree
from unittest.mock import patch

from test.helper import http_server_port, try_rm
from yt_dlp import YoutubeDL
from yt_dlp.downloader import get_suitable_downloader
from yt_dlp.downloader.dash import DashSegmentsFD
from yt_dlp.downloader.http import DASH_EXTENT_CONFLICT, DASH_MAX_RESOURCE_SIZE, HttpFD, dash_merge_extent, dash_resource_key, parse_http_size
from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.utils import DownloadError, ExtractorError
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
        if self.path == '/regular':
            self.serve()
        elif self.path == '/no-content-length':
            self.serve(content_length=False)
        elif self.path == '/no-range':
            self.serve(range=False)
        elif self.path == '/no-range-no-content-length':
            self.serve(range=False, content_length=False)
        else:
            assert False


class TestHTTPResourceExtent(unittest.TestCase):
    def test_resource_identity_ignores_only_the_fragment(self):
        url = 'https://fixture.invalid/item'
        self.assertNotEqual(dash_resource_key(url), dash_resource_key(url + '?'))
        for suffix in ('', '?', '?x=%2F&&q'):
            self.assertEqual(dash_resource_key(url + suffix), dash_resource_key(url + suffix + '#part'))

    def test_wire_decimal(self):
        for value in (0, 1, 17, DASH_MAX_RESOURCE_SIZE):
            self.assertEqual(parse_http_size('0' * 64 + str(value)), value)
        for raw in ('', '1.0', '+1', '１', str(DASH_MAX_RESOURCE_SIZE + 1), '0' * 4097):
            self.assertIsNone(parse_http_size(raw))

    def test_intersection_of_extent_observations(self):
        domain = set(range(5))
        observations = [(None, n) for n in range(4)] + [(n, n) for n in range(4)]
        for sequence in itertools.product(observations, repeat=4):
            feasible = domain.copy()
            actual = None
            for total, lower in sequence:
                feasible &= {n for n in domain if n >= lower and total in (None, n)}
                actual = dash_merge_extent(actual, total, lower)
            if actual is DASH_EXTENT_CONFLICT:
                represented = set()
            elif actual is None:
                represented = domain
            elif actual < 0:
                represented = {n for n in domain if n >= -actual}
            else:
                represented = {actual}
            self.assertEqual(represented, feasible, sequence)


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

    def test_regular(self):
        self.download_all({})

    def test_chunked(self):
        self.download_all({
            'http_chunk_size': 1000,
        })


class DASHRangeHandler(http.server.BaseHTTPRequestHandler):
    data = b'ABCDEFGHIJ'

    def log_message(self, format, *args):
        pass

    def do_HEAD(self):
        self.server.head_requests.append(self.path)
        self.send_response(200)
        if getattr(self.server, 'head_partial', False):
            self.send_header('Content-Range', 'bytes 0-9/20')
        if self.server.etag:
            self.send_header('ETag', self.server.etag)
        self.send_header('Content-Length', str(getattr(self.server, 'head_size', len(self.data))))
        self.end_headers()

    def do_GET(self):
        self.server.requests.append((self.path, self.headers.get('Range')))
        if self.path in ('/alias1', '/alias2'):
            self.send_response(302)
            self.send_header('Location', '/versioned')
            self.end_headers()
            return
        if self.headers.get('Range') == 'bytes=0-5' and getattr(self.server, 'cover_failures', 0):
            self.server.cover_failures -= 1
            self.send_error(self.server.cover_status)
            return
        if self.path == '/ordinary-error':
            self.send_error(404)
            return
        tag = self.server.etag
        source = b'' if self.path == '/empty' else self.data
        if self.path.startswith('/edition;?'):
            source = (b'Y' if 'edition=' in self.path.split('?', 1)[1].split('&') else b'X') * len(self.data)
        if self.path == '/versioned':
            version = self.server.versions.pop(0)
            tag, source = version
        if self.path == '/suffix' and self.headers.get('Range') == 'bytes=-3':
            self.send_response(206)
            self.send_header('Content-Range', 'bytes 7-9/10')
            self.send_header('Content-Length', '3')
            self.end_headers()
            self.wfile.write(source[-3:])
            return
        requested = re.fullmatch(r'bytes=([0-9]+)-([0-9]+)', self.headers.get('Range', ''))
        if self.path == '/ignore' or not requested:
            self.send_response(200)
            data = source
        else:
            start, end = map(int, requested.groups())
            if self.path == '/unsatisfiable' or not 0 <= start <= end < len(self.data):
                self.send_response(416)
                self.send_header('Content-Range', f'bytes */{len(self.data)}')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            self.send_response(206)
            data = source[start:end + 1]
            content_range = f'bytes {start}-{end}/{len(self.data)}'
            if self.path == '/wrong-start':
                content_range = f'bytes {start + 1}-{end + 1}/{len(self.data)}'
            elif self.path == '/wrong-end':
                content_range = f'bytes {start}-{end + 1}/{len(self.data)}'
            elif self.path == '/junk':
                content_range += ' junk'
            elif self.path == '/short':
                data = data[:-1]
            elif self.path == '/long':
                data += b'Z'
            self.send_header('Content-Range', content_range)
        if self.path == '/mixed-total' and not requested:
            data += b'K'
        if self.path not in ('/short', '/long'):
            self.send_header('Content-Length', str(len(data)))
        if tag:
            self.send_header('ETag', tag)
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(data)


class TestDASHByteRanges(unittest.TestCase):
    def setUp(self):
        self.server = http.server.HTTPServer(('127.0.0.1', 0), DASHRangeHandler)
        self.server.requests = []
        self.server.head_requests = []
        self.server.etag = '"fixture-v1"'
        self.server.versions = []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.shutdown)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = pathlib.Path(self.directory.name)
        self.url = f'http://127.0.0.1:{http_server_port(self.server)}'
        self.params = {'quiet': True, 'noprogress': True, 'cachedir': False,
                       'logger': FakeLogger(), 'proxy': '', 'retries': 0, 'fragment_retries': 0,
                       'skip_unavailable_fragments': False}

    def info(self, fragments):
        return {'url': self.url + '/manifest.mpd', 'protocol': 'http_dash_segments',
                'fragment_base_url': self.url + '/', 'fragments': fragments, 'ext': 'mp4'}

    def download(self, info, name, **kwargs):
        params = {**self.params, **kwargs}
        path = self.root / name
        with YoutubeDL(params, auto_init=False) as ydl:
            fd = get_suitable_downloader(info, params)
            self.assertIs(fd, DashSegmentsFD)
            return fd(ydl, params).download(str(path), info)[0]

    def test_explicit_range_in_test_mode(self):
        params = {**self.params, 'test': True}
        for strict, expected in ((False, b'CD'), (True, b'CDEF')):
            with self.subTest(strict=strict), YoutubeDL(params, auto_init=False) as ydl:
                downloader = HttpFD(ydl, params)
                downloader._TEST_FILE_SIZE = 2
                info = {'url': f'{self.url}/data', 'http_headers': {'Range': 'bytes=2-5'}, '_strict_byte_range': strict}
                path = self.root / f'sample-{strict}'
                self.assertTrue(downloader.real_download(str(path), info))
                self.assertEqual(path.read_bytes(), expected)

    def test_fragment_query_preserves_path_parameter(self):
        info = self.info([{'path': 'data;', 'byte_range': {'start': 0, 'end': 1}}])
        info['extra_param_to_segment_url'] = 'lang=en'
        self.assertTrue(self.download(info, 'parameter'))
        self.assertEqual(self.server.requests, [('/data;?lang=en', 'bytes=0-0')])
        self.assertEqual((self.root / 'parameter').read_bytes(), b'A')

    def test_fragment_query_selector_before_resume_commitment(self):
        info = self.info([
            {'path': 'edition;', 'byte_range': {'start': 0, 'end': 1}},
            {'path': 'edition;', 'byte_range': {'start': 1, 'end': 11}},
        ])
        info['extra_param_to_segment_url'] = 'tag=one'
        with self.assertRaises(DownloadError):
            self.download(info, 'edition')
        self.assertEqual((self.root / 'edition.part').read_bytes(), b'X')
        self.server.requests.clear()
        info['extra_param_to_segment_url'] = 'tag=one&edition='
        info['fragments'][1]['byte_range']['end'] = 2
        self.assertTrue(self.download(info, 'edition'))
        self.assertEqual((self.root / 'edition').read_bytes(), b'YY')
        self.assertEqual(self.server.requests, [('/edition;?tag=one&edition=', f'bytes={i}-{i}') for i in (0, 1)])
        self.assertEqual(self.server.head_requests, [])

    def test_guarded_file_requires_staging(self):
        fragments = [{'path': 'data', 'byte_range': {'start': 0, 'end': 1}}, {'path': 'missing'}]
        for plan in (fragments, lambda ctx: iter(fragments)):
            with self.subTest(plan=type(plan).__name__), self.assertRaisesRegex(DownloadError, 'temporary aggregate'):
                self.download(self.info(plan), 'guarded', nopart=True)
            self.assertFalse((self.root / 'guarded').exists())
        self.assertFalse(self.server.requests)
        self.assertTrue(self.download(self.info([{'path': 'data'}]), 'ordinary', nopart=True))
        self.assertEqual((self.root / 'ordinary').read_bytes(), b'ABCDEFGHIJ')

    def test_empty_guarded_fragment(self):
        info = self.info([{'path': 'empty'}, {'path': 'data', 'byte_range': {'start': 1, 'end': 3}}])
        self.assertTrue(self.download(info, 'empty-fragment'))
        self.assertEqual((self.root / 'empty-fragment').read_bytes(), b'BC')

    def test_explicit_http_selection(self):
        for selection, endpoint, expected in (
                ('bytes=2-5', 'data', b'CDEF'), ('bytes=-3', 'suffix', b'HIJ'),
                ('bytes=2-5', 'ignore', None), ('bytes=-3', 'ignore', None), ('bytes=7-', 'ignore', None)):
            for existing in (b'', b'H'):
                with self.subTest(selection=selection, endpoint=endpoint, existing=existing):
                    path = self.root / f'selection-{len(self.server.requests)}'
                    path.with_suffix('.part').write_bytes(existing)
                    info = {'url': f'{self.url}/{endpoint}', 'http_headers': {'Range': selection}}
                    params = {**self.params, 'http_chunk_size': 1}
                    with YoutubeDL(params, auto_init=False) as ydl:
                        downloader = HttpFD(ydl, params)
                        if expected is None:
                            with self.assertRaises(DownloadError):
                                downloader.real_download(str(path), info)
                            self.assertFalse(path.exists())
                        else:
                            self.assertTrue(downloader.real_download(str(path), info))
                            self.assertEqual(path.read_bytes(), expected)
                    self.assertEqual(self.server.requests[-1], ('/' + endpoint, selection))

    def test_manifest_to_actual_bytes(self):
        doc = xml.etree.ElementTree.fromstring(
            '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT4S">'
            '<Period><AdaptationSet mimeType="audio/mp4" codecs="mp4a.40.2">'
            '<Representation id="a"><BaseURL>data</BaseURL><SegmentList duration="2">'
            '<Initialization range="0-0"/><SegmentURL mediaRange="4-5"/>'
            '<SegmentURL mediaRange="2-3"/></SegmentList></Representation></AdaptationSet></Period></MPD>')
        with YoutubeDL(self.params, auto_init=False) as ydl:
            formats, _ = InfoExtractor(ydl)._parse_mpd_formats_and_subtitles(
                doc, mpd_url=self.url + '/manifest.mpd', mpd_base_url=self.url + '/')
        self.assertEqual(len(formats), 1)
        for external in ('native', 'ffmpeg', 'aria2c'):
            with self.subTest(external=external):
                self.server.requests.clear()
                self.assertTrue(self.download(formats[0].copy(), external, external_downloader=external))
                self.assertEqual((self.root / external).read_bytes(), b'AEFCD')
                self.assertEqual(self.server.requests, [
                    ('/data', 'bytes=0-0'), ('/data', 'bytes=4-5'), ('/data', 'bytes=2-3')])

    def test_connected_period_addressing_and_role_order(self):
        doc = xml.etree.ElementTree.fromstring(
            '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011">'
            '<Period id="p1" duration="PT1S"><AdaptationSet id="1" mimeType="video/mp4">'
            '<Role schemeIdUri="urn:test" value="main"/><Role schemeIdUri="urn:test" value="alternate"/>'
            '<Representation id="v"><SegmentList><SegmentURL media="data" mediaRange="0-0"/>'
            '</SegmentList></Representation></AdaptationSet></Period>'
            '<Period id="p2" duration="PT1S"><AdaptationSet id="1" mimeType="video/mp4">'
            '<Role schemeIdUri="urn:test" value="alternate"/><Role schemeIdUri="urn:test" value="main"/>'
            '<SupplementalProperty schemeIdUri="urn:mpeg:dash:period-connectivity:2015" value="p1"/>'
            '<Representation id="v"><SegmentList><SegmentURL media="data2"/>'
            '</SegmentList></Representation></AdaptationSet></Period></MPD>')
        with YoutubeDL(self.params, auto_init=False) as ydl:
            formats, _ = InfoExtractor(ydl)._parse_mpd_formats_and_subtitles(
                doc, mpd_url=self.url + '/manifest.mpd', mpd_base_url=self.url + '/')
        self.assertEqual(len(formats), 1)
        self.assertTrue(self.download(formats[0], 'connected'))
        self.assertEqual((self.root / 'connected').read_bytes(), b'AABCDEFGHIJ')

    def test_template_exact_count_and_query_reference(self):
        doc = xml.etree.ElementTree.fromstring(
            '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT0.07S">'
            '<Period><AdaptationSet mimeType="video/mp4"><Representation id="v">'
            '<SegmentTemplate timescale="100" duration="1" media="?chunk=$Number$&amp;sig=a%2Fb"/>'
            '</Representation></AdaptationSet></Period></MPD>')
        with YoutubeDL(self.params, auto_init=False) as ydl:
            formats, _ = InfoExtractor(ydl)._parse_mpd_formats_and_subtitles(
                doc, mpd_url=self.url + '/asset/live.mpd?manifest=old', mpd_base_url=self.url + '/asset/')
        self.assertEqual(len(formats), 1)
        self.assertEqual([f['url'] for f in formats[0]['fragments']], [
            f'{self.url}/asset/live.mpd?chunk={i}&sig=a%2Fb' for i in range(1, 8)])

    def test_round_v_period_connectivity(self):
        def period(pid, connections, media):
            descriptors = ''.join(
                f'<SupplementalProperty schemeIdUri="urn:mpeg:dash:period-continuity:2015" value="{source}"/>'
                for source in connections)
            return (f'<Period id="{pid}" duration="PT1S"><AdaptationSet id="1" mimeType="video/mp4">'
                    f'{descriptors}<Representation id="v"><SegmentList>{media}</SegmentList>'
                    '</Representation></AdaptationSet></Period>')

        def parse(periods):
            doc = xml.etree.ElementTree.fromstring('<MPD>' + ''.join(periods) + '</MPD>')
            with YoutubeDL(self.params, auto_init=False) as ydl:
                return InfoExtractor(ydl)._parse_mpd_formats_and_subtitles(
                    doc, mpd_url=self.url + '/manifest.mpd', mpd_base_url=self.url + '/')[0]

        a = period('p0', [], '<SegmentURL media="data" mediaRange="0-0"/>')
        b = period('p1', ['p0'], '<SegmentURL media="data2"/>')
        c = period('p2', ['p0', 'p1'], '<SegmentURL media="data" mediaRange="2-2"/>')
        formats = parse([a, b, c])
        self.assertEqual(len(formats), 1)
        self.assertTrue(self.download(formats[0], 'continuity'))
        self.assertEqual((self.root / 'continuity').read_bytes(), b'AABCDEFGHIJC')
        with self.assertRaises(ExtractorError):
            parse([a, a, b])
        with self.assertRaises(ExtractorError):
            parse([a.replace(' id="p0"', ''), b.replace('value="p0"', 'value="period-0"')])

    def test_round_v_lazy_failure_is_fatal(self):
        for workers in (1, 3):
            with self.subTest(workers=workers):
                info = self.info(lambda ctx: iter([
                    {'path': 'data'}, {'path': 'ordinary-error'},
                    {'path': 'data', 'byte_range': {'start': 0, 'end': 1}},
                ]))
                name = f'lazy-failure-{workers}'
                with self.assertRaises(DownloadError):
                    self.download(info, name, skip_unavailable_fragments=True,
                                  concurrent_fragment_downloads=workers)
                self.assertFalse((self.root / name).exists())

    def test_round_v_bounded_decimal_duration(self):
        for duration, expected in (('1e-100000000', 0), ('0.000000000000000001', 0), ('1.0', 8)):
            with self.subTest(duration=duration):
                doc = xml.etree.ElementTree.fromstring(
                    '<MPD mediaPresentationDuration="P0Y0M0DT0H0M0.070000000000000001S">'
                    '<Period><AdaptationSet mimeType="video/mp4"><Representation id="v">'
                    f'<SegmentTemplate timescale="100" duration="{duration}" media="s-$Number$"/>'
                    '</Representation></AdaptationSet></Period></MPD>')
                with YoutubeDL(self.params, auto_init=False) as ydl:
                    formats, _ = InfoExtractor(ydl)._parse_mpd_formats_and_subtitles(
                        doc, mpd_url=self.url + '/manifest.mpd', mpd_base_url=self.url + '/')
                self.assertEqual(sum(len(f['fragments']) for f in formats), expected)

    def test_range_response_rejection(self):
        for mode in ('ignore', 'wrong-start', 'wrong-end', 'junk', 'short', 'long', 'unsatisfiable'):
            with self.subTest(mode=mode):
                info = self.info([{'path': mode, 'byte_range': {'start': 2, 'end': 5}}])
                with self.assertRaises(DownloadError):
                    self.download(info, mode)
                self.assertFalse((self.root / mode).exists())
                self.assertEqual(self.server.requests[-1], ('/' + mode, 'bytes=2-4'))

    def test_range_partial_resume(self):
        path = self.root / 'resume'
        # A genuine committed prefix and an unverified partial sidefile.
        info = self.info([
            {'path': 'data', 'byte_range': {'start': 0, 'end': 1}},
            {'path': 'unsatisfiable', 'byte_range': {'start': 4, 'end': 7}},
        ])
        with self.assertRaises(DownloadError):
            self.download(info, path.name)
        (self.root / 'resume.part-Frag2.part').write_bytes(b'X')
        info['fragments'][1]['path'] = 'data'
        self.server.requests.clear()
        self.assertTrue(self.download(info, path.name))
        self.assertEqual(path.read_bytes(), b'AEFG')
        self.assertEqual(self.server.requests, [('/data', 'bytes=4-6')])

    def test_rejected_range_preserves_completed_fragments(self):
        for workers in (1, 2):
            with self.subTest(workers=workers):
                path = self.root / f'retry-{workers}'
                info = self.info([
                    {'path': 'data', 'byte_range': {'start': 0, 'end': 1}},
                    {'path': 'unsatisfiable', 'byte_range': {'start': 4, 'end': 7}},
                ])
                with self.assertRaises(DownloadError):
                    self.download(info, path.name, concurrent_fragment_downloads=workers)
                self.assertFalse(path.exists())
                self.assertEqual(path.with_suffix('.part').read_bytes(), b'A')

                self.server.requests.clear()
                info['fragments'][1]['path'] = 'data'
                self.assertTrue(self.download(info, path.name, concurrent_fragment_downloads=workers))
                self.assertEqual(self.server.requests, [('/data', 'bytes=4-6')])
                self.assertEqual(path.read_bytes(), b'AEFG')

    def test_changed_or_corrupted_prefix_restarts(self):
        for mode in ('range', 'content', 'index', 'length'):
            with self.subTest(mode=mode):
                path = self.root / mode
                info = self.info([
                    {'path': 'data', 'byte_range': {'start': 0, 'end': 1}},
                    {'path': 'unsatisfiable', 'byte_range': {'start': 4, 'end': 7}},
                ])
                with self.assertRaises(DownloadError):
                    self.download(info, mode)
                expected = b'AEFG'
                if mode == 'range':
                    info['fragments'][0]['byte_range'] = {'start': 1, 'end': 2}
                    expected = b'BEFG'
                elif mode == 'content':
                    path.with_suffix('.part').write_bytes(b'X')
                elif mode == 'length':
                    path.with_suffix('.part').write_bytes(b'WRONG')
                else:
                    journal = path.with_suffix('.ytdl')
                    state = json.loads(journal.read_text(encoding='utf-8'))
                    state['downloader']['current_fragment']['index'] = 999
                    journal.write_text(json.dumps(state), encoding='utf-8')
                info['fragments'][1]['path'] = 'data'
                self.server.requests.clear()
                self.assertTrue(self.download(info, mode))
                self.assertEqual(path.read_bytes(), expected)
                self.assertEqual(len(self.server.requests), 2)

    def test_resume_requires_remote_continuity(self):
        for mode in ('changed-etag', 'missing-etag'):
            with self.subTest(mode=mode):
                self.server.etag = '"fixture-v1"' if mode == 'changed-etag' else None
                info = self.info([
                    {'path': 'data', 'byte_range': {'start': 0, 'end': 1}},
                    {'path': 'unsatisfiable', 'byte_range': {'start': 4, 'end': 7}},
                ])
                with self.assertRaises(DownloadError):
                    self.download(info, mode)
                # Even if the next attempt has a valid tag, the old
                # unvalidated prefix must not be reused.
                self.server.etag = '"fixture-v2"'
                info['fragments'][1]['path'] = 'data'
                self.server.requests.clear()
                self.assertTrue(self.download(info, mode))
                self.assertEqual((self.root / mode).read_bytes(), b'AEFG')
                self.assertEqual(self.server.requests, [('/data', 'bytes=0-0'), ('/data', 'bytes=4-6')])

    def test_effective_resource_continuity(self):
        for workers in (1, 2):
            for first, second in ((None, '"v2"'), ('W/"v1"', '"v2"'),
                                  ('"v1"', '"v2"'), ('"v1"', None), (None, None)):
                with self.subTest(workers=workers, first=first, second=second):
                    self.server.versions = [(first, DASHRangeHandler.data),
                                            (second, DASHRangeHandler.data.lower())]
                    name = f'version-{workers}-{len(self.server.requests)}'
                    info = self.info([
                        {'path': 'alias1', 'byte_range': {'start': 0, 'end': 1}},
                        {'path': 'alias2', 'byte_range': {'start': 4, 'end': 6}},
                    ])
                    with self.assertRaises(DownloadError):
                        self.download(info, name, concurrent_fragment_downloads=workers)
                    self.assertFalse((self.root / name).exists())

    def test_untagged_compact_ranges_use_one_snapshot(self):
        for workers in (1, 3):
            for tag in (None, 'W/"fixture"'):
                with self.subTest(workers=workers, tag=tag):
                    self.server.etag = tag
                    self.server.requests.clear()
                    info = self.info([
                        {'path': 'data', 'byte_range': {'start': 0, 'end': 1}},
                        {'path': 'data', 'byte_range': {'start': 4, 'end': 6}},
                        {'path': 'data', 'byte_range': {'start': 2, 'end': 4}},
                    ])
                    name = f'cover-{workers}-{tag is None}'
                    self.assertTrue(self.download(info, name, concurrent_fragment_downloads=workers))
                    self.assertEqual((self.root / name).read_bytes(), b'AEFCD')
                    self.assertEqual(len(self.server.requests), 2)
                    self.assertEqual(self.server.requests[1], ('/data', 'bytes=0-5'))

    def test_shared_snapshot_retry_budget(self):
        self.server.etag = None
        fragments = [{'path': 'data', 'byte_range': {'start': start, 'end': end}}
                     for start, end in ((0, 1), (4, 6), (2, 4))]
        for workers in (1, 2, 4, 8, 16):
            for status, failures, retries in ((404, 1, 1), (416, 1, 1), (404, 2, 0), (416, 4, 3)):
                with self.subTest(workers=workers, status=status, failures=failures, retries=retries):
                    self.server.requests.clear()
                    self.server.cover_failures = failures
                    self.server.cover_status = status
                    name = f'snapshot-{workers}-{status}-{retries}'
                    params = {'concurrent_fragment_downloads': workers, 'fragment_retries': retries}
                    if failures <= retries:
                        self.assertTrue(self.download(self.info(fragments), name, **params))
                        self.assertEqual((self.root / name).read_bytes(), b'AEFCD')
                    else:
                        with self.assertRaises(DownloadError):
                            self.download(self.info(fragments), name, **params)
                        self.assertFalse((self.root / name).exists())
                    self.assertEqual(len(self.server.requests), 2 + min(failures, retries))
                    self.assertEqual(list(self.root.glob(f'{name}.part-Frag*')), [])

    def test_mixed_resource_totals_rejected(self):
        for workers in (1, 2):
            for reverse in (False, True):
                fragments = [
                    {'path': 'mixed-total', 'byte_range': {'start': 0, 'end': 1}},
                    {'path': 'mixed-total'},
                ]
                if reverse:
                    fragments.reverse()
                name = f'mixed-total-{workers}-{reverse}'
                with self.assertRaises(DownloadError):
                    self.download(self.info(fragments), name, concurrent_fragment_downloads=workers)
                self.assertFalse((self.root / name).exists())

    def test_unrelated_untagged_ordinary_fragments(self):
        self.server.etag = None
        info = self.info([
            {'path': 'data'},
            {'path': 'data'},
            {'path': 'data2', 'byte_range': {'start': 0, 'end': 1}},
        ])
        self.assertTrue(self.download(info, 'untagged-other'))
        self.assertEqual((self.root / 'untagged-other').read_bytes(), b'ABCDEFGHIJABCDEFGHIJA')

    def test_lazy_guard_does_not_splice_or_publish_on_conflict(self):
        self.server.versions = [('"v1"', DASHRangeHandler.data),
                                ('"v2"', DASHRangeHandler.data.lower())]
        info = self.info(lambda ctx: iter([
            {'path': 'versioned', 'byte_range': {'start': 0, 'end': 1}},
            {'path': 'versioned'},
        ]))
        with self.assertRaises(DownloadError):
            self.download(info, 'lazy-conflict', skip_unavailable_fragments=True, http_chunk_size=4)
        self.assertFalse((self.root / 'lazy-conflict').exists())

    def test_resume_groups_fragment_only_url_variants(self):
        for count in (256, 257):
            with self.subTest(count=count):
                info = self.info([
                    *({'path': f'data#f{i}', 'byte_range': {'start': 0, 'end': 1}} for i in range(count)),
                    {'path': 'unsatisfiable', 'byte_range': {'start': 1, 'end': 2}},
                ])
                with self.assertRaises(DownloadError):
                    self.download(info, str(count))
                info['fragments'][-1]['path'] = 'data'
                self.server.head_requests.clear()
                self.server.requests.clear()
                self.assertTrue(self.download(info, str(count)))
                self.assertEqual((self.root / str(count)).read_bytes(), b'A' * count + b'B')
                self.assertEqual(self.server.head_requests, ['/data'])
                self.assertEqual(self.server.requests, [('/data', 'bytes=1-1')])

    def test_changed_remote_size_restarts(self):
        info = self.info([
            {'path': 'data', 'byte_range': {'start': 0, 'end': 1}},
            {'path': 'unsatisfiable', 'byte_range': {'start': 4, 'end': 7}},
        ])
        with self.assertRaises(DownloadError):
            self.download(info, 'total')
        self.server.head_size = 999
        info['fragments'][1]['path'] = 'data'
        self.server.requests.clear()
        self.assertTrue(self.download(info, 'total'))
        self.assertEqual((self.root / 'total').read_bytes(), b'AEFG')
        self.assertEqual(self.server.requests, [('/data', 'bytes=0-0'), ('/data', 'bytes=4-6')])

    def test_checkpoint_only_contains_committed_resources(self):
        info = self.info([
            {'path': 'first', 'byte_range': {'start': 0, 'end': 1}},
            {'path': 'unsatisfiable', 'byte_range': {'start': 4, 'end': 7}},
            {'path': 'later', 'byte_range': {'start': 8, 'end': 9}},
        ])
        with self.assertRaises(DownloadError):
            self.download(info, 'prefetch', concurrent_fragment_downloads=3)
        journal = self.root / 'prefetch.ytdl'
        state = json.loads(journal.read_text(encoding='utf-8'))['downloader']
        self.assertEqual(state['current_fragment']['index'], 1)
        self.assertEqual(state['extra_state']['resource_count'], 1)
        info['fragments'][1]['path'] = 'second'
        self.server.requests.clear()
        self.assertTrue(self.download(info, 'prefetch', concurrent_fragment_downloads=3))
        self.assertEqual((self.root / 'prefetch').read_bytes(), b'AEFGI')
        self.assertEqual(self.server.head_requests, ['/first'])
        self.assertCountEqual(self.server.requests, [('/second', 'bytes=4-6'), ('/later', 'bytes=8-8')])

    def test_head_partial_extent_restarts(self):
        info = self.info([
            {'path': 'data', 'byte_range': {'start': 0, 'end': 1}},
            {'path': 'unsatisfiable', 'byte_range': {'start': 4, 'end': 7}},
        ])
        with self.assertRaises(DownloadError):
            self.download(info, 'partial-head')
        self.server.head_partial = True
        info['fragments'][1]['path'] = 'data'
        self.server.requests.clear()
        self.assertTrue(self.download(info, 'partial-head'))
        self.assertEqual(self.server.head_requests, ['/data'])
        self.assertEqual(self.server.requests, [('/data', 'bytes=0-0'), ('/data', 'bytes=4-6')])
        self.assertEqual((self.root / 'partial-head').read_bytes(), b'AEFG')

    def test_resource_changes_between_resume_head_and_get(self):
        info = self.info([
            {'path': 'versioned', 'byte_range': {'start': 0, 'end': 1}},
            {'path': 'unsatisfiable', 'byte_range': {'start': 4, 'end': 7}},
        ])
        self.server.versions = [(self.server.etag, DASHRangeHandler.data)]
        with self.assertRaises(DownloadError):
            self.download(info, 'raced')
        info['fragments'][1]['path'] = 'versioned'
        self.server.versions = [('"changed"', DASHRangeHandler.data.lower())]
        self.server.requests.clear()
        with self.assertRaises(DownloadError):
            self.download(info, 'raced')
        self.assertEqual(self.server.head_requests, ['/versioned'])
        self.assertEqual(self.server.requests, [('/versioned', 'bytes=4-6')])
        self.assertFalse((self.root / 'raced').exists())

    def test_sidefile_cleanup_at_checkpoint_replacement(self):
        info = self.info([
            {'path': 'data', 'byte_range': {'start': i, 'end': i + 1}} for i in (2, 0, 1)])
        write = DashSegmentsFD._write_ytdl_file

        def interrupt(fd, ctx):
            write(fd, ctx)
            if ctx.get('committed_fragment_index') == 2:
                raise OSError('after checkpoint replacement')

        for keep in (False, True):
            with self.subTest(keep=keep):
                name = f'cleanup-{keep}'
                sidefile = self.root / f'{name}.part-Frag2'
                with patch.object(DashSegmentsFD, '_write_ytdl_file', interrupt), self.assertRaisesRegex(
                        OSError, 'after checkpoint replacement'):
                    self.download(info, name, keep_fragments=keep)
                self.assertEqual(sidefile.exists(), keep)
                self.server.requests.clear()
                self.assertTrue(self.download(info, name, keep_fragments=keep))
                self.assertEqual((self.root / name).read_bytes(), b'CAB')
                self.assertEqual(self.server.requests, [('/data', 'bytes=1-1')])
                self.assertEqual(sidefile.exists(), keep)

    def test_checkpoint_disabled_after_suppressed_sidefile_error(self):
        info = self.info([
            {'path': 'data', 'byte_range': {'start': 2, 'end': 3}},
            {'path': 'data', 'byte_range': {'start': 0, 'end': 1}},
            {'path': 'unsatisfiable', 'byte_range': {'start': 1, 'end': 2}},
        ])
        sidefile = self.root / 'owned.part-Frag2'
        lookalike = self.root / 'owned.part-Frag2.keep'
        lookalike.write_bytes(b'keep')
        remove = os.remove

        def deny(path):
            if pathlib.Path(path) == sidefile:
                raise PermissionError(errno.EACCES, 'denied', path)
            return remove(path)

        params = {**self.params, 'ignoreerrors': True, 'file_access_retries': 0}
        with patch('os.remove', deny), YoutubeDL(params, auto_init=False) as ydl:
            self.assertFalse(DashSegmentsFD(ydl, params).download(str(self.root / 'owned'), info)[0])
            self.assertEqual(ydl._download_retcode, 1)
        state = json.loads((self.root / 'owned.ytdl').read_text())['downloader']['extra_state']
        self.assertEqual(state, {'dash_resume_version': 6, 'disabled': True})
        self.assertEqual(sidefile.read_bytes(), b'A')
        info['fragments'][-1]['path'] = 'data'
        self.server.requests.clear()
        self.assertTrue(self.download(info, 'owned'))
        self.assertEqual((self.root / 'owned').read_bytes(), b'CAB')
        self.assertEqual(self.server.requests, [('/data', r) for r in ('bytes=2-2', 'bytes=0-0', 'bytes=1-1')])
        self.assertFalse(self.server.head_requests)
        self.assertFalse(sidefile.exists())
        self.assertEqual(lookalike.read_bytes(), b'keep')

    def test_corrupt_checkpoint_rejected_before_head(self):
        for mode in ('old-version', 'oversized', 'partial-json', 'invalid-digest', 'count'):
            with self.subTest(mode=mode):
                info = self.info([
                    {'path': 'data', 'byte_range': {'start': 0, 'end': 1}},
                    {'path': 'unsatisfiable', 'byte_range': {'start': 4, 'end': 7}},
                ])
                with self.assertRaises(DownloadError):
                    self.download(info, mode)
                journal = self.root / f'{mode}.ytdl'
                payload = json.loads(journal.read_text(encoding='utf-8'))
                state = payload['downloader']['extra_state']
                if mode == 'old-version':
                    state['dash_resume_version'] = 5
                elif mode == 'invalid-digest':
                    state['receipts_sha256'] = ''
                elif mode == 'count':
                    state['resource_count'] = 257
                record = json.dumps(payload)
                if mode == 'oversized':
                    record += ' ' * 4096
                elif mode == 'partial-json':
                    record = record[:-1]
                journal.write_text(record, encoding='utf-8')
                info['fragments'][1]['path'] = 'data'
                self.server.requests.clear()
                self.server.head_requests.clear()
                self.assertTrue(self.download(info, mode))
                self.assertEqual(self.server.head_requests, [])
                self.assertEqual(self.server.requests, [('/data', 'bytes=0-0'), ('/data', 'bytes=4-6')])
                self.assertEqual((self.root / mode).read_bytes(), b'AEFG')

    def test_ordinary_resume_without_etag(self):
        self.server.etag = None
        info = self.info([{'path': 'data'}, {'path': 'ordinary-error'}])
        with self.assertRaises(DownloadError):
            self.download(info, 'ordinary')
        info['fragments'][1]['path'] = 'data2'
        self.server.requests.clear()
        self.assertTrue(self.download(info, 'ordinary'))
        self.assertEqual((self.root / 'ordinary').read_bytes(), DASHRangeHandler.data * 2)
        self.assertEqual(self.server.requests, [('/data2', None)])

    def test_legacy_range_resume_restarts(self):
        path = self.root / 'legacy'
        (self.root / 'legacy.part').write_bytes(DASHRangeHandler.data)
        (self.root / 'legacy.part-Frag1.part').write_bytes(b'ABC')
        (self.root / 'legacy.ytdl').write_text(json.dumps({'downloader': {
            'current_fragment': {'index': 1},
        }}), encoding='utf-8')
        info = self.info([
            {'path': 'data', 'byte_range': {'start': 4, 'end': 7}},
            {'path': 'data', 'byte_range': {'start': 2, 'end': 4}},
        ])
        self.assertTrue(self.download(info, path.name))
        self.assertEqual(path.read_bytes(), b'EFGCD')
        self.assertEqual(self.server.requests, [('/data', 'bytes=4-6'), ('/data', 'bytes=2-3')])

    def test_mixed_ranged_and_full_fragments(self):
        info = self.info([
            {'path': 'data', 'byte_range': {'start': 0, 'end': 1}},
            {'path': 'data'},
            {'path': 'data', 'byte_range': {'start': 9, 'end': 10}},
        ])
        self.assertTrue(self.download(info, 'mixed', concurrent_fragment_downloads=2))
        self.assertEqual((self.root / 'mixed').read_bytes(), b'AABCDEFGHIJJ')
        self.assertCountEqual(self.server.requests, [
            ('/data', 'bytes=0-0'), ('/data', None), ('/data', 'bytes=9-9')])


if __name__ == '__main__':
    unittest.main()
