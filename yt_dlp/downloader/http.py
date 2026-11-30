import hashlib
import os
import random
import re
import time
import urllib.parse

from .common import FileDownloader
from ..networking import Request
from ..networking.exceptions import (
    CertificateVerifyError,
    HTTPError,
    TransportError,
)
from ..utils import (
    ContentTooShortError,
    RetryManager,
    ThrottledDownload,
    int_or_none,
    parse_http_range,
    try_call,
)
from ..utils.networking import HTTPHeaderDict


# Bound resource coordinates and persisted integer lengths independently of
# the interpreter's configurable decimal-to-integer conversion limit.
DASH_MAX_RESOURCE_SIZE = (1 << 63) - 1


def parse_http_size(value):
    """Parse a wire decimal within the supported signed 63-bit resource space."""
    if not value or len(value) > 65536 or not value.isascii() or not value.isdecimal():
        return None
    significant = value.lstrip('0') or '0'
    if len(significant) <= 19:
        size = int(significant)
        if size <= DASH_MAX_RESOURCE_SIZE:
            return size


def parse_content_range(value):
    match = re.fullmatch(r'bytes ([0-9]+)-([0-9]+)/([0-9]+|\*)', value, re.I)
    if not match:
        return None
    start, end, total = map(parse_http_size, match.groups())
    if (start is None or end is None or not start <= end < DASH_MAX_RESOURCE_SIZE
            or (match[3] != '*' and (total is None or end >= total))):
        return None
    return start, end, total


def dash_merge_extent(previous, total, lower):
    """Positive: exact size; negative: lower bound; zero: contradiction."""
    if previous == 0:
        return 0
    if previous is not None:
        if previous > 0:
            if lower > previous or (total is not None and total != previous):
                return 0
            return previous
        lower = max(lower, -previous)
    if total is not None:
        return total if total >= lower else 0
    return -lower


def dash_resource_key(url):
    return hashlib.sha256(urllib.parse.urldefrag(url)[0].encode()).hexdigest()


def dash_response_validator(response):
    tags = response.headers.get_all('ETag', [])
    if len(tags) == 1 and re.fullmatch(r'"[\x21\x23-\x7e\x80-\xff]*"', tags[0]):
        return [dash_resource_key(response.url), hashlib.sha256(tags[0].encode('latin-1')).hexdigest()]


