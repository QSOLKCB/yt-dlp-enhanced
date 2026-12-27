import unittest

from test.helper import FakeYDL
from yt_dlp.extractor.vk import VKIE


class TestVKSubtitles(unittest.TestCase):
    def extract(self, subs):
        params = {'md_title': 'Test video', 'url720': 'https://example.invalid/video.mp4', 'subs': subs}
        with FakeYDL({'quiet': True}) as ydl:
            ie = VKIE(ydl)
            ie._download_payload = lambda *args: [None, '', {'player': {'params': [params]}}]
            return ie.extract('https://vkvideo.ru/video-123_456')

    def test_null_title_preserves_video(self):
        url = 'https://example.invalid/captions'
        info = self.extract([{'lang': 'ru', 'title': None, 'url': url}])
        self.assertEqual(info['subtitles'], {'ru': [{'url': url, 'ext': 'srt'}]})
        self.assertEqual(info['formats'], self.extract(None)['formats'])
        self.assertEqual(info['formats'][0]['url'], 'https://example.invalid/video.mp4')

    def test_missing_and_empty_fields(self):
        url = 'https://example.invalid/captions'
        for fields in ({}, {'lang': '', 'title': ''}, {'lang': None, 'title': None}):
            with self.subTest(fields=fields):
                info = self.extract([{'url': url, **fields}])
                self.assertEqual(info['subtitles'], {'en': [{'url': url, 'ext': 'srt'}]})

    def test_multiple_tracks_preserve_language_and_extension(self):
        first, second, third = (f'https://example.invalid/{i}' for i in range(3))
        info = self.extract([
            {'lang': None, 'title': 'clip.en.vtt', 'url': first},
            {'lang': 'en', 'title': None, 'url': second},
            {'lang': 'fr', 'title': 'clip.ass', 'url': third},
        ])
        self.assertEqual(info['subtitles'], {
            'en': [{'url': first, 'ext': 'vtt'}, {'url': second, 'ext': 'srt'}],
            'fr': [{'url': third, 'ext': 'ass'}],
        })
