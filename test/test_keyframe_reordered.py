"""R3 regressions for H.264 reordering, stream integrity and rollback."""
import itertools
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from yt_dlp import YoutubeDL
from yt_dlp.postprocessor import ModifyChaptersPP
from yt_dlp.utils import PostProcessingError


def run(*cmd):
    return subprocess.check_output(cmd, text=True)


def frame_hashes(path):
    # Independent frame-by-frame comparison, separate from the processor's aggregate hash.
    rows = run('ffmpeg', '-v', 'error', '-xerror', '-i', str(path), '-map', '0:v:0',
               '-fps_mode', 'passthrough', '-f', 'framemd5', '-')
    return [row.rsplit(',', 1)[-1].strip() for row in rows.splitlines() if row and not row.startswith('#')]


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg and ffprobe required')
class TestReorderedCuts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.work = Path(tmp.name)
        cls.clips = {}
        for ext, codec in [('mkv', 'pcm_s16le'), ('mp4', 'aac')]:
            source = cls.work / f'input.{ext}'
            run('ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=160x96:r=25:d=10',
                '-f', 'lavfi', '-i', 'sine=r=48000:d=10', '-c:v', 'libx264', '-threads', '2',
                '-bf', '3', '-g', '50', '-sc_threshold', '0', '-c:a', codec, str(source))
            metadata = json.loads(run('ffprobe', '-v', 'error', '-show_streams', '-of', 'json', str(source)))
            if not metadata['streams'][0]['has_b_frames']:
                raise AssertionError('Fixture did not produce B-frames')
            cls.clips[ext] = source.read_bytes(), frame_hashes(source)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.ydl = YoutubeDL({'quiet': True}, auto_init=False)
        self.addCleanup(self.ydl.close)

    def exercise(self, ext, ranges, removed=None, error=None):
        data, src = self.clips[ext]
        self.assertEqual(len(src), 250)
        video = self.path / f'example.{ext}'
        video.write_bytes(data)
        info = dict(filepath=str(video), duration=10, ext=ext, title='Example')
        pp = ModifyChaptersPP(self.ydl, remove_ranges=ranges, round_to_keyframes=True)
        if error:
            with self.assertRaisesRegex(PostProcessingError, error):
                pp.run(info)
            self.assertEqual(list(self.path.iterdir()), [video])
            self.assertEqual(video.read_bytes(), data)
            self.assertEqual(info['duration'], 10)
            return
        backup, result = pp.run(info)
        self.assertEqual(len(backup), 1)
        self.assertEqual(Path(backup[0]).read_bytes(), data)
        expected = [h for i, h in enumerate(src) if not any(a <= i / 25 < b for a, b in removed)]
        self.assertEqual(frame_hashes(video), expected)
        duration = len(expected) / 25
        self.assertEqual(result['duration'], duration)
        meta = json.loads(run('ffprobe', '-v', 'error', '-show_entries',
                              'packet=stream_index,pts_time:format=duration', '-of', 'json', str(video)))
        self.assertAlmostEqual(float(meta['format']['duration']), duration, delta=.05)
        v = sorted(float(p['pts_time']) for p in meta['packets'] if p['stream_index'] == 0)
        self.assertEqual(len(v), len(expected))
        for i, pts in enumerate(v):
            self.assertAlmostEqual(pts, i / 25, delta=.002)
        audio = [float(p['pts_time']) for p in meta['packets'] if p['stream_index'] == 1]
        self.assertLess(abs(audio[0]), .05)
        self.assertLess(abs(audio[-1] - duration), .05)
        self.assertTrue(all(0 < b - a < .05 for a, b in itertools.pairwise(audio)))
        run('ffmpeg', '-v', 'error', '-xerror', '-i', str(video), '-f', 'null', '-')

    def test_mkv_head(self):
        self.exercise('mkv', [(0, 4)], [(0, 4)])

    def test_mkv_tail(self):
        self.exercise('mkv', [(4, 10)], [(4, 10)])

    def test_mkv_middle(self):
        self.exercise('mkv', [(2, 4.5)], [(2, 4)])

    def test_mp4_head(self):
        self.exercise('mp4', [(0, 4)], [(0, 4)])

    def test_mp4_tail(self):
        self.exercise('mp4', [(4, 10)], [(4, 10)])

    def test_mp4_middle(self):
        self.exercise('mp4', [(2, 4)], [(2, 4)])

    def test_mp4_multiple(self):
        self.exercise('mp4', [(2, 4.2), (6, 8.5)], [(2, 4), (6, 8)])

    def test_unaligned_tail(self):
        self.exercise('mkv', [(3.92, 10)], error='unaligned')

    def test_unaligned_middle(self):
        self.exercise('mp4', [(1, 4.5)], error='unaligned')

    def test_failed_frame_check(self):
        with patch.object(ModifyChaptersPP, '_decoded_digest', side_effect=['source', 'different']):
            self.exercise('mkv', [(2, 4)], error='frames differ')
