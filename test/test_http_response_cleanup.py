import email.message
import pathlib
import tempfile
import unittest
from unittest.mock import Mock

from yt_dlp import YoutubeDL
from yt_dlp.downloader.http import HttpFD
from yt_dlp.networking.exceptions import TransportError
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
