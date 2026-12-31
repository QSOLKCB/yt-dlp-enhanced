"""tango.me live streams and recordings."""

import base64
import contextlib
import http.server
import json
import os
import re
import socketserver
import sys
import threading
import time
import urllib.parse
import uuid

from .common import InfoExtractor
from ..networking import Request
from ..networking.exceptions import HTTPError, TransportError
from ..utils import (
    ExtractorError,
    UserNotLive,
    int_or_none,
    traverse_obj,
    url_or_none,
)

_API_BASE = 'https://www.tango.me/api'
_STREAM_ID_RE = r'[A-Za-z0-9_-]{22}'
_LOOPBACK_HOSTS = ('127.0.0.1', 'localhost')
_NON_CONTENT_ROUTES = frozenset({'noscript.html'})

_WATCH_ERRORS = {
    'FAILED_WRONG_STREAM_ID': 'No tango.me stream has that id',
    'FAILED_TERMINATED': 'The stream has ended',
    'FAILED_BAD_REQUEST': 'tango.me refused the stream lookup; audio rooms are the usual cause',
}

_ENDED_MEDIA_PLAYLIST = b'#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:1\n#EXT-X-ENDLIST\n'
_MEDIA_SEQUENCE_RE = re.compile(r'^#EXT-X-MEDIA-SEQUENCE:(\d+)')
_DISCONTINUITY_SEQUENCE_RE = re.compile(r'^#EXT-X-DISCONTINUITY-SEQUENCE:(\d+)')
_HEADER_TAGS = (
    '#EXTM3U',
    '#EXT-X-VERSION',
    '#EXT-X-TARGETDURATION',
    '#EXT-X-MEDIA-SEQUENCE',
    '#EXT-X-DISCONTINUITY-SEQUENCE',
    '#EXT-X-PLAYLIST-TYPE',
    '#EXT-X-INDEPENDENT-SEGMENTS',
    '#EXT-X-I-FRAMES-ONLY',
    '#EXT-X-START',
)


def _end_playlist(body):
    if b'#EXT-X-STREAM-INF' in body or b'#EXT-X-ENDLIST' in body:
        return body
    return f'{body.decode("utf-8", "replace").rstrip()}\n#EXT-X-ENDLIST\n'.encode()


def _split_media_playlist(text):
    header, chunks, pending = [], [], []
    ended = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line == '#EXT-X-ENDLIST':
            ended = True
        elif line.startswith(_HEADER_TAGS):
            header.append(line)
        elif line.startswith('#'):
            pending.append(line)
        else:
            chunks.append((pending, line))
            pending = []
    return header, chunks, ended


def _segment_number(uri):
    name = urllib.parse.urlsplit(uri).path.rsplit('/', 1)[-1].split('.')[0]
    return int_or_none(name)


def _decode_jwt_exp(token):
    try:
        payload = token.split('.')[1]
        payload += '=' * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload)).get('exp')
    except (IndexError, KeyError, TypeError, ValueError):
        return None
    if isinstance(exp, bool) or not isinstance(exp, (int, float)):
        return None
    return float(exp)


def _exempt_loopback_from_proxy(environ=None):
    """Keep ffmpeg's loopback relay requests out of inherited HTTP proxies."""
    env = os.environ if environ is None else environ
    for name in ('no_proxy', 'NO_PROXY'):
        entries = [e.strip() for e in env.get(name, '').split(',') if e.strip()]
        present = {e.lower() for e in entries}
        missing = [host for host in _LOOPBACK_HOSTS if host not in present]
        if missing:
            env[name] = ','.join(entries + missing)


