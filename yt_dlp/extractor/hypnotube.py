import json

from .common import InfoExtractor
from ..utils import determine_ext, url_or_none
from ..utils.traversal import traverse_obj


class HypnotubeIE(InfoExtractor):
    _VALID_URL = r'https?://(?:www\.)?hypnotube\.com/video/(?P<id>[^/?#]+)\.html'
    _TESTS = [
        {
            'url': 'https://hypnotube.com/video/you-still-think-you-can-escape-13031.html',
            'info_dict': {
                'id': 'you-still-think-you-can-escape-13031',
                'ext': 'mp4',
                'title': 'You Still Think You Can Escape',
                'description': 'You Still Think You Can Escape: New video I found. 6 min video. Tags: Escape',
                'age_limit': 18,
                'view_count': int,
                'duration': 337,
                'thumbnail': r're:^https?://.*\.jpg$',
                'timestamp': 1624423527,
                'upload_date': '20210623',
            },
            'params': {'skip_download': True},
        },
    ]

    def _real_extract(self, url):
        display_id = self._match_id(url)
        payload = json.dumps({
            'languages': ['en-US'],
            'timeZone': 'America/Los_Angeles',
        }).encode()

        # Best-effort age-gate handshake; do not fail extraction if already cleared or changed.
        self._request_webpage(
            'https://hypnotube.com/age-gate',
            display_id,
            note='Bypassing age gate',
            errnote='Failed to bypass age gate',
            fatal=False,
            data=payload,
            headers={'Content-Type': 'application/json'},
        )

        webpage = self._download_webpage(url, display_id)

        json_ld = self._search_json_ld(
            webpage, display_id, expected_type='VideoObject', fatal=False) or {}

        formats = []
        media_url = traverse_obj(json_ld, ('url', {url_or_none}))
        if media_url:
            formats.append({
                'url': media_url,
                'ext': determine_ext(media_url) or 'mp4',
                'format_id': 'json_ld',
            })

        # Fallback to HTML5 <video>/<source> entries if JSON-LD has no direct media URL.
        if not formats:
            entries = self._parse_html5_media_entries(url, webpage, display_id)
            for entry in entries:
                formats.extend(entry.get('formats') or [])

        title = (
            traverse_obj(json_ld, ('title', {str}))
            or self._og_search_title(webpage, default=None)
            or self._html_search_regex(r'<title>([^<]+)</title>', webpage, 'title', fatal=False)
            or display_id
        )
        description = (
            traverse_obj(json_ld, ('description', {str}))
            or self._og_search_description(webpage, default=None)
        )

        info = {
            **json_ld,
            'id': display_id,
            'title': title,
            'description': description,
            'age_limit': 18,
        }
        if formats:
            info['formats'] = formats
            info.pop('url', None)

        return info
