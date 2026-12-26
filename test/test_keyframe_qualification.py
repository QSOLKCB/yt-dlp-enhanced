"""Offline qualification for issue 24 with FFmpeg media and independent frame comparisons."""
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


def ff(*args):
    return subprocess.check_output(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', *map(str, args)], text=True)


def inspect_media(path):
    return json.loads(subprocess.check_output([
        'ffprobe', '-v', 'error', '-show_entries',
        'stream=index,codec_name,codec_type,has_b_frames,start_time:stream_tags=title,language:stream_disposition=default,forced:packet=pts_time,stream_index,flags:format=duration,start_time',
        '-of', 'json', str(path)], text=True))


def frames(path):
    rows = ff('-threads', '2', '-i', path, '-map', '0:v:0', '-fps_mode', 'passthrough',
              '-threads:v', '1', '-f', 'framehash', '-hash', 'sha256', '-').splitlines()
    return [s.rsplit(',', 1)[1].strip() for s in rows if s and not s.startswith('#')]


def times(meta, index):
    return sorted(float(p['pts_time']) for p in meta['packets'] if p['stream_index'] == index)


class TestCutPolicy(unittest.TestCase):
    def test_preroll_is_specific_to_opus(self):
        def allowed(audio='opus', start='-0.007', video='0.0', ext='webm'):
            return ModifyChaptersPP._opus_preroll('input.' + ext, {
                'format': {'start_time': start},
                'streams': [dict(codec_type='video', codec_name='vp9', start_time=video),
                            dict(codec_type='audio', codec_name=audio, start_time=start)],
            })
        self.assertTrue(allowed())
        self.assertFalse(allowed(audio='aac'))
        self.assertFalse(allowed(start='-0.100'))
        self.assertFalse(allowed(video='0.1'))
        self.assertFalse(allowed(ext='mp4'))
        self.assertFalse(allowed(start='nan'))

    def test_reject_nonzero_start_on_tail(self):
        with YoutubeDL({'quiet': True}, auto_init=False) as ydl:
            pp = ModifyChaptersPP(ydl, round_to_keyframes=True)
            meta = {'format': {'start_time': '1.0'}, 'streams': [{'codec_type': 'video'}]}
            with patch.object(pp, 'get_metadata_object', return_value=meta), self.assertRaisesRegex(PostProcessingError, 'nonzero'):
                pp.remove_chapters('x.mkv', [{'start_time': 2, 'end_time': 4}], [], check_reordering=True)

    def test_cut_limit(self):
        with YoutubeDL({'quiet': True}, auto_init=False) as ydl:
            pp = ModifyChaptersPP(ydl, round_to_keyframes=True)
            meta = {'streams': [dict(codec_type='video', codec_name='hevc', has_b_frames=2)]}
            with self.assertRaisesRegex(PostProcessingError, 'cut count'):
                pp._copy_verified('x.mp4', 'y.mp4', [{}] * 33, meta)


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg required')
class TestCutQualification(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ydl = YoutubeDL({'quiet': True}, auto_init=False)
        self.addCleanup(self.ydl.close)

    def make(self, codec='libx264', ext='mkv', *, subs=None, dual=False, vfr=False, bframes=3):
        video = self.root / f'clip.{ext}'
        flags = {
            'libx264': ['-bf', str(bframes), '-sc_threshold', '0'],
            'libx265': ['-x265-params', 'pools=none:frame-threads=1:log-level=error:bframes=3:open-gop=0:scenecut=0'],
            'libvpx-vp9': ['-speed', '8', '-deadline', 'realtime', '-lag-in-frames', '0'],
            'libaom-av1': ['-cpu-used', '8', '-lag-in-frames', '0'],
        }
        if codec not in subprocess.check_output(['ffmpeg', '-hide_banner', '-encoders'], text=True):
            self.skipTest(f'{codec} unavailable')
        opts = ['-f', 'lavfi', '-i', 'testsrc2=size=160x96:r=25:d=8',
                '-f', 'lavfi', '-i', 'sine=frequency=330:r=48000:d=8']
        if dual:
            opts += ['-f', 'lavfi', '-i', 'sine=frequency=880:r=48000:d=8']
        if subs:
            path = self.root / 'notes.srt'
            content = '1\n00:00:02,250 --> 00:00:03,750\nDiscard\n\n'
            if subs != 'empty':
                content = ('1\n00:00:00,500 --> 00:00:02,200\nCafé\n\n'
                           '2\n00:00:02,250 --> 00:00:03,750\nDiscard\n\n'
                           '3\n00:00:03,800 --> 00:00:05,000\nAfter\n\n'
                           '4\n00:00:05,500 --> 00:00:07,500\nFinal\n')
            path.write_text(content, encoding='utf-8')
            opts += ['-i', path]
        opts += ['-map', '0:v', '-map', '1:a', '-metadata:s:a:0', 'language=eng']
        if dual:
            opts += ['-map', '2:a', '-metadata:s:a:1', 'language=fra']
        if subs:
            opts += ['-map', '3:s' if dual else '2:s', '-c:s', 'ass' if subs == 'ass' else 'srt',
                     '-metadata:s:s:0', 'language=eng', '-metadata:s:s:0', 'title=Notes', '-disposition:s:0', 'forced']
        if vfr:
            opts += ['-vf', "select='gte(t,2)+not(mod(n,2))'", '-fps_mode', 'vfr', '-force_key_frames', '0,2,4,6']
        audio = {'libaom-av1': 'libopus', 'libvpx-vp9': 'libopus'}.get(codec, 'aac' if ext == 'mp4' else 'pcm_s16le')
        ff(*opts, '-c:a', audio, '-c:v', codec, '-threads', '2', '-g', '50', *flags[codec], video)
        return video

    def check(self, path, *, reject=None, reordered=True, vfr=False, start=2):
        raw = path.read_bytes()
        before = inspect_media(path)
        video = before['streams'][0]
        self.assertEqual(bool(video['has_b_frames']), reordered)
        pts = times(before, 0)
        if vfr:
            self.assertEqual({round((b - a) * 1000) for a, b in itertools.pairwise(pts)}, {40, 80})
        keys = [float(p['pts_time']) for p in before['packets'] if p['stream_index'] == 0 and 'K' in p['flags']]
        end = max(t for t in keys if t <= 4.2)
        self.assertAlmostEqual(end, 4, delta=.2)
        pp = ModifyChaptersPP(self.ydl, remove_ranges=[(start, 4.2)], round_to_keyframes=True)
        info = dict(title='Test', filepath=str(path), duration=8, ext=path.suffix[1:])
        if reject:
            original = set(self.root.iterdir())
            with self.assertRaisesRegex(PostProcessingError, reject):
                pp.run(info)
            self.assertEqual(path.read_bytes(), raw)
            self.assertEqual(set(self.root.iterdir()), original)
            self.assertEqual(info['duration'], 8)
            return
        expected = [h for h, t in zip(frames(path), pts, strict=True) if not start <= t < end]
        backups, result = pp.run(info)
        self.assertEqual(len(backups), 1)
        self.assertEqual(Path(backups[0]).read_bytes(), raw)
        self.assertEqual(frames(path), expected)
        after = inspect_media(path)
        self.assertEqual(len(before['streams']), len(after['streams']))
        duration = 8 - end + start
        self.assertAlmostEqual(result['duration'], duration, delta=.025)
        self.assertAlmostEqual(float(after['format']['duration']), duration, delta=.05)
        expected_pts = [t if t < start else t - end + start for t in pts if not start <= t < end]
        for actual, target in zip(times(after, 0), expected_pts, strict=True):
            self.assertAlmostEqual(actual, target, delta=.002)
        for original, stream in zip(before['streams'], after['streams'], strict=True):
            for key in ('codec_type', 'codec_name', 'tags', 'disposition'):
                self.assertEqual(original.get(key, {}), stream.get(key, {}))
            if stream['codec_type'] == 'audio':
                audio = times(after, stream['index'])
                self.assertLess(abs(audio[0]), .05)
                self.assertLess(abs(audio[-1] - duration), .055)
                self.assertTrue(all(0 < b - a < .05 for a, b in itertools.pairwise(audio)))
            if stream['codec_type'] == 'subtitle':
                text = ff('-i', path, '-map', '0:s:0', '-c:s', 'copy', '-f', 'srt', '-')
                self.assertNotIn('Discard', text)
                self.assertIn('00:00:00,500 --> 00:00:02,000\nCafé', text)
                self.assertIn('00:00:02,000 --> 00:00:03,000\nAfter', text)
                self.assertIn('00:00:03,500 --> 00:00:05,500\nFinal', text)
        ff('-i', path, '-map', '0:v', '-map', '0:a', '-f', 'null', '-')

    def test_hevc_mp4(self):
        self.check(self.make('libx265', 'mp4'))

    def test_hevc_mkv_dual(self):
        self.check(self.make('libx265', dual=True))

    def test_hevc_unaligned(self):
        self.check(self.make('libx265'), start=1, reject='unaligned')

    def test_vp9_opus_webm(self):
        self.check(self.make('libvpx-vp9', 'webm'), reordered=False)

    def test_av1_opus_mkv(self):
        self.check(self.make('libaom-av1'), reordered=False)

    def test_vfr_reordered(self):
        self.check(self.make(vfr=True, dual=True), vfr=True)

    def test_dual_audio_and_subrip(self):
        self.check(self.make(dual=True, subs='srt'))

    def test_subrip_no_reordering(self):
        self.check(self.make(subs='srt', bframes=0), reordered=False)

    def test_styled_subtitles_rejected(self):
        self.check(self.make(subs='ass', bframes=0), reordered=False, reject='Only embedded SubRip')

    def test_empty_subtitle_rejected(self):
        self.check(self.make(subs='empty'), reject='No retained cues')

    def test_subtitle_remux_rollback(self):
        video = self.make(subs='srt')
        with patch.object(ModifyChaptersPP, '_decoded_digest', side_effect=['original', 'changed']):
            self.check(video, reject='frames differ')
