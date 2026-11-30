import email.message
import pathlib
import tempfile
import unittest
from unittest.mock import MagicMock, Mock

import pytest

from yt_dlp import YoutubeDL
from yt_dlp.downloader.http import HttpFD
from yt_dlp.networking import Request
from yt_dlp.networking.exceptions import RequestError, TransportError
from yt_dlp.utils import DownloadError
from yt_dlp.utils._utils import _YDLLogger as FakeLogger


class TestHTTPResponseCleanup(unittest.TestCase):
    def test_response_and_stream_ownership(self):
        for mode, exception, message in (
                ('read', RuntimeError, 'read failed'),
                ('retryable', DownloadError, 'read interrupted'),
                ('range', DownloadError, 'requested HTTP byte range'),
                ('success', OSError, 'close failed'),
                ('both', OSError, 'stream close failed')):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                path = pathlib.Path(directory) / 'result'
                headers = email.message.Message()
                headers['Content-Length'] = '2'
                reads = {'read': [b'x', RuntimeError('read failed')],
                         'retryable': [b'x', TransportError('read interrupted')]}
                response = Mock(status=200, headers=headers)
                response.read.side_effect = reads.get(mode, [b'xy', b''])
                response.close.side_effect = OSError('close failed')
                info = {'url': 'http://fixture.invalid/data'}
                if mode == 'range':
                    info['http_headers'] = {'Range': 'bytes=0-1'}
                params = {'quiet': True, 'noprogress': True, 'logger': FakeLogger(), 'retries': 0}
                with YoutubeDL(params, auto_init=False) as ydl:
                    ydl.urlopen = Mock(return_value=response)
                    fd = HttpFD(ydl, params)
                    if mode == 'both':
                        output = Mock()
                        output.write.return_value = 2
                        output.close.side_effect = OSError('stream close failed')
                        fd.sanitize_open = lambda name, mode: (output, name)
                    with self.assertRaisesRegex(exception, message):
                        fd.real_download(str(path), info)
                response.close.assert_called_once_with()
                if mode == 'both':
                    output.close.assert_called_once_with()
                self.assertFalse(path.exists())


@pytest.mark.parametrize('handler', ['Requests'], indirect=True)
def test_requests_adapter_read_and_close_failure():
    from yt_dlp.networking import _requests as adapter

    native = adapter.requests.Response()
    native.raw = Mock(closed=False, headers={})
    native.raw.close.side_effect = [OSError('close failed'), None]
    primary = adapter.urllib3.exceptions.TimeoutError('read failed')
    native.raw.read.side_effect = primary
    response = adapter.RequestsResponseAdapter(native)
    with pytest.raises(TransportError) as caught:
        response.read()
    native.raw.close.assert_called_once_with()
    assert caught.value.cause is primary
    assert 'OSError' in primary.__notes__[0]
    response.close()


@pytest.mark.parametrize('handler', ['CurlCFFI'], indirect=True)
def test_curl_adapter_read_and_close_failure():
    from yt_dlp.networking import _curlcffi as adapter

    native = adapter.curl_cffi.requests.Response()
    primary = adapter.curl_cffi.requests.errors.RequestsError('read failed', code=adapter.CurlECode.RECV_ERROR)

    def chunks():
        yield b'x'
        raise primary

    native.iter_content = chunks
    native.close = Mock(side_effect=OSError('close failed'))
    response = adapter.CurlCFFIResponseAdapter(native)
    with pytest.raises(TransportError) as caught:
        response.read()
    native.close.assert_called_once_with()
    assert caught.value.cause is primary
    assert 'OSError' in primary.__notes__[0]
    assert response.fp.closed


@pytest.mark.parametrize('handler', ['Requests'], indirect=True)
def test_requests_unrepresentable_redirect_and_close_failure():
    from yt_dlp.networking import _requests as adapter

    native = adapter.requests.Response()
    native.status_code = 302
    native.headers['Location'] = '/item?'
    native.close = Mock(side_effect=OSError('close failed'))
    with adapter.RequestsSession() as session, pytest.raises(RequestError, match='empty query') as caught:
        session.get_redirect_target(native)
    native.close.assert_called_once_with()
    assert 'OSError' in caught.value.__notes__[0]


@pytest.mark.parametrize('handler', ['CurlCFFI'], indirect=True)
def test_curl_unrepresentable_redirect_and_close_failure(monkeypatch):
    from yt_dlp.networking import _curlcffi as adapter

    for location, effective, message in (
            ('?', 'https://example.invalid/item', 'empty query'),
            ('/item?sig=%2F', 'https://[', 'Invalid HTTP redirect target')):
        native = adapter.curl_cffi.requests.Response()
        native.status_code = 200
        native.redirect_count = 1
        native.redirect_locations = [location]
        native.url = effective
        native.close = Mock(side_effect=OSError('close failed'))
        session = MagicMock()
        session.request.return_value = native
        with adapter.CurlCFFIRH(logger=FakeLogger()) as handler:
            monkeypatch.setattr(handler, '_get_instance', lambda **_: session)
            with pytest.raises(RequestError, match=message) as caught:
                handler.send(Request('http://fixture.invalid/item'))
        native.close.assert_called_once_with()
        assert 'OSError' in caught.value.__notes__[0]
