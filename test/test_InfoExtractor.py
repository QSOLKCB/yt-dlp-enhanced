#!/usr/bin/env python3

# Allow direct execution
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


import http.server
import threading
import xml.etree.ElementTree

from test.helper import FakeYDL, expect_dict, expect_value, http_server_port
from yt_dlp.extractor import YoutubeIE, get_info_extractor
from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.utils import (
    ExtractorError,
    LazyList,
    RegexNotFoundError,
    encode_data_uri,
    strip_jsonp,
)

TEAPOT_RESPONSE_STATUS = 418
TEAPOT_RESPONSE_BODY = "<h1>418 I'm a teapot</h1>"


class InfoExtractorTestRequestHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        if self.path == '/teapot':
            self.send_response(TEAPOT_RESPONSE_STATUS)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.end_headers()
            self.wfile.write(TEAPOT_RESPONSE_BODY.encode())
        elif self.path == '/fake.m3u8':
            self.send_response(200)
            self.send_header('Content-Length', '1024')
            self.end_headers()
            self.wfile.write(1024 * b'\x00')
        elif self.path == '/bipbop.m3u8':
            with open('test/testdata/m3u8/bipbop_16x9.m3u8', 'rb') as f:
                data = f.read()
            self.send_response(200)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            assert False


class DummyIE(InfoExtractor):
    def _sort_formats(self, formats, field_preference=[]):
        self._downloader.sort_formats(
            {'formats': formats, '_format_sort_fields': field_preference})


