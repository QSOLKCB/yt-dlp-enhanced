import itertools
import json
import optparse
import random
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from yt_dlp import YoutubeDL, parse_options
from yt_dlp.postprocessor import FFmpegMetadataPP, ModifyChaptersPP
from yt_dlp.utils import PostProcessingError


def options(*args):
    pps = parse_options(['--ignore-config', *args]).ydl_opts['postprocessors']
    pp = next(pp for pp in pps if pp['key'] == 'ModifyChapters')
    return {k: v for k, v in pp.items() if k != 'key'}


class TestKeyframeCuts(unittest.TestCase):
    def setUp(self):
        self.ydl = YoutubeDL({'quiet': True}, auto_init=False)
        self.addCleanup(self.ydl.close)
        self.pp = ModifyChaptersPP(self.ydl, round_to_keyframes=True)
        self.pp._keyframe_times = mock.Mock(return_value=[1, 3, 5, 7])
        self.pp.report_warning = mock.Mock()

    def plan(self, *ranges):
        marked = [{'start_time': a, 'end_time': b, 'remove': True} for a, b in ranges]
        aligned = self.pp._align_removals([], marked, 'input', 10)
        return [(c['start_time'], c['end_time']) for c in aligned]

    def test_examples(self):
        self.assertEqual(self.plan((2, 6)), [(2, 5)])
        self.assertEqual(self.plan((2, 2.5)), [])
        self.assertEqual(self.plan((0, .5)), [])
        self.assertEqual(self.pp.report_warning.call_count, 2)

    def test_boundaries(self):
        self.assertEqual(self.plan((8, float('inf'))), [(8, 10)])
        self.pp._keyframe_times.assert_not_called()
        self.assertEqual(self.plan((2, 3)), [(2, 3)])
        self.assertEqual(self.plan((3, 4)), [])
        self.assertEqual(self.plan((4, 9)), [(4, 7)])
        self.assertEqual(self.plan((8, 9)), [])
        self.assertEqual(self.plan((8, 7), (11, 12)), [])

    def test_merge_before_rounding(self):
        self.assertEqual(self.plan((4, 6), (1.2, 2), (2, 4.5), (6, 6.5), (8, 10)), [(1.2, 5), (8, 10)])
        self.pp._keyframe_times.assert_called_once()

    def test_seeded_union(self):
        rng = random.Random(24)
        for _ in range(1000):
            ranges = [sorted(rng.sample(range(11), 2)) for _ in range(rng.randint(1, 6))]
            covered = {t for a, b in ranges for t in range(a, b)}
            expected = set()
            for k in (1, 3, 5, 7, 10):
                while k - 1 in covered:
                    k -= 1
                    expected.add(k)
            actual = {t for a, b in self.plan(*ranges) for t in range(a, b)}
            self.assertEqual(actual, expected, ranges)

    def test_missing_times(self):
        self.pp._keyframe_times.return_value = []
        self.assertEqual(self.plan((0, 5), (8, 10)), [(8, 10)])
        self.pp.report_warning.assert_called_once()

    def test_chapter_remainder(self):
        chapters = [{'start_time': 0, 'end_time': 2, 'title': 'Intro', 'remove': True},
                    {'start_time': 2, 'end_time': 10, 'title': 'Main'}]
        aligned = self.pp._align_removals(chapters, [], 'input', 10)
        result, cuts = self.pp._remove_marked_arrange_sponsors(aligned)
        self.assertEqual([(c['title'], c['end_time']) for c in result], [('Intro', 1), ('Main', 9)])
        self.assertEqual(cuts[0]['end_time'], 1)

    def test_sponsor_and_manual(self):
        pp = ModifyChaptersPP(self.ydl, **options(
            '--sponsorblock-remove', 'sponsor', '--remove-chapters', '*2-3', '--round-cuts-to-keyframes'))
        _, marked = pp._mark_chapters_to_remove([], [{'category': 'sponsor', 'start_time': 3, 'end_time': 6}])
        self.assertEqual(self.pp._align_removals([], marked, 'input', 10),
                         [{'remove': True, 'start_time': 2, 'end_time': 5}])

    def test_cli(self):
        self.assertFalse(options('--remove-chapters', 'Intro')['round_to_keyframes'])
        self.assertFalse(options('--remove-chapters', 'Intro', '--round-cuts-to-keyframes',
                                 '--no-round-cuts-to-keyframes')['round_to_keyframes'])
        with self.assertRaisesRegex(optparse.OptParseError, 'mutually exclusive'):
            parse_options(['--ignore-config', '--force-keyframes-at-cuts', '--round-cuts-to-keyframes'])
        with self.assertRaises(PostProcessingError):
            ModifyChaptersPP(self.ydl, force_keyframes=True, round_to_keyframes=True)

    def test_packet_parser(self):
        pp = ModifyChaptersPP(self.ydl)
        with mock.patch('yt_dlp.postprocessor.modify_chapters.Popen') as popen:
            pp.probe_basename = 'ffprobe'
            proc = popen.return_value.__enter__.return_value
            proc.stdout = ['flags=K', 'pts_time=N/A|flags=K', 'pts_time=nan|flags=K',
                           'pts_time=3|flags=K_', 'pts_time=1|flags=K', 'pts_time=2|flags=__',
                           'pts_time=3|flags=K_', 'start_time=0.000000']
            proc.wait.return_value = 0
            self.assertEqual(pp._keyframe_times('file'), [1, 3])
            for lines in ([], ['start_time=1.5']):
                proc.stdout = lines
                with self.assertRaises(PostProcessingError):
                    pp._keyframe_times('file')
            proc.wait.return_value = 1
            with self.assertRaises(PostProcessingError):
                pp._keyframe_times('file')

    def test_bad_timestamps(self):
        self.pp.get_metadata_object = mock.Mock(return_value={'streams': [{'index': 0, 'codec_type': 'video'}]})
        for last in ({'dts_time': '1', 'pts_time': '3'}, {'dts_time': '2', 'pts_time': '2', 'flags': 'K'}):
            self.pp._probe_cut_packets = mock.Mock(return_value=[
                {'stream_index': '0', 'dts_time': '1', 'pts_time': '2'}, {'stream_index': '0', **last}])
            with self.assertRaisesRegex(PostProcessingError, 'overlapping timestamps'):
                self.pp._check_cut_timestamps('output')

    def test_vtt(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d, 'cc.vtt')
            src.write_text('WEBVTT\n\nA\n00:00.500 --> 00:02.000 align:start\nLeft\n\n'
                           '00:02.000 --> 00:03.000\nDiscard\n\n00:03.500 --> 00:05.200\nRight\n', encoding='utf8')
            output = self.pp._retime_subtitles(str(src), [{'start_time': 1, 'end_time': 4}])
            data = Path(output).read_text(encoding='utf8')
            self.assertNotIn('Discard', data)
            self.assertIn('A\n00:00:00.500 --> 00:00:01.000 align:start', data)
            self.assertIn('00:00:01.000 --> 00:00:02.200', data)


