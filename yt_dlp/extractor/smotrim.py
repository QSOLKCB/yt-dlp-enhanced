import re

from .common import InfoExtractor
from ..utils import (
    clean_html,
    determine_ext,
    extract_attributes,
    int_or_none,
    parse_iso8601,
    str_or_none,
    unescapeHTML,
    url_or_none,
    urljoin,
)
from ..utils.traversal import (
    find_element,
    find_elements,
    require,
    traverse_obj,
)


class SmotrimBaseIE(InfoExtractor):
    _BASE_URL = 'https://smotrim.ru'
    _GEO_BYPASS = False
    _GEO_COUNTRIES = ['RU']

    def _entries(self, years, playlist_id):
        for year in years:
            year_page = self._download_webpage(
                f'{self._BASE_URL}/brand/{playlist_id}/year-{year}', playlist_id)
            for link in self._extract_episode_links(year_page):
                yield self.url_result(urljoin(self._BASE_URL, link))

    def _extract_from_smotrim_api(self, typ, item_id):
        media = self._download_json(
            f'https://player-api.smotrim.ru/api/v1/{typ}/{item_id}', item_id)['data']
        if traverse_obj(media, ('locked', {bool})):
            self.raise_login_required()
        if error_msg := traverse_obj(media, ('errors', {clean_html})):
            self.raise_geo_restricted(error_msg, countries=self._GEO_COUNTRIES)

        webpage_url = f'{self._BASE_URL}/{typ}/{item_id}'
        webpage = self._download_webpage(webpage_url, item_id)
        common = {
            'thumbnail': self._html_search_meta(['og:image', 'twitter:image'], webpage, default=None),
            **traverse_obj(media, {
                'id': ('publicId', {str_or_none}),
                'title': ('episode', 'title', {clean_html}, filter),
                'season_number': ('episode', 'season', 'number', {int_or_none}),
                'series': ('brand', 'title', {clean_html}, filter),
                'series_id': ('brand', 'id', {str_or_none}),
                'duration': ('duration', {int_or_none}),
                'timestamp': ('episode', 'airDate', {parse_iso8601}),
            }),
        }

        if typ == 'audio':
            bookmark = self._search_json(
                r'class="bookmark"[^>]+value\s*=\s*"', webpage,
                'bookmark', item_id, default={}, transform_source=unescapeHTML)

            metadata = {
                'vcodec': 'none',
                **common,
                **traverse_obj(media, {
                    'ext': ('streams', 'mp3', {determine_ext(default_ext='mp3')}),
                    'url': ('streams', 'mp3', {url_or_none}),
                    'thumbnail': ('brand', 'poster', 'large', {url_or_none}),
                }),
                **traverse_obj(bookmark, {
                    'title': ('subtitle', {clean_html}),
                    'timestamp': ('published', {parse_iso8601}),
                }),
            }
        elif typ == 'channel':
            formats, subtitles = [], {}
            # TODO: Are there cases where there is no m3u8_url?
            if m3u8_url := traverse_obj(media, ('streams', 'm3u8', {url_or_none})):
                formats, subtitles = self._extract_m3u8_formats_and_subtitles(
                    m3u8_url, item_id, 'mp4', m3u8_id='hls', live=True, fatal=False)
            metadata = {
                'formats': formats,
                'subtitles': subtitles,
                **common,
                **traverse_obj(media, {
                    'id': ('id', {str_or_none}, filter),
                    'title': ('title', {clean_html}, filter),
                    'ext': ('streams', 'm3u8', {determine_ext(default_ext='m3u8')}),
                    'url': ('streams', 'm3u8', {url_or_none}),
                    'channel_id': ('id', {str_or_none}, filter),
                    'thumbnail': ('splash', 'large', {url_or_none}),
                }),
            }
        elif typ == 'audio-live':
            metadata = {
                'ext': 'mp3',
                'url': traverse_obj(media, ('source', 'auto', {url_or_none})),
                'vcodec': 'none',
                **common,
            }
        else:
            formats, subtitles = [], {}

            if m3u8_url := traverse_obj(media, ('streams', 'm3u8', {url_or_none})):
                formats, subtitles = self._extract_m3u8_formats_and_subtitles(
                    m3u8_url, item_id, 'mp4', m3u8_id='hls', fatal=False)

            metadata = {
                'formats': formats,
                'subtitles': subtitles,
                **self._search_json_ld(webpage, item_id),
                **common,
            }

        return {
            'age_limit': traverse_obj(media, ('ageRestriction', {int_or_none})),
            'is_live': typ in ('audio-live', 'live', 'channel'),
            'tags': traverse_obj(webpage, (
                {find_elements(cls='tags-list__link')}, ..., {clean_html}, filter, all, filter)),
            'webpage_url': webpage_url,
            **metadata,
        }