class TangoTokenRefresher:
    """Refreshes short-lived (~10s) CDN auth cookies (tt/ttu/tte) for ffmpeg."""

    MARGIN = 2.0
    COOLDOWN = 5.0
    FORCED_COOLDOWN = 2.0

    def __init__(self, ie, video_id):
        self.ie = ie
        self.video_id = video_id
        self.expires = 0.0
        self.username = None
        self._token = None
        self._failed_at = None
        self._lock = threading.Lock()

    @property
    def token(self):
        return self._token

    def cookie_header(self):
        self.ensure()
        return f'tt={self._token}; ttu={self.username}; tte={int(self.expires)}'

    def refresh(self):
        data = self.ie._issue_token(self.video_id, note=False)
        self._token = data['token']
        self.username = data['username']
        self.expires = float(data['expireAt'])
        self.ie.write_debug(f'Stream token refreshed (expires at {int(self.expires)})')

    def ensure(self, force=False):
        with self._lock:
            now = time.time()
            if not force and now < self.expires - self.MARGIN:
                return
            if self._failed_at is not None and now < self.expires:
                cooldown = self.FORCED_COOLDOWN if force else self.COOLDOWN
                if time.monotonic() - self._failed_at < cooldown:
                    return
            try:
                self.refresh()
                self._failed_at = None
            except Exception as err:  # noqa: BLE001
                self._failed_at = time.monotonic()
                self.ie.report_warning(f'Could not refresh stream token: {err}')


class _MediaWindow:
    """Rolling union of recent HLS media playlists to avoid gaps on late reloads."""

    def __init__(self, size):
        self.size = size
        self._chunks = {}
        self._carried = []
        self._discontinuities = 0
        self._ended = False

    def merge(self, text):
        header, chunks, ended = _split_media_playlist(text)
        if not chunks:
            return text

        base = next(
            (int(m.group(1)) for line in header if (m := _MEDIA_SEQUENCE_RE.match(line))),
            None,
        )
        if base is None:
            base = _segment_number(chunks[0][1])
        if base is None:
            base = 0

        fresh = {base + i: chunk for i, chunk in enumerate(chunks)}
        if self._chunks and max(fresh) < min(self._chunks):
            self._chunks.clear()
            self._carried.clear()
            self._discontinuities = 0

        self._chunks.update(fresh)
        self._ended = self._ended or ended
        self._prune()
        return self._render(header)

    def _prune(self):
        while len(self._chunks) > self.size:
            tags, _ = self._chunks.pop(min(self._chunks))
            key_map = [t for t in tags if t.startswith(('#EXT-X-KEY:', '#EXT-X-MAP:'))]
            if key_map:
                self._carried = key_map
            self._discontinuities += sum(t == '#EXT-X-DISCONTINUITY' for t in tags)

    def _render(self, header):
        first = min(self._chunks)
        has_seq = any(_MEDIA_SEQUENCE_RE.match(line) for line in header)
        has_disc = any(_DISCONTINUITY_SEQUENCE_RE.match(line) for line in header)
        has_target = any(line.startswith('#EXT-X-TARGETDURATION') for line in header)

        lines = []
        for line in header:
            if m := _MEDIA_SEQUENCE_RE.match(line):
                lines.append(f'#EXT-X-MEDIA-SEQUENCE:{first}')
            elif m := _DISCONTINUITY_SEQUENCE_RE.match(line):
                lines.append(f'#EXT-X-DISCONTINUITY-SEQUENCE:{int(m.group(1)) + self._discontinuities}')
            else:
                lines.append(line)
                if line.startswith('#EXT-X-TARGETDURATION') and not has_seq:
                    lines.append(f'#EXT-X-MEDIA-SEQUENCE:{first}')

        if not has_seq and not has_target:
            lines.append(f'#EXT-X-MEDIA-SEQUENCE:{first}')
        if self._discontinuities and not has_disc:
            lines.append(f'#EXT-X-DISCONTINUITY-SEQUENCE:{self._discontinuities}')

        first_tags = self._chunks[first][0]
        lines.extend(tag for tag in self._carried if tag not in first_tags)
        for seq in sorted(self._chunks):
            tags, uri = self._chunks[seq]
            lines.extend(tags)
            lines.append(uri)
        if self._ended:
            lines.append('#EXT-X-ENDLIST')
        return '\n'.join(lines) + '\n'


class _TangoRelayHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'
    timeout = 30

    def _respond(self, send_body):
        try:
            status, content_type, body = self.server.relay.fetch(self.path)
        except Exception as err:  # noqa: BLE001
            self.send_error(502, str(err))
            return
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if send_body:
            self.wfile.write(body)

    def do_GET(self):
        self._respond(send_body=True)

    def do_HEAD(self):
        self._respond(send_body=False)

    def log_message(self, *args):
        pass