class HttpFD(FileDownloader):
    def real_download(self, filename, info_dict):
        url = info_dict['url']
        request_data = info_dict.get('request_data', None)
        request_extensions = {}
        impersonate_target = self._get_impersonate_target(info_dict)
        if impersonate_target is not None:
            request_extensions['impersonate'] = impersonate_target

        class DownloadContext(dict):
            __getattr__ = dict.get
            __setattr__ = dict.__setitem__
            __delattr__ = dict.__delitem__

        ctx = DownloadContext()
        ctx.filename = filename
        ctx.tmpfilename = self.temp_name(filename)
        ctx.stream = None

        # Disable compression
        headers = HTTPHeaderDict({'Accept-Encoding': 'identity'}, info_dict.get('http_headers'))

        is_test = self.params.get('test', False)
        chunk_size = self._TEST_FILE_SIZE if is_test else (
            self.params.get('http_chunk_size')
            or info_dict.get('downloader_options', {}).get('http_chunk_size')
            or 0)

        ctx.open_mode = 'wb'
        ctx.resume_len = 0
        ctx.block_size = self.params.get('buffersize', 1024)
        ctx.start_time = time.time()

        # parse given Range
        caller_range = headers.get('Range')
        single_range = re.fullmatch(r'bytes=([0-9]*)-([0-9]*)', caller_range or '', re.I)
        req_start = req_end = None
        if single_range:
            req_start, req_end = map(parse_http_size, single_range.groups())
            if (any(raw and parsed is None for raw, parsed in zip(single_range.groups(), (req_start, req_end), strict=True))
                    or (req_start is None and not req_end)
                    or (req_start is not None and req_end is not None and req_start > req_end)):
                self.report_error('Invalid HTTP byte selection')
                return False
        strict_range = info_dict.get('_strict_byte_range')
        validators = info_dict.get('_dash_resource_validators')
        effective_validators = info_dict.get('_dash_effective_validators')
        if validators is not None:
            headers['Accept-Encoding'] = 'identity'
            # A guarded logical fragment must come from one contributing
            # response, even when a lazy plan has not yet exposed a range.
            chunk_size = 0
            if not strict_range:
                headers.pop('Range', None)
                req_start = req_end = single_range = None
        if strict_range:
            if req_start is None or req_end is None or not 0 <= req_start <= req_end < DASH_MAX_RESOURCE_SIZE:
                self.report_error('Invalid bounded DASH HTTP range')
                return False
            expected_length = req_end - req_start + 1
            # Strict fragment requests already have a bounded size.
            chunk_size = 0
            headers['Accept-Encoding'] = 'identity'

        if self.params.get('continuedl', True):
            # Establish possible resume length
            if os.path.isfile(ctx.tmpfilename):
                ctx.resume_len = os.path.getsize(ctx.tmpfilename)

        # A partial file has no record of the caller selection that created it.
        # Replay caller-supplied ranges verbatim, including suffix and custom ranges.
        if caller_range is not None:
            chunk_size = 0
        if caller_range is not None or validators is not None:
            ctx.resume_len = 0
        ctx.is_resume = ctx.resume_len > 0

        class SucceedDownload(Exception):
            pass

        class RetryDownload(Exception):
            def __init__(self, source_error):
                self.source_error = source_error

        class NextFragment(Exception):
            pass

        def establish_connection():
            ctx.chunk_size = (random.randint(int(chunk_size * 0.95), chunk_size)
                              if not is_test and chunk_size else chunk_size)
            if ctx.resume_len > 0:
                range_start = ctx.resume_len
                if req_start is not None:
                    # offset the beginning of Range to be within request
                    range_start += req_start
                if ctx.is_resume:
                    self.report_resuming_byte(ctx.resume_len)
                ctx.open_mode = 'ab'
            elif strict_range:
                range_start = req_start
            elif ctx.chunk_size > 0:
                range_start = 0
            else:
                range_start = None
            ctx.is_resume = False

            if ctx.chunk_size:
                chunk_aware_end = range_start + ctx.chunk_size - 1
                # we're not allowed to download outside Range
                range_end = chunk_aware_end if req_end is None else min(chunk_aware_end, req_end)
            elif req_end is not None:
                # there's no need for chunked downloads, so download until the end of Range
                range_end = req_end
            else:
                range_end = None

            if try_call(lambda: range_start > range_end):
                ctx.resume_len = 0
                ctx.open_mode = 'wb'
                raise RetryDownload(Exception(f'Conflicting range. (start={range_start} > end={range_end})'))

            if try_call(lambda: range_end >= ctx.content_len):
                range_end = ctx.content_len - 1

            request = Request(url, request_data, headers, extensions=request_extensions)
            has_range = range_start is not None
            if has_range:
                request.headers['Range'] = f'bytes={int(range_start)}-{int_or_none(range_end) if range_end is not None else ""}'
            # Establish connection
            try:
                ctx.data = self.ydl.urlopen(request)
                if strict_range:
                    content_range = ctx.data.headers.get('Content-Range', '')
                    match = re.fullmatch(r'bytes ([0-9]+)-([0-9]+)/([0-9]+|\*)', content_range, re.I)
                    length = ctx.data.headers.get('Content-Length')
                    if (ctx.data.status != 206 or not match
                            or any(len(value) > 19 for value in match.groups() if value != '*')
                            or (match[3] != '*' and int(match[3]) > DASH_MAX_RESOURCE_SIZE)
                            or any(len(ctx.data.headers.get_all(name, [])) > 1 for name in (
                                'Content-Range', 'Content-Length', 'Content-Encoding', 'Transfer-Encoding'))
                            or (ctx.data.headers.get('Transfer-Encoding', '').lower() not in ('', 'chunked'))
                            or (length is not None and ctx.data.headers.get('Transfer-Encoding'))
                            or int_or_none(match[1]) != range_start or int_or_none(match[2]) != range_end
                            or (match[3] != '*' and (int_or_none(match[3]) or 0) <= range_end)
                            or (length is not None and (
                                not re.fullmatch(r'[0-9]+', length)
                                or int_or_none(length) != range_end - range_start + 1))
                            or ctx.data.headers.get('Content-Encoding', 'identity').lower() != 'identity'):
                        ctx.data.close()
                        ctx.data_len = None
                        self.report_error('Server did not return the requested DASH byte range')
                        return
                    ctx.dash_total = int_or_none(match[3])
                    ctx.data_len = expected_length
                    return
                if validators is not None:
                    length = ctx.data.headers.get('Content-Length')
                    if (ctx.data.status != 200 or ctx.data.headers.get('Content-Range') is not None
                            or any(len(ctx.data.headers.get_all(name, [])) > 1 for name in (
                                'Content-Length', 'Content-Encoding', 'Transfer-Encoding'))
                            or ctx.data.headers.get('Content-Encoding', 'identity').lower() != 'identity'
                            or ctx.data.headers.get('Transfer-Encoding', '').lower() not in ('', 'chunked')
                            or (length is not None and (
                                ctx.data.headers.get('Transfer-Encoding')
                                or not re.fullmatch(r'[0-9]{1,19}', length)
                                or int(length) > DASH_MAX_RESOURCE_SIZE))):
                        info_dict['_dash_integrity_failure'] = True
                        self.report_error('Server did not return a complete identity-encoded DASH fragment')
                        return
                if single_range:
                    response_range = parse_content_range(ctx.data.headers.get('Content-Range', ''))
                    if response_range:
                        start, end, total = response_range
                        # A suffix or open end requires a known representation length.
                        if req_start is None:
                            matches = total is not None and (start, end) == (max(0, total - req_end), total - 1)
                        elif req_end is None:
                            matches = total is not None and (start, end) == (req_start, total - 1)
                        else:
                            matches = start == req_start and end == (req_end if total is None else min(req_end, total - 1))
                    length = ctx.data.headers.get('Content-Length')
                    if (ctx.data.status != 206 or not response_range or not matches
                            or any(len(ctx.data.headers.get_all(name, [])) > 1 for name in (
                                'Content-Range', 'Content-Length', 'Content-Encoding', 'Transfer-Encoding'))
                            or ctx.data.headers.get('Content-Encoding', 'identity').lower() != 'identity'
                            or ctx.data.headers.get('Transfer-Encoding', '').lower() not in ('', 'chunked')
                            or (length is not None and (
                                ctx.data.headers.get('Transfer-Encoding') or parse_http_size(length) != end - start + 1))):
                        self.report_error('Server did not return the caller-selected HTTP byte range')
                        return
                    ctx.data_len = end - start + 1
                    return
                # When trying to resume, Content-Range HTTP header of response has to be checked
                # to match the value of requested Range HTTP header. This is due to a webservers
                # that don't support resuming and serve a whole file with no Content-Range
                # set in response despite of requested Range (see
                # https://github.com/ytdl-org/youtube-dl/issues/6057#issuecomment-126129799)
                if has_range:
                    content_range = ctx.data.headers.get('Content-Range')
                    content_range_start, content_range_end, content_len = parse_http_range(content_range)
                    # Content-Range is present and matches requested Range, resume is possible
                    if range_start == content_range_start and (
                            # Non-chunked download
                            not ctx.chunk_size
                            # Chunked download and requested piece or
                            # its part is promised to be served
                            or content_range_end == range_end
                            or content_len < range_end):
                        ctx.content_len = content_len
                        if content_len or req_end:
                            ctx.data_len = min(content_len or req_end, req_end or content_len) - (req_start or 0)
                        return
                    # Content-Range is either not present or invalid. Assuming remote webserver is
                    # trying to send the whole file, resume is not possible, so wiping the local file
                    # and performing entire redownload
                    elif range_start > 0:
                        self.report_unable_to_resume()
                    ctx.resume_len = 0
                    ctx.open_mode = 'wb'
                ctx.data_len = ctx.content_len = int_or_none(ctx.data.headers.get('Content-length', None))
            except HTTPError as err:
                err.close()
                if strict_range:
                    if 500 <= err.status < 600:
                        raise RetryDownload(err)
                    raise
                if err.status == 416:
                    # Only a synthesized whole-file resume range may be
                    # removed. Never widen caller-selected or guarded requests.
                    if caller_range is not None or validators is not None or not ctx.resume_len:
                        raise
                    # Unable to resume (requested range not satisfiable)
                    try:
                        # Open the connection again without the range header
                        fallback_headers = HTTPHeaderDict(headers)
                        fallback_headers.pop('Range', None)
                        ctx.data = self.ydl.urlopen(
                            Request(url, request_data, fallback_headers, extensions=request_extensions))
                        content_length = ctx.data.headers.get('Content-Length')
                    except HTTPError as fallback_err:
                        fallback_err.close()
                        if 500 <= fallback_err.status < 600:
                            raise RetryDownload(fallback_err)
                        raise
                    else:
                        # Examine the reported length
                        if ctx.data.status != 200 or ctx.data.headers.get('Content-Range') is not None:
                            raise RetryDownload(OSError('Server did not return a complete response after HTTP 416'))
                        if content_length is not None and int_or_none(content_length) == ctx.resume_len:
                            # A size mismatch cannot establish completion.
                            self.report_file_already_downloaded(ctx.filename)
                            if not self.try_rename(ctx.tmpfilename, ctx.filename):
                                raise RetryDownload(OSError('Unable to publish downloaded file'))
                            self._hook_progress({
                                'filename': ctx.filename,
                                'status': 'finished',
                                'downloaded_bytes': ctx.resume_len,
                                'total_bytes': ctx.resume_len,
                            }, info_dict)
                            raise SucceedDownload
                        else:
                            # The length does not match, we start the download over
                            self.report_unable_to_resume()
                            ctx.resume_len = 0
                            ctx.open_mode = 'wb'
                            return
                elif err.status < 500 or err.status >= 600:
                    # Unexpected HTTP error
                    raise
                raise RetryDownload(err)
            except CertificateVerifyError:
                raise
            except TransportError as err:
                raise RetryDownload(err)

        def close_stream():
            if ctx.stream is not None:
                if ctx.tmpfilename != '-':
                    ctx.stream.close()
                ctx.stream = None

        def download():
            data_len = ctx.data.headers.get('Content-length')

            if ctx.data.headers.get('Content-encoding'):
                # Content-encoding is present, Content-length is not reliable anymore as we are
                # doing auto decompression. (See: https://github.com/yt-dlp/yt-dlp/pull/6176)
                data_len = None

            # Range HTTP header may be ignored/unsupported by a webserver
            # (e.g. extractor/scivee.py, extractor/bambuser.py).
            # However, for a test we still would like to download just a piece of a file.
            # To achieve this we limit data_len to _TEST_FILE_SIZE and manually control
            # block size when downloading a file.
            if is_test and validators is None and (data_len is None or int(data_len) > self._TEST_FILE_SIZE):
                data_len = self._TEST_FILE_SIZE

            if strict_range or single_range:
                data_len = ctx.data_len - ctx.resume_len
            if data_len is not None:
                data_len = int(data_len) + ctx.resume_len
                min_data_len = self.params.get('min_filesize')
                max_data_len = self.params.get('max_filesize')
                if min_data_len is not None and data_len < min_data_len:
                    self.to_screen(
                        f'\r[download] File is smaller than min-filesize ({data_len} bytes < {min_data_len} bytes). Aborting.')
                    return False
                if max_data_len is not None and data_len > max_data_len:
                    self.to_screen(
                        f'\r[download] File is larger than max-filesize ({data_len} bytes > {max_data_len} bytes). Aborting.')
                    return False

            byte_counter = 0 + ctx.resume_len
            block_size = ctx.block_size
            start = time.time()

            # measure time over whole while-loop, so slow_down() and best_block_size() work together properly
            now = None  # needed for slow_down() in the first loop run
            before = start  # start measuring

            def retry(e):
                close_stream()
                if ctx.tmpfilename == '-':
                    ctx.resume_len = byte_counter
                else:
                    try:
                        ctx.resume_len = os.path.getsize(ctx.tmpfilename)
                    except FileNotFoundError:
                        ctx.resume_len = 0
                raise RetryDownload(e)

            while True:
                try:
                    # Download and write
                    data_block = ctx.data.read(block_size if not is_test or validators is not None else min(block_size, data_len - byte_counter))
                except TransportError as err:
                    retry(err)

                byte_counter += len(data_block)
                if (strict_range or single_range) and byte_counter > ctx.data_len:
                    close_stream()
                    ctx.data.close()
                    if ctx.tmpfilename != '-':
                        self.try_remove(ctx.tmpfilename)
                    self.report_error('HTTP response exceeds its requested byte range')
                    return False

                # exit loop when download is finished
                if len(data_block) == 0:
                    break

                # Open destination file just in time
                if ctx.stream is None:
                    try:
                        ctx.stream, ctx.tmpfilename = self.sanitize_open(
                            ctx.tmpfilename, ctx.open_mode)
                        assert ctx.stream is not None
                        ctx.filename = self.undo_temp_name(ctx.tmpfilename)
                        self.report_destination(ctx.filename)
                    except OSError as err:
                        self.report_error(f'unable to open for writing: {err}')
                        return False

                try:
                    written = ctx.stream.write(data_block)
                    if written != len(data_block):
                        raise OSError('Incomplete HTTP body write')
                except OSError as err:
                    if validators is not None:
                        info_dict['_dash_integrity_failure'] = True
                    self.to_stderr('\n')
                    self.report_error(f'unable to write data: {err}')
                    return False

                # Apply rate limit
                self.slow_down(start, now, byte_counter - ctx.resume_len)

                # end measuring of one loop run
                now = time.time()
                after = now

                # Adjust block size
                if not self.params.get('noresizebuffer', False):
                    block_size = self.best_block_size(after - before, len(data_block))

                before = after

                # Progress message
                speed = self.calc_speed(start, now, byte_counter - ctx.resume_len)
                if ctx.data_len is None:
                    eta = None
                else:
                    eta = self.calc_eta(start, time.time(), ctx.data_len - ctx.resume_len, byte_counter - ctx.resume_len)

                self._hook_progress({
                    'status': 'downloading',
                    'downloaded_bytes': byte_counter,
                    'total_bytes': ctx.data_len,
                    'tmpfilename': ctx.tmpfilename,
                    'filename': ctx.filename,
                    'eta': eta,
                    'speed': speed,
                    'elapsed': now - ctx.start_time,
                    'ctx_id': info_dict.get('ctx_id'),
                }, info_dict)

                if not single_range and not strict_range and validators is None and data_len is not None and byte_counter == data_len:
                    break

                if speed and speed < (self.params.get('throttledratelimit') or 0):
                    # The speed must stay below the limit for 3 seconds
                    # This prevents raising error when the speed temporarily goes down
                    if ctx.throttle_start is None:
                        ctx.throttle_start = now
                    elif now - ctx.throttle_start > 3:
                        if ctx.stream is not None and ctx.tmpfilename != '-':
                            ctx.stream.close()
                        raise ThrottledDownload
                elif speed:
                    ctx.throttle_start = None

            if ctx.stream is None:
                self.to_stderr('\n')
                self.report_error('Did not get any data blocks')
                return False

            if not is_test and ctx.chunk_size and ctx.content_len is not None and byte_counter < ctx.content_len:
                ctx.resume_len = byte_counter
                raise NextFragment

            if ctx.tmpfilename != '-':
                ctx.stream.close()

            if data_len is not None and byte_counter != data_len:
                err = ContentTooShortError(byte_counter, int(data_len))
                retry(err)

            ctx.dash_body_length = byte_counter
            if ctx.tmpfilename != '-' and not self.try_rename(ctx.tmpfilename, ctx.filename):
                return False

            # Update file modification time
            if self.params.get('updatetime'):
                info_dict['filetime'] = self.try_utime(ctx.filename, ctx.data.headers.get('last-modified', None))

            self._hook_progress({
                'downloaded_bytes': byte_counter,
                'total_bytes': byte_counter,
                'filename': ctx.filename,
                'status': 'finished',
                'elapsed': time.time() - ctx.start_time,
                'ctx_id': info_dict.get('ctx_id'),
            }, info_dict)

            return True

        for retry in RetryManager(self.params.get('retries'), self.report_retry):
            try:
                if strict_range or single_range:
                    ctx.data_len = None
                establish_connection()
                if ((strict_range or single_range) and ctx.data_len is None) or info_dict.get('_dash_integrity_failure'):
                    return False
                receipt = None
                if not download():
                    close_stream()
                    return False
                if strict_range or validators is not None:
                    key = dash_resource_key(url)
                    effective = dash_resource_key(ctx.data.url)
                    validator = dash_response_validator(ctx.data)
                    total = ctx.dash_total if strict_range else ctx.dash_body_length
                    lower = req_end + 1 if strict_range else total
                    receipt = (key, effective, validator, total)
                if receipt is not None and validators is not None:
                    totals = info_dict.get('_dash_range_totals')
                    strict_resources = info_dict.get('_dash_strict_resources')
                    with info_dict['_dash_range_lock']:
                        # Compare only complete contributing bodies. A failed
                        # attempt discarded by retry must not poison a later
                        # complete response. Ordinary lazy delivery keeps its
                        # legacy policy until a resource participates in ranges.
                        # Preserve redirect history even for ordinary fragments:
                        # later ranged observations may make it relevant.
                        aliases = info_dict['_dash_alias_targets']
                        conflicts = info_dict['_dash_conflicting_resources']
                        targets = aliases.setdefault(key, set())
                        targets.add(effective)
                        affected = targets | {key}
                        if len(targets) > 1 or (key in validators and validators[key] != validator):
                            conflicts.update(affected)
                        required = strict_range or bool(affected & strict_resources)
                        extent = dash_merge_extent(totals.get(effective), total, lower) if totals is not None else None
                        mismatch = required and (
                            (key in validators and (validator is None or validators[key] != validator))
                            or (effective in effective_validators and (
                                validator is None or effective_validators[effective] != validator))
                            or bool(affected & conflicts)
                            or extent == 0)
                        if not mismatch:
                            for mapping, resource in ((validators, key), (effective_validators, effective)):
                                mapping[resource] = validator if resource not in mapping or mapping[resource] == validator else None
                            if totals is not None:
                                totals[effective] = extent
                            if required and strict_resources is not None:
                                strict_resources.update(affected)
                    if mismatch:
                        info_dict['_dash_integrity_failure'] = True
                        if ctx.tmpfilename != '-':
                            self.try_remove(ctx.filename)
                        self.report_error('DASH resource continuity cannot be established')
                        return False
                if receipt is not None:
                    info_dict['_dash_receipt'] = receipt
                return True
            except RetryDownload as err:
                if caller_range is not None or validators is not None:
                    if ctx.tmpfilename == '-' and ctx.resume_len:
                        self.report_error('Cannot replay an incomplete range on stdout')
                        return False
                    # No partial body is independently committed by the writer.
                    ctx.resume_len = 0
                    ctx.open_mode = 'wb'
                    if ctx.tmpfilename != '-':
                        self.try_remove(ctx.tmpfilename)
                        if os.path.lexists(ctx.tmpfilename):
                            self.report_error('Unable to discard incomplete DASH response')
                            return False
                retry.error = err.source_error
                continue
            except NextFragment:
                retry.error = None
                retry.attempt -= 1
                continue
            except SucceedDownload:
                return True
            except:  # noqa: E722
                close_stream()
                raise
            finally:
                if ctx.data is not None:
                    ctx.data.close()
                    ctx.data = None
        return False