class SmotrimIE(SmotrimBaseIE):
    IE_NAME = 'smotrim'
    _VALID_URL = r'(?:https?:)?//(?:(?:player|www)\.)?smotrim\.ru(?:/iframe)?/video(?:/id)?/(?P<id>\d+)'
    _EMBED_REGEX = [fr'<iframe\b[^>]+\bsrc=["\'](?P<url>{_VALID_URL})']
    _TESTS = [{
        'url': 'https://smotrim.ru/video/1539617',
        'info_dict': {
            'id': '1539617',
            'ext': 'mp4',
            'title': 'Урок №16',
            'duration': 2631,
            'series': 'Полиглот. Китайский с нуля за 16 часов!',
            'series_id': '60562',
            'thumbnail': r're:https?://cdn\.smotrim\.ru/.+\.(?:jpg|png)',
            'timestamp': 1466771100,
            'upload_date': '20160624',
            'age_limit': 12,
            'season': 'Season 2016',
            'season_number': 2016,
        },
    }, {
        'url': 'https://player.smotrim.ru/iframe/video/id/6057269',
        'info_dict': {
            'id': '6057269',
            'ext': 'mp4',
            'title': '«На белом покрывале января»',
            'age_limit': 16,
            'description': 'md5:5117191fe799a5844421aef14195f1cb',
            'duration': 835,
            'series': 'Вирус попсы',
            'series_id': '75607',
            'thumbnail': r're:https?://cdn\.smotrim\.ru/.+\.(?:jpg|png)',
            'timestamp': 1786092300,
            'upload_date': '20260807',
            'webpage_url': 'https://smotrim.ru/video/6057269',
            'season': 'Season 1',
            'season_number': 1,
        },
    }]
    _WEBPAGE_TESTS = [{
        'url': 'https://www.vesti.ru/article/4642878',
        'info_dict': {
            'id': '3007209',
            'ext': 'mp4',
            'title': 'Эфир от 08.08.2025',
            'description': 'md5:3a7837c8b737a41aa148cb8df9e54e50',
            'duration': 265,
            'series': 'Вести. Дежурная часть',
            'series_id': '5204',
            'thumbnail': r're:https?://cdn\.smotrim\.ru/.+\.(?:jpg|png)',
            'timestamp': 1754677800,
            'upload_date': '20250808',
            'webpage_url': 'https://smotrim.ru/video/3007209',
            'age_limit': 12,
            'season': 'Season 2025',
            'season_number': 2025,
        },
    }]

    def _real_extract(self, url):
        video_id = self._match_id(url)

        return self._extract_from_smotrim_api('video', video_id)


class SmotrimAudioIE(SmotrimBaseIE):
    IE_NAME = 'smotrim:audio'
    _VALID_URL = r'https?://(?:(?:player|www)\.)?smotrim\.ru(?:/iframe)?/audio(?:/id)?/(?P<id>\d+)'
    _TESTS = [{
        'url': 'https://smotrim.ru/audio/2573986',
        'md5': 'e28d94c20da524e242b2d00caef41a8e',
        'info_dict': {
            'id': '2573986',
            'ext': 'mp3',
            'title': 'Радиоспектакль',
            'duration': 3072,
            'series': 'Морис Леблан. Арсен Люпен, джентльмен-грабитель',
            'series_id': '66461',
            'thumbnail': r're:https?://cdn\.smotrim\.ru/.+\.(?:jpg|png)',
            'timestamp': 1624884358,
            'upload_date': '20210628',
            'age_limit': 12,
        },
    }, {
        'url': 'https://player.smotrim.ru/iframe/audio/id/2860468',
        'md5': '5a6bc1fa24c7142958be1ad9cfae58a8',
        'info_dict': {
            'id': '2860468',
            'ext': 'mp3',
            'title': 'Колобок и музыкальная игра "Терем-теремок"',
            'duration': 1501,
            'series': 'Весёлый колобок',
            'series_id': '68880',
            'thumbnail': r're:https?://cdn\.smotrim\.ru/.+\.(?:jpg|png)',
            'timestamp': 1755925800,
            'upload_date': '20250823',
            'webpage_url': 'https://smotrim.ru/audio/2860468',
            'age_limit': 12,
            'season': 'Season 2025',
            'season_number': 2025,
        },
    }]

    def _real_extract(self, url):
        audio_id = self._match_id(url)

        return self._extract_from_smotrim_api('audio', audio_id)


