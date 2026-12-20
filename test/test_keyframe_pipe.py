"""Check the bounded response from the FFmpeg hash muxer."""
import hashlib
import io
import unittest
from unittest.mock import Mock, patch

from yt_dlp import YoutubeDL
from yt_dlp.postprocessor import ModifyChaptersPP
from yt_dlp.utils import PostProcessingError


class TestDecoderPipe(unittest.TestCase):
    def setUp(self):
        ydl = YoutubeDL({'quiet': True}, auto_init=False)
        self.addCleanup(ydl.close)
        self.pp = ModifyChaptersPP(ydl, round_to_keyframes=True)
        popen = patch('yt_dlp.postprocessor.modify_chapters.Popen')
        self.spawn = popen.start()
        self.addCleanup(popen.stop)
        self.child = self.spawn.return_value.__enter__.return_value
        self.child.wait.return_value = 0
        self.digest = f'SHA256={hashlib.sha256(b"frame").hexdigest()}'
        self.line = self.digest.encode() + b'\n'
        self.child.stdout = io.BytesIO(self.line)

    def reject(self, data):
        self.child.stdout = io.BytesIO(data)
        with self.assertRaisesRegex(PostProcessingError, 'Could not verify'):
            self.pp._decoded_digest('video.mkv')
        self.spawn.assert_called_once()

    def test_single_line(self):
        self.assertEqual(self.pp._decoded_digest('video.mkv'), self.digest)
        self.child.wait.assert_called_once_with()
        self.child.kill.assert_not_called()

    def test_windows_line(self):
        self.child.stdout = io.BytesIO(self.line.replace(b'\n', b'\r\n'))
        self.assertEqual(self.pp._decoded_digest('video.mkv'), self.digest)

    def test_reject_duplicate(self):
        self.reject(self.line * 2)

    def test_reject_truncated(self):
        self.reject(self.line[:-2] + b'\n')

    def test_reject_wrong_algorithm(self):
        self.reject(self.line.replace(b'SHA256', b'SHA512'))

    def test_reject_empty_pixels(self):
        self.reject(f'SHA256={hashlib.sha256().hexdigest()}\n'.encode())

    def test_reject_invalid_hex(self):
        self.reject(self.line[:7] + b'g' + self.line[8:])

    def test_reject_trailing_bytes(self):
        self.reject(self.line + b'\0')

    def test_reject_missing_newline(self):
        self.reject(self.line[:-1])

    def test_bound_unexpected_stdout(self):
        self.reject(self.line + b'X' * 10000)
        self.assertEqual(self.child.stdout.tell(), 74)
        self.child.kill.assert_called_once_with(timeout=None)

    def test_read_error_propagates(self):
        self.child.stdout = Mock()
        self.child.stdout.read.side_effect = OSError('read failure')
        with self.assertRaisesRegex(OSError, 'read failure'):
            self.pp._decoded_digest('video.mkv')
        self.child.kill.assert_called_once_with(timeout=None)

    def test_reject_valid_digest_after_failure(self):
        self.child.wait.return_value = 1
        self.reject(self.line)