def probe(path):
    return json.loads(subprocess.check_output([
        'ffprobe', '-v', 'error', '-show_packets', '-show_data_hash', 'sha256', '-show_chapters',
        '-show_entries', 'packet=stream_index,pts_time,data_hash,flags:chapter=start_time,end_time:format=duration',
        '-of', 'json', str(path)]))


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires FFmpeg and ffprobe')
class TestKeyframeMedia(unittest.TestCase):
    def test_stream_copy(self):
        self.check_media(0)

    def test_reordered_frames_safe_copy_or_reject(self):
        self.check_media(3)

    def check_media(self, bframes):
        with tempfile.TemporaryDirectory() as d, YoutubeDL({'quiet': True}, auto_init=False) as ydl:
            video, sub = Path(d, 'cut sample.mkv'), Path(d, 'cut sample.srt')
            subprocess.run([
                'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=160x96:r=25:d=10',
                '-f', 'lavfi', '-i', 'sine=r=48000:d=10', '-c:v', 'libx264', '-g', '50',
                '-bf', str(bframes), '-sc_threshold', '0', '-c:a', 'pcm_s16le', str(video)], check=True)
            sub.write_text('1\n00:00:00,000 --> 00:00:00,500\nFirst\n\n'
                           '2\n00:00:02,000 --> 00:00:02,500\nDiscard\n\n'
                           '3\n00:00:05,000 --> 00:00:05,500\nAfter\n', encoding='utf8')
            before = probe(video)
            pp = ModifyChaptersPP(ydl, **options('--remove-chapters', '*1-5.1', '--round-cuts-to-keyframes'))
            self.assertEqual(pp._keyframe_times(str(video)), [0, 2, 4, 6, 8])
            info = {'filepath': str(video), 'title': 'Test', 'ext': 'mkv', 'duration': 10,
                    'chapters': [{'start_time': 0, 'end_time': 5, 'title': 'A'},
                                 {'start_time': 5, 'end_time': 10, 'title': 'B'}],
                    'requested_subtitles': {'en': {'filepath': str(sub), 'ext': 'srt'}}}
            original_bytes = video.read_bytes(), sub.read_bytes()
            try:
                _, info = pp.run(info)
            except PostProcessingError as err:
                if not bframes:
                    raise
                self.assertIn('overlapping timestamps', str(err))
                self.assertEqual((video.read_bytes(), sub.read_bytes()), original_bytes)
                self.assertEqual(info['duration'], 10)
                self.assertFalse(video.with_suffix('.temp.mkv').exists())
                print('B-frame probe: rejected overlapping timestamps, originals preserved')
                return
            self.assertEqual(info['duration'], 7)
            FFmpegMetadataPP(ydl, add_metadata=False, add_infojson=False).run(info)
            after = probe(video)
            self.assertAlmostEqual(float(after['format']['duration']), 7, delta=.04)
            self.assertEqual([(float(c['start_time']), float(c['end_time'])) for c in after['chapters']],
                             [(0, 2), (2, 7)])
            self.assertNotIn('Discard', sub.read_text(encoding='utf8'))
            self.assertIn('00:00:02,000 --> 00:00:02,500\nAfter', sub.read_text(encoding='utf8'))
            src = [p['data_hash'] for p in before['packets'] if p['stream_index'] == 0]
            dst = [p for p in after['packets'] if p['stream_index'] == 0]
            # FFmpeg can insert H.264 parameter sets in key packets during concat.
            expected = src[:25] + src[100:]
            resume = next(i for i, packet in enumerate(dst) if i and 'K' in packet['flags'])
            self.assertAlmostEqual(float(dst[resume]['pts_time']), 1, delta=.12 if bframes else .001)
            if bframes:
                # Decode-order outpoints can include packets after the requested cut start.
                self.assertLessEqual(abs(len(dst) - len(expected)), 3)
                self.assertEqual(len(dst) - resume, 150)
                self.assertIn('K', dst[resume]['flags'])
            else:
                self.assertEqual(len(dst), len(expected))
                for packet, digest in zip(dst, expected, strict=True):
                    if 'K' not in packet['flags']:
                        self.assertEqual(packet['data_hash'], digest)

            def frames(path):
                output = subprocess.check_output([
                    'ffmpeg', '-v', 'error', '-xerror', '-i', str(path), '-map', '0:v:0',
                    '-f', 'framemd5', '-'], text=True)
                return [line.split(',')[-1] for line in output.splitlines() if not line.startswith('#')]

            original = frames(video.with_suffix('.uncut.mkv'))
            self.assertEqual(len(original), 250)
            if bframes:
                self.assertEqual(frames(video)[-120:], original[-120:])
            else:
                self.assertEqual(frames(video), original[:25] + original[100:])
            audio = [p for p in after['packets'] if p['stream_index'] == 1]
            self.assertAlmostEqual(float(audio[-1]['pts_time']), 7, delta=.025)
            self.assertLess(max(float(b['pts_time']) - float(a['pts_time'])
                                for a, b in itertools.pairwise(audio)), .045)
            subprocess.run(['ffmpeg', '-v', 'error', '-xerror', '-i', str(video), '-f', 'null', '-'], check=True)