class _TangoRelayServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], ConnectionError):
            return
        super().handle_error(request, client_address)


class TangoHlsRelay:
    """Loopback HLS proxy injecting fresh CDN cookies on playlist reloads."""

    IDLE_TIMEOUT = 900
    STALE_PLAYLIST_MAX_AGE = 120
    PLAYLIST_WINDOW = 45

    def __init__(self, refresher, master_url):
        self.refresher = refresher
        parts = urllib.parse.urlsplit(master_url)
        if not (parts.hostname or '').endswith('.tango.me'):
            raise ExtractorError(f'tango.me returned a playlist on another host ({parts.hostname})', expected=True)
        self.upstream = f'{parts.scheme}://{parts.netloc}'
        self.master_path = parts.path + (f'?{parts.query}' if parts.query else '')
        self._last_request = time.monotonic()
        self._cache = {}
        self._served = set()
        self._windows = {}
        self._state = threading.RLock()
        self._closed = threading.Event()
        self._warned_stale = False
        self._warned_ended = False

        self._server = _TangoRelayServer(('127.0.0.1', 0), _TangoRelayHandler)
        self._server.relay = self
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True, name='tango-hls-relay').start()
        threading.Thread(target=self._reap, daemon=True, name='tango-hls-relay-reaper').start()

    def url(self):
        return f'http://127.0.0.1:{self.port}{self.master_path}'

    def close(self):
        self._closed.set()
        with contextlib.suppress(Exception):
            self._server.shutdown()
            self._server.server_close()

    def _reap(self):
        while not self._closed.wait(60):
            if time.monotonic() - self._last_request > self.IDLE_TIMEOUT:
                self.close()
                return

    def fetch(self, path):
        if not path.startswith('/') or path.startswith('//'):
            return 400, 'text/plain', b'bad request path\n'
        self._last_request = time.monotonic()

        with self._state:
            cached = self._cache.get(path)
            served = path in self._served
        if cached and b'#EXT-X-ENDLIST' in cached[0]:
            return 200, 'application/vnd.apple.mpegurl', cached[0]

        url = f'{self.upstream}{path}'
        last_error = None
        for attempt in range(2):
            if attempt:
                self.refresher.ensure(force=True)
                time.sleep(1)
            request = Request(
                url,
                headers={
                    'Cookie': self.refresher.cookie_header(),
                    'Origin': 'https://www.tango.me',
                    'Referer': 'https://www.tango.me/',
                    'Accept': '*/*',
                },
                extensions={'timeout': 30},
            )
            try:
                with self.refresher.ie._downloader.urlopen(request) as response:
                    body = response.read()
                    content_type = response.headers.get('Content-Type') or 'text/plain'
                break
            except HTTPError as err:
                last_error = err
                if err.status in (404, 410) and served:
                    ended_body = _end_playlist(cached[0] if cached else _ENDED_MEDIA_PLAYLIST)
                    with self._state:
                        self._cache[path] = (ended_body, 'application/vnd.apple.mpegurl', time.time())
                        if not self._warned_ended:
                            self.refresher.ie.report_warning(
                                'The stream has ended (the CDN answered 404); finishing the recording',
                            )
                            self._warned_ended = True
                    return 200, 'application/vnd.apple.mpegurl', ended_body
                if err.status not in (401, 403, 500, 502, 503, 504):
                    raise
            except TransportError as err:
                last_error = err
        else:
            if cached:
                age = time.time() - cached[2]
                if age < self.STALE_PLAYLIST_MAX_AGE:
                    with self._state:
                        if not self._warned_stale:
                            self.refresher.ie.report_warning(
                                'Stream token refresh is being throttled; replaying the last playlist until it recovers',
                            )
                            self._warned_stale = True
                    return 200, cached[1], cached[0]
                self.refresher.ie.report_warning(
                    f'Could not refresh the stream token for over {self.STALE_PLAYLIST_MAX_AGE}s; ending cleanly',
                )
                return 200, cached[1], _end_playlist(cached[0])
            raise last_error

        with self._state:
            self._warned_stale = False
            self._served.add(path)
            if body.lstrip().startswith(b'#EXTM3U'):
                body = self._rewrite_playlist(body, url, path)
                content_type = 'application/vnd.apple.mpegurl'
            self._cache[path] = (body, content_type, time.time())
        return 200, content_type, body

    def _merge_media_playlist(self, path, text):
        window = self._windows.setdefault(path, _MediaWindow(self.PLAYLIST_WINDOW))
        return window.merge(text)

    def _rewrite_playlist(self, body, upstream_url, path):
        text = body.decode('utf-8', 'replace')
        if '#EXT-X-STREAM-INF' in text:
            def relay_variant(match):
                uri = urllib.parse.urljoin(upstream_url, match.group(1))
                parts = urllib.parse.urlsplit(uri)
                variant_path = parts.path + (f'?{parts.query}' if parts.query else '')
                self._served.add(variant_path)
                return variant_path

            return re.sub(r'^(?!#)(\S+)$', relay_variant, text, flags=re.MULTILINE).encode()

        if '#EXT-X-ENDLIST' not in text or path in self._windows:
            text = self._merge_media_playlist(path, text)

        text = re.sub(
            r'(#EXT-X-(?:MAP|KEY):[^\n]*?URI=")([^"]+)(")',
            lambda m: f'{m.group(1)}{urllib.parse.urljoin(upstream_url, m.group(2))}{m.group(3)}',
            text,
        )
        lines = [
            urllib.parse.urljoin(upstream_url, line) if (line and not line.startswith('#')) else line
            for line in text.splitlines()
        ]
        return ('\n'.join(lines) + '\n').encode()


