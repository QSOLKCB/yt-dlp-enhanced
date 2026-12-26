"""Offline regressions for yt-dlp-enhanced issue 24. No network, accounts or user media."""
import copy
import itertools
import json
import os
import random
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from yt_dlp import YoutubeDL, parse_options
from yt_dlp.postprocessor import ModifyChaptersPP
from yt_dlp.utils import PostProcessingError, prepend_extension


def processors(*args):
    return parse_options(['--ignore-config', *args]).ydl_opts['postprocessors']


class Regression(unittest.TestCase):
    def setUp(self):
        self.ydl = YoutubeDL({'quiet': True, 'no_warnings': True}, auto_init=False)
        self.addCleanup(self.ydl.close)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.video = self.root / 'file.mkv'
        self.video.write_bytes(b'original')
        self.info = dict(filepath=str(self.video), duration=10, ext='mkv', title='Demo')
        self.pp = ModifyChaptersPP(self.ydl, remove_ranges=[(1, 5.1)], round_to_keyframes=True)
        self.pp._get_real_video_duration = mock.Mock(return_value=10)
        self.pp._keyframe_times = mock.Mock(return_value=[0, 2, 4, 6, 8])
        self.pp._check_cut_timestamps = mock.Mock()
        self.pp.report_warning = mock.Mock()

        def copy_media(path, *args):
            tmp = prepend_extension(path, 'temp')
            Path(tmp).write_bytes(b'cut')
            return tmp

        self.pp.remove_chapters = mock.Mock(side_effect=copy_media)

    def add_sidecar(self, data):
        sub = self.root / 'caption.srt'
        sub.write_bytes(data)
        self.info['requested_subtitles'] = {'en': {'ext': 'srt', 'filepath': str(sub)}}
        return sub

    def assert_preserved(self, error):
        before = {p: p.read_bytes() for p in self.root.iterdir()}
        initial = copy.deepcopy(self.info)
        with self.assertRaises(error):
            self.pp.run(self.info)
        self.assertEqual(initial, self.info)
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.iterdir()})

    def test_no_implicit_cut_processor(self):
        for args in [(), ('--round-cuts-to-keyframes',),
                     ('--remove-chapters', '*1-2', '--no-remove-chapters'),
                     ('--remove-chapters', '*1-2', '--allow-unplayable-formats'),
                     ('--download-sections', '*1-2', '--round-cuts-to-keyframes')]:
            with self.subTest(args=args):
                self.assertNotIn('ModifyChapters', [p['key'] for p in processors(*args)])

    def test_default_keeps_exact_ranges_and_bypasses_new_probes(self):
        self.pp._round_to_keyframes = False
        _, result = self.pp.run(self.info)
        self.assertAlmostEqual(result['duration'], 5.9)
        self.pp._keyframe_times.assert_not_called()
        self.pp._check_cut_timestamps.assert_not_called()
        self.assertEqual(self.pp.remove_chapters.call_args.args[2],
                         [{'outpoint': '1.000000'}, {'inpoint': '5.100000'}])

    def test_force_mode_unchanged(self):
        args = processors('--remove-chapters', 'Intro', '--force-keyframes-at-cuts', '--split-chapters')
        pp = {p['key']: p for p in args}
        self.assertTrue(pp['ModifyChapters']['force_keyframes'])
        self.assertFalse(pp['ModifyChapters']['round_to_keyframes'])
        self.assertTrue(pp['FFmpegSplitChapters']['force_keyframes'])
        self.assertNotIn('round_to_keyframes', pp['FFmpegSplitChapters'])

    def test_no_safe_resume_does_not_create_chapters(self):
        self.pp._keyframe_times.return_value = [0, 1, 6]
        before = copy.deepcopy(self.info)
        deleted, result = self.pp.run(self.info)
        self.assertEqual(deleted, [])
        self.assertEqual(result, before)
        self.pp.remove_chapters.assert_not_called()
        self.pp.report_warning.assert_called_once()

    def test_whole_file_rejected(self):
        self.pp._ranges_to_remove = {(0, float('inf'))}
        before = copy.deepcopy(self.info)
        self.assertEqual(self.pp.run(self.info), ([], before))
        self.pp._keyframe_times.assert_not_called()
        self.pp.remove_chapters.assert_not_called()

    def test_suffix_no_resume_needed(self):
        self.pp._ranges_to_remove = {(8, float('inf'))}
        _, output = self.pp.run(self.info)
        self.assertEqual(output['duration'], 8)
        self.assertEqual(self.pp.remove_chapters.call_args.args[2], [{'outpoint': '8.000000'}])
        self.pp._keyframe_times.assert_not_called()

    def test_multicut_and_chapter_timeline(self):
        self.pp._ranges_to_remove = {(0, 2.2), (3, 4.4), (4, 6.6), (9, 10)}
        self.info['chapters'] = [dict(start_time=a, end_time=b, title=t)
                                 for a, b, t in [(0, 3, 'A'), (3, 7, 'B'), (7, 10, 'C')]]
        before = copy.deepcopy(self.info)
        _, output = self.pp.run(self.info)
        self.assertEqual(self.info, before)
        self.assertEqual(output['duration'], 4)
        self.assertEqual([(x['start_time'], x['end_time']) for x in output['chapters']], [(0, 1), (1, 2), (2, 4)])
        self.assertEqual(self.pp.remove_chapters.call_args.args[2], [
            {'inpoint': '2.000000', 'outpoint': '3.000000'},
            {'inpoint': '6.000000', 'outpoint': '9.000000'}])
        self.pp._keyframe_times.assert_called_once()

    def test_srt_multiple_cuts_bom_unicode_and_crlf(self):
        self.pp._ranges_to_remove = {(1, 2.1), (3, 4.1)}
        srt = '1\n00:00:00,500 --> 00:00:04,200\ncafé 雪\n\n2\n00:00:03,000 --> 00:00:04,000\nGone\n\n3\n00:00:04,201 --> 00:00:04,999\nKept\n'
        sub = self.add_sidecar(srt.replace('\n', '\r\n').encode('utf-8-sig'))
        _, output = self.pp.run(self.info)
        self.assertEqual(output['duration'], 8)
        self.assertEqual(sub.read_text(encoding='utf8').strip(),
                         '1\n00:00:00,500 --> 00:00:02,200\ncafé 雪\n\n2\n00:00:02,201 --> 00:00:02,999\nKept')

    def test_malformed_subtitle_leaves_no_partial_files(self):
        self.add_sidecar(b'1\n00:00:05,000 --> 00:00:06,000\nOK\n\n2\nbad --> end\nOops\n')
        self.assert_preserved(PostProcessingError)

    def test_probe_failure_preserves_originals(self):
        self.add_sidecar(b'caption')
        self.pp._check_cut_timestamps.side_effect = PostProcessingError('probe failed')
        self.assert_preserved(PostProcessingError)

    def test_existing_backup_is_never_overwritten(self):
        self.video.with_suffix('.uncut.mkv').write_bytes(b'important')
        self.assert_preserved(PostProcessingError)

    def test_existing_temp_is_never_overwritten(self):
        self.video.with_suffix('.temp.mkv').write_bytes(b'important')
        self.assert_preserved(PostProcessingError)

    def test_failed_second_install_rolls_back_video_and_subtitle(self):
        sub = self.add_sidecar(b'1\n00:00:05,000 --> 00:00:06,000\nHello\n')
        real_replace = os.replace

        def fail_one(src, dst):
            if str(src).endswith('.temp.srt') and Path(dst) == sub:
                raise OSError('injected rename failure')
            real_replace(src, dst)
        with mock.patch('os.replace', side_effect=fail_one):
            self.assert_preserved((OSError, PostProcessingError))

    def test_no_duplicate_subtitle_replacement(self):
        sub = self.add_sidecar(b'1\n00:00:05,000 --> 00:00:06,000\nHello\n')
        self.info['requested_subtitles']['en-US'] = dict(self.info['requested_subtitles']['en'])
        backups, _ = self.pp.run(self.info)
        self.assertEqual(len(backups), 2)
        self.assertIn('00:00:02,000', sub.read_text(encoding='utf8'))

    def test_bad_numbers_cannot_pass_timestamp_check(self):
        pp = ModifyChaptersPP(self.ydl)
        pp.get_metadata_object = mock.Mock(return_value={'streams': [{'index': 0, 'codec_type': 'video'}]})
        for bad in ['nan', 'inf', '-inf', 'N/A']:
            with self.subTest(bad=bad), self.assertRaises(PostProcessingError):
                pp._probe_cut_packets = mock.Mock(return_value=[dict(stream_index='0', pts_time=bad)])
                pp._check_cut_timestamps('bad')

    def test_missing_audio_packets_rejected(self):
        pp = ModifyChaptersPP(self.ydl)
        pp.get_metadata_object = mock.Mock(return_value={'streams': [
            {'index': 0, 'codec_type': 'video'}, {'index': 1, 'codec_type': 'audio'}]})
        pp._probe_cut_packets = mock.Mock(return_value=[dict(stream_index='0', pts_time='0')])
        with self.assertRaises(PostProcessingError):
            pp._check_cut_timestamps('bad')

    def test_keepvideo_preserves_uncut_bytes(self):
        self.ydl.params['keepvideo'] = True
        info = self.ydl.run_pp(self.pp, self.info)
        self.assertEqual(self.video.read_bytes(), b'cut')
        backup = self.video.with_suffix('.uncut.mkv')
        self.assertEqual(backup.read_bytes(), b'original')
        self.assertIn(str(backup), info['__files_to_move'])

    def test_successful_run_pp_removes_only_its_own_backups(self):
        sub = self.add_sidecar(b'1\n00:00:05,000 --> 00:00:06,000\nHello\n')
        other = self.root / 'other.uncut.mkv'
        other.write_bytes(b'keep')
        self.ydl.run_pp(self.pp, self.info)
        self.assertEqual(set(self.root.iterdir()), {self.video, sub, other})
        self.assertEqual(other.read_bytes(), b'keep')
        self.assertEqual(self.video.read_bytes(), b'cut')
        self.assertIn(b'00:00:02,000', sub.read_bytes())

    def test_interrupted_render_removes_partial_files(self):
        def interrupt(path, *args):
            tmp = prepend_extension(path, 'temp')
            Path(tmp).write_bytes(b'half a video')
            Path(tmp + '.concat').write_bytes(b'ffconcat')
            raise KeyboardInterrupt

        self.pp.remove_chapters.side_effect = interrupt
        self.assert_preserved(KeyboardInterrupt)

    def test_stale_concat_file_is_preserved(self):
        self.video.with_suffix('.temp.mkv.concat').write_bytes(b'important')
        self.assert_preserved(PostProcessingError)
        self.pp.remove_chapters.assert_not_called()

    def test_failed_subtitle_decode_preserves_originals(self):
        self.add_sidecar(b'\xff\xfe\x80')
        self.assert_preserved(PostProcessingError)

    def test_fractional_overlaps_against_millisecond_oracle(self):
        rng = random.Random(2402)
        for _ in range(1000):
            pairs = [sorted(rng.sample(range(101), 2)) for _ in range(rng.randint(1, 7))]
            covered = {x for a, b in pairs for x in range(a, b)}
            keys = rng.sample(range(100), rng.randrange(12))
            self.pp._keyframe_times.return_value = [k / 1000 for k in sorted(keys)]
            expected = set()
            for k in [*keys, 100]:
                while k - 1 in covered:
                    k -= 1
                    expected.add(k)
            rows = [dict(remove=True, start_time=a / 1000, end_time=b / 1000) for a, b in pairs]
            cuts = self.pp._align_removals([], rows, 'file', .1)
            actual = {x for c in cuts for x in range(round(1000 * c['start_time']), round(1000 * c['end_time']))}
            self.assertEqual(actual, expected)


class MediaRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not all(map(shutil.which, ('ffmpeg', 'ffprobe'))):
            raise unittest.SkipTest('FFmpeg or ffprobe unavailable')
        cls.encoders = subprocess.check_output(['ffmpeg', '-hide_banner', '-encoders'], text=True)

    def test_h264_mp4(self):
        self.check_clip('mp4', 'libx264', ['-bf', '0', '-sc_threshold', '0'])

    def test_h265_mp4(self):
        self.check_clip('mp4', 'libx265', ['-x265-params', 'log-level=error:pools=none:frame-threads=1:bframes=0:scenecut=0:open-gop=0'])

    def test_vp9_webm(self):
        self.check_clip('webm', 'libvpx-vp9', ['-speed', '7', '-deadline', 'realtime', '-lag-in-frames', '0'])

    def test_av1_mkv(self):
        self.check_clip('mkv', 'libaom-av1', ['-cpu-used', '8', '-lag-in-frames', '0'])

    def test_two_audio_tracks(self):
        self.check_clip('mkv', 'libx264', ['-bf', '0', '-sc_threshold', '0'], dual=True)

    def test_variable_frame_rate(self):
        self.check_clip('mkv', 'libx264', ['-bf', '0', '-sc_threshold', '0'], vfr=True)

    def test_multiple_cuts(self):
        self.check_clip('mkv', 'libx264', ['-bf', '0', '-sc_threshold', '0'], multi=True)

    def test_h264_aac(self):
        self.check_clip('mp4', 'libx264', ['-bf', '0', '-sc_threshold', '0'], aac=True)

    @staticmethod
    def decoded(path):
        data = subprocess.check_output([
            'ffmpeg', '-v', 'error', '-xerror', '-threads', '2', '-i', str(path), '-map', '0:v:0',
            '-fps_mode', 'passthrough', '-f', 'framemd5', '-'], text=True)
        return [row.split(',')[-1].strip() for row in data.splitlines() if row and not row.startswith('#')]

    @staticmethod
    def probe(path):
        return json.loads(subprocess.check_output([
            'ffprobe', '-v', 'error', '-show_entries',
            'stream=codec_name,codec_type:packet=pts_time,stream_index,flags:format=duration',
            '-of', 'json', str(path)]))

    def check_clip(self, ext, encoder, flags, *, dual=False, vfr=False, multi=False, aac=False):
        if encoder not in self.encoders:
            self.skipTest(f'{encoder} unavailable')
        with tempfile.TemporaryDirectory() as d, YoutubeDL({'quiet': True}, auto_init=False) as ydl:
            video = Path(d, f"Trent's clip 01.{ext}")
            inputs = ['-f', 'lavfi', '-i', 'testsrc2=size=128x96:rate=20:duration=6']
            audio = []
            if dual or aac:
                for tone in ([330, 880] if dual else [440]):
                    inputs.extend(['-f', 'lavfi', '-i', f'sine=frequency={tone}:r=48000:d=6'])
                audio = ['-map', '0:v', '-map', '1:a', *(['-map', '2:a'] if dual else []),
                         '-c:a', 'aac' if aac else 'pcm_s16le']
            if vfr:
                flags = [*flags, '-vf', r'select=not(mod(n\,2))*lt(t\,2)+gte(t\,2)', '-fps_mode', 'vfr']
            subprocess.run(['ffmpeg', '-v', 'error', *inputs, *audio, '-c:v', encoder, '-threads', '2',
                            '-g', '40', '-force_key_frames', '0,2,4', *flags, str(video)], check=True)
            raw = video.read_bytes()
            before = self.probe(video)
            src = self.decoded(video)
            pts = sorted(float(pkt['pts_time']) for pkt in before['packets'] if pkt['stream_index'] == 0)
            self.assertEqual(len(src), len(pts))
            if vfr:
                self.assertEqual({round(1000 * (b - a)) for a, b in itertools.pairwise(pts)}, {50, 100})
            # Some libaom builds emit a second keyframe after each forced one.
            # Read the actual source timeline independently of the planner.
            ranges = [(1, 2.2), (3, 4.2)] if multi else [(1, 4.2)]
            keys = [float(p['pts_time']) for p in before['packets']
                    if p['stream_index'] == 0 and 'K' in p['flags']]
            cuts = [(a, max(k for k in keys if a < k <= b)) for a, b in ranges]
            pp = ModifyChaptersPP(ydl, remove_ranges=ranges, round_to_keyframes=True)
            backups, info = pp.run(dict(filepath=str(video), duration=6, title='Fixture', ext=ext))
            self.assertEqual(len(backups), 1)
            self.assertEqual(Path(backups[0]).read_bytes(), raw)
            after = self.probe(video)
            self.assertEqual(after['streams'], before['streams'])
            duration = 6 - sum(b - a for a, b in cuts)
            self.assertAlmostEqual(info['duration'], duration, delta=.001)
            self.assertAlmostEqual(float(after['format']['duration']), duration, delta=.055)
            expected = [h for h, t in zip(src, pts, strict=True) if not any(a <= t < b for a, b in cuts)]
            self.assertEqual(self.decoded(video), expected)
            for index in range(1, 3 if dual else 2 if aac else 1):
                times = [float(p['pts_time']) for p in after['packets'] if p['stream_index'] == index]
                self.assertAlmostEqual(times[-1], duration, delta=.05)
                self.assertTrue(all(0 < b - a < .05 for a, b in itertools.pairwise(times)))
