"""Decoded frame verification with bounded, optional pipe buffering."""
import hashlib
import io
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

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
        self.data = bytes(range(256)) * 8192 + b'last partial chunk'
        self.expected = f'SHA256={hashlib.sha256(self.data).hexdigest()}'
        self.pipe = self.child.stdout = io.BytesIO(self.data)
        self.control = Mock(return_value=65536)
        self.api = SimpleNamespace(fcntl=self.control, F_GETPIPE_SZ=1, F_SETPIPE_SZ=2)

    def check_digest(self):
        with patch.dict(sys.modules, fcntl=self.api):
            self.assertEqual(self.pp._decoded_digest('video.mkv'), self.expected)
        self.spawn.assert_called_once()
        self.child.wait.assert_called_once_with()
        self.child.kill.assert_not_called()

    def test_buffer_one_chunk(self):
        self.check_digest()
        self.assertEqual(self.control.call_args_list, [call(self.pipe, 1), call(self.pipe, 2, 1024 * 1024)])

    def test_never_shrink_large_pipe(self):
        self.control.return_value = 2 * 1024 * 1024
        self.check_digest()
        self.control.assert_called_once_with(self.pipe, 1)

    def test_no_redundant_resize(self):
        self.control.return_value = 1024 * 1024
        self.check_digest()
        self.control.assert_called_once_with(self.pipe, 1)

    def test_kernel_refuses_resize(self):
        self.control.side_effect = [8192, PermissionError('pipe limit')]
        self.check_digest()
        self.assertEqual(self.control.call_count, 2)

    def test_capacity_query_unavailable(self):
        self.control.side_effect = OSError('unsupported')
        self.check_digest()
        self.control.assert_called_once_with(self.pipe, 1)

    def test_platform_without_fcntl(self):
        self.api = None
        self.check_digest()

    def test_platform_without_resize(self):
        del self.api.F_SETPIPE_SZ
        self.check_digest()
        self.control.assert_not_called()

    def test_stream_without_descriptor(self):
        self.control.side_effect = TypeError('no descriptor')
        self.check_digest()
        self.control.assert_called_once_with(self.pipe, 1)

    def test_interrupt_during_resize_reaps_decoder(self):
        self.control.side_effect = [8192, KeyboardInterrupt]
        with patch.dict(sys.modules, fcntl=self.api), self.assertRaises(KeyboardInterrupt):
            self.pp._decoded_digest('video.mkv')
        self.child.kill.assert_called_once_with(timeout=None)
        self.assertEqual(self.pipe.tell(), 0)

    def test_read_error_after_resize_propagates(self):
        self.child.stdout = Mock()
        self.child.stdout.readinto.side_effect = OSError('read failure')
        with patch.dict(sys.modules, fcntl=self.api), self.assertRaisesRegex(OSError, 'read failure'):
            self.pp._decoded_digest('video.mkv')
        self.child.kill.assert_called_once_with(timeout=None)

    def test_fallback_still_checks_exit_code(self):
        self.control.side_effect = PermissionError
        self.child.wait.return_value = 1
        with patch.dict(sys.modules, fcntl=self.api), self.assertRaisesRegex(PostProcessingError, 'Could not verify'):
            self.pp._decoded_digest('video.mkv')
        self.spawn.assert_called_once()

    def test_fallback_still_checks_empty_stream(self):
        self.control.side_effect = PermissionError
        self.child.stdout = io.BytesIO()
        with patch.dict(sys.modules, fcntl=self.api), self.assertRaisesRegex(PostProcessingError, 'Could not verify'):
            self.pp._decoded_digest('video.mkv')
        self.spawn.assert_called_once()