class TangoBase(InfoExtractor):
    _API_BASE = _API_BASE
    _DROP_COOKIES = {'datadome', '_dd_s'}
    _VISITOR_COOKIES = {'Tango-VT', 'Tango-SD', 'Tango-DI', 'Tango-DeviceId'}
    _checked_in = False

    def _api_headers(self, **extra):
        return {
            'Accept': 'application/json',
            'Origin': 'https://www.tango.me',
            'Referer': 'https://www.tango.me/',
            'foreground-id': str(uuid.uuid4()),
            'interaction-id': str(uuid.uuid4()),
            'x-app-client-session-id': str(uuid.uuid4()),
            **extra,
        }

    def _retry(self, func, *, fatal=True):
        try:
            for retry in self.RetryManager(fatal=fatal):
                try:
                    return func()
                except ExtractorError as err:
                    if getattr(err.cause, 'status', None) in (401, 403):
                        raise
                    retry.error = err
        except ExtractorError as err:
            raise ExtractorError(err.orig_msg, cause=err.cause, video_id=err.video_id) from err
        return None

    def _api_json(self, path, video_id, note, query=None, data=None, headers=None, fatal=True, expected_status=None):
        return self._download_json(
            f'{self._API_BASE}{path}',
            video_id,
            note=note,
            query=query,
            data=data,
            fatal=fatal,
            expected_status=expected_status,
            headers=self._api_headers(**(headers or {})),
        )

    def _jar_lock(self):
        return getattr(self._downloader.cookiejar, '_cookies_lock', None) or contextlib.nullcontext()

    def _jar_cookies(self):
        jar = self._downloader.cookiejar
        with self._jar_lock():
            return list(jar)

    def _drop_cookies(self, names, keep_domain_prefix=None):
        jar = self._downloader.cookiejar
        with self._jar_lock():
            for cookie in self._jar_cookies():
                if cookie.name not in names and cookie.name.lower() not in names:
                    continue
                if keep_domain_prefix and cookie.domain.startswith(keep_domain_prefix):
                    continue
                with contextlib.suppress(KeyError):
                    jar.clear(cookie.domain, cookie.path, cookie.name)

    def _reset_visitor(self):
        self._drop_cookies(self._VISITOR_COOKIES, keep_domain_prefix='.www.')

    def _has_visitor_token(self):
        now = time.time()
        for cookie in self._jar_cookies():
            if cookie.name == 'Tango-VT' and cookie.value:
                exp = _decode_jwt_exp(cookie.value)
                return exp is not None and exp > now
        return False

    def _account_cookies(self):
        return [
            cookie
            for cookie in self._jar_cookies()
            if cookie.name in ('Tango-ST', 'Tango-RT', 'Tango-WST')
            or (cookie.name == 'Tango-SD' and cookie.domain.startswith('.www.'))
        ]

    def _restore_account_cookies(self, snapshot):
        jar = self._downloader.cookiejar
        with self._jar_lock():
            present = {(c.domain, c.path, c.name) for c in self._jar_cookies()}
            for cookie in snapshot:
                if (cookie.domain, cookie.path, cookie.name) not in present:
                    jar.set_cookie(cookie)

    def _check_in(self, video_id, note='Registering visitor'):
        account = self._account_cookies()
        try:
            data = self._api_json(
                '/visitor-lobby/api/public/visitors/v1/check-in',
                video_id,
                note=note,
                query={'appId': 'tango'},
                data=b'{}',
                headers={'Content-Type': 'application/json'},
            )
            if not isinstance(data, dict):
                raise ExtractorError('tango.me visitor registration failed')
            self._checked_in = True
        finally:
            self._restore_account_cookies(account)

    def _ensure_session(self, video_id, force=False):
        self._drop_cookies(self._DROP_COOKIES)
        if not force and self._has_visitor_token():
            self._checked_in = False
            return
        if force:
            self._reset_visitor()
        self._check_in(video_id, note='Re-registering visitor' if force else 'Registering visitor')

    def _issue_token(self, video_id, note='Obtaining stream token'):
        last_error = None
        for attempt in range(3):
            try:
                data = self._api_json(
                    '/stream/token-data/v1/web/visitor',
                    video_id,
                    note=note if not attempt else 'Retrying stream token',
                )
            except ExtractorError as err:
                last_error = err
                data = None
            if isinstance(data, dict) and data.get('token'):
                return {
                    'token': data['token'],
                    'username': data.get('username') or '',
                    'expireAt': int(data['expireAt']),
                }
            if attempt == 0:
                with contextlib.suppress(ExtractorError):
                    self._ensure_session(video_id, force=True)
            if attempt < 2:
                time.sleep(2**attempt)
        raise last_error or ExtractorError('tango.me did not return a stream token')

    @staticmethod
    def _id_from_body(body):
        body = (body or '').strip()
        return body if re.fullmatch(_STREAM_ID_RE, body) else ''

    def _not_live(self, label, account_id=None):
        note = ''
        if account_id and account_id != label:
            note = f' (account {account_id})'
        elif account_id and re.fullmatch(_STREAM_ID_RE, label):
            note = ' (treated as an account id)'
        hint = '' if self.get_param('wait_for_video') else '; retry with --wait-for-video 60 to wait for it'
        return UserNotLive(f'tango.me profile "{label}" is not live{note}{hint}', video_id=label)

    def _resolve_stream_id(self, alias_or_id, *, is_profile=False):
        identifier = urllib.parse.unquote(alias_or_id or '').lstrip('@')
        if not is_profile and re.fullmatch(_STREAM_ID_RE, identifier):
            return identifier, None

        account_id = self._id_from_body(
            self._retry(
                lambda: self._download_webpage(
                    f'{self._API_BASE}/visitors/profilealias/api/alias/convert',
                    identifier,
                    note='Resolving profile alias',
                    query={'alias': identifier},
                    fatal=True,
                    expected_status=404,
                    headers=self._api_headers(),
                ),
            ),
        )
        if not account_id and is_profile and re.fullmatch(_STREAM_ID_RE, identifier):
            account_id = identifier
        if not account_id:
            raise ExtractorError(f'No tango.me profile found for "{identifier}"', expected=True)

        stream_id = self._id_from_body(
            self._retry(
                lambda: self._download_webpage(
                    f'{self._API_BASE}/showroom-streams/api/public/stream/v1/id',
                    identifier,
                    note='Looking for a live stream',
                    query={'broadcasterId': account_id},
                    fatal=True,
                    expected_status=404,
                    headers=self._api_headers(),
                ),
            ),
        )
        if not stream_id:
            raise self._not_live(identifier, account_id)
        return stream_id, account_id

    def _watch(self, stream_id, *, profile=None):
        for attempt in range(2):
            try:
                data = self._retry(
                    lambda: self._api_json(
                        f'/visitors/stream/client/v2/stream/{stream_id}/watch',
                        stream_id,
                        note='Joining stream',
                        query={'requestId': ''},
                        data=b'',
                        headers={'Content-Type': 'application/json'},
                    ),
                )
                break
            except ExtractorError as err:
                if getattr(err.cause, 'status', None) not in (401, 403):
                    raise
                if attempt or self._checked_in:
                    raise ExtractorError(
                        'tango.me refused the stream lookup. For a followers-only '
                        'or private stream, retry with --cookies-from-browser chrome',
                        expected=True,
                        cause=err,
                    ) from err
                self._ensure_session(stream_id, force=True)

        if not isinstance(data, dict):
            raise ExtractorError('tango.me stream lookup failed', expected=True)
        code = data.get('code')
        if code != 'OK' or not traverse_obj(data, ('details', 'stream', {dict})):
            if profile and code == 'FAILED_TERMINATED':
                raise self._not_live(profile)
            raise ExtractorError(
                (_WATCH_ERRORS.get(code) if isinstance(code, str) else None)
                or f"tango.me returned {code or 'no data'}",
                expected=True,
            )
        return data

    def _profile_metadata(self, video_id, alias=None):
        if alias:
            url = f"https://www.tango.me/{urllib.parse.quote(alias, safe='')}"
            note = 'Downloading profile page'
        else:
            url = f'https://www.tango.me/stream/{video_id}'
            note = 'Downloading stream page'
        html = self._download_webpage(url, video_id, note=note, fatal=False) or ''
        title = self._og_search_property('title', html, default='') or ''
        name = profile_alias = description = thumbnail = followers = None

        for data in self._yield_json_ld(html, video_id, default=None):
            items = data.get('@graph') if isinstance(data, dict) else None
            for item in items if isinstance(items, list) else [data]:
                main = item.get('mainEntity') if isinstance(item, dict) else None
                for entity in main if isinstance(main, list) else [main]:
                    if not isinstance(entity, dict):
                        continue
                    profile_alias = entity.get('identifier') or profile_alias
                    name = entity.get('name') or name
                    description = entity.get('description') or description
                    thumbnail = url_or_none(entity.get('image')) or thumbnail
                    for stat in entity.get('interactionStatistic') or []:
                        if isinstance(stat, dict) and 'FollowAction' in str(stat.get('interactionType')):
                            count = int_or_none(stat.get('userInteractionCount'))
                            if count is not None:
                                followers = count

        if match := re.search(r'\(@([^)\s]+)\)', title):
            profile_alias = profile_alias or match.group(1)
            name = re.sub(r'\s*\(@[^)]*\).*$', '', title).strip() or name

        return {
            'name': name,
            'alias': profile_alias,
            'description': self._og_search_property('description', html, default=None) or description,
            'thumbnail': url_or_none(self._og_search_property('image', html, default=None)) or thumbnail,
            'followers': followers,
        }

    def _hls_formats(self, playlist_url, video_id, live):
        response = self._request_webpage(
            Request(playlist_url, proxies={'all': '__noproxy__'}),
            video_id,
            note='Downloading HLS manifest',
            fatal=False,
        )
        formats, subtitles = [], {}
        if response is not False:
            try:
                body = response.read().decode('utf-8', 'replace')
            finally:
                response.close()
            if body.lstrip().startswith('#EXTM3U'):
                formats, subtitles = self._parse_m3u8_formats_and_subtitles(
                    body, playlist_url, ext='mp4', live=live, fatal=False, video_id=video_id,
                )
        for f in formats:
            f['protocol'] = 'm3u8'
            f['http_headers'] = {
                **(f.get('http_headers') or {}),
                'Origin': 'https://www.tango.me',
                'Referer': 'https://www.tango.me/',
            }
        return formats, subtitles

    def _start_relayed_formats(self, video_id, playlist_url, live, error):
        self._ensure_session(video_id)
        refresher = TangoTokenRefresher(self, video_id)
        refresher.ensure(force=True)
        if not refresher.token:
            raise ExtractorError('tango.me did not issue a CDN token; retry the download', expected=True)

        relay = TangoHlsRelay(refresher, playlist_url)
        try:
            _exempt_loopback_from_proxy()
            formats, subtitles = self._hls_formats(relay.url(), video_id, live=live)
            if not formats:
                raise ExtractorError(error, expected=True)
        except BaseException:
            relay.close()
            raise
        return refresher, formats, subtitles

    def _extract_stream(self, url, video_id, is_profile=False):
        self._ensure_session(video_id)
        profile_label = urllib.parse.unquote(video_id or '').lstrip('@') if is_profile else None
        stream_id, account_id = self._resolve_stream_id(video_id, is_profile=is_profile)

        data = self._watch(stream_id, profile=profile_label)
        details = data.get('details') or {}
        stream = details.get('stream') or {}
        settings = details.get('settings') or {}
        hls_info = traverse_obj(details, ('viewInfo', 'hlsStreamInfo', {dict})) or {}

        status = stream.get('status') or ''
        is_live = status == 'LIVING'
        if not is_live:
            if is_profile:
                raise self._not_live(profile_label)
            if not stream.get('completeListUrl'):
                raise UserNotLive(video_id=stream_id)
            self.report_warning(
                f"Stream is not live (status: {status or 'unknown'}); falling back to the complete recording",
            )

        profile = self._profile_metadata(stream_id, alias=profile_label)
        alias = profile.get('alias') or profile_label
        name = profile.get('name') or alias or stream_id

        master_url = hls_info.get('masterUrl') or stream.get('masterListUrl') or stream.get('completeListUrl')
        if not master_url:
            raise ExtractorError('tango.me returned no HLS URL', expected=True)

        sep = '&' if '?' in master_url else '?'
        master_url = f'{master_url}{sep}accountId=&tech=lhls&label=pwatcf'
        kind = 'live stream' if is_live else 'recording'
        refresher, formats, subtitles = self._start_relayed_formats(
            stream_id,
            master_url,
            is_live,
            f'The {kind} HLS manifest could not be read. '
            'For a followers-only or private stream retry with --cookies-from-browser chrome',
        )
        if refresher.username:
            # Passed on the initial relay check; kept in sync with the token refresher.
            pass

        title = f'{name} (@{alias})' if alias and alias != name else name
        title = f'{title} - Tango {"live" if is_live else "recording"}'
        channel_url = f"https://www.tango.me/{urllib.parse.quote(alias, safe='')}" if alias else None

        info = {
            'id': stream_id,
            'title': title,
            'formats': formats,
            'subtitles': subtitles,
            'is_live': is_live,
            'live_status': 'is_live' if is_live else 'was_live',
            'uploader': name,
            'uploader_id': alias,
            'display_id': alias,
            'channel': name,
            'channel_id': (
                traverse_obj(details, ('anchor', 'encryptedAccountId'))
                or stream.get('encryptedAccountId')
                or account_id
            ),
            'channel_url': channel_url,
            'uploader_url': channel_url,
            'webpage_url': url,
            'thumbnail': stream.get('thumbnail') or profile.get('thumbnail'),
            'description': profile.get('description'),
            'channel_follower_count': profile.get('followers'),
            'concurrent_view_count': int_or_none(details.get('viewerCount')),
            'view_count': int_or_none(details.get('uniqueViewerCount')),
            'tags': traverse_obj(details, ('tags', ...)),
            'age_limit': 18,
        }
        duration_ms = int_or_none(stream.get('duration')) if is_live else None
        if duration_ms is not None:
            info['timestamp'] = int(time.time()) - duration_ms // 1000
        if not settings.get('videoEnabled', True) or settings.get('audioRoom'):
            self.to_screen('This stream is audio-only')
        return info


