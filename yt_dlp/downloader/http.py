import os
import random
import re
import stat
import sys
import time
from contextlib import suppress

from .common import FileDownloader
from ..networking import Request
from ..networking._helper import close_http_resource
from ..networking.exceptions import (
    CertificateVerifyError,
    HTTPError,
    TransportError,
)
from ..utils import (
    ContentTooShortError,
    DownloadError,
    RetryManager,
    ThrottledDownload,
    int_or_none,
    parse_http_range,
    try_call,
)
from ..utils.networking import HTTPHeaderDict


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
        ctx.output_stat = None
        ctx.reset_on_open = False
        ctx.data = None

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

        # A caller-supplied byte selection describes the output, not a hint that
        # may be widened while chunking or resuming an unrelated partial file.
        caller_range = headers.get('Range')
        single_range = re.fullmatch(r'bytes=([0-9]*)-([0-9]*)', caller_range or '', re.I)
        strict_range = info_dict.get('_strict_byte_range') is True
        req_start = req_end = None
        if single_range:
            req_start = int_or_none(single_range[1])
            req_end = int_or_none(single_range[2])
            if ((req_start is None and not req_end)
                    or (req_start is not None and req_end is not None and req_start > req_end)):
                self.report_error('Invalid HTTP byte selection')
                return False
        if strict_range and (not single_range or req_start is None or req_end is None
                             or req_end >= (1 << 63)):
            self.report_error('Invalid bounded DASH HTTP range')
            return False

        if ctx.tmpfilename != '-' and caller_range is None and self.params.get('continuedl', True):
            # Bind any existing regular staging to the length used for resume.
            with suppress(OSError):
                staged = os.lstat(ctx.tmpfilename)
                if stat.S_ISREG(staged.st_mode):
                    ctx.output_stat = staged
                    ctx.resume_len = staged.st_size

        if caller_range is not None:
            # Partial files do not record the selection that produced them.
            # Replay the caller's header verbatim from a fresh output instead.
            chunk_size = 0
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
            elif caller_range is not None:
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

            request = Request(url, request_data, HTTPHeaderDict(headers), extensions=request_extensions)
            has_range = caller_range is not None or range_start is not None
            if caller_range is None and has_range:
                range_end = int_or_none(range_end)
                request.headers['Range'] = f'bytes={int(range_start)}-{range_end if range_end is not None else ""}'
            # Establish connection
            try:
                ctx.data = self.ydl.urlopen(request)
                if info_dict.get('_dash_guarded') and not strict_range:
                    if (ctx.data.status != 200 or ctx.resume_len
                            or ctx.data.headers.get_all('Content-Range', [])
                            or ctx.data.headers.get('Content-Encoding', 'identity').lower() != 'identity'
                            or len(ctx.data.headers.get_all('Content-Encoding', [])) > 1
                            or len(ctx.data.headers.get_all('Content-Length', [])) > 1):
                        self.report_error('Invalid whole native DASH response')
                        return
                if strict_range:
                    values = {name: ctx.data.headers.get_all(name, []) for name in (
                        'Content-Range', 'Content-Length', 'Content-Encoding', 'Transfer-Encoding')}
                    match = re.fullmatch(
                        r'bytes ([0-9]+)-([0-9]+)/([0-9]+)', ctx.data.headers.get('Content-Range', ''), re.I)
                    length = int_or_none(ctx.data.headers.get('Content-Length'))
                    invalid_response = (ctx.data.status != 206 or not match
                                        or any(len(items) > 1 for items in values.values())
                                        or tuple(map(int, match.groups()[:2])) != (req_start, req_end)
                                        or int(match[3]) <= req_end
                                        or length != req_end - req_start + 1
                                        or ctx.data.headers.get('Content-Encoding', 'identity').lower() != 'identity'
                                        or ctx.data.headers.get('Transfer-Encoding'))
                    if invalid_response:
                        self.report_error(
                            'Server did not return the requested DASH byte range '
                            f'(status {ctx.data.status}; Content-Range '
                            f'{ctx.data.headers.get("Content-Range")!r}; Content-Length {length!r})')
                        return
                    ctx.data_len = req_end - req_start + 1
                    ctx.dash_total = int(match[3])
                    ctx.response_validated = True
                    return
                if single_range:
                    content_range = ctx.data.headers.get('Content-Range', '')
                    match = re.fullmatch(r'bytes ([0-9]+)-([0-9]+)/([0-9]+|\*)', content_range, re.I)
                    if match:
                        start, end = map(int, match.groups()[:2])
                        total = int_or_none(match[3])
                        if req_start is None:
                            matches = total is not None and (start, end) == (max(0, total - req_end), total - 1)
                        elif req_end is None:
                            matches = total is not None and (start, end) == (req_start, total - 1)
                        else:
                            matches = start == req_start and end == (req_end if total is None else min(req_end, total - 1))
                    else:
                        matches = False
                    length = int_or_none(ctx.data.headers.get('Content-Length'))
                    if (ctx.data.status != 206 or not matches
                            or (length is not None and length != end - start + 1)):
                        ctx.data.close()
                        self.report_error('Server did not return the caller-selected HTTP byte range')
                        return
                    ctx.data_len = end - start + 1
                    ctx.response_validated = True
                    return
                ctx.response_validated = True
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
                    if range_start > 0:
                        prepare_whole_replacement()
                        return
                    ctx.resume_len = 0
                    ctx.open_mode = 'wb'
                ctx.data_len = ctx.content_len = int_or_none(ctx.data.headers.get('Content-length', None))
            except HTTPError as err:
                close_http_resource(err, err)
                if strict_range:
                    if 500 <= err.status < 600:
                        raise RetryDownload(err)
                    raise
                if err.status == 416:
                    if caller_range is not None or info_dict.get('_dash_guarded') or not ctx.resume_len:
                        raise
                    # Unable to resume (requested range not satisfiable)
                    try:
                        # Keep synthesized ranges out of the whole-resource request.
                        fallback_headers = HTTPHeaderDict(headers)
                        fallback_headers.pop('Range', None)
                        ctx.data = self.ydl.urlopen(
                            Request(url, request_data, fallback_headers, extensions=request_extensions))
                        content_length = ctx.data.headers['Content-Length']
                    except HTTPError as fallback_err:
                        close_http_resource(fallback_err, fallback_err)
                        if fallback_err.status < 500 or fallback_err.status >= 600:
                            raise
                    else:
                        if ctx.data.status != 200 or ctx.data.headers.get_all('Content-Range', []):
                            raise DownloadError('Server did not return a whole response after HTTP 416')
                        # Only an exact size match may retain the ordinary resume shortcut.
                        if (ctx.stream is None and ctx.output_stat is not None
                                and uses_identity_encoding() and int_or_none(content_length) == ctx.resume_len
                                and not is_borrowed_output(ctx.tmpfilename)
                                and self.filesize_or_none(ctx.tmpfilename) == ctx.resume_len):
                            close_response()
                            if not publish_output():
                                return False
                            self.report_file_already_downloaded(ctx.filename)
                            self._hook_progress({
                                'filename': ctx.filename,
                                'status': 'finished',
                                'downloaded_bytes': ctx.resume_len,
                                'total_bytes': ctx.resume_len,
                            }, info_dict)
                            raise SucceedDownload
                        prepare_whole_replacement()
                        ctx.response_validated = True
                        return
                elif err.status < 500 or err.status >= 600:
                    # Unexpected HTTP error
                    raise
                raise RetryDownload(err)
            except CertificateVerifyError:
                raise
            except TransportError as err:
                raise RetryDownload(err)

        def close_stream(primary=None):
            stream, ctx.stream = ctx.stream, None
            if stream is not None and ctx.tmpfilename != '-':
                close_http_resource(stream, primary)

        def close_response(primary=None):
            if ctx.data is not None and not ctx.response_closed:
                ctx.response_closed = True
                close_http_resource(ctx.data, primary)

        def is_borrowed_output(name, descriptor_stat=None):
            if name == '-':
                return True
            target = descriptor_stat
            if target is None:
                with suppress(OSError):
                    target = os.stat(name)
            if target is None or not stat.S_ISREG(target.st_mode):
                return False
            # A regular file reached through a descriptor alias belongs to its
            # caller, including when stdout is redirected to a regular file.
            if os.path.islink(name):
                return True
            for stream in (sys.stdin, sys.stdout, sys.stderr):
                with suppress(OSError, AttributeError, ValueError):
                    if os.path.samestat(target, os.fstat(stream.fileno())):
                        return True
            return False

        def verify_output_path():
            if ctx.output_stat is not None and not os.path.samestat(ctx.output_stat, os.lstat(ctx.tmpfilename)):
                raise OSError('HTTP staging pathname changed ownership')

        def publish_output():
            try:
                verify_output_path()
            except OSError as err:
                self.report_error(f'unable to publish downloaded file: {err}')
                return False
            return self.try_rename(ctx.tmpfilename, ctx.filename)

        def uses_identity_encoding():
            encoding = ctx.data.headers.get('Content-Encoding')
            return not encoding or encoding.strip().lower() == 'identity'

        def reset_output():
            if ctx.tmpfilename == '-' or not ctx.stream.seekable():
                raise OSError('HTTP output cannot discard previously written bytes')
            opened = os.fstat(ctx.stream.fileno())
            if (not stat.S_ISREG(opened.st_mode) or is_borrowed_output(ctx.tmpfilename, opened)
                    or not os.path.samestat(opened, os.lstat(ctx.tmpfilename))):
                raise OSError('HTTP output is not an owned regular file')
            verify_output_path()
            ctx.stream.seek(0)
            ctx.stream.truncate(0)
            ctx.stream.flush()
            if ctx.stream.tell() != 0 or os.fstat(ctx.stream.fileno()).st_size != 0:
                raise OSError('HTTP output reset could not be established')

        def prepare_whole_replacement():
            if ctx.data.status != 200 or ctx.data.headers.get_all('Content-Range', []):
                raise DownloadError('Server did not return a whole HTTP response')
            if ctx.stream is not None:
                try:
                    reset_output()
                except (OSError, ValueError, AttributeError) as err:
                    message = 'Cannot replace a whole HTTP resource on this output'
                    self.report_error(message)
                    raise DownloadError(message) from err
            else:
                ctx.reset_on_open = True
            self.report_unable_to_resume()
            ctx.resume_len = 0
            ctx.open_mode = 'wb'
            ctx.chunk_size = 0
            ctx.data_len = ctx.content_len = int_or_none(ctx.data.headers.get('Content-Length'))

        def download():
            data_len = ctx.data.headers.get('Content-length')

            if not uses_identity_encoding():
                # An encoded length doesn't describe the decompressed bytes we write.
                data_len = None

            # Range HTTP header may be ignored/unsupported by a webserver
            # (e.g. extractor/scivee.py, extractor/bambuser.py).
            # However, for a test we still would like to download just a piece of a file.
            # To achieve this we limit data_len to _TEST_FILE_SIZE and manually control
            # block size when downloading a file.
            if single_range:
                data_len = ctx.data_len
            if (not strict_range and is_test
                    and (data_len is None or int(data_len) > self._TEST_FILE_SIZE)):
                data_len = self._TEST_FILE_SIZE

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
                if caller_range is not None and byte_counter:
                    try:
                        reset_output()
                    except (OSError, ValueError, AttributeError) as err:
                        close_stream(e)
                        message = 'Cannot replay a byte selection to an irreversible destination'
                        self.report_error(message)
                        raise DownloadError(message) from err
                    ctx.reset_on_open = True
                close_stream(e)
                if caller_range is not None:
                    ctx.resume_len = 0
                    ctx.open_mode = 'wb'
                elif ctx.tmpfilename == '-':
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
                    data_block = ctx.data.read(block_size if not is_test else min(block_size, data_len - byte_counter))
                except TransportError as err:
                    retry(err)

                byte_counter += len(data_block)

                if single_range and byte_counter > ctx.data_len:
                    close_stream()
                    close_response()
                    # An excess first block can arrive before we own any output.
                    if ctx.tmpfilename != '-' and ctx.output_stat is not None:
                        with suppress(OSError):
                            verify_output_path()
                            self.try_remove(ctx.tmpfilename)
                    self.report_error('HTTP response exceeds its requested byte range')
                    return False

                # exit loop when download is finished
                if len(data_block) == 0:
                    break

                # Open destination file just in time
                if ctx.stream is None:
                    try:
                        verify_output_path()
                        # Acquire the descriptor without truncating the pathname.
                        ctx.stream, ctx.tmpfilename = self.sanitize_open(
                            ctx.tmpfilename, 'ab' if ctx.tmpfilename != '-' else ctx.open_mode)
                        assert ctx.stream is not None
                        opened = None
                        if ctx.tmpfilename != '-':
                            with suppress(OSError, AttributeError, TypeError, ValueError):
                                descriptor = os.fstat(ctx.stream.fileno())
                                if stat.S_ISREG(descriptor.st_mode):
                                    opened = descriptor
                        if ctx.output_stat is not None and (
                                opened is None or not os.path.samestat(ctx.output_stat, opened)):
                            raise OSError('HTTP staging descriptor changed ownership')
                        if opened is not None:
                            if is_borrowed_output(ctx.tmpfilename, opened):
                                raise OSError('Cannot open a borrowed regular file for replacement')
                            ctx.output_stat = opened
                            verify_output_path()
                        if ctx.reset_on_open or (opened is not None and ctx.open_mode == 'wb' and opened.st_size):
                            reset_output()
                            ctx.reset_on_open = False
                        elif opened is not None and ctx.open_mode == 'ab' and opened.st_size != ctx.resume_len:
                            raise OSError('HTTP staging size changed before resume')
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

                if data_len is not None and byte_counter == data_len:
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

            if data_len is not None and byte_counter != data_len:
                err = ContentTooShortError(byte_counter, int(data_len))
                retry(err)

            # Finish all owned resources before publishing or reporting success.
            close_stream()
            close_response()
            if not publish_output():
                return False

            if strict_range or info_dict.get('_dash_guarded'):
                tags = ctx.data.headers.get_all('ETag', [])
                validator = tags[0] if len(tags) == 1 and re.fullmatch(
                    r'"[\x21\x23-\x7e\x80-\xff]*"', tags[0]) else None
                info_dict['_dash_observation'] = {
                    'requested_url': url,
                    'effective_url': ctx.data.url,
                    'validator': validator,
                    'total': ctx.dash_total if strict_range else byte_counter,
                    'start': req_start if strict_range else 0,
                    'end': req_end + 1 if strict_range else byte_counter,
                }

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
            ctx.response_closed = False
            ctx.response_validated = False
            ctx.data_len = ctx.dash_total = None
            info_dict.pop('_dash_observation', None)
            try:
                if establish_connection() is False or not ctx.response_validated:
                    close_stream()
                    return False
                result = download()
                if not result:
                    close_stream()
                return result
            except RetryDownload as err:
                close_stream(err.source_error)
                retry.error = err.source_error
                continue
            except NextFragment:
                try:
                    close_response()
                except BaseException as err:
                    close_stream(err)
                    raise
                retry.error = None
                retry.attempt -= 1
                continue
            except SucceedDownload:
                return True
            except BaseException as err:
                close_stream(err)
                raise
            finally:
                close_response(sys.exception() or retry.error)
                ctx.data = None
        return False
