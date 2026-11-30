import hashlib
import json
import sys
import threading
import time
import urllib.parse

from . import get_suitable_downloader, requires_native_dash
from .fragment import FragmentFD
from ..utils import DownloadError, ReExtractInfo, update_url_query, urljoin
from ..utils.networking import resolve_url_reference


class DashSegmentsFD(FragmentFD):
    """
    Download segments in a DASH manifest. External downloaders can take over
    the fragment downloads by supporting the 'dash_frag_urls' protocol
    """

    FD_NAME = 'dashsegments'

    def real_download(self, filename, info_dict):
        requested_formats = [{**info_dict, **fmt} for fmt in info_dict.get('requested_formats', [])]
        formats = [(fmt, requires_native_dash(fmt)) for fmt in requested_formats or [info_dict]]
        guarded = any(guard for _, guard in formats) or (bool(requested_formats) and requires_native_dash(info_dict))
        if self.params.get('nopart') and any(
                guard and (fmt.get('filepath') or filename) != '-' for fmt, guard in formats):
            self.report_error('Guarded DASH file downloads require a temporary aggregate. Enable --part to continue')
            return False
        if info_dict.get('section_start') or info_dict.get('section_end'):
            if guarded:
                self.report_error('Partial time sections are unsupported for native ranged DASH')
                return False
        if 'http_dash_segments_generator' in info_dict['protocol'].split('+'):
            real_downloader = None  # No external FD can support --live-from-start
        else:
            if info_dict.get('is_live'):
                self.report_error('Live DASH videos are not supported')
                return False
            real_downloader = None if guarded else get_suitable_downloader(
                info_dict, self.params, None, protocol='dash_frag_urls', to_stdout=(filename == '-'))

        real_start = time.time()

        args = []
        try:
            return self._download_formats(filename, info_dict, formats, args, real_downloader, real_start)
        finally:
            primary_error = sys.exc_info()[0] is not None
            close_error = None
            for ctx, _, _ in args:
                try:
                    if (ctx.get('dest_stream') is not None and ctx['tmpfilename'] != '-'
                            and not ctx['dest_stream'].closed):
                        ctx['dest_stream'].close()
                except BaseException as err:
                    if close_error is None:
                        close_error = err
            if close_error is not None and not primary_error:
                raise close_error

    def _download_formats(self, filename, info_dict, formats, args, real_downloader, real_start):
        for fmt, guarded in formats:
            # Re-extract if --load-info-json is used and 'fragments' was originally a generator
            # See https://github.com/yt-dlp/yt-dlp/issues/13906
            if isinstance(fmt['fragments'], str):
                raise ReExtractInfo('the stream needs to be re-extracted', expected=True)

            try:
                fragment_count = 1 if self.params.get('test') else len(fmt['fragments'])
            except TypeError:
                fragment_count = None
            ctx = {
                'filename': fmt.get('filepath') or filename,
                'live': 'is_from_start' if fmt.get('is_from_start') else fmt.get('is_live'),
                'total_frags': fragment_count,
                'dash_resume_guard': guarded,
                'dash_range_totals': {},
                'dash_resource_validators': {},
                'dash_effective_validators': {},
                'dash_strict_resources': set(),
                'dash_alias_targets': {},
                'dash_conflicting_resources': set(),
                'dash_committed_validators': {},
                'dash_committed_totals': {},
                'dash_range_lock': threading.Lock(),
            }

            extra_query = None
            extra_param_to_segment_url = info_dict.get('extra_param_to_segment_url')
            if extra_param_to_segment_url:
                extra_query = urllib.parse.parse_qs(extra_param_to_segment_url)

            resolved = None
            if ctx['dash_resume_guard'] and isinstance(fmt['fragments'], (list, tuple)):
                resolved = list(self._get_fragments(fmt, {'fragment_index': 0}, extra_query))
                ctx['dash_resume_keys'] = self._resume_keys(fmt, resolved)
                ctx['dash_resume_urls'] = [fragment['url'] for fragment in resolved]
                ctx['dash_resume_headers'] = fmt.get('http_headers')
                ctx['dash_resume_has_body'] = fmt.get('request_data') is not None
                ctx['total_frags'] = len(resolved)

            if real_downloader:
                self._prepare_external_frag_download(ctx)
            else:
                # Register ownership before preparation can open a stream.
                args.append([ctx, None, fmt])
                self._prepare_frag_download(ctx)
                if resolved is not None and ctx['fragment_index'] == 0 and not ctx['live']:
                    ctx['dash_cover'] = self._cover_plan(fmt, resolved)
                self._start_frag_download(ctx, fmt)
            ctx['start'] = real_start

            fragments_to_download = (iter(resolved[ctx['fragment_index']:]) if resolved is not None
                                     else self._get_fragments(fmt, ctx, extra_query))

            if real_downloader:
                self.to_screen(
                    f'[{self.FD_NAME}] Fragment downloads will be delegated to {real_downloader.get_basename()}')
                info_dict['fragments'] = list(fragments_to_download)
                fd = real_downloader(self.ydl, self.params)
                return fd.real_download(filename, info_dict)

            args[-1][1] = fragments_to_download

        return self.download_and_append_fragments_multiple(*args, is_fatal=lambda idx: idx == 0)

    @staticmethod
    def _cover_plan(fmt, fragments):
        # Only one finite, consistently addressed resource, with an explicit
        # bound on additional transfer and memory. Probe the normal range
        # first: strong-tagged servers retain their exact-range path.
        if (len(fragments) < 2 or fmt.get('request_data') is not None
                or any('byte_range' not in f or f['url'] != fragments[0]['url'] for f in fragments)):
            return None
        ranges = [f['byte_range'] for f in fragments]
        start = min(r['start'] for r in ranges)
        end = max(r['end'] for r in ranges)
        span = end - start
        requested = sum(r['end'] - r['start'] for r in ranges)
        if span > 1024 * 1024 or span > 2 * requested:
            return None
        return {'start': start, 'end': end, 'lock': threading.Lock(), 'mode': None}

    @staticmethod
    def _resume_keys(fmt, fragments):
        try:
            # Bind completed bytes to effective request inputs, not just a
            # positional marker. Unsupported serialization disables reuse.
            headers = list((fmt.get('http_headers') or {}).items())
            request_data = fmt.get('request_data')
            if request_data is not None and type(request_data) is not bytes:
                return None
            context = hashlib.sha256(json.dumps(
                [headers, request_data.hex() if request_data is not None else None], ensure_ascii=True).encode())
            keys = []
            for fragment in fragments:
                digest = context.copy()
                digest.update(json.dumps([fragment['url'], fragment.get('byte_range')], sort_keys=True).encode())
                keys.append(digest.digest())
            return keys
        except (TypeError, ValueError, AttributeError):
            return None

    def _resolve_fragments(self, fragments, ctx):
        fragments = fragments(ctx) if callable(fragments) else fragments
        return [next(iter(fragments))] if self.params.get('test') else fragments

    def _get_fragments(self, fmt, ctx, extra_query):
        fragment_base_url = fmt.get('fragment_base_url')
        fragments = self._resolve_fragments(fmt['fragments'], ctx)

        frag_index = 0
        for i, fragment in enumerate(fragments):
            frag_index += 1
            if frag_index <= ctx['fragment_index']:
                continue
            fragment_url = fragment.get('url')
            if not fragment_url:
                path = fragment.get('path')
                if (isinstance(path, str) and path and isinstance(fragment_base_url, str)
                        and fragment_base_url.startswith(('http://', 'https://'))):
                    fragment_url = resolve_url_reference(fragment_base_url, path)
                else:
                    fragment_url = urljoin(fragment_base_url, path)
            if not fragment_url:
                raise DownloadError('DASH fragment has no resolvable locator')
            if extra_query:
                fragment_url = update_url_query(fragment_url, extra_query)

            byte_range = fragment.get('byte_range')
            if byte_range is not None and (
                    type(byte_range) is not dict or any(type(key) is not str for key in byte_range)
                    or byte_range.keys() != {'start', 'end'}
                    or type(byte_range['start']) is not int or type(byte_range['end']) is not int
                    or not 0 <= byte_range['start'] < byte_range['end']):
                raise DownloadError('Invalid DASH fragment byte range')

            yield {
                'frag_index': frag_index,
                'fragment_count': fragment.get('fragment_count'),
                'index': i,
                'url': fragment_url,
                **({'byte_range': byte_range, '_strict_byte_range': True} if byte_range is not None else {}),
            }
