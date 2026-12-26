"""Offline failure and cancellation checks for rounded chapter cuts."""
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from yt_dlp import YoutubeDL
from yt_dlp.postprocessor import ModifyChaptersPP
from yt_dlp.utils import Popen, PostProcessingError, prepend_extension


class TestRoundedCutSafety(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.video = self.root / 'source.mkv'
        self.video.write_bytes(b'original')
        self.ydl = YoutubeDL({'quiet': True, 'no_warnings': True}, auto_init=False)
        self.addCleanup(self.ydl.close)
        self.pp = ModifyChaptersPP(self.ydl, round_to_keyframes=True, remove_ranges=[(2, 4.5)])
        self.info = dict(title='Test', filepath=str(self.video), ext='mkv', duration=8)

    def prepare(self, callback):
        self.pp._get_real_video_duration = Mock(return_value=8)
        self.pp._keyframe_times = Mock(return_value=[0, 2, 4, 6])
        self.pp._check_cut_timestamps = Mock()

        def render(src, *args):
            tmp = prepend_extension(src, 'temp')
            Path(tmp).write_bytes(b'cut')
            callback()
            return tmp

        self.pp.remove_chapters = Mock(side_effect=render)

    def test_backup_created_during_render(self):
        backup = self.root / 'source.uncut.mkv'
        self.prepare(lambda: backup.write_bytes(b'other job'))
        with self.assertRaises(PostProcessingError):
            self.pp.run(self.info)
        self.assertEqual(backup.read_bytes(), b'other job')
        self.assertEqual(self.video.read_bytes(), b'original')
        self.assertCountEqual(self.root.iterdir(), [backup, self.video])

    def test_changed_source_is_preserved(self):
        self.prepare(lambda: self.video.write_bytes(b'a different download'))
        with self.assertRaises(PostProcessingError):
            self.pp.run(self.info)
        self.assertEqual(self.video.read_bytes(), b'a different download')
        self.assertEqual(list(self.root.iterdir()), [self.video])

    def test_changed_staging_file_is_preserved(self):
        other = self.root / 'other.mkv'
        other.write_bytes(b'other job')
        tmp = self.root / 'source.temp.mkv'
        self.prepare(lambda: os.replace(other, tmp))
        with self.assertRaises(PostProcessingError):
            self.pp.run(self.info)
        self.assertEqual(tmp.read_bytes(), b'other job')
        self.assertEqual(self.video.read_bytes(), b'original')

    def test_failed_backup_removes_placeholder(self):
        self.prepare(lambda: None)
        with patch('os.replace', side_effect=OSError('rename failed')), self.assertRaises(PostProcessingError):
            self.pp.run(self.info)
        self.assertEqual(self.video.read_bytes(), b'original')
        self.assertEqual(list(self.root.iterdir()), [self.video])

    def test_unsupported_sidecar_preserves_pair(self):
        sub = self.root / 'styled.ass'
        sub.write_bytes(b'original subtitle')
        self.info['requested_subtitles'] = {'en': dict(filepath=str(sub), ext='ass')}
        self.prepare(lambda: None)
        with self.assertRaises(PostProcessingError):
            self.pp.run(self.info)
        self.pp.remove_chapters.assert_not_called()
        self.assertEqual(sub.read_bytes(), b'original subtitle')
        self.assertEqual(self.video.read_bytes(), b'original')

    def check_sub(self, content, ext='srt'):
        path = self.root / f'sub.{ext}'
        path.write_text(content, encoding='utf-8')
        self.info['requested_subtitles'] = {'en': dict(filepath=str(path), ext=ext)}
        self.prepare(lambda: None)
        with self.assertRaises(PostProcessingError):
            self.pp.run(self.info)
        self.assertEqual(path.read_text(encoding='utf-8'), content)
        self.assertEqual(self.video.read_bytes(), b'original')
        self.assertCountEqual(self.root.iterdir(), [path, self.video])

    def test_webvtt_timestamp_map(self):
        self.check_sub('WEBVTT\nX-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:0\n\n00:05.000 --> 00:07.000\nHello\n', 'vtt')

    def test_webvtt_inline_timestamps(self):
        self.check_sub('WEBVTT\n\n00:05.000 --> 00:07.000\nOne <00:06.000>two\n', 'vtt')

    def test_adjacent_unseparated_cues(self):
        self.check_sub('1\n00:00:04,000 --> 00:00:05,000\nA\n2\n00:00:06,000 --> 00:00:07,000\nB\n')

    def test_invalid_subtitle_seconds(self):
        self.check_sub('1\n00:00:65,000 --> 00:01:07,000\nWrong\n')

    def test_reversed_subtitle(self):
        self.check_sub('1\n00:00:07,000 --> 00:00:05,000\nWrong\n')

    def test_nonfinite_duration(self):
        self.prepare(lambda: None)
        for bad in (float('inf'), float('nan'), -1):
            self.pp._get_real_video_duration.return_value = bad
            with self.subTest(duration=bad), self.assertRaises(PostProcessingError):
                self.pp.run(self.info)
        self.pp.remove_chapters.assert_not_called()

    def test_nonfinite_boundary(self):
        for start, end in [(float('nan'), 2), (1, float('nan')), (float('-inf'), 3), (0, float('-inf'))]:
            cut = dict(start_time=start, end_time=end, remove=True)
            with self.subTest(cut=cut), self.assertRaises(PostProcessingError):
                self.pp._align_removals([], [cut], 'x', 8)

    def test_multiple_video_streams(self):
        self.pp.get_metadata_object = Mock(return_value={
            'format': {'start_time': '0'}, 'streams': [{'codec_type': 'video'}] * 2,
        })
        with patch.object(self.pp, 'concat_files') as concat, self.assertRaises(PostProcessingError):
            self.pp.remove_chapters('x.mkv', [], [], check_reordering=True)
        concat.assert_not_called()

    def packets(self, pairs, *, depth=2, kind='video'):
        self.pp.get_metadata_object = Mock(return_value={
            'streams': [{'index': 0, 'codec_type': kind, 'has_b_frames': depth}],
        })
        self.pp._probe_cut_packets = Mock(return_value=[
            dict(stream_index='0', pts_time=pts, dts_time=dts) for pts, dts in pairs])
        self.pp._check_cut_timestamps('x.mkv')

    def test_initial_decode_delay(self):
        self.packets([('0', 'N/A'), ('3', 'N/A'), ('1', '0'), ('2', '1')])

    def test_missing_pts_among_valid_packets(self):
        with self.assertRaises(PostProcessingError):
            self.packets([('0', '0'), ('N/A', '1'), ('2', '2')])

    def test_missing_dts_after_start(self):
        with self.assertRaises(PostProcessingError):
            self.packets([('0', '0'), ('1', 'N/A'), ('2', '2')])

    def test_too_many_missing_decode_timestamps(self):
        with self.assertRaises(PostProcessingError):
            self.packets([('0', 'N/A'), ('1', 'N/A'), ('2', 'N/A'), ('3', '0')])

    def test_no_audio_preroll_exception(self):
        with self.assertRaises(PostProcessingError):
            self.packets([('0', 'N/A'), ('1', '1')], kind='audio')

    def test_probe_closed_early(self):
        self.pp.probe_basename = 'ffprobe'
        with patch('yt_dlp.postprocessor.modify_chapters.Popen') as popen:
            child = popen.return_value.__enter__.return_value
            child.stdout = ['pts_time=0', 'pts_time=1']
            records = self.pp._probe_cut_packets('input')
            next(records)
            records.close()
            child.kill.assert_called_once_with(timeout=None)

    def check_blocked_peer(self, failing):
        # Real child, empty pipe. A flag alone cannot wake a blocked read.
        started = threading.Event()
        children = []

        def spawn(args, **kwargs):
            if args[args.index('-i') + 1].endswith(failing):
                if not started.wait(5):
                    raise AssertionError('Peer did not start')
                raise PostProcessingError('intentional failure')
            child = Popen([sys.executable, '-c', 'import time; time.sleep(5)'], **kwargs)
            children.append(child)
            started.set()
            return child

        with patch('yt_dlp.postprocessor.modify_chapters.Popen', side_effect=spawn), self.assertRaisesRegex(
                PostProcessingError, 'intentional failure'):
            self.pp._verify_retained_frames('source', 'result', None)
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].returncode)
        self.assertNotEqual(children[0].returncode, 0)
        self.assertTrue(children[0].stdout.closed)

    def test_source_failure_reaps_rendered_child(self):
        self.check_blocked_peer('source')

    def test_output_failure_reaps_source_child(self):
        self.check_blocked_peer('result')

    def test_interrupt_reaps_both_children(self):
        ready = threading.Event()
        children = []

        def spawn(*args, **kwargs):
            child = Popen([sys.executable, '-c', 'import time; time.sleep(5)'], **kwargs)
            children.append(child)
            if len(children) == 2:
                ready.set()
            return child

        def interrupt(*args, **kwargs):
            self.assertTrue(ready.wait(5))
            raise KeyboardInterrupt

        with patch('yt_dlp.postprocessor.modify_chapters.Popen', side_effect=spawn), patch(
                'concurrent.futures.wait', side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.pp._verify_retained_frames('source', 'result', None)
        for child in children:
            self.assertIsNotNone(child.returncode)
            self.assertNotEqual(child.returncode, 0)
            self.assertTrue(child.stdout.closed)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg and ffprobe required')
    def test_one_index_per_run(self):
        self.video.unlink()
        subprocess.run([
            'ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i', 'testsrc2=s=96x64:r=25:d=8',
            '-c:v', 'libx264', '-threads', '1', '-bf', '3', '-g', '50', '-sc_threshold', '0', str(self.video),
        ], check=True)
        original = self.video.read_bytes()
        with patch.object(self.pp, '_keyframe_times', wraps=self.pp._keyframe_times) as index:
            for _ in range(2):
                backups, result = self.pp.run(self.info)
                self.assertEqual(result['duration'], 6)
                self.assertEqual(len(backups), 1)
                self.assertEqual(Path(backups[0]).read_bytes(), original)
                os.replace(backups[0], self.video)
            self.assertEqual(index.call_count, 2)
