"""Metadata reuse must not bypass packet or decoded frame verification."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from yt_dlp import YoutubeDL
from yt_dlp.postprocessor import ModifyChaptersPP
from yt_dlp.utils import PostProcessingError


class TestCutMetadata(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / 'clip.mkv'
        self.src.write_bytes(b'original')
        self.out = self.root / 'clip.temp.mkv'
        self.info = dict(filepath=str(self.src), title='Clip', duration=8, ext='mkv')
        self.ydl = YoutubeDL({'quiet': True, 'no_warnings': True}, auto_init=False)
        self.addCleanup(self.ydl.close)
        self.pp = ModifyChaptersPP(self.ydl, round_to_keyframes=True, remove_ranges=[(2, 4)])
        self.streams = [dict(index=0, codec_type='video', codec_name='h264', has_b_frames=2)]
        self.start = '0'

    def metadata(self, path):
        source = path == str(self.src)
        return {
            'format': {'start_time': self.start if source else '0', 'duration': '8' if source else '6'},
            'streams': self.streams,
        }

    def packets(self, path, *selection):
        if selection:
            yield from (dict(pts_time=str(t), flags='K') for t in (0, 2, 4, 6))
            yield dict(start_time=self.start)
        else:
            for stream in self.streams:
                yield dict(stream_index=str(stream['index']), pts_time='0', dts_time='0', flags='K')

    def mock_media(self):
        self.pp.get_metadata_object = Mock(side_effect=self.metadata)
        self.pp._probe_cut_packets = Mock(side_effect=self.packets)
        self.pp._verify_retained_frames = Mock()
        self.pp._mux_verified = Mock(side_effect=lambda *args: self.out.write_bytes(b'rendered'))
        self.pp.concat_files = Mock(side_effect=lambda *args: self.out.write_bytes(b'rendered'))

    def check_copy(self):
        backup, result = self.pp.run(self.info)
        self.assertEqual(result['duration'], 6)
        self.assertEqual(Path(backup[0]).read_bytes(), b'original')
        self.assertEqual(self.src.read_bytes(), b'rendered')
        self.assertEqual(self.pp.get_metadata_object.call_args_list, [call(str(self.src)), call(str(self.out))])
        self.assertEqual(self.pp._probe_cut_packets.call_args_list, [
            call(str(self.src), '-select_streams', 'V:0'), call(str(self.out)),
        ])

    def test_verified_copy(self):
        self.mock_media()
        self.check_copy()
        self.pp._verify_retained_frames.assert_called_once()

    def test_ordinary_copy(self):
        self.mock_media()
        self.streams[0]['has_b_frames'] = 0
        self.check_copy()
        self.pp._verify_retained_frames.assert_not_called()

    def test_missing_last_chapter_end(self):
        self.mock_media()
        self.info['chapters'] = [{'title': 'Chapter', 'start_time': 0}]
        self.check_copy()
        self.assertNotIn('end_time', self.info['chapters'][0])

    def test_opus_preroll(self):
        self.mock_media()
        self.start = '-0.007'
        self.streams = [
            dict(index=0, codec_type='video', codec_name='vp9', start_time='0'),
            dict(index=1, codec_type='audio', codec_name='opus', start_time=self.start),
        ]
        self.check_copy()
        self.pp._verify_retained_frames.assert_called_once()

    def test_reused_processor_after_skip(self):
        self.mock_media()
        self.pp._ranges_to_remove = {(2, 3)}
        for _ in range(2):
            self.assertEqual(self.pp.run(self.info)[0], [])
        self.assertEqual(self.pp.get_metadata_object.call_args_list, [call(str(self.src))] * 2)

    def test_probe_failure_is_not_cached(self):
        self.mock_media()
        self.pp.get_metadata_object.side_effect = PostProcessingError('probe failed')
        with self.assertRaisesRegex(PostProcessingError, 'probe failed'):
            self.pp.run(self.info)
        self.mock_media()
        self.check_copy()

    def test_source_changed_during_probe(self):
        self.mock_media()

        def change(path):
            self.src.write_bytes(b'another download')
            return self.metadata(path)

        self.pp.get_metadata_object.side_effect = change
        with self.assertRaisesRegex(PostProcessingError, 'File changed'):
            self.pp.run(self.info)
        self.assertEqual(self.src.read_bytes(), b'another download')
        self.pp._mux_verified.assert_not_called()

    def test_source_replaced_after_index(self):
        self.mock_media()

        def replace(*args):
            yield from self.packets(*args)
            st = self.src.stat()
            other = self.root / 'other.mkv'
            other.write_bytes(b'replaced')
            os.utime(other, ns=(st.st_atime_ns, st.st_mtime_ns))
            os.replace(other, self.src)

        self.pp._probe_cut_packets.side_effect = replace
        with self.assertRaisesRegex(PostProcessingError, 'File changed'):
            self.pp.run(self.info)
        self.assertEqual(self.src.read_bytes(), b'replaced')
        self.assertEqual(list(self.root.iterdir()), [self.src])
        self.pp._mux_verified.assert_not_called()

    def test_output_changed_during_timestamp_scan(self):
        self.mock_media()

        def change(path, *selection):
            yield from self.packets(path, *selection)
            if not selection:
                self.out.write_bytes(b'changed after probing')

        self.pp._probe_cut_packets.side_effect = change
        with self.assertRaisesRegex(PostProcessingError, 'File changed'):
            self.pp.run(self.info)
        self.assertEqual(self.src.read_bytes(), b'original')
        self.assertEqual(list(self.root.iterdir()), [self.src])

    def test_bad_output_timestamps_still_rejected(self):
        self.mock_media()

        def bad(path, *selection):
            yield from self.packets(path, *selection)
            if not selection:
                yield dict(stream_index='0', pts_time='1', dts_time='0')

        self.pp._probe_cut_packets.side_effect = bad
        with self.assertRaisesRegex(PostProcessingError, 'overlapping timestamps'):
            self.pp.run(self.info)
        self.assertEqual(self.src.read_bytes(), b'original')
        self.assertEqual(list(self.root.iterdir()), [self.src])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg and ffprobe required')
    def test_real_probes_per_run(self):
        self.src.unlink()
        subprocess.run([
            'ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i', 'testsrc2=s=96x64:r=25:d=8',
            '-c:v', 'libx264', '-threads', '1', '-bf', '3', '-g', '50', '-sc_threshold', '0', str(self.src),
        ], check=True)
        original = self.src.read_bytes()
        for _ in range(2):
            with patch.object(self.pp, 'get_metadata_object', wraps=self.pp.get_metadata_object) as probe:
                backups, result = self.pp.run(self.info)
                self.assertEqual(probe.call_args_list, [call(str(self.src)), call(str(self.out))])
            self.assertEqual(result['duration'], 6)
            self.assertEqual(Path(backups[0]).read_bytes(), original)
            os.replace(backups[0], self.src)