class SmotrimLiveIE(SmotrimBaseIE):
    IE_NAME = 'smotrim:live'
    _VALID_URL = r'''(?x:
        (?:https?:)?//
            (?:(?:(?:test)?player|www)\.)?
            (?:
                smotrim\.ru|
                vgtrk\.com
            )
            (?:/iframe)?/
            (?P<type>
                channel|
                (?:audio-)?live
            )
            (?:/u?id)?/(?P<id>[\da-f-]+)
    )'''
    _EMBED_REGEX = [fr'<iframe\b[^>]+\bsrc=["\'](?P<url>{_VALID_URL})']
    _TESTS = [{
        'url': 'https://smotrim.ru/channel/76',
        'info_dict': {
            'id': '76',
            'ext': 'mp4',
            'title': str,
            'channel_id': '76',
            'display_id': '76',
            'live_status': 'is_live',
            'thumbnail': r're:https?://cdn\.smotrim\.ru/.+\.(?:jpg|png)',
        },
        'params': {'skip_download': 'Livestream'},
    }, {
        # Radio
        'url': 'https://smotrim.ru/channel/81',
        'info_dict': {
            'id': '81',
            'ext': 'mp4',
            'title': str,
            'channel_id': '81',
            'live_status': 'is_live',
            'thumbnail': r're:https?://cdn\.smotrim\.ru/.+\.(?:jpg|png)',
        },
        'params': {'skip_download': 'Livestream'},
    }, {
        # Sometimes geo-restricted to Russia
        'url': 'https://player.smotrim.ru/iframe/live/uid/381308c7-a066-4c4f-9656-83e2e792a7b4',
        'info_dict': {
            'id': '4',
            'ext': 'mp4',
            'title': str,
            'channel_id': '4',
            'display_id': '381308c7-a066-4c4f-9656-83e2e792a7b4',
            'live_status': 'is_live',
            'thumbnail': r're:https?://cdn\.smotrim\.ru/.+\.(?:jpg|png)',
            'webpage_url': 'https://smotrim.ru/channel/4',
        },
        'params': {'skip_download': 'Livestream'},
    }, {
        'url': 'https://smotrim.ru/live/19201',
        'only_matching': True,
    }, {
        'url': 'https://player.smotrim.ru/iframe/audio-live/id/81',
        'only_matching': True,
    }, {
        'url': 'https://testplayer.vgtrk.com/iframe/live/id/19201',
        'only_matching': True,
    }]

    def _real_extract(self, url):
        typ, display_id = self._match_valid_url(url).group('type', 'id')
        video_id = display_id

        if typ == 'live':
            if re.fullmatch(r'[0-9]+', display_id):
                url = self._request_webpage(url, display_id).url
                typ = self._match_valid_url(url).group('type')
            else:
                channel_map = self._download_json(
                    'https://player.smotrim.ru/uuid_channel_map.json', display_id)

                video_id = traverse_obj(channel_map, (
                    lambda _, v: v['UUID'] == display_id, 'CHANNEL_ID',
                    {str_or_none}, any, {require('channel ID')}))
                typ = 'channel'

        return {
            'display_id': display_id,
            **self._extract_from_smotrim_api(typ, video_id),
        }


