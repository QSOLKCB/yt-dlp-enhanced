import copy
import io
import json
import unittest

from test.helper import FakeYDL
from yt_dlp.extractor.ted import TedTalkIE
from yt_dlp.networking import Response

PAGE_URL = 'https://www.ted.com/talks/test_talk'
CDN = 'https://cdn.example.invalid/'
ORIGINAL = CDN + 'original.m3u8'
RU = CDN + 'ru.m3u8'
ES = CDN + 'es.m3u8'
MASTER = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=400000,CODECS="avc1.64001f,mp4a.40.2"\n'
AUDIO = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=128000,CODECS="mp4a.40.2"\n'


def dub(language, url):
    return {'languageCode': language, 'url': url}


class TestTedDubs(unittest.TestCase):
    def extract(self, streams, requested=None, manifests=None, *, fail_original_once=False, external=None, audio_only=False):
        player = {
            'resources': {
                'hls': {'stream': ORIGINAL},
                'h264': [{'file': CDN + 'original.mp4', 'bitrate': 400}],
            },
            'dubbedVideoStreams': streams,
            'thumb': CDN + 'cover.jpg',
        }
        data = {'props': {'pageProps': {'videoData': {
            'id': '123', 'title': 'Test talk', 'description': 'Synthetic fixture',
            'duration': 10, 'audioDownload': CDN + 'original.mp3',
            'videoPlayerData': player,
        }}}}
        if audio_only:
            player['resources'] = {}
        if external is not None:
            del player['resources']
            player['external'] = external
            del data['props']['pageProps']['videoData']['audioDownload']
        page = '<script id="__NEXT_DATA__" type="application/json">' + json.dumps(data) + '</script>'
        responses = {ORIGINAL: MASTER + 'original-video.m3u8\n', **(manifests or {})}
        requests = []

        def request(url, *args, **kwargs):
            requests.append(url)
            self.assertIn(url, responses)
            if responses[url] is None or (fail_original_once and url == ORIGINAL and requests.count(ORIGINAL) == 1):
                self.assertFalse(kwargs['fatal'])
                return False
            return Response(io.BytesIO(responses[url].encode()), url, {'Content-Type': 'application/vnd.apple.mpegurl'})

        options = {'extractor_args': {'tedtalk': {'dub_languages': requested}}} if requested is not None else {}
        with FakeYDL(options) as ydl:
            ie = TedTalkIE(ydl)
            ie._download_webpage = lambda *args, **kwargs: page
            ie._request_webpage = request
            result = ie.extract(PAGE_URL)
        return result, requests

    def test_default_preserves_original_and_avoids_dub_requests(self):
        baseline, _ = self.extract(None)
        for requested in (None, [], ['original'], ['de']):
            with self.subTest(requested=requested):
                info, requests = self.extract([dub('ru', RU)], requested)
                self.assertEqual(info, baseline)
                self.assertEqual(requests, [ORIGINAL])

    def test_multiple_languages_and_duplicate_declarations(self):
        baseline, _ = self.extract(None)
        info, requests = self.extract(
            [dub('RU', RU), dub('ru', RU), dub('es', ES)], ['all'],
            {RU: MASTER + 'ru-video.m3u8\n', ES: AUDIO + 'es-audio.m3u8\n'})
        self.assertEqual(requests, [ORIGINAL, RU, ES])
        self.assertEqual(info['formats'][:len(baseline['formats'])], baseline['formats'])
        self.assertEqual(info['subtitles'], baseline['subtitles'])
        dubs = info['formats'][len(baseline['formats']):]
        self.assertEqual([f['language'] for f in dubs], ['ru', 'es'])
        self.assertEqual(dubs[1]['vcodec'], 'none')
        self.assertTrue(all(f['language_preference'] == -10 for f in dubs))
        self.assertEqual(len({f['format_id'] for f in info['formats']}), len(info['formats']))

    def test_format_selection_and_exact_child_deduplication(self):
        baseline, _ = self.extract(None)
        second = CDN + 'ru-second.m3u8'
        info, requests = self.extract(
            [dub('ru', RU), dub('ru', second), dub('es', ES)], ['all'],
            {RU: MASTER + 'ru-video.m3u8\n', second: MASTER + 'ru-video.m3u8\n',
             ES: AUDIO + 'es-audio.m3u8\n'})
        self.assertEqual(requests, [ORIGINAL, RU, second, ES])
        self.assertEqual(len([f for f in info['formats'] if f.get('language') == 'ru']), 1)
        with FakeYDL() as ydl:
            def select(result, spec):
                ydl.sort_formats(result)
                return ydl._select_formats(result['formats'], ydl.build_format_selector(spec))

            self.assertEqual(select(info, 'best')[0]['url'], select(baseline, 'best')[0]['url'])
            self.assertEqual(select(info, 'best[language=ru]')[0]['url'], CDN + 'ru-video.m3u8')
            self.assertEqual(select(info, 'bestaudio[language=es]')[0]['url'], CDN + 'es-audio.m3u8')

    def test_matching_audio_rendition_does_not_relabel_video(self):
        manifest = (
            '#EXTM3U\n'
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Russian",LANGUAGE="ru",URI="ru-audio.m3u8"\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=500000,CODECS="avc1.64001f,mp4a.40.2",AUDIO="audio"\n'
            'video-only.m3u8\n')
        info, _ = self.extract([dub('ru', RU)], ['ru'], {RU: manifest})
        dubs = [f for f in info['formats'] if f.get('language') == 'ru']
        self.assertEqual([(f['url'], f['vcodec']) for f in dubs], [(CDN + 'ru-audio.m3u8', 'none')])

    def test_selected_language_and_signed_query(self):
        url = RU + '?token=x%2Fy&&flag='
        info, requests = self.extract(
            [dub('es', ES), dub('ru', url)], ['RU', 'ru'],
            {url: MASTER + 'ru-video.m3u8\n'})
        self.assertEqual(requests, [ORIGINAL, url])
        self.assertEqual(info['formats'][-1]['language'], 'ru')

    def test_malformed_metadata_never_requests(self):
        baseline, _ = self.extract(None)
        malformed = [
            None, 1, False, 'ru', {}, {'languageCode': 'ru'},
            dub([], RU), dub('ru/../../en', RU), dub('all', RU),
            dub('original', RU), dub('ru', []), dub('ru', 'file:///tmp/a.m3u8'),
            dub('ru', '//cdn.example.invalid/a.m3u8'), dub('ru', 'https:///a.m3u8'),
            dub('ru', 'https://[bad/a.m3u8'), dub('ru', 'https://host:bad/a.m3u8'),
            dub('ru', 'https://user@host/a.m3u8'), dub('ru', 'https://host/a.mp4'),
            dub('ru', 'https://host/a.m3u8\n'), dub('ru', ORIGINAL),
        ]
        for streams in (None, {}, 'text', 42, malformed):
            with self.subTest(streams=streams):
                info, requests = self.extract(streams, ['all'])
                self.assertEqual(info, baseline)
                self.assertEqual(requests, [ORIGINAL])

    def test_conflicting_manifest_languages(self):
        baseline, _ = self.extract(None)
        info, requests = self.extract([dub('ru', RU), dub('es', RU), dub('ru', RU)], ['all'])
        self.assertEqual(info, baseline)
        self.assertEqual(requests, [ORIGINAL])

    def test_unavailable_and_non_hls_responses(self):
        baseline, _ = self.extract(None)
        info, requests = self.extract([dub('ru', RU), dub('es', ES)], ['all'],
                                      {RU: None, ES: '<html>not a playlist</html>'})
        self.assertEqual(info, baseline)
        self.assertEqual(requests, [ORIGINAL, RU, ES])

    def test_malformed_playlist_does_not_discard_other_dubs(self):
        info, requests = self.extract(
            [dub('ru', RU), dub('es', ES)], ['all'],
            {RU: MASTER + '//[invalid/playlist.m3u8\n', ES: AUDIO + 'es-audio.m3u8\n'})
        self.assertEqual(requests, [ORIGINAL, RU, ES])
        self.assertEqual([f['language'] for f in info['formats'] if f.get('language')], ['es'])

    def test_drm_and_original_child_alias_are_not_advertised(self):
        baseline, _ = self.extract(None)
        drm = '#EXTM3U\n#EXT-X-SESSION-KEY:METHOD=SAMPLE-AES,URI="skd://key"\n'
        info, requests = self.extract(
            [dub('ru', RU), dub('es', ES)], ['all'],
            {RU: drm + MASTER.split('\n', 1)[1] + 'ru-video.m3u8\n',
             ES: MASTER + 'original-video.m3u8\n'})
        self.assertEqual(info, baseline)
        self.assertEqual(requests, [ORIGINAL, RU, ES])

    def test_overflowing_optional_manifest_preserves_original_and_sibling(self):
        baseline, _ = self.extract(None)
        overflow = MASTER.replace('400000', '1e309') + 'ru-video.m3u8\n'
        info, requests = self.extract(
            [dub('ru', RU), dub('es', ES)], ['all'],
            {RU: overflow, ES: AUDIO + 'es-audio.m3u8\n'})
        self.assertEqual(requests, [ORIGINAL, RU, ES])
        self.assertEqual(info['formats'][:-1], baseline['formats'])
        self.assertEqual(info['formats'][-1]['language'], 'es')
        self.assertEqual(info['formats'][-1]['url'], CDN + 'es-audio.m3u8')
        self.assertEqual(info['subtitles'], baseline['subtitles'])

    def test_failed_original_manifest_cannot_be_relabelled_as_dub(self):
        baseline, _ = self.extract(None, fail_original_once=True)
        info, requests = self.extract(
            [dub('ru', ORIGINAL), dub('es', ES)], ['all'],
            {ES: AUDIO + 'es-audio.m3u8\n'}, fail_original_once=True)
        self.assertEqual(requests, [ORIGINAL, ES])
        self.assertEqual(info['formats'][:-1], baseline['formats'])
        self.assertEqual(info['formats'][-1]['language'], 'es')
        self.assertEqual(info['formats'][-1]['url'], CDN + 'es-audio.m3u8')

    def test_external_original_fallback_precedes_dub_extraction(self):
        external = {'service': 'YouTube', 'code': 'BaW_jenozKc'}
        baseline, requests = self.extract(None, external=external)
        self.assertEqual(baseline['_type'], 'url')
        self.assertEqual(baseline['url'], 'BaW_jenozKc')
        self.assertEqual(requests, [])
        info, requests = self.extract(
            [dub('ru', RU)], ['ru'], {RU: AUDIO + 'ru-audio.m3u8\n'},
            external=external)
        self.assertEqual(info, baseline)
        self.assertEqual(requests, [])

    def test_dub_formats_require_positive_audio_evidence(self):
        cases = (
            ('header-only', '#EXTM3U\n'),
            ('bare-uri', '#EXTM3U\narbitrary.mp4\n'),
            ('arbitrary-text', '#EXTM3U\nthis is not a playlist\n'),
            ('empty-media', '#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXT-X-ENDLIST\n'),
            ('missing-uri', '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=128000\n'),
            ('unknown-codecs', '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=128000\nunknown.m3u8\n'),
            ('video-only', '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=500000,CODECS="avc1.64001f"\nvideo.m3u8\n'),
        )
        baseline, _ = self.extract(None)
        for name, manifest in cases:
            with self.subTest(case=name):
                info, requests = self.extract(
                    [dub('ru', RU), dub('es', ES)], ['all'],
                    {RU: manifest, ES: AUDIO + 'healthy-spanish.m3u8\n'})
                self.assertEqual(requests, [ORIGINAL, RU, ES])
                self.assertEqual(info['formats'][:-1], baseline['formats'])
                self.assertEqual(info['formats'][-1]['language'], 'es')
                self.assertEqual(info['formats'][-1]['url'], CDN + 'healthy-spanish.m3u8')
                self.assertEqual(info['subtitles'], baseline['subtitles'])

    def test_conflicting_child_urls(self):
        baseline, _ = self.extract(None)
        info, requests = self.extract(
            [dub('ru', RU), dub('es', ES)], ['all'],
            {RU: MASTER + 'shared.m3u8\n', ES: MASTER + 'shared.m3u8\n'})
        self.assertEqual(info, baseline)
        self.assertEqual(requests, [ORIGINAL, RU, ES])

    def test_conflicting_explicit_child_languages_are_not_discarded(self):
        baseline, _ = self.extract(None)
        russian = '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Russian",LANGUAGE="ru",URI="shared.m3u8"\n'
        spanish = '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Spanish",LANGUAGE="es",URI="shared.m3u8"\n'
        healthy = '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Healthy",LANGUAGE="ru",URI="healthy.m3u8"\n'
        for first, second in ((russian, spanish), (spanish, russian)):
            with self.subTest(first=first):
                info, requests = self.extract(
                    [dub('ru', RU)], ['ru'], {RU: '#EXTM3U\n' + first + second + healthy})
                self.assertEqual(requests, [ORIGINAL, RU])
                self.assertEqual(info['formats'][:-1], baseline['formats'])
                self.assertEqual(info['formats'][-1]['url'], CDN + 'healthy.m3u8')
                self.assertEqual(info['formats'][-1]['language'], 'ru')
                self.assertEqual(info['subtitles'], baseline['subtitles'])
        info, _ = self.extract(
            [dub('ru', RU)], ['ru'], {RU: '#EXTM3U\n' + russian + russian.replace('LANGUAGE="ru"', 'LANGUAGE="RU"')})
        self.assertEqual([f['url'] for f in info['formats'] if f.get('language') == 'ru'], [CDN + 'shared.m3u8'])

    def test_rejected_language_evidence_survives_across_requested_manifests(self):
        baseline, _ = self.extract(None)
        manifests = {
            RU: AUDIO + 'shared.m3u8\n',
            ES: '#EXTM3U\n'
                '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="French",LANGUAGE="fr",URI="shared.m3u8"\n'
                '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Spanish",LANGUAGE="es",URI="healthy.m3u8"\n',
        }
        for declarations in ([dub('ru', RU), dub('es', ES)], [dub('es', ES), dub('ru', RU)]):
            with self.subTest(declarations=declarations):
                info, requests = self.extract(declarations, ['all'], manifests)
                self.assertEqual(requests, [ORIGINAL, *(d['url'] for d in declarations)])
                self.assertEqual(info['formats'][:-1], baseline['formats'])
                self.assertEqual(info['formats'][-1]['url'], CDN + 'healthy.m3u8')
                self.assertEqual(info['formats'][-1]['language'], 'es')

    def test_rejected_in_band_evidence_survives_across_manifests(self):
        baseline, _ = self.extract(None)
        foreign = (
            '#EXTM3U\n'
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="French",LANGUAGE="fr",DEFAULT=YES,AUTOSELECT=YES\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=500000,CODECS="avc1.64001f,mp4a.40.2",AUDIO="audio",'
            'PROGRESSIVE-URI="https://cdn.example.invalid/shared.mp4"\n'
            'shared.m3u8\n'
            + AUDIO.split('\n', 1)[1] + 'healthy-spanish.m3u8\n')
        manifests = {
            RU: MASTER + 'shared.m3u8\n' + MASTER.split('\n', 1)[1] + 'shared.mp4\n',
            ES: foreign,
        }
        for declarations in ([dub('ru', RU), dub('es', ES)], [dub('es', ES), dub('ru', RU)]):
            with self.subTest(declarations=declarations):
                info, requests = self.extract(declarations, ['all'], manifests)
                self.assertEqual(requests, [ORIGINAL, *(d['url'] for d in declarations)])
                self.assertEqual(info['formats'][:-1], baseline['formats'])
                self.assertEqual(info['formats'][-1]['url'], CDN + 'healthy-spanish.m3u8')
                self.assertEqual(info['formats'][-1]['language'], 'es')
                self.assertNotIn('_ted_in_band_languages', info['formats'][-1])

    def test_audio_only_original_selection_is_preserved(self):
        baseline, requests = self.extract(None, audio_only=True)
        self.assertEqual(requests, [])
        for manifest in (
            MASTER + 'ru-video.m3u8\n',
            MASTER + 'ru-video.m3u8\n' + AUDIO.split('\n', 1)[1] + 'ru-audio.m3u8\n',
        ):
            with self.subTest(manifest=manifest):
                info, requests = self.extract([dub('ru', RU)], ['ru'], {RU: manifest}, audio_only=True)
                self.assertEqual(requests, [RU])
                self.assertEqual(info['formats'][:len(baseline['formats'])], baseline['formats'])
                self.assertTrue(all(f.get('vcodec') == 'none' for f in info['formats']))
                with FakeYDL() as ydl:
                    def select(result, spec):
                        result = copy.deepcopy(result)
                        ydl.sort_formats(result)
                        return ydl._select_formats(result['formats'], ydl.build_format_selector(spec))

                    for spec in ('best', 'bestvideo*+bestaudio/best'):
                        self.assertEqual(select(info, spec), select(baseline, spec))
                    if 'ru-audio.m3u8' in manifest:
                        self.assertEqual(select(info, 'bestaudio[language=ru]')[0]['url'], CDN + 'ru-audio.m3u8')
                    else:
                        self.assertEqual(info, baseline)

    def test_conflicting_in_band_audio_is_not_relabelled(self):
        baseline, _ = self.extract(None)
        manifest = (
            '#EXTM3U\n'
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Spanish",LANGUAGE="es",DEFAULT=YES,AUTOSELECT=YES\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=500000,CODECS="avc1.64001f,mp4a.40.2",AUDIO="audio"\n'
            'spanish-muxed.m3u8\n')
        info, requests = self.extract(
            [dub('ru', RU), dub('es', ES)], ['all'],
            {RU: manifest, ES: AUDIO + 'healthy-spanish.m3u8\n'})
        self.assertEqual(requests, [ORIGINAL, RU, ES])
        self.assertEqual(info['formats'][:-1], baseline['formats'])
        self.assertEqual(info['formats'][-1]['language'], 'es')
        self.assertEqual(info['formats'][-1]['url'], CDN + 'healthy-spanish.m3u8')
        self.assertEqual(info['subtitles'], baseline['subtitles'])

    def test_in_band_language_filter_preserves_matching_and_unrelated_groups(self):
        manifest = (
            '#EXTM3U\n'
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="foreign",NAME="Spanish",LANGUAGE="es",DEFAULT=YES,AUTOSELECT=YES\n'
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="local",NAME="Russian",LANGUAGE="RU",DEFAULT=YES,AUTOSELECT=YES\n'
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="alternate",NAME="Russian",LANGUAGE="ru",URI="ru-audio.m3u8"\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=500000,CODECS="avc1.64001f,mp4a.40.2",AUDIO="foreign",'
            'PROGRESSIVE-URI="https://cdn.example.invalid/es.mp4"\n'
            'es-muxed.m3u8\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=510000,CODECS="avc1.64001f,mp4a.40.2",AUDIO="foreign"\n'
            'https://cdn.example.invalid/es-exact.m3u8?\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=600000,CODECS="avc1.64001f,mp4a.40.2",AUDIO="local"\n'
            'ru-muxed.m3u8\n'
            + MASTER.split('\n', 1)[1] + 'independent.m3u8\n')
        info, requests = self.extract([dub('ru', RU)], ['ru'], {RU: manifest})
        self.assertEqual(requests, [ORIGINAL, RU])
        self.assertEqual({f['url'] for f in info['formats'] if f.get('language') == 'ru'}, {
            CDN + 'ru-audio.m3u8', CDN + 'ru-muxed.m3u8', CDN + 'independent.m3u8',
        })

    def test_video_only_and_explicit_other_language(self):
        baseline, _ = self.extract(None)
        manifest = (
            '#EXTM3U\n'
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Spanish",LANGUAGE="es",URI="spanish.m3u8"\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=500000,CODECS="avc1.64001f,mp4a.40.2",AUDIO="audio"\n'
            'video-only.m3u8\n'
            + MASTER.split('\n', 1)[1] + 'unlabelled.m3u8\n')
        info, requests = self.extract([dub('ru', RU)], ['all'], {RU: manifest})
        self.assertEqual(info, baseline)
        self.assertEqual(requests, [ORIGINAL, RU])


if __name__ == '__main__':
    unittest.main()