class TangoFeedIE(TangoBase):
    IE_NAME = 'tango:live'
    _VALID_URL = r'https?://(?:www\.|m\.)?tango\.me/(?i:live)/?(?:[?#]|$)'
    _TESTS = [{
        'url': 'https://www.tango.me/live',
        'info_dict': {'id': 'live', 'title': 'Tango live feed'},
        'playlist_mincount': 1,
        'params': {'extract_flat': True, 'skip_download': True},
    }]

    def _real_extract(self, url):
        self._ensure_session('live')
        data = self._retry(
            lambda: self._api_json(
                '/showroom-streams/api/public/web/catalog/v1',
                'live',
                note='Downloading live feed',
                query={'traceId': str(uuid.uuid4())},
                data=json.dumps({'size': 30, 'platform': 'web_desktop', 'hMarketingCampaign': False}).encode(),
                headers={'Content-Type': 'application/json'},
            ),
        )
        entries = [
            self.url_result(
                f'https://www.tango.me/stream/{stream_id}',
                TangoIE,
                stream_id,
                f"{traverse_obj(item, ('broadcaster', 'name')) or stream_id} - Tango live",
            )
            for item in traverse_obj(data, ('catalogItems', ...)) or []
            if (stream_id := item.get('encryptedStreamId'))
        ]
        if not entries:
            raise ExtractorError('No live streams on the tango.me feed', expected=True)
        return self.playlist_result(entries, 'live', 'Tango live feed')


