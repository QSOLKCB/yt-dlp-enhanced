"""Decoded frame verification equivalence, cancellation, error propagation and full frame coverage."""
import hashlib
import io
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from yt_dlp import YoutubeDL
from yt_dlp.postprocessor import ModifyChaptersPP
from yt_dlp.utils import PostProcessingError


class TestFrameVerification(unittest.TestCase):
    def setUp(self):
        self.ydl = YoutubeDL({'quiet': True}, auto_init=False)
        self.addCleanup(self.ydl.close)
        self.pp = ModifyChaptersPP(self.ydl, round_to_keyframes=True)

    def decoder(self, data, status=0):
        child = MagicMock()
        child.stdout = io.BytesIO(data)
        child.wait.return_value = status
        proc = patch('yt_dlp.postprocessor.modify_chapters.Popen')
        proc.start().return_value.__enter__.return_value = child
        self.addCleanup(proc.stop)
        return child

    def test_digest_record(self):
        data = bytes(range(256)) * 9000 + b'end'
        self.decoder(f'SHA256={hashlib.sha256(data).hexdigest()}\n'.encode())
        self.assertEqual(self.pp._decoded_digest('clip.mp4'), 'SHA256=' + hashlib.sha256(data).hexdigest())

    def test_one_byte_reads(self):
        data = b'partial reads are allowed'

        class ShortReader(io.RawIOBase):
            def __init__(self, payload):
                self.stream = io.BytesIO(payload)

            def readable(self):
                return True

            def readinto(self, buf):
                return self.stream.readinto(buf[:1])

        reader = io.BufferedReader(ShortReader(f'SHA256={hashlib.sha256(data).hexdigest()}\n'.encode()))
        self.addCleanup(reader.close)
        self.decoder(b'').stdout = reader
        self.assertEqual(self.pp._decoded_digest('clip.mp4'), 'SHA256=' + hashlib.sha256(data).hexdigest())

    def test_reject_empty_output(self):
        self.decoder(b'')
        with self.assertRaises(PostProcessingError):
            self.pp._decoded_digest('clip.mp4')

    def test_reject_failed_process_after_output(self):
        self.decoder(b'partial', 1)
        with self.assertRaises(PostProcessingError):
            self.pp._decoded_digest('clip.mp4')

    def test_kill_interrupted_decoder(self):
        child = self.decoder(b'')
        child.stdout = MagicMock()
        child.stdout.read.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.pp._decoded_digest('clip.mp4')
        child.kill.assert_called_once_with(timeout=None)

    def test_cancellation_stops_decoder(self):
        child = self.decoder(b'first chunk')
        cancel = threading.Event()
        cancel.set()
        with self.assertRaisesRegex(PostProcessingError, 'cancelled'):
            self.pp._decoded_digest('clip.mp4', cancel=cancel)
        child.kill.assert_called_once_with(timeout=None)

    def test_scans_overlap(self):
        barrier = threading.Barrier(2, timeout=10)

        def scan(filename, select=None, *, cancel=None):
            self.assertEqual(select, 'drop' if filename == 'source' else None)
            barrier.wait()
            return 'matching'

        with patch.object(self.pp, '_decoded_digest', side_effect=scan):
            self.pp._verify_retained_frames('source', 'result', 'drop')

    def test_worker_exception_is_propagated(self):
        def scan(filename, *args, **kwargs):
            if filename == 'source':
                raise PostProcessingError('source failed')
            return 'result'

        with patch.object(self.pp, '_decoded_digest', side_effect=scan), self.assertRaisesRegex(PostProcessingError, 'source failed'):
            self.pp._verify_retained_frames('source', 'result', 'drop')

    def test_render_failure_cancels_source(self):
        ended = threading.Event()

        def scan(filename, select=None, *, cancel=None):
            if filename == 'result':
                raise PostProcessingError('result failed')
            if cancel.wait(10):
                ended.set()

        with patch.object(self.pp, '_decoded_digest', side_effect=scan), self.assertRaisesRegex(PostProcessingError, 'result failed'):
            self.pp._verify_retained_frames('source', 'result', 'drop')
        self.assertTrue(ended.is_set())


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg required')
class TestMediaVerification(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.ydl = YoutubeDL({'quiet': True}, auto_init=False)
        self.addCleanup(self.ydl.close)
        self.pp = ModifyChaptersPP(self.ydl, round_to_keyframes=True, remove_ranges=[(2, 4.1)])

    def clip(self, name, *, depth=8, change=False):
        video = self.root / name
        args = ['-vf', "drawbox=x=0:y=0:w=48:h=48:color=black:t=fill:enable='gte(t,5)'"] if change else []
        subprocess.run([
            'ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i', 'testsrc2=s=192x112:r=25:d=6',
            *args, '-pix_fmt', 'yuv420p10le' if depth == 10 else 'yuv420p', '-c:v', 'libx264',
            '-threads', '2', '-g', '50', '-bf', '3', '-sc_threshold', '0', str(video),
        ], check=True)
        return video

    def compare_raw(self, path, select=None):
        args = ['-vf', f"select='not({select})'"] if select else []
        reference = subprocess.check_output([
            'ffmpeg', '-v', 'error', '-nostdin', '-xerror', '-copyts', '-i', str(path), '-map', '0:v:0',
            *args, '-fps_mode', 'passthrough', '-threads:v', '1', '-c:v', 'rawvideo',
            '-f', 'rawvideo', '-',
        ])
        self.assertEqual(self.pp._decoded_digest(str(path), select), 'SHA256=' + hashlib.sha256(reference).hexdigest())

    def test_match_unfiltered_mp4(self):
        self.compare_raw(self.clip('test.mp4'))

    def test_match_multicut_mkv(self):
        self.compare_raw(self.clip('test.mkv'), 'gte(t,1)*lt(t,2)+gte(t,3)*lt(t,4)')

    def test_match_ten_bit(self):
        self.compare_raw(self.clip('test.mkv', depth=10), 'gte(t,2)*lt(t,4)')

    def test_detect_change_far_from_join(self):
        source = self.clip('source.mkv')
        changed = self.clip('different.mkv', change=True)
        with self.assertRaisesRegex(PostProcessingError, 'frames differ'):
            self.pp._verify_retained_frames(str(source), str(changed), None)

    def test_real_decode_failure_preserves_original(self):
        video = self.clip('test.mkv')
        original = video.read_bytes()
        info = dict(title='Test', filepath=str(video), ext='mkv', duration=6)

        def corrupt(filename, output, *args):
            Path(output).write_bytes(b'broken video')

        with patch.object(self.pp, '_mux_verified', side_effect=corrupt), self.assertRaises(PostProcessingError):
            self.pp.run(info)
        self.assertEqual(list(self.root.iterdir()), [video])
        self.assertEqual(video.read_bytes(), original)
        self.assertEqual(info['duration'], 6)