class TestInfoExtractor(unittest.TestCase):
    def setUp(self):
        self.ie = DummyIE(FakeYDL())
        self.ie._allow_native_dash_ranges = True

    def test_default_gate_withholds_complete_connected_identity(self):
        import xml.etree.ElementTree as ET

        ie = DummyIE(FakeYDL())
        ie._allow_native_dash_ranges = False
        for reverse in (False, True):
            periods = []
            for index in range(2):
                addressing = ' mediaRange="0-0"' if bool(index) == reverse else ''
                edge = ('<SupplementalProperty schemeIdUri="urn:mpeg:dash:period-connectivity:2015" '
                        'value="p0"/>') if index else ''
                periods.append(
                    f'<Period id="p{index}" duration="PT1S">'
                    '<AssetIdentifier schemeIdUri="urn:example:id" value="episode"/>'
                    f'<AdaptationSet id="1" mimeType="video/mp4">{edge}'
                    '<Representation id="v"><SegmentList>'
                    f'<SegmentURL media="p{index}"{addressing}/>'
                    '</SegmentList></Representation></AdaptationSet></Period>')
            sibling = ('<Period id="s" duration="PT1S"><AdaptationSet mimeType="video/mp4">'
                       '<Representation id="s"><SegmentList><SegmentURL media="s"/>'
                       '</SegmentList></Representation></AdaptationSet></Period>')
            formats = ie._parse_mpd_formats(ET.fromstring(
                '<MPD>' + ''.join(periods) + sibling + '</MPD>'), mpd_url='http://example.org/a.mpd')
            self.assertEqual(len(formats), 1)
            self.assertEqual(formats[0]['fragments'][0]['path'], 's')

    def test_publication_date_compatibility(self):
        from yt_dlp.extractor.generic import GenericIE
        from yt_dlp.extractor.voicy import VoicyIE

        rss_url = 'https://example.com/feed.xml'
        generic = GenericIE(FakeYDL())
        for date, expected in (
            ('Fri, 01 Mar 2024 00:15:00 (local) +0530', 1709232300),
            ('Fri, 01 Mar 2024 00:15:00 +0530 (local)', 1709232300),
            ('Fri, 01 Mar 2024 00:15:00 (local) +0530 UTC', None),
            ('Fri Mar  1 03:30:00 +03 2024', 1709253000),
            ('Thu Feb 29 21:30:00 -03 2024', 1709253000),
            ('Fri Mar  1 03:30:00 +24 2024', None),
        ):
            with self.subTest(date=date):
                doc = xml.etree.ElementTree.fromstring(
                    '<rss><channel><title>Fixture</title><item><title>Episode</title>'
                    '<enclosure url="https://example.com/episode.mp3"/>'
                    f'<pubDate>{date}</pubDate></item></channel></rss>')
                result = generic._extract_rss(rss_url, 'fixture', doc)
                self.assertEqual(result['entries'][0]['timestamp'], expected)

        voicy = VoicyIE(FakeYDL())
        for date, expected in (
            ('Sun Nov  6 08:49:37 UTC 1994', '19941106'),
            ('Sun Nov  6 23:49:37 PST 1994', '19941106'),
            ('Sun Nov  6 08:49:37 UTC PST 1994', None),
            ('Fri Mar  1 03:30:00 +03 2024', '20240301'),
            ('Thu Feb 29 21:30:00 -03 2024', '20240229'),
            ('Fri Mar  1 03:30:00 +24 2024', None),
        ):
            with self.subTest(date=date):
                result = voicy._extract_from_playlist_data({
                    'PlaylistId': 1, 'PlaylistName': 'Fixture', 'Published': date, 'VoiceData': []})
                self.assertEqual(result['upload_date'], expected)

    def test_rss_publication_date_wire_folding(self):
        from yt_dlp.extractor.generic import GenericIE
        from yt_dlp.utils import unified_timestamp

        generic = GenericIE(FakeYDL())
        rss_url = 'https://example.com/feed.xml'
        prefix = b'Fri, 01 Mar 2024 00:15:00 (local)'
        for separator, parsed, expected in (
            (b' ', ' ', 1709232300),
            (b'\r\n ', '\n ', 1709232300),
            (b'\r\n\t', '\n\t', 1709232300),
            (b'\n ', '\n ', 1709232300),
            (b'\r ', '\n ', 1709232300),
            (b'&#13;&#10; ', '\r\n ', 1709232300),
            (b'&#10;\t', '\n\t', 1709232300),
            (b'\r\n', '\n', None),
            (b'\r\n\r\n ', '\n\n ', None),
            (b'&#13; ', '\r ', None),
            (b'&#13;&#13;&#10; ', '\r\r\n ', None),
            (b'\r\n&#160;', '\n\xa0', None),
        ):
            with self.subTest(separator=separator):
                doc = xml.etree.ElementTree.fromstring(
                    b'<rss><channel><item><enclosure url="https://example.com/episode.mp3"/>'
                    b'<pubDate>' + prefix + separator + b'+0530</pubDate></item></channel></rss>')
                self.assertEqual(doc.find('./channel/item/pubDate').text,
                                 prefix.decode() + parsed + '+0530')
                result = generic._extract_rss(rss_url, 'fixture', doc)
                self.assertEqual(result['entries'][0]['timestamp'], expected)

        for date, expected in (
            (b'Fri, 01 Mar 2024 00:15:00 (a\r\n b) +0530', 1709232300),
            (b'Fri, 01 Mar 2024 00:15:00 +0530\r\n (local)', 1709232300),
            (prefix + b'\r\n +0530 UTC', None),
            (prefix + b'\r\n +05\r\n 30', None),
            (b'Fri, 01 Mar 2024 00:15:00 (local\r\n +0530', None),
            (b'', None),
        ):
            with self.subTest(date=date):
                doc = xml.etree.ElementTree.fromstring(
                    b'<rss><channel><item><enclosure url="https://example.com/episode.mp3"/>'
                    b'<pubDate>' + date + b'</pubDate></item></channel></rss>')
                result = generic._extract_rss(rss_url, 'fixture', doc)
                self.assertEqual(result['entries'][0]['timestamp'], expected)

        doc = xml.etree.ElementTree.fromstring(
            b'<rss><channel><item><enclosure url="https://example.com/episode.mp3"/></item></channel></rss>')
        self.assertIsNone(generic._extract_rss(rss_url, 'fixture', doc)['entries'][0]['timestamp'])

        # Raw date helpers must still reject bare LF even with indentation.
        self.assertIsNone(unified_timestamp(prefix.decode() + '\n +0530'))
        self.assertEqual(unified_timestamp(prefix.decode() + '\r\n +0530'), 1709232300)

    def test_ie_key(self):
        self.assertEqual(get_info_extractor(YoutubeIE.ie_key()), YoutubeIE)

    def test_get_netrc_login_info(self):
        for params in [
            {'usenetrc': True, 'netrc_location': './test/testdata/netrc/netrc'},
            {'netrc_cmd': f'"{sys.executable}" ./test/testdata/netrc/print_netrc.py'},
        ]:
            ie = DummyIE(FakeYDL(params))
            self.assertEqual(ie._get_netrc_login_info(netrc_machine='normal_use'), ('user', 'pass'))
            self.assertEqual(ie._get_netrc_login_info(netrc_machine='empty_user'), ('', 'pass'))
            self.assertEqual(ie._get_netrc_login_info(netrc_machine='empty_pass'), ('user', ''))
            self.assertEqual(ie._get_netrc_login_info(netrc_machine='both_empty'), ('', ''))
            self.assertEqual(ie._get_netrc_login_info(netrc_machine='nonexistent'), (None, None))
            with self.assertRaises(ExtractorError):
                ie._get_netrc_login_info(netrc_machine=';echo rce')

    def test_html_search_regex(self):
        html = '<p id="foo">Watch this <a href="http://www.youtube.com/watch?v=BaW_jenozKc">video</a></p>'
        search = lambda re, *args: self.ie._html_search_regex(re, html, *args)
        self.assertEqual(search(r'<p id="foo">(.+?)</p>', 'foo'), 'Watch this video')

    def test_opengraph(self):
        ie = self.ie
        html = '''
            <meta name="og:title" content='Foo'/>
            <meta content="Some video's description " name="og:description"/>
            <meta property='og:image' content='http://domain.com/pic.jpg?key1=val1&amp;key2=val2'/>
            <meta content='application/x-shockwave-flash' property='og:video:type'>
            <meta content='Foo' property=og:foobar>
            <meta name="og:test1" content='foo > < bar'/>
            <meta name="og:test2" content="foo >//< bar"/>
            <meta property=og-test3 content='Ill-formatted opengraph'/>
            <meta property=og:test4 content=unquoted-value/>
            '''
        self.assertEqual(ie._og_search_title(html), 'Foo')
        self.assertEqual(ie._og_search_description(html), 'Some video\'s description ')
        self.assertEqual(ie._og_search_thumbnail(html), 'http://domain.com/pic.jpg?key1=val1&key2=val2')
        self.assertEqual(ie._og_search_video_url(html, default=None), None)
        self.assertEqual(ie._og_search_property('foobar', html), 'Foo')
        self.assertEqual(ie._og_search_property('test1', html), 'foo > < bar')
        self.assertEqual(ie._og_search_property('test2', html), 'foo >//< bar')
        self.assertEqual(ie._og_search_property('test3', html), 'Ill-formatted opengraph')
        self.assertEqual(ie._og_search_property(('test0', 'test1'), html), 'foo > < bar')
        self.assertRaises(RegexNotFoundError, ie._og_search_property, 'test0', html, None, fatal=True)
        self.assertRaises(RegexNotFoundError, ie._og_search_property, ('test0', 'test00'), html, None, fatal=True)
        self.assertEqual(ie._og_search_property('test4', html), 'unquoted-value')

    def test_html_search_meta(self):
        ie = self.ie
        html = '''
            <meta name="a" content="1" />
            <meta name='b' content='2'>
            <meta name="c" content='3'>
            <meta name=d content='4'>
            <meta property="e" content='5' >
            <meta content="6" name="f">
        '''

        self.assertEqual(ie._html_search_meta('a', html), '1')
        self.assertEqual(ie._html_search_meta('b', html), '2')
        self.assertEqual(ie._html_search_meta('c', html), '3')
        self.assertEqual(ie._html_search_meta('d', html), '4')
        self.assertEqual(ie._html_search_meta('e', html), '5')
        self.assertEqual(ie._html_search_meta('f', html), '6')
        self.assertEqual(ie._html_search_meta(('a', 'b', 'c'), html), '1')
        self.assertEqual(ie._html_search_meta(('c', 'b', 'a'), html), '3')
        self.assertEqual(ie._html_search_meta(('z', 'x', 'c'), html), '3')
        self.assertRaises(RegexNotFoundError, ie._html_search_meta, 'z', html, None, fatal=True)
        self.assertRaises(RegexNotFoundError, ie._html_search_meta, ('z', 'x'), html, None, fatal=True)

    def test_search_json_ld_realworld(self):
        _TESTS = [
            # https://github.com/ytdl-org/youtube-dl/issues/23306
            (
                r'''<script type="application/ld+json">
{
"@context": "http://schema.org/",
"@type": "VideoObject",
"name": "1 On 1 With Kleio",
"url": "https://www.eporner.com/hd-porn/xN49A1cT3eB/1-On-1-With-Kleio/",
"duration": "PT0H12M23S",
"thumbnailUrl": ["https://static-eu-cdn.eporner.com/thumbs/static4/7/78/780/780814/9_360.jpg", "https://imggen.eporner.com/780814/1920/1080/9.jpg"],
"contentUrl": "https://gvideo.eporner.com/xN49A1cT3eB/xN49A1cT3eB.mp4",
"embedUrl": "https://www.eporner.com/embed/xN49A1cT3eB/1-On-1-With-Kleio/",
"image": "https://static-eu-cdn.eporner.com/thumbs/static4/7/78/780/780814/9_360.jpg",
"width": "1920",
"height": "1080",
"encodingFormat": "mp4",
"bitrate": "6617kbps",
"isFamilyFriendly": "False",
"description": "Kleio Valentien",
"uploadDate": "2015-12-05T21:24:35+01:00",
"interactionStatistic": {
"@type": "InteractionCounter",
"interactionType": { "@type": "http://schema.org/WatchAction" },
"userInteractionCount": 1120958
}, "aggregateRating": {
"@type": "AggregateRating",
"ratingValue": "88",
"ratingCount": "630",
"bestRating": "100",
"worstRating": "0"
}, "actor": [{
"@type": "Person",
"name": "Kleio Valentien",
"url": "https://www.eporner.com/pornstar/kleio-valentien/"
}]}
                </script>''',
                {
                    'title': '1 On 1 With Kleio',
                    'description': 'Kleio Valentien',
                    'url': 'https://gvideo.eporner.com/xN49A1cT3eB/xN49A1cT3eB.mp4',
                    'timestamp': 1449347075,
                    'duration': 743.0,
                    'view_count': 1120958,
                    'width': 1920,
                    'height': 1080,
                },
                {},
            ),
            (
                r'''<script type="application/ld+json">
      {
      "@context": "https://schema.org",
      "@graph": [
      {
      "@type": "NewsArticle",
      "mainEntityOfPage": {
      "@type": "WebPage",
      "@id": "https://www.ant1news.gr/Society/article/620286/symmoria-anilikon-dikigoros-thymaton-ithelan-na-toys-apoteleiosoyn"
      },
      "headline": "Συμμορία ανηλίκων – δικηγόρος θυμάτων: ήθελαν να τους αποτελειώσουν",
      "name": "Συμμορία ανηλίκων – δικηγόρος θυμάτων: ήθελαν να τους αποτελειώσουν",
      "description": "Τα παιδιά δέχθηκαν την επίθεση επειδή αρνήθηκαν να γίνουν μέλη της συμμορίας, ανέφερε ο Γ. Ζαχαρόπουλος.",
      "image": {
      "@type": "ImageObject",
      "url": "https://ant1media.azureedge.net/imgHandler/1100/a635c968-be71-447c-bf9c-80d843ece21e.jpg",
      "width": 1100,
      "height": 756            },
      "datePublished": "2021-11-10T08:50:00+03:00",
      "dateModified": "2021-11-10T08:52:53+03:00",
      "author": {
      "@type": "Person",
      "@id": "https://www.ant1news.gr/",
      "name": "Ant1news",
      "image": "https://www.ant1news.gr/images/logo-e5d7e4b3e714c88e8d2eca96130142f6.png",
      "url": "https://www.ant1news.gr/"
      },
      "publisher": {
      "@type": "Organization",
      "@id": "https://www.ant1news.gr#publisher",
      "name": "Ant1news",
      "url": "https://www.ant1news.gr",
      "logo": {
      "@type": "ImageObject",
      "url": "https://www.ant1news.gr/images/logo-e5d7e4b3e714c88e8d2eca96130142f6.png",
      "width": 400,
      "height": 400                },
      "sameAs": [
      "https://www.facebook.com/Ant1news.gr",
      "https://twitter.com/antennanews",
      "https://www.youtube.com/channel/UC0smvAbfczoN75dP0Hw4Pzw",
      "https://www.instagram.com/ant1news/"
      ]
      },

      "keywords": "μαχαίρωμα,συμμορία ανηλίκων,ΕΙΔΗΣΕΙΣ,ΕΙΔΗΣΕΙΣ ΣΗΜΕΡΑ,ΝΕΑ,Κοινωνία - Ant1news",


      "articleSection": "Κοινωνία"
      }
      ]
      }
                </script>''',
                {
                    'timestamp': 1636523400,
                    'title': 'md5:91fe569e952e4d146485740ae927662b',
                },
                {'expected_type': 'NewsArticle'},
            ),
            (
                r'''<script type="application/ld+json">
                {"url":"/vrtnu/a-z/het-journaal/2021/het-journaal-het-journaal-19u-20211231/",
                "name":"Het journaal 19u",
                "description":"Het journaal 19u van vrijdag 31 december 2021.",
                "potentialAction":{"url":"https://vrtnu.page.link/pfVy6ihgCAJKgHqe8","@type":"ShareAction"},
                "mainEntityOfPage":{"@id":"1640092242445","@type":"WebPage"},
                "publication":[{
                    "startDate":"2021-12-31T19:00:00.000+01:00",
                    "endDate":"2022-01-30T23:55:00.000+01:00",
                    "publishedBy":{"name":"een","@type":"Organization"},
                    "publishedOn":{"url":"https://www.vrt.be/vrtnu/","name":"VRT NU","@type":"BroadcastService"},
                    "@id":"pbs-pub-3a7ec233-da95-4c1e-9b2b-cf5fdfebcbe8",
                    "@type":"BroadcastEvent"
                    }],
                "video":{
                    "name":"Het journaal - Aflevering 365 (Seizoen 2021)",
                    "description":"Het journaal 19u van vrijdag 31 december 2021. Bekijk aflevering 365 van seizoen 2021 met VRT NU via de site of app.",
                    "thumbnailUrl":"//images.vrt.be/width1280/2021/12/31/80d5ed00-6a64-11ec-b07d-02b7b76bf47f.jpg",
                    "expires":"2022-01-30T23:55:00.000+01:00",
                    "hasPart":[
                        {"name":"Explosie Turnhout","startOffset":70,"@type":"Clip"},
                        {"name":"Jaarwisseling","startOffset":440,"@type":"Clip"},
                        {"name":"Natuurbranden Colorado","startOffset":1179,"@type":"Clip"},
                        {"name":"Klimaatverandering","startOffset":1263,"@type":"Clip"},
                        {"name":"Zacht weer","startOffset":1367,"@type":"Clip"},
                        {"name":"Financiële balans","startOffset":1383,"@type":"Clip"},
                        {"name":"Club Brugge","startOffset":1484,"@type":"Clip"},
                        {"name":"Mentale gezondheid bij topsporters","startOffset":1575,"@type":"Clip"},
                        {"name":"Olympische Winterspelen","startOffset":1728,"@type":"Clip"},
                        {"name":"Sober oudjaar in Nederland","startOffset":1873,"@type":"Clip"}
                        ],
                    "duration":"PT34M39.23S",
                    "uploadDate":"2021-12-31T19:00:00.000+01:00",
                    "@id":"vid-9457d0c6-b8ac-4aba-b5e1-15aa3a3295b5",
                    "@type":"VideoObject"
                },
                "genre":["Nieuws en actua"],
                "episodeNumber":365,
                "partOfSeries":{"name":"Het journaal","@id":"222831405527","@type":"TVSeries"},
                "partOfSeason":{"name":"Seizoen 2021","@id":"961809365527","@type":"TVSeason"},
                "@context":"https://schema.org","@id":"961685295527","@type":"TVEpisode"}</script>
                ''',
                {
                    'chapters': [
                        {'title': 'Explosie Turnhout', 'start_time': 70, 'end_time': 440},
                        {'title': 'Jaarwisseling', 'start_time': 440, 'end_time': 1179},
                        {'title': 'Natuurbranden Colorado', 'start_time': 1179, 'end_time': 1263},
                        {'title': 'Klimaatverandering', 'start_time': 1263, 'end_time': 1367},
                        {'title': 'Zacht weer', 'start_time': 1367, 'end_time': 1383},
                        {'title': 'Financiële balans', 'start_time': 1383, 'end_time': 1484},
                        {'title': 'Club Brugge', 'start_time': 1484, 'end_time': 1575},
                        {'title': 'Mentale gezondheid bij topsporters', 'start_time': 1575, 'end_time': 1728},
                        {'title': 'Olympische Winterspelen', 'start_time': 1728, 'end_time': 1873},
                        {'title': 'Sober oudjaar in Nederland', 'start_time': 1873, 'end_time': 2079.23},
                    ],
                    'title': 'Het journaal - Aflevering 365 (Seizoen 2021)',
                }, {},
            ),
            (
                # test multiple thumbnails in a list
                r'''
<script type="application/ld+json">
{"@context":"https://schema.org",
"@type":"VideoObject",
"thumbnailUrl":["https://www.rainews.it/cropgd/640x360/dl/img/2021/12/30/1640886376927_GettyImages.jpg"]}
</script>''',
                {
                    'thumbnails': [{'url': 'https://www.rainews.it/cropgd/640x360/dl/img/2021/12/30/1640886376927_GettyImages.jpg'}],
                },
                {},
            ),
            (
                # test single thumbnail
                r'''
<script type="application/ld+json">
{"@context":"https://schema.org",
"@type":"VideoObject",
"thumbnailUrl":"https://www.rainews.it/cropgd/640x360/dl/img/2021/12/30/1640886376927_GettyImages.jpg"}
</script>''',
                {
                    'thumbnails': [{'url': 'https://www.rainews.it/cropgd/640x360/dl/img/2021/12/30/1640886376927_GettyImages.jpg'}],
                },
                {},
            ),
            (
                # test thumbnail_url key without URL scheme
                r'''
<script type="application/ld+json">
{
"@context": "https://schema.org",
"@type": "VideoObject",
"thumbnail_url": "//www.nobelprize.org/images/12693-landscape-medium-gallery.jpg"
}</script>''',
                {
                    'thumbnails': [{'url': 'https://www.nobelprize.org/images/12693-landscape-medium-gallery.jpg'}],
                },
                {},
            ),
        ]
        for html, expected_dict, search_json_ld_kwargs in _TESTS:
            expect_dict(
                self,
                self.ie._search_json_ld(html, None, **search_json_ld_kwargs),
                expected_dict,
            )

    def test_download_json(self):
        uri = encode_data_uri(b'{"foo": "blah"}', 'application/json')
        self.assertEqual(self.ie._download_json(uri, None), {'foo': 'blah'})
        uri = encode_data_uri(b'callback({"foo": "blah"})', 'application/javascript')
        self.assertEqual(self.ie._download_json(uri, None, transform_source=strip_jsonp), {'foo': 'blah'})
        uri = encode_data_uri(b'{"foo": invalid}', 'application/json')
        self.assertRaises(ExtractorError, self.ie._download_json, uri, None)
        self.assertEqual(self.ie._download_json(uri, None, fatal=False), None)

    def test_parse_html5_media_entries(self):
        # inline video tag
        expect_dict(
            self,
            self.ie._parse_html5_media_entries(
                'https://127.0.0.1/video.html',
                r'<html><video src="/vid.mp4" /></html>', None)[0],
            {
                'formats': [{
                    'url': 'https://127.0.0.1/vid.mp4',
                }],
            })

        # from https://www.r18.com/
        # with kpbs in label
        expect_dict(
            self,
            self.ie._parse_html5_media_entries(
                'https://www.r18.com/',
                r'''
                <video id="samplevideo_amateur" class="js-samplevideo video-js vjs-default-skin vjs-big-play-centered" controls preload="auto" width="400" height="225" poster="//pics.r18.com/digital/amateur/mgmr105/mgmr105jp.jpg">
                    <source id="video_source" src="https://awscc3001.r18.com/litevideo/freepv/m/mgm/mgmr105/mgmr105_sm_w.mp4" type="video/mp4"  res="240" label="300kbps">
                    <source id="video_source" src="https://awscc3001.r18.com/litevideo/freepv/m/mgm/mgmr105/mgmr105_dm_w.mp4" type="video/mp4"  res="480" label="1000kbps">
                    <source id="video_source" src="https://awscc3001.r18.com/litevideo/freepv/m/mgm/mgmr105/mgmr105_dmb_w.mp4" type="video/mp4"  res="740" label="1500kbps">
                    <p>Your browser does not support the video tag.</p>
                </video>
                ''', None)[0],
            {
                'formats': [{
                    'url': 'https://awscc3001.r18.com/litevideo/freepv/m/mgm/mgmr105/mgmr105_sm_w.mp4',
                    'ext': 'mp4',
                    'format_id': '300kbps',
                    'height': 240,
                    'tbr': 300,
                }, {
                    'url': 'https://awscc3001.r18.com/litevideo/freepv/m/mgm/mgmr105/mgmr105_dm_w.mp4',
                    'ext': 'mp4',
                    'format_id': '1000kbps',
                    'height': 480,
                    'tbr': 1000,
                }, {
                    'url': 'https://awscc3001.r18.com/litevideo/freepv/m/mgm/mgmr105/mgmr105_dmb_w.mp4',
                    'ext': 'mp4',
                    'format_id': '1500kbps',
                    'height': 740,
                    'tbr': 1500,
                }],
                'thumbnail': '//pics.r18.com/digital/amateur/mgmr105/mgmr105jp.jpg',
            })

        # from https://www.csfd.cz/
        # with width and height
        expect_dict(
            self,
            self.ie._parse_html5_media_entries(
                'https://www.csfd.cz/',
                r'''
                <video width="770" height="328" preload="none" controls  poster="https://img.csfd.cz/files/images/film/video/preview/163/344/163344118_748d20.png?h360" >
                    <source src="https://video.csfd.cz/files/videos/157/750/157750813/163327358_eac647.mp4" type="video/mp4" width="640" height="360">
                    <source src="https://video.csfd.cz/files/videos/157/750/157750813/163327360_3d2646.mp4" type="video/mp4" width="1280" height="720">
                    <source src="https://video.csfd.cz/files/videos/157/750/157750813/163327356_91f258.mp4" type="video/mp4" width="1920" height="1080">
                    <source src="https://video.csfd.cz/files/videos/157/750/157750813/163327359_962b4a.webm" type="video/webm" width="640" height="360">
                    <source src="https://video.csfd.cz/files/videos/157/750/157750813/163327361_6feee0.webm" type="video/webm" width="1280" height="720">
                    <source src="https://video.csfd.cz/files/videos/157/750/157750813/163327357_8ab472.webm" type="video/webm" width="1920" height="1080">
                    <track src="https://video.csfd.cz/files/subtitles/163/344/163344115_4c388b.srt" type="text/x-srt" kind="subtitles" srclang="cs" label="cs">
                </video>
                ''', None)[0],
            {
                'formats': [{
                    'url': 'https://video.csfd.cz/files/videos/157/750/157750813/163327358_eac647.mp4',
                    'ext': 'mp4',
                    'width': 640,
                    'height': 360,
                }, {
                    'url': 'https://video.csfd.cz/files/videos/157/750/157750813/163327360_3d2646.mp4',
                    'ext': 'mp4',
                    'width': 1280,
                    'height': 720,
                }, {
                    'url': 'https://video.csfd.cz/files/videos/157/750/157750813/163327356_91f258.mp4',
                    'ext': 'mp4',
                    'width': 1920,
                    'height': 1080,
                }, {
                    'url': 'https://video.csfd.cz/files/videos/157/750/157750813/163327359_962b4a.webm',
                    'ext': 'webm',
                    'width': 640,
                    'height': 360,
                }, {
                    'url': 'https://video.csfd.cz/files/videos/157/750/157750813/163327361_6feee0.webm',
                    'ext': 'webm',
                    'width': 1280,
                    'height': 720,
                }, {
                    'url': 'https://video.csfd.cz/files/videos/157/750/157750813/163327357_8ab472.webm',
                    'ext': 'webm',
                    'width': 1920,
                    'height': 1080,
                }],
                'subtitles': {
                    'cs': [{'url': 'https://video.csfd.cz/files/subtitles/163/344/163344115_4c388b.srt'}],
                },
                'thumbnail': 'https://img.csfd.cz/files/images/film/video/preview/163/344/163344118_748d20.png?h360',
            })

        # from https://tamasha.com/v/Kkdjw
        # with height in label
        expect_dict(
            self,
            self.ie._parse_html5_media_entries(
                'https://tamasha.com/v/Kkdjw',
                r'''
                <video crossorigin="anonymous">
                        <source src="https://s-v2.tamasha.com/statics/videos_file/19/8f/Kkdjw_198feff8577d0057536e905cce1fb61438dd64e0_n_240.mp4" type="video/mp4" label="AUTO" res="0"/>
                                <source src="https://s-v2.tamasha.com/statics/videos_file/19/8f/Kkdjw_198feff8577d0057536e905cce1fb61438dd64e0_n_240.mp4" type="video/mp4"
                                        label="240p" res="240"/>
                                <source src="https://s-v2.tamasha.com/statics/videos_file/20/00/Kkdjw_200041c66f657fc967db464d156eafbc1ed9fe6f_n_144.mp4" type="video/mp4"
                                        label="144p" res="144"/>
                </video>
                ''', None)[0],
            {
                'formats': [{
                    'url': 'https://s-v2.tamasha.com/statics/videos_file/19/8f/Kkdjw_198feff8577d0057536e905cce1fb61438dd64e0_n_240.mp4',
                }, {
                    'url': 'https://s-v2.tamasha.com/statics/videos_file/19/8f/Kkdjw_198feff8577d0057536e905cce1fb61438dd64e0_n_240.mp4',
                    'ext': 'mp4',
                    'format_id': '240p',
                    'height': 240,
                }, {
                    'url': 'https://s-v2.tamasha.com/statics/videos_file/20/00/Kkdjw_200041c66f657fc967db464d156eafbc1ed9fe6f_n_144.mp4',
                    'ext': 'mp4',
                    'format_id': '144p',
                    'height': 144,
                }],
            })

        # from https://www.directvnow.com
        # with data-src
        expect_dict(
            self,
            self.ie._parse_html5_media_entries(
                'https://www.directvnow.com',
                r'''
                <video id="vid1" class="header--video-masked active" muted playsinline>
                    <source data-src="https://cdn.directv.com/content/dam/dtv/prod/website_directvnow-international/videos/DTVN_hdr_HBO_v3.mp4" type="video/mp4" />
                </video>
                ''', None)[0],
            {
                'formats': [{
                    'ext': 'mp4',
                    'url': 'https://cdn.directv.com/content/dam/dtv/prod/website_directvnow-international/videos/DTVN_hdr_HBO_v3.mp4',
                }],
            })

        # from https://www.directvnow.com
        # with data-src
        expect_dict(
            self,
            self.ie._parse_html5_media_entries(
                'https://www.directvnow.com',
                r'''
                <video id="vid1" class="header--video-masked active" muted playsinline>
                    <source data-src="https://cdn.directv.com/content/dam/dtv/prod/website_directvnow-international/videos/DTVN_hdr_HBO_v3.mp4" type="video/mp4" />
                </video>
                ''', None)[0],
            {
                'formats': [{
                    'url': 'https://cdn.directv.com/content/dam/dtv/prod/website_directvnow-international/videos/DTVN_hdr_HBO_v3.mp4',
                    'ext': 'mp4',
                }],
            })

        # from https://www.klarna.com/uk/
        # with data-video-src
        expect_dict(
            self,
            self.ie._parse_html5_media_entries(
                'https://www.directvnow.com',
                r'''
                <video loop autoplay muted class="responsive-video block-kl__video video-on-medium">
                    <source src="" data-video-desktop data-video-src="https://www.klarna.com/uk/wp-content/uploads/sites/11/2019/01/KL062_Smooth3_0_DogWalking_5s_920x080_.mp4" type="video/mp4" />
                </video>
                ''', None)[0],
            {
                'formats': [{
                    'url': 'https://www.klarna.com/uk/wp-content/uploads/sites/11/2019/01/KL062_Smooth3_0_DogWalking_5s_920x080_.mp4',
                    'ext': 'mp4',
                }],
            })

        # from https://0000.studio/
        # with type attribute but without extension in URL
        expect_dict(
            self,
            self.ie._parse_html5_media_entries(
                'https://0000.studio',
                r'''
                <video src="https://d1ggyt9m8pwf3g.cloudfront.net/protected/ap-northeast-1:1864af40-28d5-492b-b739-b32314b1a527/archive/clip/838db6a7-8973-4cd6-840d-8517e4093c92"
                    controls="controls" type="video/mp4" preload="metadata" autoplay="autoplay" playsinline class="object-contain">
                </video>
                ''', None)[0],
            {
                'formats': [{
                    'url': 'https://d1ggyt9m8pwf3g.cloudfront.net/protected/ap-northeast-1:1864af40-28d5-492b-b739-b32314b1a527/archive/clip/838db6a7-8973-4cd6-840d-8517e4093c92',
                    'ext': 'mp4',
                }],
            })

    def test_extract_jwplayer_data_realworld(self):
        # from http://www.suffolk.edu/sjc/
        expect_dict(
            self,
            self.ie._extract_jwplayer_data(r'''
                <script type='text/javascript'>
                    jwplayer('my-video').setup({
                        file: 'rtmp://192.138.214.154/live/sjclive',
                        fallback: 'true',
                        width: '95%',
                      aspectratio: '16:9',
                      primary: 'flash',
                      mediaid:'XEgvuql4'
                    });
                </script>
                ''', None, require_title=False),
            {
                'id': 'XEgvuql4',
                'formats': [{
                    'url': 'rtmp://192.138.214.154/live/sjclive',
                    'ext': 'flv',
                }],
            })

        # from https://www.pornoxo.com/videos/7564/striptease-from-sexy-secretary/
        expect_dict(
            self,
            self.ie._extract_jwplayer_data(r'''
<script type="text/javascript">
    jwplayer("mediaplayer").setup({
        'videoid': "7564",
        'width': "100%",
        'aspectratio': "16:9",
        'stretching': "exactfit",
        'autostart': 'false',
        'flashplayer': "https://t04.vipstreamservice.com/jwplayer/v5.10/player.swf",
        'file': "https://cdn.pornoxo.com/key=MF+oEbaxqTKb50P-w9G3nA,end=1489689259,ip=104.199.146.27/ip=104.199.146.27/speed=6573765/buffer=3.0/2009-12/4b2157147afe5efa93ce1978e0265289c193874e02597.flv",
        'image': "https://t03.vipstreamservice.com/thumbs/pxo-full/2009-12/14/a4b2157147afe5efa93ce1978e0265289c193874e02597.flv-full-13.jpg",
        'filefallback': "https://cdn.pornoxo.com/key=9ZPsTR5EvPLQrBaak2MUGA,end=1489689259,ip=104.199.146.27/ip=104.199.146.27/speed=6573765/buffer=3.0/2009-12/m_4b2157147afe5efa93ce1978e0265289c193874e02597.mp4",
        'logo.hide': true,
        'skin': "https://t04.vipstreamservice.com/jwplayer/skin/modieus-blk.zip",
        'plugins': "https://t04.vipstreamservice.com/jwplayer/dock/dockableskinnableplugin.swf",
        'dockableskinnableplugin.piclink': "/index.php?key=ajax-videothumbsn&vid=7564&data=2009-12--14--4b2157147afe5efa93ce1978e0265289c193874e02597.flv--17370",
        'controlbar': 'bottom',
        'modes': [
            {type: 'flash', src: 'https://t04.vipstreamservice.com/jwplayer/v5.10/player.swf'}
        ],
        'provider': 'http'
    });
    //noinspection JSAnnotator
    invideo.setup({
        adsUrl: "/banner-iframe/?zoneId=32",
        adsUrl2: "",
        autostart: false
    });
</script>
            ''', 'dummy', require_title=False),
            {
                'thumbnail': 'https://t03.vipstreamservice.com/thumbs/pxo-full/2009-12/14/a4b2157147afe5efa93ce1978e0265289c193874e02597.flv-full-13.jpg',
                'formats': [{
                    'url': 'https://cdn.pornoxo.com/key=MF+oEbaxqTKb50P-w9G3nA,end=1489689259,ip=104.199.146.27/ip=104.199.146.27/speed=6573765/buffer=3.0/2009-12/4b2157147afe5efa93ce1978e0265289c193874e02597.flv',
                    'ext': 'flv',
                }],
            })

        # from http://www.indiedb.com/games/king-machine/videos
        expect_dict(
            self,
            self.ie._extract_jwplayer_data(r'''
<script>
jwplayer("mediaplayer").setup({"abouttext":"Visit Indie DB","aboutlink":"http:\/\/www.indiedb.com\/","displaytitle":false,"autostart":false,"repeat":false,"title":"king machine trailer 1","sharing":{"link":"http:\/\/www.indiedb.com\/games\/king-machine\/videos\/king-machine-trailer-1","code":"<iframe width=\"560\" height=\"315\" src=\"http:\/\/www.indiedb.com\/media\/iframe\/1522983\" frameborder=\"0\" allowfullscreen><\/iframe><br><a href=\"http:\/\/www.indiedb.com\/games\/king-machine\/videos\/king-machine-trailer-1\">king machine trailer 1 - Indie DB<\/a>"},"related":{"file":"http:\/\/rss.indiedb.com\/media\/recommended\/1522983\/feed\/rss.xml","dimensions":"160x120","onclick":"link"},"sources":[{"file":"http:\/\/cdn.dbolical.com\/cache\/videos\/games\/1\/50\/49678\/encode_mp4\/king-machine-trailer.mp4","label":"360p SD","default":"true"},{"file":"http:\/\/cdn.dbolical.com\/cache\/videos\/games\/1\/50\/49678\/encode720p_mp4\/king-machine-trailer.mp4","label":"720p HD"}],"image":"http:\/\/media.indiedb.com\/cache\/images\/games\/1\/50\/49678\/thumb_620x2000\/king-machine-trailer.mp4.jpg","advertising":{"client":"vast","tag":"http:\/\/ads.intergi.com\/adrawdata\/3.0\/5205\/4251742\/0\/1013\/ADTECH;cors=yes;width=560;height=315;referring_url=http:\/\/www.indiedb.com\/games\/king-machine\/videos\/king-machine-trailer-1;content_url=http:\/\/www.indiedb.com\/games\/king-machine\/videos\/king-machine-trailer-1;media_id=1522983;title=king+machine+trailer+1;device=__DEVICE__;model=__MODEL__;os=Windows+OS;osversion=__OSVERSION__;ua=__UA__;ip=109.171.17.81;uniqueid=1522983;tags=__TAGS__;number=58cac25928151;time=1489683033"},"width":620,"height":349}).once("play", function(event) {
            videoAnalytics("play");
}).once("complete", function(event) {
    videoAnalytics("completed");
});
</script>
                ''', 'dummy'),
            {
                'title': 'king machine trailer 1',
                'thumbnail': 'http://media.indiedb.com/cache/images/games/1/50/49678/thumb_620x2000/king-machine-trailer.mp4.jpg',
                'formats': [{
                    'url': 'http://cdn.dbolical.com/cache/videos/games/1/50/49678/encode_mp4/king-machine-trailer.mp4',
                    'height': 360,
                    'ext': 'mp4',
                }, {
                    'url': 'http://cdn.dbolical.com/cache/videos/games/1/50/49678/encode720p_mp4/king-machine-trailer.mp4',
                    'height': 720,
                    'ext': 'mp4',
                }],
            })

    def test_remove_duplicate_formats_ordered_fragments(self):
        base = 'https://example.com/'
        a, b = {'url': base + 'a'}, {'url': base + 'b'}

        def fmt(fragments, **kwargs):
            return {'url': base + 'manifest', 'protocol': 'http_dash_segments', 'fragments': fragments, **kwargs}

        expected = [
            fmt([a, b]),
            fmt([b, a]),
            fmt([a, a, b]),
            fmt([{**a, 'byte_range': {'start': 0, 'end': 10}}, b]),
            fmt([{**a, 'byte_range': {'start': 10, 'end': 20}}, b]),
            fmt([a, b], http_headers={'Referer': base}),
            fmt([a, b], protocol='m3u8_native'),
            fmt([{**a, 'duration': 1}, b]),
        ]
        relative = fmt([{'path': 'a'}, {'path': 'b'}], fragment_base_url=base)
        formats = [*expected, relative, *expected]
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(formats, expected)

        malformed = fmt([{**a, 'byte_range': {'start': 0}}])
        lazy = fmt(lambda ctx: iter([a]))
        ordinary = {'url': base + 'file'}
        formats = [malformed, malformed, lazy, lazy, ordinary, ordinary]
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(formats, [malformed, malformed, lazy, lazy, ordinary])

    def test_remove_duplicate_formats_request_identity(self):
        url = 'https://example.com/data'
        base = {'url': url, 'fragments': [{'url': url}]}
        for field, left, right in (
            ('request_data', b'A', b'B'),
            ('hls_media_playlist_data', 'a', 'b'),
            ('has_drm', True, False),
            ('manifest_stream_number', 0, 1),
            ('unknown_option', {'x': [1]}, {'x': [2]}),
        ):
            with self.subTest(field=field):
                a, b = {**base, field: left}, {**base, field: right}
                formats = [a, b, a.copy(), b.copy()]
                self.ie._remove_duplicate_formats(formats)
                self.assertEqual(formats, [a, b])

        formats = [base, {**base, 'url': url + '.m3u8'}]
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(len(formats), 2)

    def test_remove_duplicate_formats_uncertain_identity(self):
        url = 'https://example.com/data'

        def broken():
            self.fail('lazy fragment source was evaluated')
            yield None

        for fragments in (LazyList(broken()), {}, '', 0, [{'url': 'not a URL'}],
                          [{'path': 'x'}], [{'path': url}]):
            with self.subTest(kind=type(fragments)):
                f = {'url': url, 'fragments': fragments, 'fragment_base_url': 'https://['}
                formats = [f, f.copy()]
                self.ie._remove_duplicate_formats(formats)
                self.assertEqual(len(formats), 2)

        cyclic = {}
        cyclic['self'] = cyclic
        f = {'url': url, 'fragments': [{'url': url}], 'option': cyclic}
        formats = [f, f.copy()]
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(len(formats), 2)

        formats = [{'url': url, 'fragments': [{'url': url, 'byte_range': r}]}
                   for r in ({}, None)]
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(len(formats), 1)

    def test_remove_duplicate_formats_distinct_metadata(self):
        url = 'https://example.com/data'
        formats = [{'url': url, 'fragments': [{'url': url, 'duration': i}]}
                   for i in range(1024)]
        expected = formats.copy()
        formats.extend(f.copy() for f in expected)
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(formats, expected)

    def test_remove_duplicate_formats_header_order_and_lazy_locator(self):
        from yt_dlp.utils.networking import HTTPHeaderDict

        url = 'https://example.com/data'
        base = {'url': url, 'protocol': 'http_dash_segments', 'fragments': [{'url': url}]}
        pairs = [('X-Edition', 'A'), ('x-edition', 'B')]
        a, b = ({**base, 'http_headers': dict(p)} for p in (pairs, pairs[::-1]))
        self.assertNotEqual(HTTPHeaderDict(a['http_headers'])['X-Edition'],
                            HTTPHeaderDict(b['http_headers'])['X-Edition'])
        formats = [a, b, a.copy(), b.copy()]
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(formats, [a, b])

        formats = [{**base, 'http_headers': HTTPHeaderDict({'X': 'A'})} for _ in range(2)]
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(len(formats), 1)

        def broken():
            self.fail('lazy locator was evaluated')
            yield None

        for locator in (LazyList(broken()), 'https://host\x00/path'):
            f = {**base, 'fragments': [{'url': locator}]}
            formats = [f, f.copy()]
            self.ie._remove_duplicate_formats(formats)
            self.assertEqual(len(formats), 2)

    def test_remove_duplicate_formats_shared_graph(self):
        url = 'https://example.com/data'
        base = {'url': url, 'fragments': [{'url': url}]}
        value = 0
        other = 0
        for _ in range(64):
            value = [value, value]
            other = [other, other]
        formats = [{**base, 'option': value}, {**base, 'option': other}]
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(len(formats), 1)

        formats = [{**base, 'option': i * sys.hash_info.modulus} for i in range(1024)]
        expected = formats.copy()
        formats.extend(f.copy() for f in expected)
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(formats, expected)

    def test_remove_duplicate_formats_native_relative_locators(self):
        url = 'https://example.com/'
        for protocol in ('http_dash_segments_generator', 'mhtml', 'ism'):
            with self.subTest(protocol=protocol):
                base = {'url': url + 'manifest', 'protocol': protocol}
                a = {**base, 'fragment_base_url': url, 'fragments': [{'path': 'image'}]}
                b = {**base, 'fragments': [{'url': url + 'image'}]}
                formats = [a, b]
                self.ie._remove_duplicate_formats(formats)
                self.assertEqual(len(formats), 2 if protocol == 'ism' else 1)

        formats = [{'url': url, 'fragments': [], 'request_data': b'A'},
                   {'url': url, 'fragments': [], 'request_data': b'B'}]
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(len(formats), 2)

    def test_remove_duplicate_formats_implicit_protocol_and_bad_paths(self):
        base = 'https://example.com/'
        for primary in ('ism://example.com/manifest', base + 'manifest'):
            relative = {'url': primary, 'fragment_base_url': base, 'fragments': [{'path': 'pic'}]}
            absolute = {'url': primary, 'fragments': [{'url': base + 'pic'}]}
            formats = [relative, absolute]
            self.ie._remove_duplicate_formats(formats)
            self.assertEqual(len(formats), 2)
            self.assertIs(formats[1], absolute)

        for path in ('pi\tc', 'p\nic', '\x00pic', 'x\x00y', '\rpic'):
            relative = {'url': base, 'protocol': 'http_dash_segments',
                        'fragment_base_url': base, 'fragments': [{'path': path}]}
            absolute = {'url': base, 'protocol': 'http_dash_segments',
                        'fragments': [{'url': base + 'pic'}]}
            formats = [relative, absolute, relative.copy()]
            self.ie._remove_duplicate_formats(formats)
            self.assertEqual(len(formats), 3)

    def test_remove_duplicate_formats_unsupported_keys(self):
        class Key(str):
            __hash__ = str.__hash__

            def __eq__(self, other):
                raise AssertionError('unsupported key compared')

            def __ne__(self, other):
                raise AssertionError('unsupported key compared')

        url = 'https://example.com/data'
        for level in ('format', 'fragment', 'range'):
            fragment = {'url': url}
            f = {'url': url, 'fragments': [fragment]}
            if level == 'format':
                target = f
            elif level == 'fragment':
                target = fragment
            else:
                target = fragment['byte_range'] = {'start': 0, 'end': 1}
            target[Key('optional')] = 1
            formats = [f, f.copy()]
            self.ie._remove_duplicate_formats(formats)
            self.assertEqual(len(formats), 2)

    def test_remove_duplicate_formats_failed_prefix_and_shared_metadata(self):
        url = 'https://example.com/data'
        shared = {'payload': 'x' * 4096, 'nested': [1, 2, 3]}
        good = {'url': url, 'fragments': [{'url': url}], 'option': shared}
        bad = {'url': url, 'fragments': [{'url': url + str(i)} for i in range(256)]
               + [{'url': 'bad'}], 'option': {'other': shared}}
        different = {**good, 'option': {'payload': 'y' * 4096}}
        formats = [bad, good, bad.copy(), different, good.copy(), different.copy()]
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(formats, [bad, good, bad.copy(), different])

    @unittest.skipUnless(sys.implementation.name == 'cpython', 'CPython allocation tracing required')
    def test_remove_duplicate_formats_releases_intern_tables(self):
        import gc
        import tracemalloc

        if tracemalloc.is_tracing():
            self.skipTest('Independent allocation trace required')
        source = {'url': 'https://example.com/manifest',
                  'fragments': [{'url': f'https://example.com/{i}'} for i in range(3000)]}
        gc_enabled = gc.isenabled()
        gc.disable()
        tracemalloc.start()
        try:
            before, _ = tracemalloc.get_traced_memory()
            for _ in range(4):
                formats = [source, {**source, 'format_id': 'other'}]
                self.ie._remove_duplicate_formats(formats)
                self.assertEqual(len(formats), 2)
            after, _ = tracemalloc.get_traced_memory()
            # Allow interpreter/cache noise, but not multiple live intern tables.
            self.assertLess(after - before, 512 * 1024)
        finally:
            tracemalloc.stop()
            if gc_enabled:
                gc.enable()

    def test_remove_duplicate_formats_preselected_inputs(self):
        url = 'https://example.com/manifest'
        pairs = [('X-Audio', 'A'), ('x-audio', 'B')]
        formats = [
            {'url': url, 'protocol': 'http_dash_segments', 'fragments': [{'url': url}],
             'requested_formats': [{'url': url, 'http_headers': dict(headers)}]}
            for headers in (pairs, pairs[::-1])]
        expected = formats.copy()
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(formats, expected)

    def test_remove_duplicate_formats_preselected_child_only(self):
        url = 'https://example.com/manifest'
        child = {'url': url, 'protocol': 'http_dash_segments', 'fragments': [{'url': url}]}
        for outer in ({}, {'fragments': None}, {'fragments': []},
                      {'fragments': [{'url': url}]}):
            with self.subTest(outer=outer):
                formats = [{'url': url, **outer, 'requested_formats': [
                    {**child, 'http_headers': {'X-Audio': value}}]} for value in ('A', 'B')]
                expected = formats.copy()
                self.ie._remove_duplicate_formats(formats)
                self.assertEqual(formats, expected)

        # The actual merged selector shape need not contain a top-level URL.
        from yt_dlp import YoutubeDL

        video = {**child, 'id': 'x', 'format_id': 'v', 'ext': 'mp4', 'vcodec': 'avc1', 'acodec': 'none'}
        audio = {'id': 'x', 'format_id': 'a', 'url': url + '/audio', 'protocol': 'https',
                 'ext': 'm4a', 'vcodec': 'none', 'acodec': 'mp4a'}
        with YoutubeDL({'quiet': True, 'cachedir': False}, auto_init=False) as ydl:
            merged, = ydl.build_format_selector('bv+ba')({
                'formats': [audio, video], 'has_merged_format': False, 'incomplete_formats': False})
        self.assertNotIn('url', merged)
        formats = [merged, merged.copy()]
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(len(formats), 2)

    def test_remove_duplicate_formats_inconsistent_native_headers(self):
        from yt_dlp.utils.networking import HTTPHeaderDict

        url = 'https://example.com/data'
        base = {'url': url, 'fragments': [{'url': url}]}
        headers = HTTPHeaderDict({'X-Control': 'B'})
        headers._HTTPHeaderDict__sensitive_map['X-Control'] = 'X-Audio'
        a, b = ({**base, 'http_headers': h} for h in (headers, {'X-Audio': 'B'}))
        formats = [a, b]
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(len(formats), 2)

        headers = HTTPHeaderDict({'X-Control': 'B'})

        def unexpected():
            self.fail('instance checker invoked')

        headers._identity_items = unexpected
        a = {**base, 'http_headers': headers}
        formats = [a, a.copy()]
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(len(formats), 1)

    def test_remove_duplicate_formats_shadowed_native_headers(self):
        from yt_dlp.utils.networking import HTTPHeaderDict

        url = 'https://example.com/data'
        base = {'url': url, 'fragments': [{'url': url}]}

        def unexpected():
            self.fail('public header callback invoked during deduplication')

        for method in ('sensitive', 'items', 'keys', 'get', 'copy'):
            with self.subTest(method=method):
                headers = HTTPHeaderDict({'X-Edition': 'A'})
                setattr(headers, method, unexpected)
                a = {**base, 'http_headers': headers}
                b = {**base, 'http_headers': HTTPHeaderDict({'X-Edition': 'A'})}
                formats = [a, b, a.copy()]
                self.ie._remove_duplicate_formats(formats)
                self.assertEqual(len(formats), 3)
                self.assertIs(formats[0], a)
                self.assertIs(formats[1], b)

        incomplete = HTTPHeaderDict({'X-Edition': 'A'})
        del incomplete._HTTPHeaderDict__sensitive_map
        a = {**base, 'http_headers': incomplete}
        formats = [a, a.copy(), b]
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(len(formats), 3)

    def test_remove_duplicate_formats_header_spelling_hooks(self):
        from yt_dlp.utils.networking import HTTPHeaderDict

        class Key(str):
            armed = False

            def __hash__(self):
                if self.armed:
                    raise AssertionError('unsupported header spelling hashed')
                return super().__hash__()

        key = Key('X-Test')
        headers = HTTPHeaderDict()
        headers[key] = 'value'
        url = 'https://example.com/data'
        f = {'url': url, 'fragments': [{'url': url}], 'http_headers': headers}
        key.armed = True

        # Public insertion normalizes string subclasses to plain strings.
        spelling, = headers.sensitive()
        self.assertIs(type(spelling), str)
        self.assertEqual(spelling, 'X-Test')
        formats = [f, f.copy()]
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(len(formats), 1)
        self.assertIs(formats[0], f)

        # Reconstruct unsupported internal spelling metadata directly.
        # Deduplication must retain both formats without invoking its hooks.
        headers._HTTPHeaderDict__sensitive_map['X-Test'] = key
        formats = [f, f.copy()]
        expected = formats.copy()
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(len(formats), 2)
        for actual, original in zip(formats, expected, strict=True):
            self.assertIs(actual, original)

    def test_remove_duplicate_formats_unsupported_type_hooks(self):
        class Meta(type):
            def __eq__(cls, other):
                raise AssertionError('unsupported type compared')

            def __ne__(cls, other):
                raise AssertionError('unsupported type compared')

        class Value(metaclass=Meta):
            pass

        url = 'https://example.com/data'
        for f in ({'url': url, 'fragments': [{'url': url}], 'option': Value()},
                  {'url': url, 'fragments': Value()},
                  {'url': url, 'fragments': [{'url': url}], 'http_headers': {'X': Value()}}):
            formats = [f, f.copy()]
            self.ie._remove_duplicate_formats(formats)
            self.assertEqual(len(formats), 2)

        class Unstable(list):
            def __iter__(self):
                raise AssertionError('unsupported outer iterator invoked')

        formats = Unstable([{'url': url}, {'url': url}])
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(len(formats), 2)

    def test_remove_duplicate_formats_shared_sequence_context(self):
        url = 'https://example.com/'
        shared = [{'path': 'seg'}]
        base = {'url': url + 'manifest', 'protocol': 'http_dash_segments', 'fragments': shared}
        a = {**base, 'fragment_base_url': url + 'a/'}
        b = {**base, 'fragment_base_url': url + 'b/'}
        equivalent = {**base, 'fragments': [{'url': url + 'a/seg'}]}
        bad = {**base, 'fragment_base_url': 'invalid'}
        formats = [bad, a, b, equivalent, a.copy(), bad.copy(), b.copy()]
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(formats, [bad, a, b, bad.copy()])

    def test_remove_duplicate_formats_shared_sequence_work(self):
        from unittest.mock import patch

        from yt_dlp.utils.networking import resolve_url_reference

        url = 'https://example.com/'
        for malformed in (False, True):
            fragments = [{'path': f'{n}.m4s'} for n in range(64)]
            if malformed:
                fragments.append({'path': chr(0) + 'bad'})
            formats = [{'url': url + 'manifest', 'protocol': 'http_dash_segments',
                        'fragment_base_url': url, 'fragments': fragments, 'format_id': str(n)}
                       for n in range(16)]
            with patch('yt_dlp.extractor.common.resolve_url_reference', wraps=resolve_url_reference) as join:
                self.ie._remove_duplicate_formats(formats)
            self.assertEqual(len(formats), 16)
            self.assertEqual(join.call_count, 64)

    def test_remove_duplicate_formats_duplicate_first_sequence_work(self):
        from unittest.mock import patch

        from yt_dlp.utils.networking import resolve_url_reference

        url = 'https://example.com/'
        shared = [{'path': f'{n}.m4s'} for n in range(128)]
        seed = {'url': url + 'manifest', 'protocol': 'http_dash_segments',
                'fragment_base_url': url, 'fragments': [f.copy() for f in shared]}
        formats = [seed, *({**seed, 'fragments': shared} for _ in range(64))]
        with patch('yt_dlp.extractor.common.resolve_url_reference', wraps=resolve_url_reference) as join:
            self.ie._remove_duplicate_formats(formats)
        self.assertEqual(len(formats), 1)
        self.assertIs(formats[0], seed)
        self.assertEqual(join.call_count, 256)

    def test_remove_duplicate_formats_negative_cache_bound(self):
        url = 'https://example.com/'
        # Distinct malformed sequences may evict negative entries, but cannot
        # suppress a valid alternative or change its first-seen ordering.
        bad = [{'url': url, 'fragments': [{'url': 'invalid'}]} for _ in range(300)]
        good = {'url': url, 'fragments': [{'url': url}]}
        formats = [bad[0], good, *bad[1:], bad[0].copy(), good.copy()]
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(formats, [bad[0], good, *bad[1:], bad[0].copy()])

    def test_remove_duplicate_formats_unchanged_and_filtered_order(self):
        url = 'https://example.com/'
        first = {'url': url + 'first'}
        second = {'url': url + 'second'}
        preselected = {'requested_formats': [first]}
        fragmented = {'url': url + 'manifest', 'fragments': [{'url': url + 'segment'}]}
        expected = [first, preselected, fragmented, second]
        formats = expected.copy()
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(len(formats), len(expected))
        for actual, original in zip(formats, expected, strict=True):
            self.assertIs(actual, original)

        formats.extend((first.copy(), fragmented.copy(), second.copy()))
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(len(formats), len(expected))
        for actual, original in zip(formats, expected, strict=True):
            self.assertIs(actual, original)

    def test_remove_duplicate_formats_distinct_discriminators(self):
        from unittest.mock import patch

        from yt_dlp.utils.networking import resolve_url_reference

        url = 'https://example.com/'
        base = {'url': url + 'manifest', 'protocol': 'http_dash_segments',
                'fragment_base_url': url, 'fragments': [{'path': 'seg'}]}
        a = {**base, 'format_id': 'same', 'ext': 'mp4'}
        b = {**base, 'format_id': 'same', 'ext': 'm4a'}
        c = {**base, 'format_id': 'other', 'ext': 'mp4'}
        with patch('yt_dlp.extractor.common.resolve_url_reference', wraps=resolve_url_reference) as join:
            formats = [a, b, c]
            self.ie._remove_duplicate_formats(formats)
            self.assertEqual(join.call_count, 0)
            self.assertEqual(formats, [a, b, c])

        # Repeated discriminators still need full identity; interleaving direct,
        # preselected and uncertain descriptors must preserve survivor order.
        distinct = {**a, 'fragments': [{'path': 'different'}]}
        direct = {'url': url}
        preselected = {'requested_formats': [a]}
        unknown = {**base, 'format_id': 1, 'ext': 'mp4'}
        formats = [a, direct, b, preselected, distinct, a.copy(), unknown,
                   direct.copy(), c, unknown.copy(), distinct.copy()]
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(formats, [a, direct, b, preselected, distinct, unknown, c])

    def test_remove_duplicate_formats_alternating_duplicate_sequences(self):
        from unittest.mock import patch

        from yt_dlp.utils.networking import resolve_url_reference

        url = 'https://example.com/'
        first = [{'path': f'{n}.m4s'} for n in range(128)]
        second = [fragment.copy() for fragment in first]
        seed = {'url': url + 'manifest', 'protocol': 'http_dash_segments',
                'fragment_base_url': url, 'fragments': [f.copy() for f in first]}
        formats = [seed, *({**seed, 'fragments': (first, second)[i % 2]} for i in range(64))]
        with patch('yt_dlp.extractor.common.resolve_url_reference', wraps=resolve_url_reference) as join:
            self.ie._remove_duplicate_formats(formats)
        self.assertEqual(len(formats), 1)
        self.assertIs(formats[0], seed)
        self.assertEqual(join.call_count, 384)

    @unittest.skipUnless(sys.implementation.name == 'cpython', 'CPython allocation tracing required')
    def test_remove_duplicate_formats_small_calls_release_helpers(self):
        import gc
        import tracemalloc

        if tracemalloc.is_tracing():
            self.skipTest('Independent allocation trace required')
        url = 'https://example.com/data'
        ordinary = {'url': url}
        fragmented = {'url': url, 'fragments': [{'url': url}]}
        gc_enabled = gc.isenabled()
        gc.disable()
        tracemalloc.start()
        try:
            before, _ = tracemalloc.get_traced_memory()
            for _ in range(4000):
                formats = [ordinary, ordinary.copy()]
                self.ie._remove_duplicate_formats(formats)
                self.assertEqual(len(formats), 1)
            after, _ = tracemalloc.get_traced_memory()
            self.assertLess(after - before, 256 * 1024)

            for _ in range(1000):
                formats = [fragmented, fragmented.copy()]
                self.ie._remove_duplicate_formats(formats)
                self.assertEqual(len(formats), 1)
            after, _ = tracemalloc.get_traced_memory()
            self.assertLess(after - before, 512 * 1024)
        finally:
            tracemalloc.stop()
            if gc_enabled:
                gc.enable()

    def test_remove_duplicate_formats_dash_resource_resolution(self):
        from yt_dlp.utils.networking import resolve_url_reference

        base = 'https://example.com/d//index?sig=1'
        for protocol in ('http_dash_segments', 'http_dash_segments_generator'):
            for path, different in (('clip', 'https://example.com/d/clip'),
                                    ('?', 'https://example.com/d//index?sig=1')):
                with self.subTest(protocol=protocol, path=path):
                    target = resolve_url_reference(base, path)
                    self.assertNotEqual(target, different)
                    fmt = {'url': base, 'protocol': protocol}
                    relative = {**fmt, 'fragment_base_url': base, 'fragments': [{'path': path}]}
                    absolute = {**fmt, 'fragments': [{'url': target}]}
                    distinct = {**fmt, 'fragments': [{'url': different}]}
                    formats = [relative, distinct, absolute, relative.copy()]
                    self.ie._remove_duplicate_formats(formats)
                    self.assertEqual(formats, [relative, distinct])
                    self.assertIs(formats[0], relative)
                    self.assertIs(formats[1], distinct)

        # The shared list resolves differently under DASH and MHTML.
        shared = [{'path': 'clip'}]
        dash = {'url': base, 'protocol': 'http_dash_segments',
                'fragment_base_url': base, 'fragments': shared}
        mhtml = {**dash, 'protocol': 'mhtml'}
        dash_abs = {**dash, 'fragments': [{'url': 'https://example.com/d//clip'}]}
        mhtml_abs = {**mhtml, 'fragments': [{'url': 'https://example.com/d/clip'}]}
        formats = [dash, mhtml, dash_abs, mhtml_abs]
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(formats, [dash, mhtml])

        # Invalid explicit ranges must not become equivalent to no range.
        plain = {'url': base, 'protocol': 'http_dash_segments', 'fragments': [{'url': base}]}
        for bounds in ({}, {'start': 0, 'end': (1 << 63) + 1}):
            invalid = {**plain, 'fragments': [{'url': base, 'byte_range': bounds}]}
            formats = [plain, invalid, invalid.copy()]
            self.ie._remove_duplicate_formats(formats)
            self.assertEqual(len(formats), 3)

    def test_remove_duplicate_formats(self):
        a = {'url': 'https://example.com/a.mp4'}
        b = {'url': 'https://example.com/b.mp4'}
        expected = [{
            'url': 'https://example.com/manifest.mpd',
            'fragments': fragments,
        } for fragments in (
            [a, b],
            [{**a, 'byte_range': {'start': 0, 'end': 10}}, b],
            [{**a, 'byte_range': {'start': 1, 'end': 10}}, b],
            [{**a, 'byte_range': {'start': 0, 'end': 20}}, b],
        )]
        formats = expected * 2
        distinct = {
            'url': 'https://example.com/manifest.mpd',
            'fragments': [b, a, a],
        }
        formats.append(distinct)
        self.ie._remove_duplicate_formats(formats)
        self.assertEqual(formats, [*expected, distinct])

    def test_parse_m3u8_formats(self):
        _TEST_CASES = [
            (
                # https://github.com/ytdl-org/youtube-dl/issues/11995
                # http://teamcoco.com/video/clueless-gamer-super-bowl-for-honor
                'img_bipbop_adv_example_fmp4',
                'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                [{
                    # 60kbps (bitrate not provided in m3u8); sorted as worst because it's grouped with lowest bitrate video track
                    'format_id': 'aud1-English',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/a1/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'language': 'en',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'audio_ext': 'mp4',
                    'source_preference': 0,
                }, {
                    # 192kbps (bitrate not provided in m3u8)
                    'format_id': 'aud3-English',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/a3/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'language': 'en',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'audio_ext': 'mp4',
                    'source_preference': 1,
                }, {
                    # 384kbps (bitrate not provided in m3u8); sorted as best because it's grouped with the highest bitrate video track
                    'format_id': 'aud2-English',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/a2/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'language': 'en',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'audio_ext': 'mp4',
                    'source_preference': 2,
                }, {
                    'format_id': '530',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v2/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 480,
                    'height': 270,
                    'vcodec': 'avc1.640015',
                }, {
                    'format_id': '561',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v2/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 480,
                    'height': 270,
                    'vcodec': 'avc1.640015',
                }, {
                    'format_id': '753',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v2/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 480,
                    'height': 270,
                    'vcodec': 'avc1.640015',
                }, {
                    'format_id': '895',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v3/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 640,
                    'height': 360,
                    'vcodec': 'avc1.64001e',
                }, {
                    'format_id': '926',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v3/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 640,
                    'height': 360,
                    'vcodec': 'avc1.64001e',
                }, {
                    'format_id': '1118',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v3/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 640,
                    'height': 360,
                    'vcodec': 'avc1.64001e',
                }, {
                    'format_id': '1265',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v4/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 768,
                    'height': 432,
                    'vcodec': 'avc1.64001e',
                }, {
                    'format_id': '1295',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v4/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 768,
                    'height': 432,
                    'vcodec': 'avc1.64001e',
                }, {
                    'format_id': '1487',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v4/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 768,
                    'height': 432,
                    'vcodec': 'avc1.64001e',
                }, {
                    'format_id': '2168',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v5/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 960,
                    'height': 540,
                    'vcodec': 'avc1.640020',
                }, {
                    'format_id': '2198',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v5/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 960,
                    'height': 540,
                    'vcodec': 'avc1.640020',
                }, {
                    'format_id': '2390',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v5/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 960,
                    'height': 540,
                    'vcodec': 'avc1.640020',
                }, {
                    'format_id': '3168',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v6/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 1280,
                    'height': 720,
                    'vcodec': 'avc1.640020',
                }, {
                    'format_id': '3199',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v6/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 1280,
                    'height': 720,
                    'vcodec': 'avc1.640020',
                }, {
                    'format_id': '3391',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v6/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 1280,
                    'height': 720,
                    'vcodec': 'avc1.640020',
                }, {
                    'format_id': '4670',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v7/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 1920,
                    'height': 1080,
                    'vcodec': 'avc1.64002a',
                }, {
                    'format_id': '4701',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v7/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 1920,
                    'height': 1080,
                    'vcodec': 'avc1.64002a',
                }, {
                    'format_id': '4893',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v7/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 1920,
                    'height': 1080,
                    'vcodec': 'avc1.64002a',
                }, {
                    'format_id': '6170',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v8/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 1920,
                    'height': 1080,
                    'vcodec': 'avc1.64002a',
                }, {
                    'format_id': '6200',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v8/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 1920,
                    'height': 1080,
                    'vcodec': 'avc1.64002a',
                }, {
                    'format_id': '6392',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v8/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 1920,
                    'height': 1080,
                    'vcodec': 'avc1.64002a',
                }, {
                    'format_id': '7968',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v9/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 1920,
                    'height': 1080,
                    'vcodec': 'avc1.64002a',
                }, {
                    'format_id': '7998',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v9/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 1920,
                    'height': 1080,
                    'vcodec': 'avc1.64002a',
                }, {
                    'format_id': '8190',
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/v9/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'width': 1920,
                    'height': 1080,
                    'vcodec': 'avc1.64002a',
                }],
                {},
            ),
            (
                'bipbop_16x9',
                'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/bipbop_16x9_variant.m3u8',
                [{
                    'format_id': 'bipbop_audio-BipBop Audio 2',
                    'format_index': None,
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/alternate_audio_aac/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/bipbop_16x9_variant.m3u8',
                    'language': 'eng',
                    'ext': 'mp4',
                    'protocol': 'm3u8_native',
                    'preference': None,
                    'quality': None,
                    'vcodec': 'none',
                    'audio_ext': 'mp4',
                    'video_ext': 'none',
                }, {
                    'format_id': '41',
                    'format_index': None,
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/gear0/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/bipbop_16x9_variant.m3u8',
                    'tbr': 41.457,
                    'ext': 'mp4',
                    'fps': None,
                    'protocol': 'm3u8_native',
                    'preference': None,
                    'quality': None,
                    'vcodec': 'none',
                    'acodec': 'mp4a.40.2',
                    'audio_ext': 'mp4',
                    'video_ext': 'none',
                    'abr': 41.457,
                }, {
                    'format_id': '263',
                    'format_index': None,
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/gear1/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/bipbop_16x9_variant.m3u8',
                    'tbr': 263.851,
                    'ext': 'mp4',
                    'fps': None,
                    'protocol': 'm3u8_native',
                    'preference': None,
                    'quality': None,
                    'width': 416,
                    'height': 234,
                    'vcodec': 'avc1.4d400d',
                    'acodec': 'mp4a.40.2',
                    'video_ext': 'mp4',
                    'audio_ext': 'none',
                }, {
                    'format_id': '577',
                    'format_index': None,
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/gear2/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/bipbop_16x9_variant.m3u8',
                    'tbr': 577.61,
                    'ext': 'mp4',
                    'fps': None,
                    'protocol': 'm3u8_native',
                    'preference': None,
                    'quality': None,
                    'width': 640,
                    'height': 360,
                    'vcodec': 'avc1.4d401e',
                    'acodec': 'mp4a.40.2',
                    'video_ext': 'mp4',
                    'audio_ext': 'none',
                }, {
                    'format_id': '915',
                    'format_index': None,
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/gear3/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/bipbop_16x9_variant.m3u8',
                    'tbr': 915.905,
                    'ext': 'mp4',
                    'fps': None,
                    'protocol': 'm3u8_native',
                    'preference': None,
                    'quality': None,
                    'width': 960,
                    'height': 540,
                    'vcodec': 'avc1.4d401f',
                    'acodec': 'mp4a.40.2',
                    'video_ext': 'mp4',
                    'audio_ext': 'none',
                }, {
                    'format_id': '1030',
                    'format_index': None,
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/gear4/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/bipbop_16x9_variant.m3u8',
                    'tbr': 1030.138,
                    'ext': 'mp4',
                    'fps': None,
                    'protocol': 'm3u8_native',
                    'preference': None,
                    'quality': None,
                    'width': 1280,
                    'height': 720,
                    'vcodec': 'avc1.4d401f',
                    'acodec': 'mp4a.40.2',
                    'video_ext': 'mp4',
                    'audio_ext': 'none',
                }, {
                    'format_id': '1924',
                    'format_index': None,
                    'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/gear5/prog_index.m3u8',
                    'manifest_url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/bipbop_16x9_variant.m3u8',
                    'tbr': 1924.009,
                    'ext': 'mp4',
                    'fps': None,
                    'protocol': 'm3u8_native',
                    'preference': None,
                    'quality': None,
                    'width': 1920,
                    'height': 1080,
                    'vcodec': 'avc1.4d401f',
                    'acodec': 'mp4a.40.2',
                    'video_ext': 'mp4',
                    'audio_ext': 'none',
                }],
                {
                    'en': [{
                        'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/subtitles/eng/prog_index.m3u8',
                        'ext': 'vtt',
                        'protocol': 'm3u8_native',
                    }, {
                        'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/subtitles/eng_forced/prog_index.m3u8',
                        'ext': 'vtt',
                        'protocol': 'm3u8_native',
                    }],
                    'fr': [{
                        'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/subtitles/fra/prog_index.m3u8',
                        'ext': 'vtt',
                        'protocol': 'm3u8_native',
                    }, {
                        'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/subtitles/fra_forced/prog_index.m3u8',
                        'ext': 'vtt',
                        'protocol': 'm3u8_native',
                    }],
                    'es': [{
                        'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/subtitles/spa/prog_index.m3u8',
                        'ext': 'vtt',
                        'protocol': 'm3u8_native',
                    }, {
                        'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/subtitles/spa_forced/prog_index.m3u8',
                        'ext': 'vtt',
                        'protocol': 'm3u8_native',
                    }],
                    'ja': [{
                        'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/subtitles/jpn/prog_index.m3u8',
                        'ext': 'vtt',
                        'protocol': 'm3u8_native',
                    }, {
                        'url': 'https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_16x9/subtitles/jpn_forced/prog_index.m3u8',
                        'ext': 'vtt',
                        'protocol': 'm3u8_native',
                    }],
                },
            ),
        ]

        for m3u8_file, m3u8_url, expected_formats, expected_subs in _TEST_CASES:
            with open(f'./test/testdata/m3u8/{m3u8_file}.m3u8', encoding='utf-8') as f:
                formats, subs = self.ie._parse_m3u8_formats_and_subtitles(
                    f.read(), m3u8_url, ext='mp4')
                self.ie._sort_formats(formats)
                expect_value(self, formats, expected_formats, None)
                expect_value(self, subs, expected_subs, None)

    def test_parse_mpd_templates(self):
        mpd = '''
            <MPD xmlns="urn:mpeg:dash:schema:mpd:2011">
                <Period duration="PT4S">
                    <AdaptationSet mimeType="video/mp4">
                        <Representation id="v" bandwidth="1000">
                            <SegmentTemplate media="{media}" initialization="{initialization}">
                                <SegmentTimeline><S t="0" d="2" r="1" /></SegmentTimeline>
                            </SegmentTemplate>
                        </Representation>
                    </AdaptationSet>
                </Period>
            </MPD>
        '''
        for media, initialization, expected in (
            (
                '$$Number%03d$$-$Number%03d$.m4s',
                '$$RepresentationID$$-$RepresentationID$-$$Bandwidth$$-$Bandwidth%06d$.mp4',
                ['$RepresentationID$-v-$Bandwidth$-001000.mp4', '$Number%03d$-001.m4s', '$Number%03d$-002.m4s'],
            ), (
                'a%20b-$$$$-$$Time$$-$Time$.m4s', 'init.mp4',
                ['init.mp4', 'a%20b-$$-$Time$-0.m4s', 'a%20b-$$-$Time$-2.m4s'],
            ),
        ):
            with self.subTest(media=media, initialization=initialization):
                mpd_doc = xml.etree.ElementTree.fromstring(mpd.format(media=media, initialization=initialization))
                formats, _ = self.ie._parse_mpd_formats_and_subtitles(mpd_doc, mpd_url='https://example.com/manifest.mpd')
                self.assertEqual([fragment['path'] for fragment in formats[0]['fragments']], expected)

    def test_generic_fragment_query(self):
        for option, expected in (
                ('mode=left?right&cap=', 'mode=left?right&cap='),
                ('mode=left%3Fright', 'mode=left%3Fright'),
                ('https://example.com/p=a?mode=left?right', 'mode=left?right'),
                ('?mode=left?right', 'mode=left?right'), ('file.mpd?k=v', 'k=v'),
                ('./clip;edition=1?lang=en', 'lang=en'), ('../clip;edition=1?lang=en', 'lang=en'),
                ('/clip;edition=1?lang=en', 'lang=en'), ('/clip&x?lang=en', 'lang=en'),
                ('clip;edition=1?lang=en', 'clip;edition=1?lang=en'),
                ('', 'manifest=1'), ('?', None)):
            with self.subTest(option=option):
                ie = get_info_extractor('Generic')(FakeYDL({'extractor_args': {'generic': {'fragment_query': [option]}}}))
                info = {'formats': []}
                ie._extra_manifest_info(info, 'https://example.com/show.mpd?manifest=1')
                self.assertEqual(info['extra_param_to_segment_url'], expected)

    def test_mpd_segment_list_byte_ranges(self):
        for timeline in ('', '<SegmentTimeline><S d="2" r="1"/></SegmentTimeline>'):
            with self.subTest(timeline=timeline):
                doc = xml.etree.ElementTree.fromstring(
                    '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT4S">'
                    '<Period><AdaptationSet mimeType="audio/mp4" codecs="mp4a.40.2">'
                    '<SegmentList duration="2"><Initialization range="0-0"/>'
                    f'{timeline}<SegmentURL mediaRange="1-2"/>'
                    '<SegmentURL media="https://example.com/other.mp4" mediaRange="3-5"/>'
                    '</SegmentList><Representation id="a"><BaseURL>track.mp4</BaseURL></Representation>'
                    '</AdaptationSet></Period></MPD>')
                formats, _ = self.ie._parse_mpd_formats_and_subtitles(
                    doc, mpd_url='https://example.com/manifest.mpd', mpd_base_url='https://example.com/')
                self.assertEqual(len(formats), 1)
                self.assertEqual(formats[0]['fragments'], [
                    {'url': 'https://example.com/track.mp4', 'byte_range': {'start': 0, 'end': 1}},
                    {'url': 'https://example.com/track.mp4', 'byte_range': {'start': 1, 'end': 3}, 'duration': 2.0},
                    {'url': 'https://example.com/other.mp4', 'byte_range': {'start': 3, 'end': 6}, 'duration': 2.0},
                ])

    def test_mpd_range_activation(self):
        doc = xml.etree.ElementTree.fromstring(
            '<MPD><Period><AdaptationSet mimeType="video/mp4">'
            '<Representation id="ranged"><BaseURL>media.bin</BaseURL><SegmentList>'
            '<SegmentURL mediaRange="0-0"/></SegmentList></Representation>'
            '<Representation id="ordinary"><BaseURL>ordinary.mp4</BaseURL></Representation>'
            '</AdaptationSet></Period></MPD>')
        formats = DummyIE(FakeYDL())._parse_mpd_formats(
            doc, mpd_url='https://example.com/manifest.mpd')
        self.assertEqual([f['format_id'] for f in formats], ['ranged', 'ordinary'])

    def test_mpd_ranged_alternatives_and_open_repeat(self):
        doc = xml.etree.ElementTree.fromstring(
            '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT2S">'
            '<BaseURL>/season/</BaseURL><Period><AdaptationSet mimeType="audio/mp4" codecs="mp4a.40.2">'
            '<Representation id="a"><BaseURL>/files/b.mp4</BaseURL><SegmentList>'
            '<Initialization range="0-0"/><SegmentTimeline><S d="1" r="-1"/></SegmentTimeline>'
            '<SegmentURL mediaRange="2-2"/><SegmentURL mediaRange="4-4"/>'
            '</SegmentList></Representation>'
            '<Representation id="b"><BaseURL>/files/b.mp4</BaseURL><SegmentList>'
            '<Initialization range="0-0"/><SegmentTimeline><S d="1" r="-1"/></SegmentTimeline>'
            '<SegmentURL mediaRange="4-4"/><SegmentURL mediaRange="2-2"/>'
            '</SegmentList></Representation></AdaptationSet></Period></MPD>')
        formats, _ = self.ie._parse_mpd_formats_and_subtitles(
            doc, mpd_url='https://example.com/manifest.mpd', mpd_base_url='https://example.com/')
        self.assertEqual([f['format_id'] for f in formats], ['a', 'b'])
        for f, starts in zip(formats, ([0, 2, 4], [0, 4, 2]), strict=True):
            self.assertEqual([fragment['url'] for fragment in f['fragments']], ['https://example.com/files/b.mp4'] * 3)
            self.assertEqual([fragment['byte_range'] for fragment in f['fragments']],
                             [{'start': start, 'end': start + 1} for start in starts])

    def test_mpd_generated_descriptor_budget(self):
        self.ie._MPD_GENERATED_DESCRIPTOR_LIMIT = 8

        def parse(adaptation):
            return self.ie._parse_mpd_formats(xml.etree.ElementTree.fromstring(
                '<MPD><Period duration="PT1S"><AdaptationSet mimeType="video/mp4">'
                + adaptation + '</AdaptationSet></Period></MPD>'))

        for final_size in (2, 3, 4):
            for timeline in (False, True):
                def representation(i, count):
                    if timeline:
                        template = (f'<SegmentTemplate initialization="i" media="p-$Time$"><SegmentTimeline>'
                                    f'<S d="1" r="{count - 1}"/></SegmentTimeline></SegmentTemplate>')
                    else:
                        template = f'<SegmentTemplate initialization="i" media="p-$Number$" duration="1" timescale="{count}"/>'
                    return f'<Representation id="{i}">{template}</Representation>'

                with self.subTest(size=final_size, timeline=timeline):
                    reps = representation('a', 3) + representation('b', final_size)
                    if final_size == 4:
                        with self.assertRaisesRegex(ExtractorError, 'generated fragment budget'):
                            parse(reps)
                    else:
                        self.assertEqual(sum(len(f['fragments']) for f in parse(reps)), 5 + final_size)

        explicit = '<SegmentList>' + '<SegmentURL media="p"/>' * 9 + '</SegmentList>'
        self.assertEqual(len(parse(f'<Representation id="v">{explicit}</Representation>')[0]['fragments']), 9)
        with self.assertRaisesRegex(ExtractorError, 'generated fragment budget'):
            parse(explicit + '<Representation id="a"/><Representation id="b"/>')

    def test_mpd_inherited_invalid_timeline_planning_budget(self):
        self.ie._MPD_INHERITED_TIMELINE_LIMIT = 2
        template = ('<SegmentTemplate media="s-$Time$"><SegmentTimeline><S d="1"/>'
                    '<S d="1" r="-2"/></SegmentTimeline></SegmentTemplate>')

        def parse(count):
            reps = ''.join(f'<Representation id="v{i}"/>' for i in range(count))
            doc = xml.etree.ElementTree.fromstring(
                f'<MPD><Period><AdaptationSet mimeType="video/mp4">{template}{reps}</AdaptationSet>'
                '<AdaptationSet mimeType="video/mp4"><Representation id="good"><BaseURL>good.mp4</BaseURL>'
                '</Representation></AdaptationSet></Period></MPD>')
            return self.ie._parse_mpd_formats(doc)

        self.assertEqual([f['format_id'] for f in parse(2)], ['good'])
        with self.assertRaisesRegex(ExtractorError, 'inherited timeline scan budget'):
            parse(3)

    def test_mpd_plans_all_periods_before_expansion(self):
        self.ie._MPD_GENERATED_DESCRIPTOR_LIMIT = 3
        period = ('<Period duration="PT2S"><AdaptationSet mimeType="video/mp4"><Representation id="v">'
                  '<SegmentTemplate duration="1" media="$Number$"/></Representation></AdaptationSet></Period>')
        periods = self.ie._parse_mpd_periods(xml.etree.ElementTree.fromstring(f'<MPD>{period}{period}</MPD>'))
        with self.assertRaisesRegex(ExtractorError, 'generated fragment budget'):
            next(periods)

    def test_mpd_template_padding(self):
        for spec, expected in [('04X', ['0001']), ('065d', []), ('s', [])]:
            with self.subTest(spec=spec):
                doc = xml.etree.ElementTree.fromstring(
                    '<MPD><Period duration="PT1S"><AdaptationSet mimeType="video/mp4"><Representation id="v">'
                    f'<SegmentTemplate media="$Number%{spec}$" duration="1"/></Representation></AdaptationSet></Period></MPD>')
                self.assertEqual([frag['path'] for f in self.ie._parse_mpd_formats(doc) for frag in f['fragments']], expected)

    def test_mpd_duration_lexical_forms(self):
        for duration in ('2', ' 2 ', '+2', '000000000000000000002'):
            with self.subTest(duration=duration):
                doc = xml.etree.ElementTree.fromstring(
                    '<MPD><Period duration="PT1S"><AdaptationSet mimeType="video/mp4"><Representation id="v">'
                    f'<SegmentTemplate media="s-$Number$" timescale="10" duration="{duration}"/>'
                    '</Representation></AdaptationSet></Period></MPD>')
                self.assertEqual([f['path'] for f in self.ie._parse_mpd_formats(doc)[0]['fragments']],
                                 ['s-1', 's-2', 's-3', 's-4', 's-5'])

    def test_mpd_seconds_decimal_point(self):
        for duration, timescale in (('PT.07S', 100), ('PT7.S', 1)):
            with self.subTest(duration=duration):
                doc = xml.etree.ElementTree.fromstring(
                    f'<MPD><Period duration="{duration}"><AdaptationSet mimeType="video/mp4"><Representation id="v">'
                    f'<SegmentTemplate media="s-$Number$" timescale="{timescale}" duration="1"/>'
                    '</Representation></AdaptationSet></Period></MPD>')
                self.assertEqual([f['path'] for fmt in self.ie._parse_mpd_formats(doc) for f in fmt['fragments']],
                                 [f's-{i}' for i in range(1, 8)])

    def test_mpd_complete_connected_representation(self):
        def period(index, *, source=None, exclude=False, good=False, bandwidth=100):
            connection = (f'<SupplementalProperty schemeIdUri="urn:mpeg:dash:period-connectivity:2015" '
                          f'value="{source}"/>' if source else '')
            return (f'<Period id="p{index}" duration="PT1S"><AdaptationSet id="1" mimeType="video/mp4">'
                    f'{connection}<Representation id="v" bandwidth="{bandwidth}">'
                    f'<SegmentTemplate media="p{index}-$Number$" timescale="{100001 if exclude else 1}" duration="1"/>'
                    '</Representation></AdaptationSet>'
                    + ('<AdaptationSet id="2" mimeType="video/mp4"><Representation id="other">'
                       '<BaseURL>other.mp4</BaseURL></Representation></AdaptationSet>' if good else '')
                    + '</Period>')

        def formats(parts):
            return self.ie._parse_mpd_formats(
                xml.etree.ElementTree.fromstring('<MPD>' + ''.join(parts) + '</MPD>'),
                mpd_url='https://example.com/manifest.mpd', mpd_base_url='https://example.com/')

        for rejected in range(3):
            with self.subTest(rejected=rejected):
                result = formats([period(i, source=f'p{i - 1}' if i else None,
                                         exclude=i == rejected, good=i == 2) for i in range(3)])
                self.assertEqual([f['format_id'] for f in result], ['other'])

        for source in ('p1', 'p2', 'unknown'):
            with self.subTest(source=source):
                result = formats([period(0), period(1, source=source), period(2, source='p1', good=True)])
                self.assertEqual([f['format_id'] for f in result], ['other'])

        result = formats([period(0), period(1, source='p0', bandwidth=200)])
        self.assertEqual([[fragment['path'] for fragment in f['fragments']] for f in result], [['p0-1', 'p1-1']])

    def test_mpd_connected_media_configuration(self):
        def period(idx, layout, *, child_layout=None, sample_rates='48000 96000', codec='mp4a.40.2'):
            def channels(value):
                return (f'<AudioChannelConfiguration schemeIdUri="urn:mpeg:dash:23003:3:audio_channel_configuration:2011" '
                        f'value="{value}"/>') if value else ''

            link = '<SupplementalProperty schemeIdUri="urn:mpeg:dash:period-connectivity:2015" value="p0"/>' if idx else ''
            alternative = ('<AdaptationSet id="2" mimeType="audio/mp4"><Representation id="independent">'
                           '<BaseURL>complete.m4a</BaseURL></Representation></AdaptationSet>') if idx else ''
            return (f'<Period id="p{idx}"><AdaptationSet id="1" mimeType="audio/mp4" codecs="{codec}" '
                    f'audioSamplingRate="{sample_rates}">{channels(layout)}{link}<Representation id="v">{channels(child_layout)}'
                    f'<SegmentList><SegmentURL media="p{idx}"/></SegmentList></Representation></AdaptationSet>{alternative}</Period>')

        for second, compatible in ((period(1, '2'), True), (period(1, '6', child_layout='2'), True),
                                   (period(1, None, child_layout='2'), True), (period(1, '6'), False),
                                   (period(1, '2', sample_rates='44100 48000'), False),
                                   (period(1, '2', codec='mp4a.40.5'), False)):
            with self.subTest(second=second):
                doc = xml.etree.ElementTree.fromstring('<MPD>' + period(0, '2') + second + '</MPD>')
                formats = self.ie._parse_mpd_formats(doc)
                self.assertEqual([f['format_id'] for f in formats], ['v', 'independent'] if compatible else ['independent'])
                if compatible:
                    self.assertEqual([frag['path'] for frag in formats[0]['fragments']], ['p0', 'p1'])

    def test_mpd_adaptation_id_lexical_space(self):
        canonical = self.ie._mpd_adaptation_id
        for value, expected in (
                ('0', 0), ('-00', 0), (' +0001\t', 1), ('0' * 6000 + '1', 1),
                ('4294967295', 4294967295), ('+04294967295', 4294967295)):
            with self.subTest(value=value):
                self.assertEqual(canonical(value), expected)
        self.assertEqual(len({canonical(v) for v in (
            None, '', 'video', '1x', '１', '1', '1.0', '1e0', '-1', '4294967296', '\xa01')}), 11)

    def test_mpd_scoped_rendition_plans(self):
        def period(pid, aid, reps, *, source=None, asset='show'):
            link = (f'<SupplementalProperty schemeIdUri="urn:mpeg:dash:period-connectivity:2015" value="{source}"/>'
                    if source is not None else '')
            adaptation = f' id="{aid}"' if aid is not None else ''
            body = ''.join(
                f'<Representation id="{rid}" bandwidth="{bandwidth}" sar="{sar}">'
                + (f'<SegmentList><SegmentURL media="{marker}" mediaRange="0-0"/></SegmentList>' if marker else
                   '<SegmentTemplate media="bad-$Number$" duration="1" timescale="100001"/>')
                + '</Representation>' for rid, marker, bandwidth, sar in reps)
            return (f'<Period id="{pid}" duration="PT1S"><AssetIdentifier schemeIdUri="fixture" value="{asset}"/>'
                    f'<AdaptationSet{adaptation} mimeType="video/mp4">{link}{body}</AdaptationSet></Period>')

        def plans(*periods):
            mpd = xml.etree.ElementTree.fromstring('<MPD>' + ''.join(periods) + '</MPD>')
            return [''.join(frag['path'] for frag in fmt['fragments']) for fmt in self.ie._parse_mpd_formats(mpd)]

        first = [('red', 'A', 1, '1:1'), ('blue', 'X', 2, '1:1')]
        second = [('blue', 'Y', 1, '1:1'), ('red', 'B', 2, '1:1')]
        for source in (None, '1'):
            with self.subTest(source=source):
                self.assertEqual(plans(period('1', '1', first), period('01', ' +01 ', second, source=source)), ['AB', 'XY'])
        # A change shared by every rendition does not distinguish cameras.
        # A transfer shape that distinguishes competing cameras remains a
        # barrier when the rendition switches to the competing shape.
        whole = period('2', '1', second).replace(' mediaRange="0-0"', '')
        self.assertEqual(plans(period('1', '1', first), whole), ['AB', 'XY'])
        mixed_first = period('1', '1', first).replace('media="X" mediaRange="0-0"', 'media="X"')
        mixed_second = whole.replace('media="Y"', 'media="Y" mediaRange="0-0"')
        self.assertEqual(plans(mixed_first, mixed_second), ['A', 'X', 'Y', 'B'])
        # A stable independent configuration distinguishes the otherwise
        # ambiguous cameras even when both rate and addressing exchange places.
        self.assertEqual(plans(*(document.replace('id="blue" bandwidth=', 'id="blue" width="1920" bandwidth=')
                                 for document in (mixed_first, mixed_second))), ['AB', 'XY'])
        self.assertEqual(plans(period('1', '1', first), period('2', '1', [second[0], ('red', 'B', 2, '2:1')])), ['XY'])

        def single(marker):
            return [('red', marker, 1, '1:1')]

        self.assertEqual(plans(period('p0', None, [*single(None), ('other', 'X', 1, '1:1')]),
                               period('p1', None, single('B'))), ['X', 'B'])
        self.assertEqual(plans(period('p0', None, first), period('p1', None, single('B'))), ['AB', 'X'])
        for asset in ('show', 'other'):
            with self.subTest(asset=asset):
                self.assertEqual(plans(period('p0', '1', single('A')), period('p1', '1', single('B'), source='p0'),
                                       period('p2', '1', single('X'), asset=asset),
                                       period('p3', '1', single('Y'), source='p2', asset=asset)), ['AB', 'XY'])
        rejected = period('1', '1', [*single(None), ('blue', 'X', 2, '1:1')]).replace(' mediaRange="0-0"', '')
        self.assertEqual(plans(*(document.replace('id="blue" bandwidth=', 'id="blue" width="1920" bandwidth=')
                                 for document in (rejected, mixed_second))), ['XY'])
        # Even within one asset, a bad forward reference in a different
        # explicitly bounded component does not invalidate a healthy pair.
        self.assertEqual(plans(period('p0', '1', single('A')), period('p1', '1', single('B'), source='p0'),
                               period('p2', '1', single('X')), period('p3', '1', single('Y'), source='p4'),
                               period('p4', '1', single('Z'), source='p2')), ['AB'])
        self.assertEqual(plans(period('duplicate', '1', single('A')), period('p1', '1', single('B'), source='duplicate'),
                               period('duplicate', '1', single('X')), period('p3', '1', single('Y'), source='duplicate'),
                               period('p4', '1', single('U')), period('p5', '1', single('V'), source='p4')), ['UV'])
        self.assertEqual(plans(period('p0', '1', single('A')), period('p1', '1', single('B'), source='missing'),
                               period('p2', '1', single('U')), period('p3', '1', single('V'), source='p2')), ['UV'])
        # Unresolved identity cannot publish the predecessor alone.
        for bad_id, source in (('2', '1'), ('1x', '1'), ('4294967296', '1'), ('1', '01')):
            with self.subTest(aid=bad_id, source=source), self.assertRaises(ExtractorError):
                plans(period('1', '1', single('A')), period('2', bad_id, single('B'), source=source))
        # A duplicate in the source period remains a duplicate after typing.
        duplicate = period('1', '01', single('A')).replace('</Period>', (
            '<AdaptationSet id="1" mimeType="video/mp4"><Representation id="blue">'
            '<SegmentList><SegmentURL media="X"/></SegmentList></Representation></AdaptationSet></Period>'))
        with self.assertRaises(ExtractorError):
            plans(duplicate, period('2', '1', single('B'), source='1'))

    def test_mpd_asset_association(self):
        def period(idx, *, asset='show', invalid=False):
            address = (f'<SegmentTemplate media="s{idx}-$Number$" duration="1" timescale="100001"/>' if invalid
                       else f'<SegmentList><SegmentURL media="s{idx}" mediaRange="0-0"/></SegmentList>')
            return (f'<Period duration="PT1S"><AssetIdentifier schemeIdUri="urn:asset" value="{asset}"/>'
                    f'<AdaptationSet id="a" mimeType="video/mp4"><Representation id="v" bandwidth="{100 + idx}">'
                    f'{address}</Representation></AdaptationSet></Period>')

        def paths(*parts):
            doc = xml.etree.ElementTree.fromstring('<MPD>' + ''.join(parts) + '</MPD>')
            return [[f['path'] for f in fmt['fragments']] for fmt in self.ie._parse_mpd_formats(doc)]

        for rejected in range(3):
            with self.subTest(rejected=rejected):
                self.assertEqual(paths(*(period(i, invalid=i == rejected) for i in range(3)),
                                       period(3, asset='other')), [['s3']])
        self.assertEqual(paths(*(period(i) for i in range(3))), [['s0', 's1', 's2']])
        self.assertEqual(paths(period(0, invalid=True), period(1, asset='other'), period(2)), [['s1']])

    def test_mpd_connected_sar(self):
        def period(idx, sar):
            link = '<SupplementalProperty schemeIdUri="urn:mpeg:dash:period-connectivity:2015" value="p0"/>' if idx else ''
            attr = f' sar="{sar}"' if sar is not None else ''
            return (f'<Period id="p{idx}"><AdaptationSet id="a" mimeType="video/mp4">{link}'
                    f'<Representation id="v" width="96" height="64"{attr}>'
                    f'<SegmentList><SegmentURL media="s{idx}"/></SegmentList></Representation></AdaptationSet></Period>')

        for left, right, compatible in (('1:1', '2:2', True), ('08:06', '4:3', True),
                                        ('1:1', '2:1', False), ('1:0', '1:1', False),
                                        ('x', None, False), ('0:1', '0:2', False)):
            with self.subTest(left=left, right=right):
                doc = xml.etree.ElementTree.fromstring('<MPD>' + period(0, left) + period(1, right) + '</MPD>')
                if compatible:
                    formats = self.ie._parse_mpd_formats(doc)
                    self.assertEqual([[f['path'] for f in fmt['fragments']] for fmt in formats], [['s0', 's1']])
                else:
                    with self.assertRaises(ExtractorError):
                        self.ie._parse_mpd_formats(doc)

    def test_mpd_associated_whole_resource(self):
        def period(idx, mode, explicit):
            link = (f'<SupplementalProperty schemeIdUri="urn:mpeg:dash:period-connectivity:2015" value="p{idx - 1}"/>'
                    if idx and explicit else '')
            bounds = ' mediaRange="0-0"' if mode == 'range' else ''
            address = {
                'direct': f'<BaseURL>p{idx}.mp4</BaseURL><SegmentBase/>',
                'excluded': '<SegmentTemplate media="s-$Number$" duration="1" timescale="100001"/>',
            }.get(mode, f'<SegmentList><SegmentURL media="p{idx}.mp4"{bounds}/></SegmentList>')
            independent = ('<AdaptationSet id="2" mimeType="video/mp4"><Representation id="other">'
                           '<BaseURL>independent.mp4</BaseURL></Representation></AdaptationSet>' if idx == 0 else '')
            return (f'<Period id="p{idx}" duration="PT1S"><AssetIdentifier schemeIdUri="asset" value="show"/>'
                    f'<AdaptationSet id="1" mimeType="video/mp4">{link}<Representation id="v">{address}'
                    f'</Representation></AdaptationSet>{independent}</Period>')

        for modes in (('range', 'range'), ('range', 'list'), ('range', 'direct'), ('direct', 'range'),
                      ('direct', 'direct'), ('range', 'direct', 'list'), ('direct', 'excluded', 'range')):
            for explicit in (True, False):
                with self.subTest(modes=modes, explicit=explicit):
                    mpd = xml.etree.ElementTree.fromstring('<MPD>' + ''.join(
                        period(idx, mode, explicit) for idx, mode in enumerate(modes)) + '</MPD>')
                    formats = self.ie._parse_mpd_formats(mpd, mpd_url='https://example.com/show.mpd')
                    self.assertEqual([f['format_id'] for f in formats], ['other'] if 'direct' in modes else ['v', 'other'])
                    self.assertEqual(formats[-1]['url'], 'https://example.com/independent.mp4')
                    if 'direct' not in modes:
                        self.assertEqual([f['path'] for f in formats[0]['fragments']], ['p0.mp4', 'p1.mp4'])

    def test_mpd_missing_connected_alternative(self):
        def period(idx, representations, link=''):
            reps = ''.join(
                f'<Representation id="{rid}"><SegmentList><SegmentURL media="{rid}{idx}"/></SegmentList></Representation>'
                for rid in representations)
            return (f'<Period id="p{idx}"><AdaptationSet id="1" mimeType="video/mp4">'
                    + link + reps + '</AdaptationSet></Period>')

        link = '<SupplementalProperty schemeIdUri="urn:mpeg:dash:period-connectivity:2015" value="p0"/>'
        doc = xml.etree.ElementTree.fromstring('<MPD>' + period(0, ['a', 'b']) + period(1, ['a', 'c'], link) + '</MPD>')
        self.assertEqual([[g['path'] for g in f['fragments']] for f in self.ie._parse_mpd_formats(doc)], [['a0', 'a1']])
        empty = xml.etree.ElementTree.fromstring('<MPD>' + period(0, ['a']) + period(1, [], link) + '</MPD>')
        with self.assertRaises(ExtractorError):
            self.ie._parse_mpd_formats(empty)

    def test_mpd_document_directory(self):
        doc = xml.etree.ElementTree.fromstring(
            '<MPD><Period><AdaptationSet mimeType="video/mp4"><Representation id="v">'
            '<SegmentList><SegmentURL media="clip.bin" mediaRange="0-0"/></SegmentList>'
            '</Representation></AdaptationSet></Period></MPD>')
        for directory in ('https://example.com/d//', 'https://example.com/d///'):
            for supplied_base in (None, directory):
                with self.subTest(directory=directory, supplied_base=supplied_base):
                    fmt, = self.ie._parse_mpd_formats(
                        doc, mpd_url=directory + 'index.mpd', mpd_base_url=supplied_base)
                    self.assertEqual(fmt['fragments'], [{
                        'url': directory + 'clip.bin', 'byte_range': {'start': 0, 'end': 1},
                    }])

    def test_mpd_ranged_period_continuity(self):
        def representation(rep_id, bounds, base):
            return (f'<Representation id="{rep_id}"><BaseURL>{base}</BaseURL><SegmentList>'
                    f'<SegmentURL mediaRange="{bounds}"/></SegmentList></Representation>')

        periods = (
            representation('a', '0-0', 'one/pack.mp4'),
            representation('a', '2-2', 'two/pack.mp4') + representation('b', '3-3', 'two/pack.mp4'),
            representation('a', '4-4', 'three/pack.mp4'),
        )
        doc = xml.etree.ElementTree.fromstring(
            '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011">'
            + ''.join(f'<Period><AdaptationSet mimeType="audio/mp4" codecs="mp4a.40.2">{p}</AdaptationSet></Period>'
                      for p in periods) + '</MPD>')
        formats, _ = self.ie._parse_mpd_formats_and_subtitles(
            doc, mpd_url='https://example.com/manifest.mpd', mpd_base_url='https://example.com/')
        self.assertEqual([f['format_id'] for f in formats], ['a', 'b'])
        self.assertEqual([fragment['byte_range']['start'] for fragment in formats[0]['fragments']], [0, 2, 4])
        self.assertEqual([fragment['url'] for fragment in formats[0]['fragments']],
                         [f'https://example.com/{part}/pack.mp4' for part in ('one', 'two', 'three')])

    def test_mpd_query_only_base_and_period_boundary(self):
        doc = xml.etree.ElementTree.fromstring(
            '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT3S">'
            '<BaseURL>?media=1</BaseURL><Period start="PT0S"><AdaptationSet mimeType="audio/mp4">'
            '<Representation id="a"><SegmentList><SegmentTimeline><S d="1" r="-1"/></SegmentTimeline>'
            '<SegmentURL mediaRange="0-0"/><SegmentURL mediaRange="1-1"/>'
            '</SegmentList></Representation></AdaptationSet></Period>'
            '<Period start="PT2S"><AdaptationSet mimeType="audio/mp4"><Representation id="a">'
            '<SegmentList><SegmentURL mediaRange="2-2"/></SegmentList></Representation></AdaptationSet></Period></MPD>')
        formats, _ = self.ie._parse_mpd_formats_and_subtitles(
            doc, mpd_url='https://example.com/show/index.mpd', mpd_base_url='https://example.com/show/')
        self.assertEqual(len(formats), 1)
        self.assertEqual([f['byte_range']['start'] for f in formats[0]['fragments']], [0, 1, 2])
        self.assertEqual([f['url'] for f in formats[0]['fragments']], ['https://example.com/show/index.mpd?media=1'] * 3)

    def test_mpd_ranged_ambiguous_period_is_barrier(self):
        for rep_id in (' id="a"', ''):
            def rep(n):
                return (f'<Representation{rep_id}><BaseURL>pack.mp4</BaseURL><SegmentList>'
                        f'<SegmentURL mediaRange="{n}-{n}"/></SegmentList></Representation>')

            doc = xml.etree.ElementTree.fromstring(
                '<MPD><Period><AdaptationSet mimeType="audio/mp4">' + rep(0)
                + '</AdaptationSet></Period><Period><AdaptationSet mimeType="audio/mp4">' + rep(1) + rep(2)
                + '</AdaptationSet></Period><Period><AdaptationSet mimeType="audio/mp4">' + rep(3)
                + '</AdaptationSet></Period></MPD>')
            formats, _ = self.ie._parse_mpd_formats_and_subtitles(
                doc, mpd_url='https://example.com/manifest.mpd', mpd_base_url='https://example.com/')
            self.assertEqual([[f['byte_range']['start'] for f in fmt['fragments']] for fmt in formats],
                             [[0], [1], [2], [3]])

    def test_mpd_effective_content_components(self):
        def view(value):
            return f'<Viewpoint schemeIdUri="urn:camera" value="{value}"/>'

        def component(cid, descriptors, attrs=''):
            return f'<ContentComponent id="{cid}" {attrs}>{descriptors}</ContentComponent>'

        def plans(*parts, explicit=False, links=None, attrs=(), rep_attrs=(), exclude=None, duplicate=False):
            periods = []
            sources = {1: 0} if explicit else links or {}
            for idx, descriptors in enumerate(parts):
                attr = attrs[idx] if idx < len(attrs) else ''
                rep_attr = rep_attrs[idx] if idx < len(rep_attrs) else ''
                bounds = ' mediaRange="invalid"' if idx == exclude else ''
                link = (f'<SupplementalProperty schemeIdUri="urn:mpeg:dash:period-connectivity:2015" value="p{sources[idx]}"/>'
                        if idx in sources else '')
                other = ('<AdaptationSet id="3" mimeType="video/mp4"><Representation id="other">'
                         '<BaseURL>else.mp4</BaseURL></Representation></AdaptationSet>' if idx == 1 else '')
                periods.append(
                    f'<Period id="p{idx}"><AssetIdentifier schemeIdUri="urn:asset" value="scene"/>'
                    f'<AdaptationSet id="1" mimeType="video/mp4" {attr}>{link}{descriptors}'
                    f'<Representation id="v" {rep_attr}><SegmentList><SegmentURL media="p{idx}"{bounds}/></SegmentList></Representation>'
                    f'</AdaptationSet>{other}</Period>')
            doc = xml.etree.ElementTree.fromstring(f'<MPD>{"".join(periods)}</MPD>')
            if duplicate:
                sibling = xml.etree.ElementTree.fromstring(xml.etree.ElementTree.tostring(doc[-1].find('AdaptationSet')))
                sibling.find('Representation').set('id', 'alternative')
                doc[-1].append(sibling)
            formats = self.ie._parse_mpd_formats(doc)
            self.assertIn('other', [f['format_id'] for f in formats])
            return [[frag['path'] for frag in f['fragments']] for f in formats if f['format_id'] == 'v']

        west, east = view('west'), view('east')
        nested_west = component(1, west, 'contentType="video"')
        both = [['p0', 'p1']]
        apart = [['p0'], ['p1']]
        for explicit in (False, True):
            with self.subTest(explicit=explicit):
                self.assertEqual(plans(west, nested_west, explicit=explicit), both)
                self.assertEqual(plans(west, west + nested_west, explicit=explicit), both)
                self.assertEqual(plans(component(1, west), component(1, east), explicit=explicit),
                                 [] if explicit else apart)
                self.assertEqual(plans(west, component(1, west, 'lang="en"'), explicit=explicit,
                                       attrs=('lang="en"', '')), both)
        for key, value, equivalent in (('lang', 'en-US', 'EN-us'), ('lang', 'zxx', 'ZXX'), ('par', '3:2', '6:4')):
            direct, right = f'{key}="{value}"', f'{key}="{equivalent}"'
            with self.subTest(key=key, value=value):
                self.assertEqual(plans('', component(1, '', right), explicit=True, attrs=(direct, direct)), both)
                self.assertEqual(plans(component(1, west, direct) + component(2, east),
                                       component(2, east) + component('01', west, right), explicit=True), both)
                self.assertEqual(plans('', component(1, '', right), attrs=(direct, ''), exclude=1), [])
        self.assertEqual(plans('', component(1, '', 'lang="&#9;EN-us&#13;"'), explicit=True, attrs=('lang=" en-US "',)), both)
        for bad in (('lang="en_US"', 'lang="fr_FR"'), ('par="1:0"', 'par="3:0"')):
            self.assertEqual(plans('', '', explicit=True, rep_attrs=bad), [])
        special = (None, 'mul', 'und', 'mis', 'zxx', 'en')
        for first in special:
            for second in special:
                attrs = tuple(f'lang="{value}"' if value else '' for value in (first, second))
                self.assertEqual(plans('', '', explicit=True, attrs=attrs), both if first == second else [])
        for key, invalid in (('lang', 'en_US'), ('lang', 'KSH'), ('par', '1:0'), ('par', '0:1'),
                             ('par', '1e0:2'), ('par', '1' * 4097 + ':1')):
            with self.subTest(invalid=invalid[:12]):
                attrs = (f'{key}="{invalid}"',) * 2
                self.assertEqual(plans('', '', explicit=True, attrs=attrs), [])
        for tag in ('Viewpoint', 'Label', 'Role'):
            before = f'<{tag} schemeIdUri="urn:scheme" value="main" id="local1"/>'
            after = before.replace('local1', 'local2')
            self.assertEqual(plans(before, after, explicit=True), both)
        multiplex = component(1, east) + component(2, west)
        self.assertEqual(plans(multiplex, component(2, west) + component('01', east)), both)
        self.assertEqual(plans(multiplex, component(1, west) + component(2, east)), apart)
        self.assertEqual(plans(multiplex, component(2, west)), apart)
        for ambiguous in (west + component(1, east), component(1, west) + component('01', east),
                          west + multiplex, component(1, '<x:unknown xmlns:x="urn:vendor"/>'),
                          '<Viewpoint schemeIdUri="urn:struct"><x:value xmlns:x="urn:vendor"/></Viewpoint>'):
            with self.subTest(ambiguous=ambiguous):
                self.assertEqual(plans(ambiguous, ambiguous), [])
                self.assertEqual(plans(ambiguous, ambiguous, explicit=True), [])
                self.assertEqual(plans(west, ambiguous), [])
                self.assertEqual(plans(west, ambiguous, exclude=1), [])
                self.assertEqual(plans(ambiguous, west, exclude=0), [])
        unknown = component(1, '<x:unknown xmlns:x="urn:vendor"/>')
        for left, right in ((unknown, unknown), (unknown, west), (west, unknown)):
            self.assertEqual(plans(west, west, left, right, links={1: 0, 3: 2}), both)
        for duplicate in (False, True):
            self.assertEqual(plans(west, west, unknown, links={1: 0}, exclude=2, duplicate=duplicate), [])
        self.assertEqual(plans(west, west, unknown, links={1: 0, 2: 1}, exclude=2), [])

    def test_mpd_distinct_adaptation_lanes(self):
        def adaptation(view, adaptation_id, start, connect=''):
            return (f'<AdaptationSet id="{adaptation_id}" mimeType="video/mp4"><Label>{view}</Label>'
                    f'{connect}<BaseURL>{view}/</BaseURL><Representation id="v"><SegmentList>'
                    f'<SegmentURL media="pack.mp4" mediaRange="{start}-{start}"/>'
                    '</SegmentList></Representation></AdaptationSet>')

        doc = xml.etree.ElementTree.fromstring(
            '<MPD><Period id="p0">' + adaptation('left', 1, 0)
            + '</Period><Period id="p1">' + adaptation('right', 2, 1)
            + '</Period><Period id="p2">' + adaptation(
                'left', 1, 2, '<SupplementalProperty schemeIdUri="urn:mpeg:dash:period-connectivity:2015" value="p0"/>')
            + '</Period></MPD>')
        formats, _ = self.ie._parse_mpd_formats_and_subtitles(
            doc, mpd_url='https://example.com/manifest.mpd', mpd_base_url='https://example.com/')
        self.assertEqual([[f['byte_range']['start'] for f in fmt['fragments']] for fmt in formats], [[0, 2], [1]])

    def test_mpd_exact_decimal_and_query_resolution(self):
        doc = xml.etree.ElementTree.fromstring(
            '<MPD><BaseURL>  ?old=1  </BaseURL><Period duration="PT1.14S">'
            '<AdaptationSet mimeType="audio/mp4"><Representation id="a"><SegmentList timescale="100">'
            '<SegmentTimeline><S d="57" r="-1"/></SegmentTimeline>'
            '<SegmentURL media="?" mediaRange="0-0"/><SegmentURL media="?" mediaRange="1-1"/>'
            '</SegmentList></Representation></AdaptationSet></Period></MPD>')
        formats, _ = self.ie._parse_mpd_formats_and_subtitles(
            doc, mpd_url='https://example.com/show/index.mpd', mpd_base_url='https://example.com/show/')
        self.assertEqual(len(formats), 1)
        self.assertEqual([f['url'] for f in formats[0]['fragments']], ['https://example.com/show/index.mpd?'] * 2)
        self.assertEqual([f['duration'] for f in formats[0]['fragments']], [0.57, 0.57])

    def test_mpd_template_open_repeat(self):
        doc = xml.etree.ElementTree.fromstring(
            '<MPD><Period duration="PT4S"><AdaptationSet mimeType="audio/mp4"><Representation id="a">'
            '<SegmentTemplate initialization="init" media="s-$Time$"><SegmentTimeline>'
            '<S t="0" d="1" r="-1"/></SegmentTimeline></SegmentTemplate>'
            '</Representation></AdaptationSet></Period></MPD>')
        formats, _ = self.ie._parse_mpd_formats_and_subtitles(
            doc, mpd_url='https://example.com/manifest.mpd', mpd_base_url='https://example.com/')
        self.assertEqual([f['path'] for f in formats[0]['fragments']], ['init', 's-0', 's-1', 's-2', 's-3'])

    def test_mpd_segment_addressing_override(self):
        doc = xml.etree.ElementTree.fromstring(
            '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT2S">'
            '<Period><AdaptationSet mimeType="audio/mp4"><SegmentList>'
            '<SegmentURL media="parent.mp4" mediaRange="0-0"/></SegmentList>'
            '<Representation id="child"><SegmentTemplate duration="1" '
            'initialization="init.mp4" media="child-$Number$.mp4"/></Representation>'
            '</AdaptationSet></Period></MPD>')
        formats, _ = self.ie._parse_mpd_formats_and_subtitles(
            doc, mpd_url='https://example.com/manifest.mpd', mpd_base_url='https://example.com/')
        self.assertEqual(len(formats), 1)
        self.assertEqual([f['path'] for f in formats[0]['fragments']],
                         ['init.mp4', 'child-1.mp4', 'child-2.mp4'])
        self.assertTrue(all('byte_range' not in f for f in formats[0]['fragments']))

    def test_mpd_inconsistent_timeline_preserves_sibling(self):
        doc = xml.etree.ElementTree.fromstring(
            '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period>'
            '<AdaptationSet mimeType="audio/mp4" codecs="mp4a.40.2">'
            '<Representation id="bad"><SegmentList><SegmentTimeline><S d="1" r="2"/></SegmentTimeline>'
            '<SegmentURL media="bad.mp4" mediaRange="0-0"/></SegmentList></Representation>'
            '<Representation id="good"><SegmentList><SegmentURL media="good.mp4" mediaRange="1-1"/>'
            '</SegmentList></Representation></AdaptationSet></Period></MPD>')
        formats, _ = self.ie._parse_mpd_formats_and_subtitles(
            doc, mpd_url='https://example.com/manifest.mpd', mpd_base_url='https://example.com/')
        self.assertEqual([f['format_id'] for f in formats], ['good'])

    def test_mpd_segment_list_range_validation(self):
        for value in ('', '3-2', '-1-3', '1-', '1 - 3', '1-3,5-6'):
            with self.subTest(value=value):
                doc = xml.etree.ElementTree.fromstring(
                    '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period>'
                    '<AdaptationSet mimeType="audio/mp4" codecs="mp4a.40.2">'
                    '<Representation id="bad"><SegmentList>'
                    f'<SegmentURL media="track.mp4" mediaRange="{value}"/>'
                    '</SegmentList></Representation>'
                    '<Representation id="good"><SegmentList>'
                    '<Initialization sourceURL="init.mp4"/><SegmentURL media="track.mp4"/>'
                    '</SegmentList></Representation></AdaptationSet></Period></MPD>')
                formats, _ = self.ie._parse_mpd_formats_and_subtitles(
                    doc, mpd_url='https://example.com/manifest.mpd', mpd_base_url='https://example.com/')
                self.assertEqual(len(formats), 1)
                self.assertEqual(formats[0]['format_id'], 'good')
                self.assertEqual(formats[0]['fragments'], [{'path': 'init.mp4'}, {'path': 'track.mp4'}])

    def test_parse_mpd_formats(self):
        _TEST_CASES = [
            (
                # https://github.com/ytdl-org/youtube-dl/issues/13919
                # Also tests duplicate representation ids, see
                # https://github.com/ytdl-org/youtube-dl/issues/15111
                'float_duration',
                'http://unknown/manifest.mpd',  # mpd_url
                None,  # mpd_base_url
                [{
                    'manifest_url': 'http://unknown/manifest.mpd',
                    'ext': 'm4a',
                    'format_id': '318597',
                    'format_note': 'DASH audio',
                    'protocol': 'http_dash_segments',
                    'acodec': 'mp4a.40.2',
                    'vcodec': 'none',
                    'tbr': 61.587,
                }, {
                    'manifest_url': 'http://unknown/manifest.mpd',
                    'ext': 'mp4',
                    'format_id': '318597',
                    'format_note': 'DASH video',
                    'protocol': 'http_dash_segments',
                    'acodec': 'none',
                    'vcodec': 'avc1.42001f',
                    'tbr': 318.597,
                    'width': 340,
                    'height': 192,
                }, {
                    'manifest_url': 'http://unknown/manifest.mpd',
                    'ext': 'mp4',
                    'format_id': '638590',
                    'format_note': 'DASH video',
                    'protocol': 'http_dash_segments',
                    'acodec': 'none',
                    'vcodec': 'avc1.42001f',
                    'tbr': 638.59,
                    'width': 512,
                    'height': 288,
                }, {
                    'manifest_url': 'http://unknown/manifest.mpd',
                    'ext': 'mp4',
                    'format_id': '1022565',
                    'format_note': 'DASH video',
                    'protocol': 'http_dash_segments',
                    'acodec': 'none',
                    'vcodec': 'avc1.4d001f',
                    'tbr': 1022.565,
                    'width': 688,
                    'height': 384,
                }, {
                    'manifest_url': 'http://unknown/manifest.mpd',
                    'ext': 'mp4',
                    'format_id': '2046506',
                    'format_note': 'DASH video',
                    'protocol': 'http_dash_segments',
                    'acodec': 'none',
                    'vcodec': 'avc1.4d001f',
                    'tbr': 2046.506,
                    'width': 1024,
                    'height': 576,
                }, {
                    'manifest_url': 'http://unknown/manifest.mpd',
                    'ext': 'mp4',
                    'format_id': '3998017',
                    'format_note': 'DASH video',
                    'protocol': 'http_dash_segments',
                    'acodec': 'none',
                    'vcodec': 'avc1.640029',
                    'tbr': 3998.017,
                    'width': 1280,
                    'height': 720,
                }, {
                    'manifest_url': 'http://unknown/manifest.mpd',
                    'ext': 'mp4',
                    'format_id': '5997485',
                    'format_note': 'DASH video',
                    'protocol': 'http_dash_segments',
                    'acodec': 'none',
                    'vcodec': 'avc1.640032',
                    'tbr': 5997.485,
                    'width': 1920,
                    'height': 1080,
                }],
                {},
            ), (
                # https://github.com/ytdl-org/youtube-dl/pull/14844
                'urls_only',
                'http://unknown/manifest.mpd',  # mpd_url
                None,  # mpd_base_url
                [{
                    'manifest_url': 'http://unknown/manifest.mpd',
                    'ext': 'mp4',
                    'format_id': 'h264_aac_144p_m4s',
                    'format_note': 'DASH video',
                    'protocol': 'http_dash_segments',
                    'acodec': 'mp4a.40.2',
                    'vcodec': 'avc3.42c01e',
                    'tbr': 200,
                    'width': 256,
                    'height': 144,
                }, {
                    'manifest_url': 'http://unknown/manifest.mpd',
                    'ext': 'mp4',
                    'format_id': 'h264_aac_240p_m4s',
                    'format_note': 'DASH video',
                    'protocol': 'http_dash_segments',
                    'acodec': 'mp4a.40.2',
                    'vcodec': 'avc3.42c01e',
                    'tbr': 400,
                    'width': 424,
                    'height': 240,
                }, {
                    'manifest_url': 'http://unknown/manifest.mpd',
                    'ext': 'mp4',
                    'format_id': 'h264_aac_360p_m4s',
                    'format_note': 'DASH video',
                    'protocol': 'http_dash_segments',
                    'acodec': 'mp4a.40.2',
                    'vcodec': 'avc3.42c01e',
                    'tbr': 800,
                    'width': 640,
                    'height': 360,
                }, {
                    'manifest_url': 'http://unknown/manifest.mpd',
                    'ext': 'mp4',
                    'format_id': 'h264_aac_480p_m4s',
                    'format_note': 'DASH video',
                    'protocol': 'http_dash_segments',
                    'acodec': 'mp4a.40.2',
                    'vcodec': 'avc3.42c01e',
                    'tbr': 1200,
                    'width': 856,
                    'height': 480,
                }, {
                    'manifest_url': 'http://unknown/manifest.mpd',
                    'ext': 'mp4',
                    'format_id': 'h264_aac_576p_m4s',
                    'format_note': 'DASH video',
                    'protocol': 'http_dash_segments',
                    'acodec': 'mp4a.40.2',
                    'vcodec': 'avc3.42c01e',
                    'tbr': 1600,
                    'width': 1024,
                    'height': 576,
                }, {
                    'manifest_url': 'http://unknown/manifest.mpd',
                    'ext': 'mp4',
                    'format_id': 'h264_aac_720p_m4s',
                    'format_note': 'DASH video',
                    'protocol': 'http_dash_segments',
                    'acodec': 'mp4a.40.2',
                    'vcodec': 'avc3.42c01e',
                    'tbr': 2400,
                    'width': 1280,
                    'height': 720,
                }, {
                    'manifest_url': 'http://unknown/manifest.mpd',
                    'ext': 'mp4',
                    'format_id': 'h264_aac_1080p_m4s',
                    'format_note': 'DASH video',
                    'protocol': 'http_dash_segments',
                    'acodec': 'mp4a.40.2',
                    'vcodec': 'avc3.42c01e',
                    'tbr': 4400,
                    'width': 1920,
                    'height': 1080,
                }],
                {},
            ), (
                # https://github.com/ytdl-org/youtube-dl/issues/20346
                # Media considered unfragmented even though it contains
                # Initialization tag
                'unfragmented',
                'https://v.redd.it/hw1x7rcg7zl21/DASHPlaylist.mpd',  # mpd_url
                'https://v.redd.it/hw1x7rcg7zl21',  # mpd_base_url
                [{
                    'url': 'https://v.redd.it/hw1x7rcg7zl21/audio',
                    'manifest_url': 'https://v.redd.it/hw1x7rcg7zl21/DASHPlaylist.mpd',
                    'ext': 'm4a',
                    'format_id': 'AUDIO-1',
                    'format_note': 'DASH audio',
                    'container': 'm4a_dash',
                    'acodec': 'mp4a.40.2',
                    'vcodec': 'none',
                    'tbr': 129.87,
                    'asr': 48000,

                }, {
                    'url': 'https://v.redd.it/hw1x7rcg7zl21/DASH_240',
                    'manifest_url': 'https://v.redd.it/hw1x7rcg7zl21/DASHPlaylist.mpd',
                    'ext': 'mp4',
                    'format_id': 'VIDEO-2',
                    'format_note': 'DASH video',
                    'container': 'mp4_dash',
                    'acodec': 'none',
                    'vcodec': 'avc1.4d401e',
                    'tbr': 608.0,
                    'width': 240,
                    'height': 240,
                    'fps': 30,
                }, {
                    'url': 'https://v.redd.it/hw1x7rcg7zl21/DASH_360',
                    'manifest_url': 'https://v.redd.it/hw1x7rcg7zl21/DASHPlaylist.mpd',
                    'ext': 'mp4',
                    'format_id': 'VIDEO-1',
                    'format_note': 'DASH video',
                    'container': 'mp4_dash',
                    'acodec': 'none',
                    'vcodec': 'avc1.4d401e',
                    'tbr': 804.261,
                    'width': 360,
                    'height': 360,
                    'fps': 30,
                }],
                {},
            ), (
                'subtitles',
                'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/manifest.mpd',
                'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/',
                [{
                    'format_id': 'audio=128001',
                    'manifest_url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/manifest.mpd',
                    'ext': 'm4a',
                    'tbr': 128.001,
                    'asr': 48000,
                    'format_note': 'DASH audio',
                    'container': 'm4a_dash',
                    'vcodec': 'none',
                    'acodec': 'mp4a.40.2',
                    'url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/manifest.mpd',
                    'fragment_base_url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/dash/',
                    'protocol': 'http_dash_segments',
                    'audio_ext': 'm4a',
                    'video_ext': 'none',
                    'abr': 128.001,
                }, {
                    'format_id': 'video=100000',
                    'manifest_url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/manifest.mpd',
                    'ext': 'mp4',
                    'width': 336,
                    'height': 144,
                    'tbr': 100,
                    'format_note': 'DASH video',
                    'container': 'mp4_dash',
                    'vcodec': 'avc1.4D401F',
                    'acodec': 'none',
                    'url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/manifest.mpd',
                    'fragment_base_url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/dash/',
                    'protocol': 'http_dash_segments',
                    'video_ext': 'mp4',
                    'audio_ext': 'none',
                    'vbr': 100,
                }, {
                    'format_id': 'video=326000',
                    'manifest_url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/manifest.mpd',
                    'ext': 'mp4',
                    'width': 562,
                    'height': 240,
                    'tbr': 326,
                    'format_note': 'DASH video',
                    'container': 'mp4_dash',
                    'vcodec': 'avc1.4D401F',
                    'acodec': 'none',
                    'url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/manifest.mpd',
                    'fragment_base_url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/dash/',
                    'protocol': 'http_dash_segments',
                    'video_ext': 'mp4',
                    'audio_ext': 'none',
                    'vbr': 326,
                }, {
                    'format_id': 'video=698000',
                    'manifest_url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/manifest.mpd',
                    'ext': 'mp4',
                    'width': 844,
                    'height': 360,
                    'tbr': 698,
                    'format_note': 'DASH video',
                    'container': 'mp4_dash',
                    'vcodec': 'avc1.4D401F',
                    'acodec': 'none',
                    'url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/manifest.mpd',
                    'fragment_base_url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/dash/',
                    'protocol': 'http_dash_segments',
                    'video_ext': 'mp4',
                    'audio_ext': 'none',
                    'vbr': 698,
                }, {
                    'format_id': 'video=1493000',
                    'manifest_url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/manifest.mpd',
                    'ext': 'mp4',
                    'width': 1126,
                    'height': 480,
                    'tbr': 1493,
                    'format_note': 'DASH video',
                    'container': 'mp4_dash',
                    'vcodec': 'avc1.4D401F',
                    'acodec': 'none',
                    'url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/manifest.mpd',
                    'fragment_base_url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/dash/',
                    'protocol': 'http_dash_segments',
                    'video_ext': 'mp4',
                    'audio_ext': 'none',
                    'vbr': 1493,
                }, {
                    'format_id': 'video=4482000',
                    'manifest_url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/manifest.mpd',
                    'ext': 'mp4',
                    'width': 1688,
                    'height': 720,
                    'tbr': 4482,
                    'format_note': 'DASH video',
                    'container': 'mp4_dash',
                    'vcodec': 'avc1.4D401F',
                    'acodec': 'none',
                    'url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/manifest.mpd',
                    'fragment_base_url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/dash/',
                    'protocol': 'http_dash_segments',
                    'video_ext': 'mp4',
                    'audio_ext': 'none',
                    'vbr': 4482,
                }],
                {
                    'en': [
                        {
                            'ext': 'mp4',
                            'manifest_url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/manifest.mpd',
                            'url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/manifest.mpd',
                            'fragment_base_url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/dash/',
                            'protocol': 'http_dash_segments',
                        },
                    ],
                },
            ), (
                # SCTE 214 supplemental codecs (e.g. Dolby AV1)
                # Based on unfragmented.mpd with scte214:supplementalCodecs on VIDEO-1 only
                'supplemental_codecs',
                'https://v.redd.it/hw1x7rcg7zl21/DASHPlaylist.mpd',  # mpd_url
                'https://v.redd.it/hw1x7rcg7zl21',  # mpd_base_url
                [{
                    'url': 'https://v.redd.it/hw1x7rcg7zl21/audio',
                    'manifest_url': 'https://v.redd.it/hw1x7rcg7zl21/DASHPlaylist.mpd',
                    'ext': 'm4a',
                    'format_id': 'AUDIO-1',
                    'format_note': 'DASH audio',
                    'container': 'm4a_dash',
                    'acodec': 'mp4a.40.2',
                    'vcodec': 'none',
                    'tbr': 129.87,
                    'asr': 48000,
                }, {
                    'url': 'https://v.redd.it/hw1x7rcg7zl21/DASH_240',
                    'manifest_url': 'https://v.redd.it/hw1x7rcg7zl21/DASHPlaylist.mpd',
                    'ext': 'mp4',
                    'format_id': 'VIDEO-2',
                    'format_note': 'DASH video',
                    'container': 'mp4_dash',
                    'acodec': 'none',
                    'vcodec': 'avc1.4d401e',
                    'tbr': 608.0,
                    'width': 240,
                    'height': 240,
                    'fps': 30,
                }, {
                    'url': 'https://v.redd.it/hw1x7rcg7zl21/DASH_360',
                    'manifest_url': 'https://v.redd.it/hw1x7rcg7zl21/DASHPlaylist.mpd',
                    'ext': 'mp4',
                    'format_id': 'VIDEO-1',
                    'format_note': 'DASH video, dav1.10.02',
                    'container': 'mp4_dash',
                    'acodec': 'none',
                    'vcodec': 'avc1.4d401e',
                    'tbr': 804.261,
                    'width': 360,
                    'height': 360,
                    'fps': 30,
                }],
                {},
            ),
        ]

        for mpd_file, mpd_url, mpd_base_url, expected_formats, expected_subtitles in _TEST_CASES:
            with open(f'./test/testdata/mpd/{mpd_file}.mpd', encoding='utf-8') as f:
                formats, subtitles = self.ie._parse_mpd_formats_and_subtitles(
                    xml.etree.ElementTree.fromstring(f.read()),
                    mpd_base_url=mpd_base_url, mpd_url=mpd_url)
                self.ie._sort_formats(formats)
                expect_value(self, formats, expected_formats, None)
                expect_value(self, subtitles, expected_subtitles, None)

    def test_parse_mpd_frame_rate(self):
        mpd = '''
            <MPD xmlns="urn:mpeg:dash:schema:mpd:2011">
                <Period>
                    <AdaptationSet mimeType="video/mp4" frameRate="{frame_rate}">
                        <Representation id="v" bandwidth="100000">
                            <BaseURL>https://example.com/video.mp4</BaseURL>
                        </Representation>
                    </AdaptationSet>
                </Period>
            </MPD>
        '''
        for frame_rate, expected in (
            ('30', 30),
            ('30000/1001', 30000 / 1001),
            ('30/1', 30),
            ('0/1', 0),
            ('30/0', None),
            ('30/1/2', None),
            ('', None),
        ):
            with self.subTest(frame_rate=frame_rate):
                mpd_doc = xml.etree.ElementTree.fromstring(mpd.format(frame_rate=frame_rate))
                formats, _ = self.ie._parse_mpd_formats_and_subtitles(mpd_doc)
                self.assertEqual(formats[0]['fps'], expected)

    def test_parse_ism_formats(self):
        _TEST_CASES = [
            (
                'sintel',
                'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/Manifest',
                [{
                    'format_id': 'audio-128',
                    'url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/Manifest',
                    'manifest_url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/Manifest',
                    'ext': 'isma',
                    'tbr': 128,
                    'asr': 48000,
                    'vcodec': 'none',
                    'acodec': 'AACL',
                    'protocol': 'ism',
                    'audio_channels': 2,
                    '_download_params': {
                        'stream_type': 'audio',
                        'duration': 8880746666,
                        'timescale': 10000000,
                        'width': 0,
                        'height': 0,
                        'fourcc': 'AACL',
                        'codec_private_data': '1190',
                        'sampling_rate': 48000,
                        'channels': 2,
                        'bits_per_sample': 16,
                        'nal_unit_length_field': 4,
                    },
                }, {
                    'format_id': 'video-100',
                    'url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/Manifest',
                    'manifest_url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/Manifest',
                    'ext': 'ismv',
                    'width': 336,
                    'height': 144,
                    'tbr': 100,
                    'vcodec': 'AVC1',
                    'acodec': 'none',
                    'protocol': 'ism',
                    '_download_params': {
                        'stream_type': 'video',
                        'duration': 8880746666,
                        'timescale': 10000000,
                        'width': 336,
                        'height': 144,
                        'fourcc': 'AVC1',
                        'codec_private_data': '00000001674D401FDA0544EFFC2D002CBC40000003004000000C03C60CA80000000168EF32C8',
                        'channels': 2,
                        'bits_per_sample': 16,
                        'nal_unit_length_field': 4,
                    },
                }, {
                    'format_id': 'video-326',
                    'url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/Manifest',
                    'manifest_url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/Manifest',
                    'ext': 'ismv',
                    'width': 562,
                    'height': 240,
                    'tbr': 326,
                    'vcodec': 'AVC1',
                    'acodec': 'none',
                    'protocol': 'ism',
                    '_download_params': {
                        'stream_type': 'video',
                        'duration': 8880746666,
                        'timescale': 10000000,
                        'width': 562,
                        'height': 240,
                        'fourcc': 'AVC1',
                        'codec_private_data': '00000001674D401FDA0241FE23FFC3BC83BA44000003000400000300C03C60CA800000000168EF32C8',
                        'channels': 2,
                        'bits_per_sample': 16,
                        'nal_unit_length_field': 4,
                    },
                }, {
                    'format_id': 'video-698',
                    'url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/Manifest',
                    'manifest_url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/Manifest',
                    'ext': 'ismv',
                    'width': 844,
                    'height': 360,
                    'tbr': 698,
                    'vcodec': 'AVC1',
                    'acodec': 'none',
                    'protocol': 'ism',
                    '_download_params': {
                        'stream_type': 'video',
                        'duration': 8880746666,
                        'timescale': 10000000,
                        'width': 844,
                        'height': 360,
                        'fourcc': 'AVC1',
                        'codec_private_data': '00000001674D401FDA0350BFB97FF06AF06AD1000003000100000300300F1832A00000000168EF32C8',
                        'channels': 2,
                        'bits_per_sample': 16,
                        'nal_unit_length_field': 4,
                    },
                }, {
                    'format_id': 'video-1493',
                    'url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/Manifest',
                    'manifest_url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/Manifest',
                    'ext': 'ismv',
                    'width': 1126,
                    'height': 480,
                    'tbr': 1493,
                    'vcodec': 'AVC1',
                    'acodec': 'none',
                    'protocol': 'ism',
                    '_download_params': {
                        'stream_type': 'video',
                        'duration': 8880746666,
                        'timescale': 10000000,
                        'width': 1126,
                        'height': 480,
                        'fourcc': 'AVC1',
                        'codec_private_data': '00000001674D401FDA011C3DE6FFF0D890D871000003000100000300300F1832A00000000168EF32C8',
                        'channels': 2,
                        'bits_per_sample': 16,
                        'nal_unit_length_field': 4,
                    },
                }, {
                    'format_id': 'video-4482',
                    'url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/Manifest',
                    'manifest_url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/Manifest',
                    'ext': 'ismv',
                    'width': 1688,
                    'height': 720,
                    'tbr': 4482,
                    'vcodec': 'AVC1',
                    'acodec': 'none',
                    'protocol': 'ism',
                    '_download_params': {
                        'stream_type': 'video',
                        'duration': 8880746666,
                        'timescale': 10000000,
                        'width': 1688,
                        'height': 720,
                        'fourcc': 'AVC1',
                        'codec_private_data': '00000001674D401FDA01A816F97FFC1ABC1AB440000003004000000C03C60CA80000000168EF32C8',
                        'channels': 2,
                        'bits_per_sample': 16,
                        'nal_unit_length_field': 4,
                    },
                }],
                {
                    'eng': [
                        {
                            'ext': 'ismt',
                            'protocol': 'ism',
                            'url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/Manifest',
                            'manifest_url': 'https://sdn-global-streaming-cache-3qsdn.akamaized.net/stream/3144/files/17/07/672975/3144-kZT4LWMQw6Rh7Kpd.ism/Manifest',
                            '_download_params': {
                                'stream_type': 'text',
                                'duration': 8880746666,
                                'timescale': 10000000,
                                'fourcc': 'TTML',
                                'codec_private_data': '',
                            },
                        },
                    ],
                },
            ),
            (
                'ec-3_test',
                'https://smstr01.dmm.t-online.de/smooth24/smoothstream_m1/streaming/sony/9221438342941275747/636887760842957027/25_km_h-Trailer-9221571562372022953_deu_20_1300k_HD_H_264_ISMV.ism/Manifest',
                [{
                    'format_id': 'audio_deu-127',
                    'url': 'https://smstr01.dmm.t-online.de/smooth24/smoothstream_m1/streaming/sony/9221438342941275747/636887760842957027/25_km_h-Trailer-9221571562372022953_deu_20_1300k_HD_H_264_ISMV.ism/Manifest',
                    'manifest_url': 'https://smstr01.dmm.t-online.de/smooth24/smoothstream_m1/streaming/sony/9221438342941275747/636887760842957027/25_km_h-Trailer-9221571562372022953_deu_20_1300k_HD_H_264_ISMV.ism/Manifest',
                    'ext': 'isma',
                    'tbr': 127,
                    'asr': 48000,
                    'vcodec': 'none',
                    'acodec': 'AACL',
                    'protocol': 'ism',
                    'language': 'deu',
                    'audio_channels': 2,
                    '_download_params': {
                        'stream_type': 'audio',
                        'duration': 370000000,
                        'timescale': 10000000,
                        'width': 0,
                        'height': 0,
                        'fourcc': 'AACL',
                        'language': 'deu',
                        'codec_private_data': '1190',
                        'sampling_rate': 48000,
                        'channels': 2,
                        'bits_per_sample': 16,
                        'nal_unit_length_field': 4,
                    },
                }, {
                    'format_id': 'audio_deu_1-224',
                    'url': 'https://smstr01.dmm.t-online.de/smooth24/smoothstream_m1/streaming/sony/9221438342941275747/636887760842957027/25_km_h-Trailer-9221571562372022953_deu_20_1300k_HD_H_264_ISMV.ism/Manifest',
                    'manifest_url': 'https://smstr01.dmm.t-online.de/smooth24/smoothstream_m1/streaming/sony/9221438342941275747/636887760842957027/25_km_h-Trailer-9221571562372022953_deu_20_1300k_HD_H_264_ISMV.ism/Manifest',
                    'ext': 'isma',
                    'tbr': 224,
                    'asr': 48000,
                    'vcodec': 'none',
                    'acodec': 'EC-3',
                    'protocol': 'ism',
                    'language': 'deu',
                    'audio_channels': 6,
                    '_download_params': {
                        'stream_type': 'audio',
                        'duration': 370000000,
                        'timescale': 10000000,
                        'width': 0,
                        'height': 0,
                        'fourcc': 'EC-3',
                        'language': 'deu',
                        'codec_private_data': '00063F000000AF87FBA7022DFB42A4D405CD93843BDD0700200F00',
                        'sampling_rate': 48000,
                        'channels': 6,
                        'bits_per_sample': 16,
                        'nal_unit_length_field': 4,
                    },
                }, {
                    'format_id': 'video_deu-23',
                    'url': 'https://smstr01.dmm.t-online.de/smooth24/smoothstream_m1/streaming/sony/9221438342941275747/636887760842957027/25_km_h-Trailer-9221571562372022953_deu_20_1300k_HD_H_264_ISMV.ism/Manifest',
                    'manifest_url': 'https://smstr01.dmm.t-online.de/smooth24/smoothstream_m1/streaming/sony/9221438342941275747/636887760842957027/25_km_h-Trailer-9221571562372022953_deu_20_1300k_HD_H_264_ISMV.ism/Manifest',
                    'ext': 'ismv',
                    'width': 384,
                    'height': 216,
                    'tbr': 23,
                    'vcodec': 'AVC1',
                    'acodec': 'none',
                    'protocol': 'ism',
                    'language': 'deu',
                    '_download_params': {
                        'stream_type': 'video',
                        'duration': 370000000,
                        'timescale': 10000000,
                        'width': 384,
                        'height': 216,
                        'fourcc': 'AVC1',
                        'language': 'deu',
                        'codec_private_data': '000000016742C00CDB06077E5C05A808080A00000300020000030009C0C02EE0177CC6300F142AE00000000168CA8DC8',
                        'channels': 2,
                        'bits_per_sample': 16,
                        'nal_unit_length_field': 4,
                    },
                }, {
                    'format_id': 'video_deu-403',
                    'url': 'https://smstr01.dmm.t-online.de/smooth24/smoothstream_m1/streaming/sony/9221438342941275747/636887760842957027/25_km_h-Trailer-9221571562372022953_deu_20_1300k_HD_H_264_ISMV.ism/Manifest',
                    'manifest_url': 'https://smstr01.dmm.t-online.de/smooth24/smoothstream_m1/streaming/sony/9221438342941275747/636887760842957027/25_km_h-Trailer-9221571562372022953_deu_20_1300k_HD_H_264_ISMV.ism/Manifest',
                    'ext': 'ismv',
                    'width': 400,
                    'height': 224,
                    'tbr': 403,
                    'vcodec': 'AVC1',
                    'acodec': 'none',
                    'protocol': 'ism',
                    'language': 'deu',
                    '_download_params': {
                        'stream_type': 'video',
                        'duration': 370000000,
                        'timescale': 10000000,
                        'width': 400,
                        'height': 224,
                        'fourcc': 'AVC1',
                        'language': 'deu',
                        'codec_private_data': '00000001674D4014E98323B602D4040405000003000100000300320F1429380000000168EAECF2',
                        'channels': 2,
                        'bits_per_sample': 16,
                        'nal_unit_length_field': 4,
                    },
                }, {
                    'format_id': 'video_deu-680',
                    'url': 'https://smstr01.dmm.t-online.de/smooth24/smoothstream_m1/streaming/sony/9221438342941275747/636887760842957027/25_km_h-Trailer-9221571562372022953_deu_20_1300k_HD_H_264_ISMV.ism/Manifest',
                    'manifest_url': 'https://smstr01.dmm.t-online.de/smooth24/smoothstream_m1/streaming/sony/9221438342941275747/636887760842957027/25_km_h-Trailer-9221571562372022953_deu_20_1300k_HD_H_264_ISMV.ism/Manifest',
                    'ext': 'ismv',
                    'width': 640,
                    'height': 360,
                    'tbr': 680,
                    'vcodec': 'AVC1',
                    'acodec': 'none',
                    'protocol': 'ism',
                    'language': 'deu',
                    '_download_params': {
                        'stream_type': 'video',
                        'duration': 370000000,
                        'timescale': 10000000,
                        'width': 640,
                        'height': 360,
                        'fourcc': 'AVC1',
                        'language': 'deu',
                        'codec_private_data': '00000001674D401EE981405FF2E02D4040405000000300100000030320F162D3800000000168EAECF2',
                        'channels': 2,
                        'bits_per_sample': 16,
                        'nal_unit_length_field': 4,
                    },
                }, {
                    'format_id': 'video_deu-1253',
                    'url': 'https://smstr01.dmm.t-online.de/smooth24/smoothstream_m1/streaming/sony/9221438342941275747/636887760842957027/25_km_h-Trailer-9221571562372022953_deu_20_1300k_HD_H_264_ISMV.ism/Manifest',
                    'manifest_url': 'https://smstr01.dmm.t-online.de/smooth24/smoothstream_m1/streaming/sony/9221438342941275747/636887760842957027/25_km_h-Trailer-9221571562372022953_deu_20_1300k_HD_H_264_ISMV.ism/Manifest',
                    'ext': 'ismv',
                    'width': 640,
                    'height': 360,
                    'tbr': 1253,
                    'vcodec': 'AVC1',
                    'acodec': 'none',
                    'protocol': 'ism',
                    'vbr': 1253,
                    'language': 'deu',
                    '_download_params': {
                        'stream_type': 'video',
                        'duration': 370000000,
                        'timescale': 10000000,
                        'width': 640,
                        'height': 360,
                        'fourcc': 'AVC1',
                        'language': 'deu',
                        'codec_private_data': '00000001674D401EE981405FF2E02D4040405000000300100000030320F162D3800000000168EAECF2',
                        'channels': 2,
                        'bits_per_sample': 16,
                        'nal_unit_length_field': 4,
                    },
                }, {
                    'format_id': 'video_deu-2121',
                    'url': 'https://smstr01.dmm.t-online.de/smooth24/smoothstream_m1/streaming/sony/9221438342941275747/636887760842957027/25_km_h-Trailer-9221571562372022953_deu_20_1300k_HD_H_264_ISMV.ism/Manifest',
                    'manifest_url': 'https://smstr01.dmm.t-online.de/smooth24/smoothstream_m1/streaming/sony/9221438342941275747/636887760842957027/25_km_h-Trailer-9221571562372022953_deu_20_1300k_HD_H_264_ISMV.ism/Manifest',
                    'ext': 'ismv',
                    'width': 768,
                    'height': 432,
                    'tbr': 2121,
                    'vcodec': 'AVC1',
                    'acodec': 'none',
                    'protocol': 'ism',
                    'language': 'deu',
                    '_download_params': {
                        'stream_type': 'video',
                        'duration': 370000000,
                        'timescale': 10000000,
                        'width': 768,
                        'height': 432,
                        'fourcc': 'AVC1',
                        'language': 'deu',
                        'codec_private_data': '00000001674D401EECA0601BD80B50101014000003000400000300C83C58B6580000000168E93B3C80',
                        'channels': 2,
                        'bits_per_sample': 16,
                        'nal_unit_length_field': 4,
                    },
                }, {
                    'format_id': 'video_deu-3275',
                    'url': 'https://smstr01.dmm.t-online.de/smooth24/smoothstream_m1/streaming/sony/9221438342941275747/636887760842957027/25_km_h-Trailer-9221571562372022953_deu_20_1300k_HD_H_264_ISMV.ism/Manifest',
                    'manifest_url': 'https://smstr01.dmm.t-online.de/smooth24/smoothstream_m1/streaming/sony/9221438342941275747/636887760842957027/25_km_h-Trailer-9221571562372022953_deu_20_1300k_HD_H_264_ISMV.ism/Manifest',
                    'ext': 'ismv',
                    'width': 1280,
                    'height': 720,
                    'tbr': 3275,
                    'vcodec': 'AVC1',
                    'acodec': 'none',
                    'protocol': 'ism',
                    'language': 'deu',
                    '_download_params': {
                        'stream_type': 'video',
                        'duration': 370000000,
                        'timescale': 10000000,
                        'width': 1280,
                        'height': 720,
                        'fourcc': 'AVC1',
                        'language': 'deu',
                        'codec_private_data': '00000001674D4020ECA02802DD80B501010140000003004000000C83C60C65800000000168E93B3C80',
                        'channels': 2,
                        'bits_per_sample': 16,
                        'nal_unit_length_field': 4,
                    },
                }, {
                    'format_id': 'video_deu-5300',
                    'url': 'https://smstr01.dmm.t-online.de/smooth24/smoothstream_m1/streaming/sony/9221438342941275747/636887760842957027/25_km_h-Trailer-9221571562372022953_deu_20_1300k_HD_H_264_ISMV.ism/Manifest',
                    'manifest_url': 'https://smstr01.dmm.t-online.de/smooth24/smoothstream_m1/streaming/sony/9221438342941275747/636887760842957027/25_km_h-Trailer-9221571562372022953_deu_20_1300k_HD_H_264_ISMV.ism/Manifest',
                    'ext': 'ismv',
                    'width': 1920,
                    'height': 1080,
                    'tbr': 5300,
                    'vcodec': 'AVC1',
                    'acodec': 'none',
                    'protocol': 'ism',
                    'language': 'deu',
                    '_download_params': {
                        'stream_type': 'video',
                        'duration': 370000000,
                        'timescale': 10000000,
                        'width': 1920,
                        'height': 1080,
                        'fourcc': 'AVC1',
                        'language': 'deu',
                        'codec_private_data': '00000001674D4028ECA03C0113F2E02D4040405000000300100000030320F18319600000000168E93B3C80',
                        'channels': 2,
                        'bits_per_sample': 16,
                        'nal_unit_length_field': 4,
                    },
                }, {
                    'format_id': 'video_deu-8079',
                    'url': 'https://smstr01.dmm.t-online.de/smooth24/smoothstream_m1/streaming/sony/9221438342941275747/636887760842957027/25_km_h-Trailer-9221571562372022953_deu_20_1300k_HD_H_264_ISMV.ism/Manifest',
                    'manifest_url': 'https://smstr01.dmm.t-online.de/smooth24/smoothstream_m1/streaming/sony/9221438342941275747/636887760842957027/25_km_h-Trailer-9221571562372022953_deu_20_1300k_HD_H_264_ISMV.ism/Manifest',
                    'ext': 'ismv',
                    'width': 1920,
                    'height': 1080,
                    'tbr': 8079,
                    'vcodec': 'AVC1',
                    'acodec': 'none',
                    'protocol': 'ism',
                    'language': 'deu',
                    '_download_params': {
                        'stream_type': 'video',
                        'duration': 370000000,
                        'timescale': 10000000,
                        'width': 1920,
                        'height': 1080,
                        'fourcc': 'AVC1',
                        'language': 'deu',
                        'codec_private_data': '00000001674D4028ECA03C0113F2E02D4040405000000300100000030320F18319600000000168E93B3C80',
                        'channels': 2,
                        'bits_per_sample': 16,
                        'nal_unit_length_field': 4,
                    },
                }],
                {},
            ),
        ]

        for ism_file, ism_url, expected_formats, expected_subtitles in _TEST_CASES:
            with open(f'./test/testdata/ism/{ism_file}.Manifest', encoding='utf-8') as f:
                formats, subtitles = self.ie._parse_ism_formats_and_subtitles(
                    xml.etree.ElementTree.fromstring(f.read()), ism_url=ism_url)
                self.ie._sort_formats(formats)
                expect_value(self, formats, expected_formats, None)
                expect_value(self, subtitles, expected_subtitles, None)

    def test_parse_f4m_formats(self):
        _TEST_CASES = [
            (
                # https://github.com/ytdl-org/youtube-dl/issues/14660
                'custom_base_url',
                'http://api.new.livestream.com/accounts/6115179/events/6764928/videos/144884262.f4m',
                [{
                    'manifest_url': 'http://api.new.livestream.com/accounts/6115179/events/6764928/videos/144884262.f4m',
                    'ext': 'flv',
                    'format_id': '2148',
                    'protocol': 'f4m',
                    'tbr': 2148,
                    'width': 1280,
                    'height': 720,
                }],
            ),
        ]

        for f4m_file, f4m_url, expected_formats in _TEST_CASES:
            with open(f'./test/testdata/f4m/{f4m_file}.f4m', encoding='utf-8') as f:
                formats = self.ie._parse_f4m_formats(
                    xml.etree.ElementTree.fromstring(f.read()),
                    f4m_url, None)
                self.ie._sort_formats(formats)
                expect_value(self, formats, expected_formats, None)

    def test_parse_xspf(self):
        _TEST_CASES = [
            (
                'foo_xspf',
                'https://example.org/src/foo_xspf.xspf',
                [{
                    'id': 'foo_xspf',
                    'title': 'Pandemonium',
                    'description': 'Visit http://bigbrother404.bandcamp.com',
                    'duration': 202.416,
                    'formats': [{
                        'manifest_url': 'https://example.org/src/foo_xspf.xspf',
                        'url': 'https://example.org/src/cd1/track%201.mp3',
                    }],
                }, {
                    'id': 'foo_xspf',
                    'title': 'Final Cartridge (Nichico Twelve Remix)',
                    'description': 'Visit http://bigbrother404.bandcamp.com',
                    'duration': 255.857,
                    'formats': [{
                        'manifest_url': 'https://example.org/src/foo_xspf.xspf',
                        'url': 'https://example.org/%E3%83%88%E3%83%A9%E3%83%83%E3%82%AF%E3%80%80%EF%BC%92.mp3',
                    }],
                }, {
                    'id': 'foo_xspf',
                    'title': 'Rebuilding Nightingale',
                    'description': 'Visit http://bigbrother404.bandcamp.com',
                    'duration': 287.915,
                    'formats': [{
                        'manifest_url': 'https://example.org/src/foo_xspf.xspf',
                        'url': 'https://example.org/src/track3.mp3',
                    }, {
                        'manifest_url': 'https://example.org/src/foo_xspf.xspf',
                        'url': 'https://example.com/track3.mp3',
                    }],
                }],
            ),
        ]

        for xspf_file, xspf_url, expected_entries in _TEST_CASES:
            with open(f'./test/testdata/xspf/{xspf_file}.xspf', encoding='utf-8') as f:
                entries = self.ie._parse_xspf(
                    xml.etree.ElementTree.fromstring(f.read()),
                    xspf_file, xspf_url=xspf_url, xspf_base_url=xspf_url)
                expect_value(self, entries, expected_entries, None)
                for i in range(len(entries)):
                    expect_dict(self, entries[i], expected_entries[i])

    def test_response_with_expected_status_returns_content(self):
        # Checks for mitigations against the effects of
        # <https://bugs.python.org/issue15002> that affect Python 3.4.1+, which
        # manifest as `_download_webpage`, `_download_xml`, `_download_json`,
        # or the underlying `_download_webpage_handle` returning no content
        # when a response matches `expected_status`.

        httpd = http.server.HTTPServer(
            ('127.0.0.1', 0), InfoExtractorTestRequestHandler)
        port = http_server_port(httpd)
        server_thread = threading.Thread(target=httpd.serve_forever)
        server_thread.daemon = True
        server_thread.start()

        content, _ = self.ie._download_webpage_handle(
            f'http://127.0.0.1:{port}/teapot', None,
            expected_status=TEAPOT_RESPONSE_STATUS)
        self.assertEqual(content, TEAPOT_RESPONSE_BODY)

    def test_search_nextjs_data(self):
        data = '<script id="__NEXT_DATA__" type="application/json">{"props":{}}</script>'
        self.assertEqual(self.ie._search_nextjs_data(data, None), {'props': {}})
        self.assertEqual(self.ie._search_nextjs_data('', None, fatal=False), {})
        self.assertEqual(self.ie._search_nextjs_data('', None, default=None), None)
        self.assertEqual(self.ie._search_nextjs_data('', None, default={}), {})
        with self.assertWarns(DeprecationWarning):
            self.assertEqual(self.ie._search_nextjs_data('', None, default='{}'), {})

    def test_search_nextjs_v13_data(self):
        HTML = R'''
            <script>(self.__next_f=self.__next_f||[]).push([0])</script>
            <script>self.__next_f.push([2,"0:[\"$\",\"$L0\",null,{\"do_not_add_this\":\"fail\"}]\n"])</script>
            <script>self.__next_f.push([1,"1:I[46975,[],\"HTTPAccessFallbackBoundary\"]\n2:I[32630,[\"8183\",\"static/chunks/8183-768193f6a9e33cdd.js\"]]\n"])</script>
            <script nonce="abc123">self.__next_f.push([1,"e:[false,[\"$\",\"div\",null,{\"children\":[\"$\",\"$L18\",null,{\"foo\":\"bar\"}]}],false]\n    "])</script>
            <script>self.__next_f.push([1,"2a:[[\"$\",\"div\",null,{\"className\":\"flex flex-col\",\"children\":[]}],[\"$\",\"$L16\",null,{\"meta\":{\"dateCreated\":1730489700,\"uuid\":\"40cac41d-8d29-4ef5-aa11-75047b9f0907\"}}]]\n"])</script>
            <script>self.__next_f.push([1,"df:[\"$undefined\",[\"$\",\"div\",null,{\"children\":[\"$\",\"$L17\",null,{}],\"do_not_include_this_field\":\"fail\"}],[\"$\",\"div\",null,{\"children\":[[\"$\",\"$L19\",null,{\"duplicated_field_name\":{\"x\":1}}],[\"$\",\"$L20\",null,{\"duplicated_field_name\":{\"y\":2}}]]}],\"$undefined\"]\n"])</script>
            <script>self.__next_f.push([3,"MzM6WyIkIiwiJEwzMiIsbnVsbCx7ImRlY29kZWQiOiJzdWNjZXNzIn1d"])</script>
            '''
        EXPECTED = {
            '18': {
                'foo': 'bar',
            },
            '16': {
                'meta': {
                    'dateCreated': 1730489700,
                    'uuid': '40cac41d-8d29-4ef5-aa11-75047b9f0907',
                },
            },
            '19': {
                'duplicated_field_name': {'x': 1},
            },
            '20': {
                'duplicated_field_name': {'y': 2},
            },
        }
        self.assertEqual(self.ie._search_nextjs_v13_data(HTML, None), EXPECTED)
        self.assertEqual(self.ie._search_nextjs_v13_data('', None, fatal=False), {})
        self.assertEqual(self.ie._search_nextjs_v13_data(None, None, fatal=False), {})

    def test_search_nuxt_json(self):
        HTML_TMPL = '<script data-ssr="true" id="__NUXT_DATA__" type="application/json">[{}]</script>'
        VALID_DATA = '''
            ["ShallowReactive",1],
            {"data":2,"state":21,"once":25,"_errors":28,"_server_errors":30},
            ["ShallowReactive",3],
            {"$abcdef123456":4},
            {"podcast":5,"activeEpisodeData":7},
            {"podcast":6,"seasons":14},
            {"title":10,"id":11},
            ["Reactive",8],
            {"episode":9,"creators":18,"empty_list":20},
            {"title":12,"id":13,"refs":34,"empty_refs":35},
            "Series Title",
            "podcast-id-01",
            "Episode Title",
            "episode-id-99",
            [15,16,17],
            1,
            2,
            3,
            [19],
            "Podcast Creator",
            [],
            {"$ssite-config":22},
            {"env":23,"name":24,"map":26,"numbers":14},
            "production",
            "podcast-website",
            ["Set"],
            ["Reactive",27],
            ["Map"],
            ["ShallowReactive",29],
            {},
            ["NuxtError",31],
            {"status":32,"message":33},
            503,
            "Service Unavailable",
            [36,37],
            [38,39],
            ["Ref",40],
            ["ShallowRef",41],
            ["EmptyRef",42],
            ["EmptyShallowRef",43],
            "ref",
            "shallow_ref",
            "{\\"ref\\":1}",
            "{\\"shallow_ref\\":2}"
        '''
        PAYLOAD = {
            'data': {
                '$abcdef123456': {
                    'podcast': {
                        'podcast': {
                            'title': 'Series Title',
                            'id': 'podcast-id-01',
                        },
                        'seasons': [1, 2, 3],
                    },
                    'activeEpisodeData': {
                        'episode': {
                            'title': 'Episode Title',
                            'id': 'episode-id-99',
                            'refs': ['ref', 'shallow_ref'],
                            'empty_refs': [{'ref': 1}, {'shallow_ref': 2}],
                        },
                        'creators': ['Podcast Creator'],
                        'empty_list': [],
                    },
                },
            },
            'state': {
                '$ssite-config': {
                    'env': 'production',
                    'name': 'podcast-website',
                    'map': [],
                    'numbers': [1, 2, 3],
                },
            },
            'once': [],
            '_errors': {},
            '_server_errors': {
                'status': 503,
                'message': 'Service Unavailable',
            },
        }
        PARTIALLY_INVALID = [(
            '''
            {"data":1},
            {"invalid_raw_list":2},
            [15,16,17]
            ''',
            {'data': {'invalid_raw_list': [None, None, None]}},
        ), (
            '''
            {"data":1},
            ["EmptyRef",2],
            "not valid JSON"
            ''',
            {'data': None},
        ), (
            '''
            {"data":1},
            ["EmptyShallowRef",2],
            "not valid JSON"
            ''',
            {'data': None},
        )]
        INVALID = [
            '''
                []
            ''',
            '''
                ["unsupported",1],
                {"data":2},
                {}
            ''',
        ]
        DEFAULT = object()

        self.assertEqual(self.ie._search_nuxt_json(HTML_TMPL.format(VALID_DATA), None), PAYLOAD)
        self.assertEqual(self.ie._search_nuxt_json('', None, fatal=False), {})
        self.assertIs(self.ie._search_nuxt_json('', None, default=DEFAULT), DEFAULT)

        for data, expected in PARTIALLY_INVALID:
            self.assertEqual(
                self.ie._search_nuxt_json(HTML_TMPL.format(data), None, fatal=False), expected)

        for data in INVALID:
            self.assertIs(
                self.ie._search_nuxt_json(HTML_TMPL.format(data), None, default=DEFAULT), DEFAULT)


