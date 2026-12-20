"""Offline packet parsing and timestamp invariants for rounded cuts."""
import itertools
import unittest
from unittest.mock import patch

from yt_dlp import YoutubeDL
from yt_dlp.postprocessor import ModifyChaptersPP
from yt_dlp.utils import PostProcessingError, float_or_none


class TestCutPackets(unittest.TestCase):
    def setUp(self):
        ydl = YoutubeDL({'quiet': True}, auto_init=False)
        self.addCleanup(ydl.close)
        self.pp = ModifyChaptersPP(ydl, round_to_keyframes=True)
        self.pp.probe_basename = 'ffprobe'
        proc = patch('yt_dlp.postprocessor.modify_chapters.Popen')
        self.spawn = proc.start()
        self.addCleanup(proc.stop)
        self.child = self.spawn.return_value.__enter__.return_value
        self.child.wait.return_value = 0
        self.video = dict(index=0, codec_type='video', has_b_frames=2)
        self.audio = dict(index=1, codec_type='audio')

    def check(self, lines, *streams):
        self.child.stdout = lines
        self.pp._check_cut_timestamps('cut', lambda _: {'streams': streams or [self.video]})

    def entries(self):
        cmd = self.spawn.call_args.args[0]
        return cmd[cmd.index('-show_entries') + 1]

    def test_input_only_requests_index_fields(self):
        self.child.stdout = ['flags=K__|pts_time=0', 'start_time=0']
        self.assertEqual(self.pp._keyframe_times('src'), [0])
        self.assertEqual(self.entries(), 'packet=pts_time,flags:format=start_time')

    def test_sparse_index(self):
        self.child.stdout = itertools.chain(
            ['flags=K__|pts_time=0'], itertools.repeat('pts_time=1|flags=___', 10000),
            ['pts_time=2|flags=_K_|', 'start_time=0'])
        self.assertEqual(list(self.pp._probe_cut_packets('src', '-select_streams', 'V:0')), [
            {'flags': 'K__', 'pts_time': '0'}, {'pts_time': '2', 'flags': '_K_'}, {'start_time': '0'},
        ])

    def test_keyframe_validation(self):
        self.child.stdout = [
            'pts_time=NaN|flags=K', 'flags=K|pts_time=-1', 'pts_time=2|flags=K',
            'flags=K|pts_time=2', 'flags=___|tag=K|pts_time=4', 'start_time=0',
        ]
        self.assertEqual(self.pp._keyframe_times('src'), [2])

    def test_invalid_input_start(self):
        for tail in ('', 'start_time=N/A', 'start_time=nan', 'start_time=2'):
            self.child.stdout = ['pts_time=0|flags=K', tail]
            with self.subTest(tail=tail), self.assertRaisesRegex(PostProcessingError, 'start time'):
                self.pp._keyframe_times('src')

    def test_no_keyframes_still_checks_exit(self):
        self.child.stdout = ['pts_time=1|flags=___', 'start_time=0']
        self.child.wait.return_value = 1
        with self.assertRaisesRegex(PostProcessingError, 'ffprobe failed'):
            self.pp._keyframe_times('src')

    def test_output_keeps_non_key_packets(self):
        self.child.stdout = [
            'stream_index=1|pts_time=0|dts_time=0|flags=K__|',
            'flags=___|dts_time=3|stream_index=0|pts_time=4|ignored|note=x=y',
        ]
        self.assertEqual(list(self.pp._probe_cut_packets('cut')), [
            dict(stream_index='1', pts_time='0', dts_time='0', flags='K__'),
            dict(stream_index='0', pts_time='4', dts_time='3', flags='___', note='x=y'),
        ])
        self.assertEqual(self.entries(), 'packet=stream_index,pts_time,dts_time,flags')

    def test_all_field_orders(self):
        fields = ['stream_index=0', 'dts_time=0', 'pts_time=1', 'flags=K__']
        self.child.stdout = ('|'.join(parts) for parts in itertools.permutations(fields))
        self.assertEqual(list(self.pp._probe_cut_packets('cut')), [
            dict(stream_index='0', dts_time='0', pts_time='1', flags='K__'),
        ] * 24)

    def test_convert_equal_timestamps_once(self):
        with patch('yt_dlp.postprocessor.modify_chapters.float_or_none', wraps=float_or_none) as convert:
            self.check(['stream_index=0|pts_time=0|dts_time=0|flags=K__',
                        'stream_index=0|pts_time=2|dts_time=1|flags=___'])
            self.assertEqual(convert.call_count, 3)

    def test_equal_malformed_timestamps(self):
        for value in ('N/A', 'nan', 'inf', '-inf', '', 'bad', '1e999'):
            with self.subTest(value=value), self.assertRaises(PostProcessingError):
                self.check([f'stream_index=0|pts_time={value}|dts_time={value}|flags=___',
                            'stream_index=0|pts_time=1|dts_time=1|flags=K'])

    def test_interleaved_streams(self):
        self.check([
            'stream_index=0|pts_time=0|dts_time=N/A|flags=K__',
            'stream_index=1|pts_time=-0.01|dts_time=-0.01|flags=KD_|',
            'stream_index=0|pts_time=3|dts_time=N/A|flags=___',
            'stream_index=2|pts_time=N/A|dts_time=N/A|flags=K__',
            'stream_index=0|pts_time=1|dts_time=0|flags=___',
            'stream_index=1|pts_time=0|dts_time=0|flags=K__',
            'stream_index=0|pts_time=4|dts_time=1|flags=K__',
        ], self.video, self.audio, dict(index=2, codec_type='subtitle'))

    def test_non_key_dts_must_increase(self):
        for dts in ('-1', '0', '0.000', 'N/A', 'nan', 'inf', 'bad'):
            with self.subTest(dts=dts), self.assertRaises(PostProcessingError):
                self.check(['stream_index=0|pts_time=0|dts_time=0|flags=K',
                            f'stream_index=0|pts_time=2|dts_time={dts}|flags=___'])

    def test_keyframe_checks_highest_pts(self):
        with self.assertRaisesRegex(PostProcessingError, 'overlapping'):
            self.check([
                'stream_index=0|pts_time=3|dts_time=-1|flags=___',
                'stream_index=0|pts_time=1|dts_time=0|flags=___',
                'stream_index=0|pts_time=3|dts_time=1|flags=_K_',
            ])

    def test_missing_audio_packets(self):
        with self.assertRaisesRegex(PostProcessingError, 'Could not verify'):
            self.check(['stream_index=0|pts_time=0|dts_time=0|flags=K'], self.video, self.audio)

    def test_output_probe_fails_after_valid_rows(self):
        self.child.wait.return_value = 1
        with self.assertRaisesRegex(PostProcessingError, 'ffprobe failed'):
            self.check(['stream_index=0|pts_time=0|dts_time=0|flags=K'])