class SmotrimPlaylistIE(SmotrimBaseIE):
    IE_NAME = 'smotrim:playlist'
    _PAGE_SIZE = 15
    _VALID_URL = r'https?://smotrim\.ru/(?P<type>brand|podcast)/(?P<id>\d+)/?(?P<season>[\w-]+)?'
    _TESTS = [{
        # Video
        'url': 'https://smotrim.ru/brand/64356',
        'info_dict': {
            'id': '64356',
            'title': 'Большие и маленькие',
        },
        'playlist_mincount': 55,
    }, {
        # Video, season
        'url': 'https://smotrim.ru/brand/57821/season-1',
        'info_dict': {
            'id': '57821',
            'title': 'Берега',
            'season': 'Сезон 1',
        },
        'playlist_count': 2,
    }, {
        # Audio
        'url': 'https://smotrim.ru/brand/68880',
        'info_dict': {
            'id': '68880',
            'title': 'Веселый колобок',
        },
        'playlist_mincount': 156,
        'params': {'skip_download': True},
    }, {
        # Podcast
        'url': 'https://smotrim.ru/brand/73223',
        'info_dict': {
            'id': '73223',
            'title': '100 минут',
        },
        'playlist_mincount': 27,
    }]

    def _fetch_page(self, endpoint, key, playlist_id, page):
        page += 1
        items = self._download_json(
            f'{self._BASE_URL}/api/{endpoint}', playlist_id,
            f'Downloading page {page}', query={
                key: playlist_id,
                'limit': self._PAGE_SIZE,
                'page': page,
            })

        return [
            self.url_result(urljoin(self._BASE_URL, link))
            for link in traverse_obj(items, ('contents', -1, 'list', ..., 'link', {str}))
        ]

    def _extract_episode_links(self, webpage):
        links = traverse_obj(webpage, (
            {find_elements(attr='href', value=r'/(?:video|audio)/\d+', tag='a', html=True, regex=True)},
            ...,
            {extract_attributes},
            'href',
        ))
        if not links:
            # Fallback for Nuxt SSR pages where episode IDs live in serialized state/data
            links = [
                f'/video/{m}'
                for m in re.findall(r'"publicId"\s*:\s*"?(\d+)"?|/video/(\d+)', webpage)
                for m in (m if isinstance(m, str) else next((x for x in m if x), None),)
                if m
            ]
        # Preserve order while deduplicating
        return list(dict.fromkeys(links))

    def _real_extract(self, url):
        playlist_id, season = self._match_valid_url(url).group('id', 'season')

        webpage = self._download_webpage(url, playlist_id)
        playlist_title = (
            traverse_obj(webpage, ({find_element(cls='header__title_title')}, {clean_html}))
            or self._html_search_meta(['og:title', 'twitter:title'], webpage, default=None)
        )
        if playlist_title:
            playlist_title = re.sub(
                r'^(?:Шоу|Сериал|Радиопрограмма|Подкаст)\s+', '', playlist_title)
            playlist_title = re.sub(
                r'\s*(?:\d+\s*сезон\s*\(\d{4}\)\s*)?(?:—\s*)?(?:смотреть|слушать)[\s\S]*$',
                '', playlist_title).strip()

        if season:
            season_title = (
                traverse_obj(webpage, ({find_element(cls='header__title_subtitle')}, {clean_html}))
                or (re.search(r'«[^»]+»\s*\(([^,)]+,\s*\d{4})\)', webpage) and None)
                or traverse_obj(re.search(r'(Сезон\s+\d+)', webpage), (1, {str_or_none}))
            )
            return self.playlist_from_matches(
                self._extract_episode_links(webpage), playlist_id, playlist_title,
                getter=lambda link: urljoin(self._BASE_URL, link), season=season_title)

        years = traverse_obj(webpage, (
            {find_elements(cls='brand-episodes__badge')},
            ...,
            {find_element(tag='a')},
            {clean_html},
            filter,
        ))

        if years:
            return self.playlist_result(
                self._entries(years, playlist_id), playlist_id, playlist_title)

        return self.playlist_from_matches(
            self._extract_episode_links(webpage), playlist_id, playlist_title,
            getter=lambda link: urljoin(self._BASE_URL, link))