class TestInfoExtractorNetwork(unittest.TestCase):
    def setUp(self, /):
        self.httpd = http.server.HTTPServer(
            ('127.0.0.1', 0), InfoExtractorTestRequestHandler)
        self.port = http_server_port(self.httpd)

        self.server_thread = threading.Thread(target=self.httpd.serve_forever)
        self.server_thread.daemon = True
        self.server_thread.start()

        self.called = False

        def require_warning(*args, **kwargs):
            self.called = True

        self.ydl = FakeYDL()
        self.ydl.report_warning = require_warning
        self.ie = DummyIE(self.ydl)

    def tearDown(self, /):
        self.ydl.close()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.server_thread.join(1)

    def test_extract_m3u8_formats(self):
        formats, subtitles = self.ie._extract_m3u8_formats_and_subtitles(
            f'http://127.0.0.1:{self.port}/bipbop.m3u8', None, fatal=False)
        self.assertFalse(self.called)
        self.assertTrue(formats)
        self.assertTrue(subtitles)

    def test_extract_m3u8_formats_warning(self):
        formats, subtitles = self.ie._extract_m3u8_formats_and_subtitles(
            f'http://127.0.0.1:{self.port}/fake.m3u8', None, fatal=False)
        self.assertTrue(self.called, 'Warning was not issued for binary m3u8 file')
        self.assertFalse(formats)
        self.assertFalse(subtitles)


if __name__ == '__main__':
    unittest.main()
