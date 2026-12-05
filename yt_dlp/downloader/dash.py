import os
import sys
import threading
import time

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
        guarded = any(is_guarded for _, is_guarded in formats) or (
            bool(requested_formats) and requires_native_dash(info_dict))
        if guarded and (filename == '-' or self.params.get('nopart')):
            self.report_error('Native ranged DASH requires staged file output with --part enabled')
            return False
        if guarded and (info_dict.get('section_start') or info_dict.get('section_end')):
            self.report_error('Partial time sections are unsupported for native ranged DASH')
            return False
        if 'http_dash_segments_generator' in info_dict['protocol'].split('+'):
            real_downloader = None  # No external FD can support --live-from-start
        else:
            if info_dict.get('is_live'):
                self.report_error('Live DASH videos are not supported')
            real_downloader = None if guarded else get_suitable_downloader(
                info_dict, self.params, None, protocol='dash_frag_urls', to_stdout=(filename == '-'))

        real_start = time.time()

        args = []
        try:
            for fmt, is_guarded in formats:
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
                    'dash_guarded': is_guarded,
                    'dash_resources': {},
                    'dash_aliases': {},
                    'dash_resource_lock': threading.Lock(),
                }

                if is_guarded:
                    self._discard_guarded_progress(ctx['filename'], fragment_count)
                if real_downloader:
                    self._prepare_external_frag_download(ctx)
                else:
                    self._prepare_and_start_frag_download(ctx, fmt)
                ctx['start'] = real_start

                fragments_to_download = self._get_fragments(
                    fmt, ctx, info_dict.get('extra_param_to_segment_url'))

                if real_downloader:
                    self.to_screen(
                        f'[{self.FD_NAME}] Fragment downloads will be delegated to {real_downloader.get_basename()}')
                    info_dict['fragments'] = list(fragments_to_download)
                    fd = real_downloader(self.ydl, self.params)
                    return fd.real_download(filename, info_dict)

                args.append([ctx, fragments_to_download, fmt])

            return self.download_and_append_fragments_multiple(*args, is_fatal=lambda _: guarded)
        finally:
            primary = sys.exception()
            for entry in args:
                ctx = entry[0]
                stream = ctx.get('dest_stream')
                if stream is not None and ctx.get('tmpfilename') != '-' and not stream.closed:
                    try:
                        stream.close()
                    except BaseException as err:
                        if primary is None:
                            raise
                        primary.add_note(f'DASH output cleanup also failed: {type(err).__name__}')

    def _discard_guarded_progress(self, filename, fragment_count):
        staging = self.temp_name(filename)
        self.try_remove(staging)
        if os.path.lexists(staging):
            raise DownloadError('Cannot establish fresh native DASH staging')
        self.try_remove(self.ytdl_filename(filename))
        for index in range(1, (fragment_count or 0) + 1):
            fragment = f'{self.temp_name(filename)}-Frag{index}'
            self.try_remove(fragment)
            self.try_remove(self.temp_name(fragment))

    def _download_fragment(self, ctx, *args, **kwargs):
        success = super()._download_fragment(ctx, *args, **kwargs)
        if not success or not ctx.get('dash_guarded'):
            return success
        observation = ctx.pop('dash_observation', None)
        if observation is None:
            raise DownloadError('Missing native DASH response observation')
        # Fragments select no HTTP representation; preserve the exact query.
        requested = observation['requested_url'].partition('#')[0]
        effective = observation['effective_url'].partition('#')[0]
        state = observation['validator'], observation['total']
        with ctx['dash_resource_lock']:
            prior_target = ctx['dash_aliases'].setdefault(requested, effective)
            prior_state = ctx['dash_resources'].get(effective)
            if prior_target != effective or (prior_state is not None and (
                    state[0] is None or prior_state != state)):
                self.try_remove(ctx.get('fragment_filename_sanitized'))
                ctx.pop('fragment_filename_sanitized', None)
                raise DownloadError('Cannot establish native DASH resource continuity')
            ctx['dash_resources'][effective] = state
        return True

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
                    type(byte_range) is not dict or byte_range.keys() != {'start', 'end'}
                    or type(byte_range['start']) is not int or type(byte_range['end']) is not int
                    or not 0 <= byte_range['start'] < byte_range['end'] <= (1 << 63)):
                raise DownloadError('Invalid DASH fragment byte range')

            yield {
                'frag_index': frag_index,
                'fragment_count': fragment.get('fragment_count'),
                'index': i,
                'url': fragment_url,
                **({'byte_range': byte_range, '_strict_byte_range': True} if byte_range is not None else {}),
            }
