"""Integration checks for hashing the selected decoded pixels in FFmpeg."""
import hashlib
import io
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from yt_dlp import YoutubeDL
from yt_dlp.postprocessor import ModifyChaptersPP
from yt_dlp.utils import PostProcessingError


class TestNativeHash(unittest.TestCase):
    def setUp(self):
        ydl = YoutubeDL({'quiet': True}, auto_init=False)
        self.addCleanup(ydl.close)
        self.pp = ModifyChaptersPP(ydl, round_to_keyframes=True)

    def command(self, select=None):
        with patch('yt_dlp.postprocessor.modify_chapters.Popen') as spawn:
            child = spawn.return_value.__enter__.return_value
            child.stdout = io.BytesIO(b'SHA256=' + b'1' * 64 + b'\n')
            child.wait.return_value = 0
            self.pp._decoded_digest('video.mkv', select)
        spawn.assert_called_once()
        return spawn.call_args.args[0]

    def test_muxer(self):
        self.assertEqual(self.command()[-7:], ['-c:v', 'rawvideo', '-f', 'hash', '-hash', 'sha256', '-'])

    def test_source_filter(self):
        args = self.command('lt(t,1)')
        self.assertEqual(args[args.index('-vf') + 1], "select='not(lt(t,1))'")

    def test_output_unfiltered(self):
        args = self.command()
        self.assertNotIn('-vf', args)
        self.assertEqual(args[args.index('-map') + 1], '0:v:0')

    def test_keep_timestamps(self):
        args = self.command()
        self.assertIn('-copyts', args)
        self.assertIn('-xerror', args)
        self.assertEqual(args[args.index('-fps_mode') + 1], 'passthrough')

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg required')
    def test_all_frames_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'test.mkv')
            subprocess.run([
                'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=64x48:r=5:d=1',
                '-c:v', 'ffv1', path,
            ], check=True)
            with self.assertRaises(PostProcessingError):
                self.pp._decoded_digest(path, '1')

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg required')
    def test_ordered_pixels(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'test.mkv')
            frames = [bytes([x]) * (64 * 48 * 3 // 2) for x in (50, 90, 120, 160)]
            subprocess.run([
                'ffmpeg', '-v', 'error', '-f', 'rawvideo', '-s', '64x48', '-pix_fmt', 'yuv420p',
                '-framerate', '1', '-i', '-', '-c:v', 'ffv1', path,
            ], input=b''.join(frames), check=True)
            expected = hashlib.sha256(frames[0] + frames[2] + frames[3]).hexdigest()
            self.assertEqual(self.pp._decoded_digest(path, 'eq(n,1)'), f'SHA256={expected}')
