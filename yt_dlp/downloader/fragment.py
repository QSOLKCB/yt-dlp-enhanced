import concurrent.futures
import contextlib
import hashlib
import itertools
import json
import math
import os
import re
import struct
import sys
import tempfile
import time

from .common import FileDownloader
from .http import DASH_MAX_RESOURCE_SIZE, HttpFD, dash_request_url, dash_resource_key, dash_response_validator, parse_http_size
from ..aes import aes_cbc_decrypt_bytes, unpad_pkcs7
from ..networking import Request
from ..networking.exceptions import HTTPError, IncompleteRead, RequestError
from ..utils import DownloadError, RetryManager, parse_http_range, traverse_obj
from ..utils.networking import HTTPHeaderDict
from ..utils.progress import ProgressCalculator


class HttpQuietDownloader(HttpFD):
    def to_screen(self, *args, **kargs):
        pass

    to_console_title = to_screen


class FragmentFD(FileDownloader):
    """
    A base file downloader class for fragmented media (e.g. f4m/m3u8 manifests).

    Available options:

    fragment_retries:   Number of times to retry a fragment for HTTP error
                        (DASH and hlsnative only). Default is 0 for API, but 10 for CLI
    skip_unavailable_fragments:
                        Skip unavailable fragments (DASH and hlsnative only)
    keep_fragments:     Keep downloaded fragments on disk after downloading is
                        finished
    concurrent_fragment_downloads:  The number of threads to use for native hls and dash downloads
    _no_ytdl_file:      Don't use .ytdl file

    For each incomplete fragment download yt-dlp keeps on disk a special
    bookkeeping file with download state and metadata (in future such files will
    be used for any incomplete download handled by yt-dlp). This file is
    used to properly handle resuming, check download file consistency and detect
    potential errors. The file has a .ytdl extension and represents a standard
    JSON file of the following format:

    extractor:
        Dictionary of extractor related data. TBD.

    downloader:
        Dictionary of downloader related data. May contain following data:
            current_fragment:
                Dictionary with current (being downloaded) fragment data:
                index:  0-based index of current fragment among all fragments
            fragment_count:
                Total count of fragments

    This feature is experimental and file format may change in future.
    """

    def report_retry_fragment(self, err, frag_index, count, retries):
        self.deprecation_warning('yt_dlp.downloader.FragmentFD.report_retry_fragment is deprecated. '
                                 'Use yt_dlp.downloader.FileDownloader.report_retry instead')
        return self.report_retry(err, count, retries, frag_index)

    def report_skip_fragment(self, frag_index, err=None):
        err = f' {err};' if err else ''
        self.to_screen(f'[download]{err} Skipping fragment {frag_index:d} ...')

    def _prepare_url(self, info_dict, url):
        headers = info_dict.get('http_headers')
        return Request(url, None, headers) if headers else url

    def _prepare_and_start_frag_download(self, ctx, info_dict):
        self._prepare_frag_download(ctx)
        self._start_frag_download(ctx, info_dict)

    def __do_ytdl_file(self, ctx):
        return ctx['live'] is not True and ctx['tmpfilename'] != '-' and not self.params.get('_no_ytdl_file')

    def _read_ytdl_file(self, ctx):
        assert 'ytdl_corrupt' not in ctx
        stream, _ = self.sanitize_open(self.ytdl_filename(ctx['filename']), 'r')
        try:
            # Version 6 guarded journals contain only fixed-size hashes and counters.
            if ctx.get('dash_resume_guard'):
                data = stream.read(4097)
                if len(data) > 4096:
                    raise ValueError('Oversized DASH checkpoint')
            else:
                data = stream.read()
            ytdl_data = json.loads(data)
            ctx['fragment_index'] = ytdl_data['downloader']['current_fragment']['index']
            if 'extra_state' in ytdl_data['downloader']:
                ctx['extra_state'] = ytdl_data['downloader']['extra_state']
        except Exception:
            ctx['ytdl_corrupt'] = True
        finally:
            stream.close()

    def _write_ytdl_file(self, ctx):
        downloader = {'current_fragment': {'index': ctx.get('committed_fragment_index', ctx['fragment_index'])}}
        if 'extra_state' in ctx:
            downloader['extra_state'] = ctx['extra_state']
        if ctx.get('fragment_count') is not None and not ctx.get('dash_resume_guard'):
            downloader['fragment_count'] = ctx['fragment_count']
        payload = json.dumps({'downloader': downloader})
        filename = self.ytdl_filename(ctx['filename'])
        if ctx.get('dash_resume_guard'):
            # Keep the last complete record if a write or replacement fails.
            # Its length and hashes must still match the aggregate on restart.
            with tempfile.NamedTemporaryFile(
                    'w', encoding='ascii', dir=os.path.dirname(filename) or '.', delete=False) as stream:
                temporary = stream.name
                try:
                    if stream.write(payload) != len(payload):
                        raise OSError('Incomplete DASH checkpoint write')
                    stream.close()
                    os.replace(temporary, filename)
                finally:
                    if os.path.exists(temporary):
                        self.try_remove(temporary)
        else:
            stream, _ = self.sanitize_open(filename, 'w')
            try:
                stream.write(payload)
            finally:
                stream.close()

    def _download_fragment(self, ctx, frag_url, info_dict, headers=None, request_data=None):
        fragment_filename = '%s-Frag%d' % (ctx['tmpfilename'], ctx['fragment_index'])
        fragment_info_dict = {
            'url': frag_url,
            'http_headers': headers or info_dict.get('http_headers'),
            'request_data': request_data,
            'ctx_id': ctx.get('ctx_id'),
        }
        if info_dict.get('_strict_byte_range'):
            fragment_info_dict['_strict_byte_range'] = True
            fragment_info_dict['_dash_range_totals'] = ctx.get('dash_range_totals')
            fragment_info_dict['_dash_range_lock'] = ctx.get('dash_range_lock')
        if ctx.get('dash_resume_guard'):
            fragment_info_dict['_dash_resource_validators'] = ctx['dash_resource_validators']
            fragment_info_dict['_dash_effective_validators'] = ctx['dash_effective_validators']
            fragment_info_dict['_dash_range_lock'] = ctx['dash_range_lock']
            fragment_info_dict['_dash_range_totals'] = ctx['dash_range_totals']
            fragment_info_dict['_dash_strict_resources'] = ctx['dash_strict_resources']
            fragment_info_dict['_dash_alias_targets'] = ctx['dash_alias_targets']
            fragment_info_dict['_dash_conflicting_resources'] = ctx['dash_conflicting_resources']
            # Sidefiles have no committed identity/content receipt. This also
            # covers a formerly ranged sidefile now used by an ordinary segment.
            for name in dict.fromkeys((fragment_filename, self.temp_name(fragment_filename))):
                self.try_remove(name)
                if os.path.lexists(name):
                    self.report_error('Unable to discard unverified DASH fragment')
                    return False

        frag_resume_len = 0
        if ctx['dl'].params.get('continuedl', True):
            frag_resume_len = self.filesize_or_none(self.temp_name(fragment_filename))
        fragment_info_dict['frag_resume_len'] = ctx['frag_resume_len'] = frag_resume_len

        cover = ctx.get('dash_cover')
        try:
            if cover is not None:
                success = self._download_dash_cover_fragment(ctx, cover, fragment_filename, fragment_info_dict)
            else:
                success, _ = ctx['dl'].download(fragment_filename, fragment_info_dict)
        finally:
            ctx['dash_integrity_failure'] = fragment_info_dict.get('_dash_integrity_failure', False)
        if not success:
            return False
        if fragment_info_dict.get('filetime'):
            ctx['fragment_filetime'] = fragment_info_dict.get('filetime')
        ctx['fragment_filename_sanitized'] = fragment_filename
        ctx['dash_receipt'] = fragment_info_dict.get('_dash_receipt')
        return True

    def _bootstrap_dash_cover(self, ctx, cover, filename, info):
        # The caller holds the bootstrap lock. Probe observations stay private
        # unless this tagged response becomes the first contributing fragment.
        histories = ('_dash_resource_validators', '_dash_effective_validators', '_dash_range_totals',
                     '_dash_strict_resources', '_dash_alias_targets', '_dash_conflicting_resources')
        probe_info = {**info, **{name: info[name].copy() for name in histories}}
        probe = None
        headers = HTTPHeaderDict(info['http_headers'])
        headers['Range'] = 'bytes=%d-%d' % (cover['start'], cover['end'] - 1)
        snapshot_dl = HttpQuietDownloader(self.ydl, {
            **ctx['dl'].params, 'continuedl': False, 'nopart': False,
        })

        def report_retry(err, count, retries):
            self.report_retry(err, count, retries, ctx['fragment_index'])

        for retry in RetryManager(self.params.get('fragment_retries'), report_retry):
            try:
                if probe is None:
                    if not ctx['dl'].download(filename, probe_info)[0]:
                        return False
                    probe = probe_info.get('_dash_receipt')
                    if probe is None:
                        self.report_error('Missing DASH range response receipt')
                        return False
                    if probe[2] is not None:
                        for name in histories:
                            info[name].update(probe_info[name])
                        if probe_info.get('filetime'):
                            info['filetime'] = probe_info['filetime']
                        info['_dash_receipt'] = probe
                        cover['mode'] = 'tagged'
                        return True
                    self.try_remove(filename)
                    if os.path.lexists(filename):
                        self.report_error('Unable to discard DASH probe sidefile')
                        return False

                snapshot_info = {'url': info['url'], 'http_headers': headers, '_strict_byte_range': True}
                with tempfile.TemporaryDirectory(prefix='yt-dlp-dash-') as directory:
                    snapshot_file = os.path.join(directory, 'range')
                    if not snapshot_dl.real_download(snapshot_file, snapshot_info):
                        return False
                    receipt = snapshot_info.get('_dash_receipt')
                    if (receipt is None or receipt[:2] != probe[:2]
                            or (probe[3] is not None and receipt[3] is not None and probe[3] != receipt[3])):
                        self.report_error('DASH covering response changed resource identity or length')
                        return False
                    with open(snapshot_file, 'rb') as stream:
                        snapshot = stream.read(cover['end'] - cover['start'] + 1)
                    if len(snapshot) != cover['end'] - cover['start']:
                        self.report_error('Incomplete DASH covering response')
                        return False
                cover.update(mode='snapshot', data=snapshot, receipt=(receipt[0], receipt[1], None, receipt[3]))
                return True
            except (HTTPError, IncompleteRead) as err:
                retry.error = err
        return False

    def _download_dash_cover_fragment(self, ctx, cover, filename, info):
        with cover['lock']:
            first = cover['mode'] is None
            if first:
                # Exceptions, cancellation and exhausted retries are terminal
                # for the waiters. Only this owner consumes bootstrap retries.
                cover['mode'] = 'failed'
                if not self._bootstrap_dash_cover(ctx, cover, filename, info):
                    return False
                if cover['mode'] == 'tagged':
                    return True
            elif cover['mode'] == 'failed':
                return False
            if cover['mode'] == 'snapshot':
                start, end, _ = parse_http_range(info['http_headers'].get('Range'))
                content = cover['data'][start - cover['start']:end - cover['start'] + 1]
                if len(content) != end - start + 1:
                    self.report_error('DASH fragment lies outside its covering response')
                    return False
                with open(filename, 'wb') as stream:
                    if stream.write(content) != len(content):
                        raise OSError('Incomplete DASH snapshot fragment write')
                info['_dash_receipt'] = cover['receipt']
                if not first:
                    ctx['dl']._hook_progress({
                        'status': 'finished', 'filename': filename,
                        'downloaded_bytes': len(content), 'total_bytes': len(content),
                        'ctx_id': ctx.get('ctx_id'),
                    }, info)
                return True
        return ctx['dl'].download(filename, info)[0]

    def _read_fragment(self, ctx):
        if not ctx.get('fragment_filename_sanitized'):
            return None
        try:
            down, frag_sanitized = self.sanitize_open(ctx['fragment_filename_sanitized'], 'rb')
        except FileNotFoundError:
            if ctx.get('live'):
                return None
            raise
        ctx['fragment_filename_sanitized'] = frag_sanitized
        with down:
            return down.read()

    def _append_fragment(self, ctx, frag_content):
        written = ctx['dest_stream'].write(frag_content)
        if written != len(frag_content):
            raise OSError('Incomplete aggregate fragment write')
        ctx['dest_stream'].flush()
        if 'committed_fragment_index' in ctx:
            ctx['committed_fragment_index'] = ctx['fragment_index']
        was_disabled = ctx.get('dash_resume_disabled', False)
        guarded = ctx.get('dash_resume_guard')
        keep = self.params.get('keep_fragments', False)
        # Only a successful unlink (or explicit retention) lets the checkpoint
        # authorize skipping this owned sidefile on restart.
        cleaned = not guarded or keep or self.try_remove(ctx['fragment_filename_sanitized'])
        if guarded and not was_disabled:
            ctx['dash_content_hash'].update(frag_content)
            ctx['dash_committed_bytes'] += len(frag_content)
            index = ctx['fragment_index']
            keys = ctx.get('dash_resume_keys')
            if keys is not None:
                ctx['dash_prefix_hash'].update(keys[index - 1])
            validators = ctx['dash_committed_validators']
            totals = ctx['dash_committed_totals']
            receipt = ctx.get('dash_receipt')
            if receipt is not None:
                key, effective, validator, total = receipt
            if (not cleaned or receipt is None or validator is None or total is None or not 0 <= total <= DASH_MAX_RESOURCE_SIZE
                    or (key in validators and validators[key] != validator)
                    or (key not in validators and len(validators) >= 256)
                    or (effective in totals and totals[effective] != total)):
                ctx['dash_resume_disabled'] = True
                validators.clear()
                totals.clear()
                ctx['extra_state'] = {'dash_resume_version': 6, 'disabled': True}
            else:
                if key not in validators:
                    if not validators:
                        ctx['dash_receipts_hash'] = hashlib.sha256()
                    self._hash_dash_receipt(ctx['dash_receipts_hash'], key, validator, total)
                    validators[key] = validator
                    totals[effective] = total
                ctx['extra_state'] = {
                    'dash_resume_version': 6,
                    'length': ctx['dash_committed_bytes'],
                    'content_sha256': ctx['dash_content_hash'].hexdigest(),
                    'prefix_sha256': ctx['dash_prefix_hash'].hexdigest(),
                    'receipts_sha256': ctx['dash_receipts_hash'].hexdigest(),
                    'resource_count': len(validators),
                }
        journal = self.__do_ytdl_file(ctx)
        if journal and not (guarded and was_disabled):
            self._write_ytdl_file(ctx)
        if not guarded and not keep:
            self.try_remove(ctx['fragment_filename_sanitized'])
        del ctx['fragment_filename_sanitized']

    @staticmethod
    def _hash_dash_receipt(digest, key, validator, total):
        # Requested URL hash, effective URL hash, strong ETag hash, exact size.
        # Fixed-width fields bind the first committed observation of each URL.
        digest.update(bytes.fromhex(key + validator[0] + validator[1]) + total.to_bytes(8, 'big'))

    def _verify_dash_prefix(self, ctx, resume_len):
        index = ctx['fragment_index']
        state = ctx.get('extra_state')
        keys = ctx.get('dash_resume_keys')
        urls = ctx.get('dash_resume_urls')
        if (ctx.get('ytdl_corrupt') or keys is None or urls is None or ctx.get('dash_resume_has_body')
                or type(index) is not int or not 0 < index <= len(keys) or not isinstance(state, dict)
                or state.keys() != {'dash_resume_version', 'length', 'prefix_sha256', 'content_sha256',
                                    'receipts_sha256', 'resource_count'}
                or type(state['dash_resume_version']) is not int or state['dash_resume_version'] != 6
                or type(state['length']) is not int or state['length'] != resume_len
                or not os.path.isfile(ctx['tmpfilename'])
                or type(state['resource_count']) is not int or not 0 < state['resource_count'] <= 256
                or any(not isinstance(state[field], str) or not re.fullmatch('[0-9a-f]{64}', state[field])
                       for field in ('prefix_sha256', 'content_sha256', 'receipts_sha256'))):
            return False
        # Each descriptor binds the format headers and original URL. Revalidate
        # each distinct HTTP target in first-commit order, as the writer does.
        completed_urls = {}
        for url in itertools.islice(urls, index):
            completed_urls[dash_request_url(url)] = None
            if len(completed_urls) > state['resource_count']:
                return False
        if len(completed_urls) != state['resource_count']:
            return False
        prefix = hashlib.sha256()
        for key in keys[:index]:
            prefix.update(key)
        if prefix.hexdigest() != state['prefix_sha256']:
            return False
        content = hashlib.sha256()
        if resume_len:
            try:
                with open(ctx['tmpfilename'], 'rb') as stream:
                    content = hashlib.file_digest(stream, 'sha256')
            except OSError:
                return False
        if content.hexdigest() != state.get('content_sha256'):
            return False

        receipts_hash = hashlib.sha256()
        verified = {}
        verified_totals = {}
        verified_effective = {}
        headers = HTTPHeaderDict(ctx.get('dash_resume_headers'))
        headers['Accept-Encoding'] = 'identity'
        for name in ('Range', 'If-Range', 'If-Match', 'If-None-Match', 'If-Modified-Since', 'If-Unmodified-Since'):
            headers.pop(name, None)
        for url in completed_urls:
            key = dash_resource_key(url)
            try:
                with self.ydl.urlopen(Request(url, headers=headers, method='HEAD')) as response:
                    lengths = response.headers.get_all('Content-Length', [])
                    expected = dash_response_validator(response)
                    total = parse_http_size(lengths[0]) if len(lengths) == 1 else None
                    if (response.status != 200 or expected is None or total is None
                            or response.headers.get_all('Content-Range', [])
                            or response.headers.get('Content-Encoding', 'identity').lower() != 'identity'
                            or len(response.headers.get_all('Content-Encoding', [])) > 1
                            or response.headers.get_all('Transfer-Encoding', [])
                            or (expected[0] in verified_totals and verified_totals[expected[0]] != total)
                            or (expected[0] in verified_effective and verified_effective[expected[0]] != expected)):
                        return False
                    verified_effective[expected[0]] = expected
                    verified_totals[expected[0]] = total
            except HTTPError as err:
                err.close()
                return False
            except RequestError:
                return False
            self._hash_dash_receipt(receipts_hash, key, expected, total)
            verified[key] = expected
        if receipts_hash.hexdigest() != state['receipts_sha256']:
            return False
        ctx['dash_resource_validators'].update(verified)
        ctx['dash_effective_validators'].update(verified_effective)
        ctx['dash_range_totals'].update(verified_totals)
        ctx['dash_committed_validators'].update(verified)
        ctx['dash_committed_totals'].update(verified_totals)
        ctx['dash_strict_resources'].update(verified)
        ctx['dash_strict_resources'].update(verified_effective)
        ctx['dash_alias_targets'].update((key, {value[0]}) for key, value in verified.items())
        ctx.update(dash_receipts_hash=receipts_hash, dash_prefix_hash=prefix, dash_content_hash=content, dash_committed_bytes=resume_len or 0)
        return True

    def _prepare_frag_download(self, ctx):
        if not ctx.setdefault('live', False) and ctx['total_frags'] is not None:
            total_frags_str = '%d' % ctx['total_frags']
            ad_frags = ctx.get('ad_frags', 0)
            if ad_frags:
                total_frags_str += ' (not including %d ad)' % ad_frags
        else:
            total_frags_str = 'unknown (live)'
        self.to_screen(f'[{self.FD_NAME}] Total fragments: {total_frags_str}')
        self.report_destination(ctx['filename'])
        dl = HttpQuietDownloader(self.ydl, {
            **self.params,
            'noprogress': True,
            'test': False,
            'sleep_interval': 0,
            'max_sleep_interval': 0,
            'sleep_interval_subtitles': 0,
        })
        tmpfilename = self.temp_name(ctx['filename'])
        open_mode = 'wb'

        # Establish possible resume length
        resume_len = self.filesize_or_none(tmpfilename)
        if resume_len > 0:
            open_mode = 'ab'

        # Should be initialized before ytdl file check
        ctx.update({
            'tmpfilename': tmpfilename,
            'fragment_index': 0,
        })

        if ctx.get('dash_resume_guard'):
            # Only a verified committed prefix may be reused. Unknown/lazy
            # descriptors and legacy journals restart without consuming them.
            journal = self.__do_ytdl_file(ctx)
            eligible = (journal and self.params.get('continuedl', True)
                        and ctx.get('dash_resume_keys') is not None and not ctx.get('dash_resume_has_body'))
            if eligible and os.path.isfile(self.ytdl_filename(ctx['filename'])):
                self._read_ytdl_file(ctx)
            if not eligible or not self._verify_dash_prefix(ctx, resume_len):
                ctx['fragment_index'] = resume_len = 0
                open_mode = 'wb'
                ctx.update(
                    dash_prefix_hash=hashlib.sha256(), dash_content_hash=hashlib.sha256(),
                    dash_committed_bytes=0, extra_state={'dash_resume_version': 6})
                ctx.pop('ytdl_corrupt', None)
                ctx['dash_resource_validators'].clear()
                ctx['dash_effective_validators'].clear()
                ctx['dash_range_totals'].clear()
                ctx['dash_committed_validators'].clear()
                ctx['dash_committed_totals'].clear()
                ctx['dash_strict_resources'].clear()
                ctx['dash_alias_targets'].clear()
                ctx['dash_conflicting_resources'].clear()
            if not eligible:
                ctx['dash_resume_disabled'] = True
                ctx['extra_state'] = {'dash_resume_version': 6, 'disabled': True}
            if journal:
                self._write_ytdl_file(ctx)
        elif self.__do_ytdl_file(ctx):
            ytdl_file_exists = os.path.isfile(self.ytdl_filename(ctx['filename']))
            continuedl = self.params.get('continuedl', True)
            if continuedl and ytdl_file_exists:
                self._read_ytdl_file(ctx)
                is_corrupt = ctx.get('ytdl_corrupt') is True
                index = ctx['fragment_index']
                state = ctx.get('extra_state')
                is_inconsistent = ((isinstance(state, dict) and 'dash_resume_version' in state)
                                   or type(index) is not int or index < 0
                                   or (ctx['total_frags'] is not None and index > ctx['total_frags'])
                                   or (index > 0 and not resume_len))
                if is_corrupt or is_inconsistent:
                    self.report_warning('Inconsistent or corrupt fragment journal. Restarting from the beginning ...')
                    ctx['fragment_index'] = resume_len = 0
                    open_mode = 'wb'
                    ctx.pop('ytdl_corrupt', None)
                    self._write_ytdl_file(ctx)
            else:
                if not continuedl:
                    if ytdl_file_exists:
                        self._read_ytdl_file(ctx)
                    ctx['fragment_index'] = resume_len = 0
                self._write_ytdl_file(ctx)
                assert ctx['fragment_index'] == 0

        dest_stream, tmpfilename = self.sanitize_open(tmpfilename, open_mode)

        ctx.update({
            'dl': dl,
            'dest_stream': dest_stream,
            'tmpfilename': tmpfilename,
            # Total complete fragments downloaded so far in bytes
            'complete_frags_downloaded_bytes': resume_len,
        })

    def _start_frag_download(self, ctx, info_dict):
        resume_len = ctx['complete_frags_downloaded_bytes']
        total_frags = ctx['total_frags']
        ctx_id = ctx.get('ctx_id')
        # Stores the download progress, updated by the progress hook
        state = {
            'status': 'downloading',
            'downloaded_bytes': resume_len,
            'fragment_index': ctx['fragment_index'],
            'fragment_count': total_frags,
            'filename': ctx['filename'],
            'tmpfilename': ctx['tmpfilename'],
        }

        ctx['started'] = time.time()
        progress = ProgressCalculator(resume_len)

        def frag_progress_hook(s):
            if s['status'] not in ('downloading', 'finished'):
                return

            if not total_frags and ctx.get('fragment_count'):
                state['fragment_count'] = ctx['fragment_count']

            if ctx_id is not None and s.get('ctx_id') != ctx_id:
                return

            state['max_progress'] = ctx.get('max_progress')
            state['progress_idx'] = ctx.get('progress_idx')

            state['elapsed'] = progress.elapsed
            frag_total_bytes = s.get('total_bytes') or 0
            s['fragment_info_dict'] = s.pop('info_dict', {})

            # XXX: Fragment resume is not accounted for here
            if not ctx['live']:
                estimated_size = (
                    (ctx['complete_frags_downloaded_bytes'] + frag_total_bytes)
                    / (state['fragment_index'] + 1) * (total_frags or 1))
                progress.total = estimated_size
                progress.update(s.get('downloaded_bytes'))
                state['total_bytes_estimate'] = progress.total
            else:
                progress.update(s.get('downloaded_bytes'))

            if s['status'] == 'finished':
                state['fragment_index'] += 1
                if 'committed_fragment_index' not in ctx:
                    ctx['fragment_index'] = state['fragment_index']
                progress.thread_reset()

            state['downloaded_bytes'] = ctx['complete_frags_downloaded_bytes'] = progress.downloaded
            state['speed'] = ctx['speed'] = progress.speed.smooth
            state['eta'] = progress.eta.smooth

            self._hook_progress(state, info_dict)

        ctx['dl'].add_progress_hook(frag_progress_hook)

        return ctx['started']

    def _finish_frag_download(self, ctx, info_dict):
        if ctx['tmpfilename'] != '-':
            ctx['dest_stream'].close()
        else:
            ctx['dest_stream'].flush()
        elapsed = time.time() - ctx['started']

        to_file = ctx['tmpfilename'] != '-'
        if to_file:
            downloaded_bytes = self.filesize_or_none(ctx['tmpfilename'])
        else:
            downloaded_bytes = ctx['complete_frags_downloaded_bytes']

        if not downloaded_bytes:
            if to_file:
                self.try_remove(ctx['tmpfilename'])
            self.report_error('The downloaded file is empty')
            return False
        elif to_file:
            if not self.try_rename(ctx['tmpfilename'], ctx['filename']):
                return False
            filetime = ctx.get('fragment_filetime')
            if self.params.get('updatetime') and filetime:
                with contextlib.suppress(Exception):
                    os.utime(ctx['filename'], (time.time(), filetime))

        if self.__do_ytdl_file(ctx):
            self.try_remove(self.ytdl_filename(ctx['filename']))
        self._hook_progress({
            'downloaded_bytes': downloaded_bytes,
            'total_bytes': downloaded_bytes,
            'filename': ctx['filename'],
            'status': 'finished',
            'elapsed': elapsed,
            'ctx_id': ctx.get('ctx_id'),
            'max_progress': ctx.get('max_progress'),
            'progress_idx': ctx.get('progress_idx'),
        }, info_dict)
        return True

    def _prepare_external_frag_download(self, ctx):
        if 'live' not in ctx:
            ctx['live'] = False
        if not ctx['live']:
            total_frags_str = '%d' % ctx['total_frags']
            ad_frags = ctx.get('ad_frags', 0)
            if ad_frags:
                total_frags_str += ' (not including %d ad)' % ad_frags
        else:
            total_frags_str = 'unknown (live)'
        self.to_screen(f'[{self.FD_NAME}] Total fragments: {total_frags_str}')

        tmpfilename = self.temp_name(ctx['filename'])

        # Should be initialized before ytdl file check
        ctx.update({
            'tmpfilename': tmpfilename,
            'fragment_index': 0,
        })

    def decrypter(self, info_dict):
        _key_cache = {}

        def _get_key(url):
            if url not in _key_cache:
                _key_cache[url] = self.ydl.urlopen(self._prepare_url(info_dict, url)).read()
            return _key_cache[url]

        def decrypt_fragment(fragment, frag_content):
            if frag_content is None:
                return
            decrypt_info = fragment.get('decrypt_info')
            if not decrypt_info or decrypt_info['METHOD'] != 'AES-128':
                return frag_content
            iv = decrypt_info.get('IV') or struct.pack('>8xq', fragment['media_sequence'])
            decrypt_info['KEY'] = (decrypt_info.get('KEY')
                                   or _get_key(traverse_obj(info_dict, ('hls_aes', 'uri')) or decrypt_info['URI']))
            # Don't decrypt the content in tests since the data is explicitly truncated and it's not to a valid block
            # size (see https://github.com/ytdl-org/youtube-dl/pull/27660). Tests only care that the correct data downloaded,
            # not what it decrypts to.
            if self.params.get('test', False):
                return frag_content
            return unpad_pkcs7(aes_cbc_decrypt_bytes(frag_content, decrypt_info['KEY'], iv))

        return decrypt_fragment

    def download_and_append_fragments_multiple(self, *args, **kwargs):
        """
        @params (ctx1, fragments1, info_dict1), (ctx2, fragments2, info_dict2), ...
                all args must be either tuple or list
        """
        interrupt_trigger = [True]
        max_progress = len(args)
        if max_progress == 1:
            return self.download_and_append_fragments(*args[0], **kwargs)
        max_workers = self.params.get('concurrent_fragment_downloads', 1)
        if max_progress > 1:
            self._prepare_multiline_status(max_progress)
        is_live = any(traverse_obj(args, (..., 2, 'is_live')))

        def thread_func(idx, ctx, fragments, info_dict, tpe):
            ctx['max_progress'] = max_progress
            ctx['progress_idx'] = idx
            return self.download_and_append_fragments(
                ctx, fragments, info_dict, **kwargs, tpe=tpe, interrupt_trigger=interrupt_trigger)

        class FTPE(concurrent.futures.ThreadPoolExecutor):
            # has to stop this or it's going to wait on the worker thread itself
            def __exit__(self, exc_type, exc_val, exc_tb):
                pass

        if os.name == 'nt':
            def future_result(future):
                while True:
                    try:
                        return future.result(0.1)
                    except KeyboardInterrupt:
                        raise
                    except TimeoutError:
                        continue
        else:
            def future_result(future):
                return future.result()

        def interrupt_trigger_iter(fg):
            for f in fg:
                if not interrupt_trigger[0]:
                    break
                yield f

        jobs = []
        result = True
        cleanup_error = None
        primary_error = None
        with contextlib.ExitStack() as cleanup:
            def shutdown(pool):
                nonlocal cleanup_error
                try:
                    pool.shutdown(wait=True)
                except BaseException as err:
                    if cleanup_error is None:
                        cleanup_error = err

            try:
                for idx, (ctx, fragments, info_dict) in enumerate(args):
                    tpe = FTPE(math.ceil(max_workers / max_progress))
                    cleanup.callback(shutdown, tpe)
                    jobs.append(tpe.submit(thread_func, idx, ctx, interrupt_trigger_iter(fragments), info_dict, tpe))
                for job in jobs:
                    try:
                        result = future_result(job) and result
                    except KeyboardInterrupt:
                        interrupt_trigger[0] = False
            except BaseException as err:
                primary_error = err
                interrupt_trigger[0] = False
                raise
        if cleanup_error is not None and primary_error is None:
            raise cleanup_error
        if not interrupt_trigger[0] and not is_live:
            raise KeyboardInterrupt
        # we expect the user wants to stop and DO WANT the preceding postprocessors to run;
        # so returning a intermediate result here instead of KeyboardInterrupt on live
        return result

    def download_and_append_fragments(self, ctx, fragments, info_dict, **kwargs):
        ctx['committed_fragment_index'] = ctx['fragment_index']
        try:
            return self._download_and_append_fragments(ctx, fragments, info_dict, **kwargs)
        finally:
            # The aggregate belongs to the writer, even when a fragment worker fails.
            if ctx['tmpfilename'] != '-' and not ctx['dest_stream'].closed:
                primary_error = sys.exc_info()[0] is not None
                try:
                    ctx['dest_stream'].close()
                except BaseException:
                    if not primary_error:
                        raise

    def _download_and_append_fragments(
            self, ctx, fragments, info_dict, *, is_fatal=(lambda idx: False),
            pack_func=(lambda content, idx: content), finish_func=None,
            tpe=None, interrupt_trigger=(True, )):

        if not self.params.get('skip_unavailable_fragments', True):
            is_fatal = lambda _: True

        def download_fragment(fragment, ctx):
            if not interrupt_trigger[0]:
                return

            frag_index = ctx['fragment_index'] = fragment['frag_index']
            ctx['last_error'] = None
            ctx.pop('fragment_filename_sanitized', None)
            ctx['dash_receipt'] = None
            ctx['dash_integrity_failure'] = False
            headers = HTTPHeaderDict(info_dict.get('http_headers'))
            byte_range = fragment.get('byte_range')
            if byte_range:
                headers['Range'] = 'bytes=%d-%d' % (byte_range['start'], byte_range['end'] - 1)

            # Never skip the first fragment
            fatal = ctx.get('dash_resume_guard') or fragment.get('_strict_byte_range') or is_fatal(fragment.get('index') or (frag_index - 1))

            def error_callback(err, count, retries):
                self.report_retry(err, count, retries, frag_index, fatal)
                ctx['last_error'] = err

            for retry in RetryManager(self.params.get('fragment_retries'), error_callback):
                try:
                    ctx['fragment_count'] = fragment.get('fragment_count')
                    fragment_info = ({**info_dict, '_strict_byte_range': True}
                                     if fragment.get('_strict_byte_range') else info_dict)
                    if not self._download_fragment(
                            ctx, fragment['url'], fragment_info, headers, info_dict.get('request_data')):
                        return
                except (HTTPError, IncompleteRead) as err:
                    retry.error = err
                    continue
                except DownloadError:  # has own retry settings
                    if fatal or ctx.get('dash_integrity_failure'):
                        raise

        def append_fragment(frag_content, fragment, ctx):
            frag_index = fragment['frag_index']
            if ctx.get('dash_integrity_failure'):
                self.report_error(f'DASH fragment {frag_index} failed integrity validation')
                return False
            if frag_content or (frag_content == b'' and ctx.get('dash_receipt') and ctx['dash_receipt'][3] == 0):
                self._append_fragment(ctx, pack_func(frag_content, frag_index))
            elif not ctx.get('dash_resume_guard') and not fragment.get('_strict_byte_range') and not is_fatal(frag_index - 1):
                self.report_skip_fragment(frag_index, 'fragment not found')
            else:
                self.report_error(f'fragment {frag_index} not found, unable to continue')
                return False
            return True

        decrypt_fragment = self.decrypter(info_dict)

        max_workers = math.ceil(
            self.params.get('concurrent_fragment_downloads', 1) / ctx.get('max_progress', 1))
        if max_workers > 1:
            def _download_fragment(fragment):
                ctx_copy = ctx.copy()
                download_fragment(fragment, ctx_copy)
                return (fragment, ctx_copy.get('fragment_filename_sanitized'),
                        ctx_copy.get('dash_receipt'), ctx_copy.get('dash_integrity_failure'))

            with tpe or concurrent.futures.ThreadPoolExecutor(max_workers) as pool:
                try:
                    for fragment, frag_filename, receipt, integrity_failure in pool.map(_download_fragment, fragments):
                        ctx.update({
                            'fragment_filename_sanitized': frag_filename,
                            'fragment_index': fragment['frag_index'],
                            'dash_receipt': receipt,
                            'dash_integrity_failure': integrity_failure,
                        })
                        if not append_fragment(decrypt_fragment(fragment, self._read_fragment(ctx)), fragment, ctx):
                            return False
                except KeyboardInterrupt:
                    self._finish_multiline_status()
                    self.report_error(
                        'Interrupted by user. Waiting for all threads to shutdown...', is_error=False, tb=False)
                    pool.shutdown(wait=False)
                    raise
        else:
            for fragment in fragments:
                if not interrupt_trigger[0]:
                    break
                try:
                    download_fragment(fragment, ctx)
                    ctx['fragment_index'] = fragment['frag_index']
                    result = append_fragment(
                        decrypt_fragment(fragment, self._read_fragment(ctx)), fragment, ctx)
                except KeyboardInterrupt:
                    if info_dict.get('is_live'):
                        break
                    raise
                if not result:
                    return False

        if not interrupt_trigger[0] and not info_dict.get('is_live'):
            return False
        if finish_func is not None:
            tail = finish_func()
            written = ctx['dest_stream'].write(tail)
            if written != len(tail):
                raise OSError('Incomplete aggregate finalization write')
            ctx['dest_stream'].flush()
        return self._finish_frag_download(ctx, info_dict)