class TangoIE(TangoBase):
    IE_NAME = 'tango'
    _VALID_URL = (
        r'https?://(?:www\.|m\.)?tango\.me/'
        r'(?!v2/[0-9a-fA-F]{32}/)'
        r'(?:(?P<kind>(?i:stream|live|profile))/)?'
        r'(?!(?i:live|stream|profile|search|explore|login|signup|gifts|store|settings|wallet)'
        r'(?:[/?#]|$))'
        r'(?P<id>[^/?#&]+)'
    )
    _TESTS = [
        {
            'url': 'https://tango.me/stream/noscript.html',
            'info_dict': {'id': 'noscript.html'},
            'expected_exception': 'ExtractorError',
        },
        {'url': 'https://www.tango.me/stream/AAAABBBBCCCCDDDDEEEEFF', 'only_matching': True},
        {'url': 'https://www.tango.me/tango_tester', 'only_matching': True},
        {'url': 'https://www.tango.me/@tango_tester', 'only_matching': True},
        {'url': 'https://www.tango.me/profile/tango_tester', 'only_matching': True},
        {'url': 'https://www.tango.me/live/AAAABBBBCCCCDDDDEEEEFF', 'only_matching': True},
    ]

    def _real_extract(self, url):
        match = self._match_valid_url(url)
        route_id = match.group('id')
        if route_id.lower() in _NON_CONTENT_ROUTES:
            raise ExtractorError(
                f'tango.me served its no-JavaScript page ({route_id}), which carries no stream id. '
                'Pass the original https://www.tango.me/stream/<id> URL or a profile URL',
                expected=True,
            )
        return self._extract_stream(
            url,
            route_id,
            is_profile=(match.group('kind') or '').lower() not in ('stream', 'live'),
        )


class TangoCdnIE(TangoBase):
    IE_NAME = 'tango:cdn'
    _VALID_URL = (
        r'https?://(?!(?:www|m)\.)[a-z0-9-]+\.tango\.me/v2/'
        r'(?P<id>[0-9a-fA-F]{32})/[a-z0-9_]+\.m3u8(?:[?#]|$)'
    )
    _TESTS = [{
        'url': 'https://cinema-in41.tango.me/v2/0123456789abcdef0123456789abcdef/live.m3u8?token=expired&username=expired',
        'only_matching': True,
    }]

    def _real_extract(self, url):
        video_id = self._match_id(url)
        parts = urllib.parse.urlsplit(url)
        playlist_url = f'{parts.scheme}://{parts.netloc}{parts.path}'
        _, formats, subtitles = self._start_relayed_formats(
            video_id,
            playlist_url,
            True,
            'The CDN playlist could not be read; the stream has probably ended. '
            'A followers-only stream needs --cookies-from-browser chrome',
        )
        return {
            'id': video_id,
            'title': f'Tango live {video_id}',
            'formats': formats,
            'subtitles': subtitles,
            'is_live': True,
            'live_status': 'is_live',
            'age_limit': 18,
            'webpage_url': playlist_url,
        }
