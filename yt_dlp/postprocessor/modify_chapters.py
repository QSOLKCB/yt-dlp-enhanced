import bisect
import concurrent.futures
import contextlib
import copy
import functools
import hashlib
import heapq
import math
import os
import re
import subprocess
import tempfile
import threading
from pathlib import Path

from .common import PostProcessor
from .ffmpeg import FFmpegPostProcessor, FFmpegSubtitlesConvertorPP
from .sponsorblock import SponsorBlockPP
from ..utils import (
    Popen,
    PostProcessingError,
    float_or_none,
    orderedSet,
    parse_duration,
    prepend_extension,
    shell_quote,
    timetuple_from_msec,
)

_TINY_CHAPTER_DURATION = 1
DEFAULT_SPONSORBLOCK_CHAPTER_TITLE = '[SponsorBlock]: %(category_names)l'


class _CutMetadata:
    """One read-only metadata snapshot per file for a single rounded cut operation."""

    def __init__(self, probe):
        self._probe = probe
        self._files = {}

    @staticmethod
    def _identity(path):
        try:
            st = os.stat(path)
        except OSError as e:
            raise PostProcessingError(f'Cannot check file during chapter removal: {path}') from e
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

    def __call__(self, path):
        if path not in self._files:
            before = self._identity(path)
            metadata = self._probe(path)
            if self._identity(path) != before:
                raise PostProcessingError(f'File changed during metadata probe: {path}')
            self._files[path] = before, metadata
        else:
            self._check(path)
        return self._files[path][1]

    def _check(self, path):
        if self._identity(path) != self._files[path][0]:
            raise PostProcessingError(f'File changed during chapter removal: {path}')

    def check_files(self):
        for path in self._files:
            self._check(path)


class _CutVerification(threading.Event):
    """Interrupt both FFmpeg readers, including one blocked inside readinto()."""

    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()
        self._processes = set()

    @contextlib.contextmanager
    def track(self, proc):
        with self._lock:
            if self.is_set():
                raise PostProcessingError('Frame verification cancelled. Original retained')
            self._processes.add(proc)
        try:
            yield
        finally:
            with self._lock:
                self._processes.discard(proc)

    def abort(self):
        with self._lock:
            self.set()
            for proc in self._processes:
                # The owning thread closes its pipe and waits for the child.
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()


class ModifyChaptersPP(FFmpegPostProcessor):
    def __init__(self, downloader, remove_chapters_patterns=None, remove_sponsor_segments=None, remove_ranges=None,
                 *, sponsorblock_chapter_title=DEFAULT_SPONSORBLOCK_CHAPTER_TITLE, force_keyframes=False,
                 round_to_keyframes=False):
        FFmpegPostProcessor.__init__(self, downloader)
        self._remove_chapters_patterns = set(remove_chapters_patterns or [])
        self._remove_sponsor_segments = set(remove_sponsor_segments or []) - set(SponsorBlockPP.NON_SKIPPABLE_CATEGORIES.keys())
        self._ranges_to_remove = set(map(tuple, remove_ranges or []))
        if round_to_keyframes and force_keyframes:
            raise PostProcessingError('Cannot round cuts and force keyframes at the same time')
        self._round_to_keyframes = round_to_keyframes
        self._sponsorblock_chapter_title = sponsorblock_chapter_title
        self._force_keyframes = force_keyframes

    @PostProcessor._restrict_to(images=False)
    def run(self, info):
        get_duration = self._get_real_video_duration
        if self._round_to_keyframes:
            probe = _CutMetadata(self.get_metadata_object)
            get_duration = functools.partial(get_duration, probe=probe)
            # Keep the caller's timeline intact if validation rejects a stream copy.
            info = info.copy()
            if info.get('chapters'):
                info['chapters'] = copy.deepcopy(info['chapters'])
            self._fixup_chapters(info, get_duration=get_duration)
        else:
            self._fixup_chapters(info)
        # Chapters must be preserved intact when downloading multiple formats of the same video.
        chapters, sponsor_chapters = self._mark_chapters_to_remove(
            copy.deepcopy(info.get('chapters')) or [],
            copy.deepcopy(info.get('sponsorblock_chapters')) or [])
        if not chapters and not sponsor_chapters:
            return [], info

        real_duration = get_duration(info['filepath'])
        if self._round_to_keyframes and (not math.isfinite(real_duration) or real_duration <= 0):
            raise PostProcessingError('Invalid input duration for rounded cuts. Original retained')
        if not chapters:
            duration = real_duration if self._round_to_keyframes else info.get('duration') or real_duration
            chapters = [{'start_time': 0, 'end_time': duration, 'title': info['title']}]

        if self._round_to_keyframes:
            # Scope the index to one run. Reusing the processor must not reuse a previous file's index.
            keyframes = functools.cache(functools.partial(self._keyframe_times, probe=probe))
            chapters = self._align_removals(chapters, sponsor_chapters, info['filepath'], real_duration, keyframes)
            if not info.get('chapters') and len(chapters) == 1:
                return [], info
        else:
            chapters += sponsor_chapters
        arranged, cuts = self._remove_marked_arrange_sponsors(chapters)
        if cuts and not arranged:
            self.report_warning('You have requested to remove the entire video, which is not possible')
            return [], info
        info['chapters'] = arranged
        if not cuts:
            return [], info

        original_duration, info['duration'] = info.get('duration'), info['chapters'][-1]['end_time']
        if self._duration_mismatch(real_duration, original_duration, 1):
            if not self._duration_mismatch(real_duration, info['duration']):
                self.to_screen(f'Skipping {self.pp_key()} since the video appears to be already cut')
                return [], info
            if not info.get('__real_download'):
                raise PostProcessingError('Cannot cut video since the real and expected durations mismatch. '
                                          'Different chapters may have already been removed')
            else:
                self.write_debug('Expected and actual durations mismatch')

        concat_opts = self._make_concat_opts(cuts, real_duration)
        self.write_debug('Concat spec = {}'.format(', '.join(f'{c.get("inpoint", 0.0)}-{c.get("outpoint", "inf")}' for c in concat_opts)))

        def remove_chapters(file, is_sub):
            if self._round_to_keyframes and is_sub and file.lower().endswith(('.srt', '.vtt')):
                return file, self._retime_subtitles(file, cuts)
            if self._round_to_keyframes and not is_sub:
                return file, self.remove_chapters(file, cuts, concat_opts, False, True, keyframes, probe)
            return file, self.remove_chapters(file, cuts, concat_opts, self._force_keyframes and not is_sub)

        if self._round_to_keyframes:
            return self._install_rounded_cuts(info, remove_chapters, probe), info

        in_out_files = [remove_chapters(info['filepath'], False)]
        in_out_files.extend(remove_chapters(in_file, True) for in_file in self._get_supported_subs(info))

        # Renaming should only happen after all files are processed
        files_to_remove = []
        for in_file, out_file in in_out_files:
            mtime = os.stat(in_file).st_mtime
            uncut_file = prepend_extension(in_file, 'uncut')
            os.replace(in_file, uncut_file)
            os.replace(out_file, in_file)
            self.try_utime(in_file, mtime, mtime)
            files_to_remove.append(uncut_file)

        return files_to_remove, info

    def _install_rounded_cuts(self, info, render, probe):
        # Two languages can point to the same external subtitle. Prepare each file once.
        files = [info['filepath'], *orderedSet(self._get_supported_subs(info))]
        planned = [(src, prepend_extension(src, 'temp'), prepend_extension(src, 'uncut'))
                   for src in files]
        reserved = set()
        for _, tmp, backup in planned:
            for path in (tmp, tmp + '.concat', backup):
                key = os.path.normcase(os.path.abspath(path))
                if key in reserved or os.path.lexists(path):
                    raise PostProcessingError(f'Refusing to overwrite an existing or conflicting file: {path}')
                reserved.add(key)

        def identity(path):
            st = os.stat(path)
            return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns

        backups, staged = [], {}
        try:
            originals = {src: identity(src) for src in files}
            for i, (src, tmp, _) in enumerate(planned):
                # Reserve names exclusively. A second run may have started since preflight.
                for path in (tmp, tmp + '.concat'):
                    with open(path, 'xb') as handle:
                        staged[path] = os.fstat(handle.fileno())
                render(src, i != 0)
                if not i:
                    self._check_cut_timestamps(tmp, probe)
            probe.check_files()
            for src, tmp, backup in planned:
                if identity(src) != originals[src] or not os.path.samestat(staged[tmp], os.lstat(tmp)):
                    raise PostProcessingError(f'File changed during chapter removal: {src}')
                mtime = os.stat(src).st_mtime
                with open(backup, 'xb') as handle:
                    staged[backup] = os.fstat(handle.fileno())
                os.replace(src, backup)
                backups.append((src, backup))
                os.replace(tmp, src)
                self.try_utime(src, mtime, mtime)
        except BaseException as error:
            # Include the current file even if its second rename was the one that failed.
            for src, backup in reversed(backups):
                try:
                    os.replace(backup, src)
                except OSError as restore_error:
                    self.report_warning(f'Could not restore {src} from {backup}: {restore_error}')
            if isinstance(error, (OSError, UnicodeError)):
                raise PostProcessingError(f'Unable to finish chapter removal: {error}') from error
            raise
        finally:
            for path, owned in staged.items():
                with contextlib.suppress(FileNotFoundError):
                    if os.path.samestat(owned, os.lstat(path)):
                        self._delete_downloaded_files(path)
        return [backup for _, backup in backups]

    @staticmethod
    def _retime_subtitles(filename, cuts):
        # The concat demuxer can seek back to a discarded cue in sparse text streams.
        # Map both endpoints onto the kept timeline, collapsing fully removed cues.
        def shift(t):
            removed = sum(max(0, min(t, c['end_time']) - c['start_time']) for c in cuts)
            return round((t - removed) * 1000)

        def stamp_ms(ms):
            return '%02d:%02d:%02d,%03d' % timetuple_from_msec(ms)

        stamp = r'(?:\d+:)?[0-5]\d:[0-5]\d[.,]\d{3}'
        timing = re.compile(rf'^({stamp})[ \t]+-->[ \t]+({stamp})([ \t].*|)$', re.M)
        vtt = filename.lower().endswith('.vtt')
        output = prepend_extension(filename, 'temp')
        with open(filename, encoding='utf-8-sig') as src:
            blocks = re.split(r'\n[ \t]*\n+', src.read().strip())
        with open(output, 'w', encoding='utf-8') as dst:
            index = 0
            for block in blocks:
                if vtt and (re.search(rf'<{stamp}>', block) or block.startswith('X-TIMESTAMP-MAP')
                            or '\nX-TIMESTAMP-MAP' in block):
                    raise PostProcessingError(f'Unsupported WebVTT timestamp mapping or inline timing in {filename}')
                match = timing.search(block)
                if not match:
                    if '-->' in block:
                        raise PostProcessingError(f'Unsupported subtitle timing in {filename}')
                    dst.write(block + '\n\n')
                    continue
                begin, finish = (parse_duration(ts.replace(',', '.')) for ts in match.group(1, 2))
                if timing.search(block, match.end()) or begin is None or finish is None or finish <= begin:
                    raise PostProcessingError(f'Ambiguous or reversed subtitle timing in {filename}')
                start, end = shift(begin), shift(finish)
                if end <= start:
                    continue
                index += 1
                times = f'{stamp_ms(start)} --> {stamp_ms(end)}'
                prefix = block[:match.start()] if vtt else f'{index}\n'
                if vtt:
                    times = times.replace(',', '.')
                dst.write(prefix + times + match[3] + block[match.end():] + '\n\n')
        return output

    def _probe_cut_packets(self, filename, *selection):
        if self.probe_basename != 'ffprobe':
            raise PostProcessingError('Rounding cuts requires ffprobe')
        # Stream packet records instead of buffering a full JSON dump for long recordings.
        keyframes = selection == ('-select_streams', 'V:0')
        entries = 'packet=pts_time,flags:format=start_time' if keyframes else 'packet=stream_index,pts_time,dts_time,flags'
        cmd = [self.probe_executable, '-v', 'error', *selection, '-show_entries', entries, '-of', 'compact=p=0',
               self._ffmpeg_filename_argument(filename)]
        self.write_debug(f'ffprobe command line: {shell_quote(cmd)}')
        with Popen(cmd, text=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE) as proc:
            try:
                for line in proc.stdout:
                    # Only the input index can discard non-key packets. Keep the format
                    # record even for a missing or invalid start time.
                    if keyframes and 'K' not in line and 'start_time=' not in line:
                        continue
                    fields = {}
                    for item in line.strip().split('|'):
                        name, sep, value = item.partition('=')
                        if sep:
                            fields[name] = value
                    yield fields
            except BaseException:
                proc.kill(timeout=None)
                raise
            if proc.wait():
                raise PostProcessingError('ffprobe failed while checking chapter cuts')

    def _keyframe_times(self, filename, *, probe=None):
        times, start_time = set(), None
        for fields in self._probe_cut_packets(filename, '-select_streams', 'V:0'):
            if 'start_time' in fields:
                start_time = float_or_none(fields['start_time'])
            if 'K' in fields.get('flags', ''):
                pts = float_or_none(fields.get('pts_time'))
                if pts is not None and math.isfinite(pts) and pts >= 0:
                    times.add(pts)
        if start_time is not None and -.010 <= start_time < 0 and 0 in times:
            metadata = (probe or self.get_metadata_object)(filename)
            if self._opus_preroll(filename, metadata):
                start_time = 0
        if start_time != 0:
            raise PostProcessingError('Cannot safely round cuts on an input with a nonzero or unknown start time')
        return sorted(times)

    def _check_cut_timestamps(self, filename, probe=None):
        # The concat demuxer cuts on DTS. Reordered frames or audio preroll may
        # overlap the next segment even when its first video frame is a keyframe.
        streams = (probe or self.get_metadata_object)(filename).get('streams', [])
        media = {str(s['index']) for s in streams if s.get('codec_type') in ('audio', 'video')}
        # Matroska can omit initial DTS values until the decoder reorder queue fills.
        preroll = {str(s['index']): int(s.get('has_b_frames') or 0)
                   for s in streams if s.get('codec_type') == 'video'}
        last_dts, max_pts = {}, {}
        for fields in self._probe_cut_packets(filename):
            stream = fields.get('stream_index')
            if stream not in media:
                continue
            raw_pts, raw_dts = fields.get('pts_time'), fields.get('dts_time')
            pts = float_or_none(raw_pts)
            # Audio and video without reordering often have identical timestamps.
            dts = pts if raw_dts == raw_pts else float_or_none(raw_dts)
            if (pts is not None and not math.isfinite(pts)) or (dts is not None and not math.isfinite(dts)):
                raise PostProcessingError('Non-finite timestamp in cut output')
            if pts is None:
                raise PostProcessingError('Missing presentation timestamp in cut output. Original retained')
            previous = last_dts.get(stream)
            if dts is None:
                if previous is not None or not preroll.get(stream) or raw_dts not in (None, 'N/A'):
                    raise PostProcessingError('Missing decode timestamp in cut output. Original retained')
                preroll[stream] -= 1
            highest = max_pts.get(stream)
            if ((dts is not None and previous is not None and dts <= previous)
                    or (highest is not None and pts <= highest and 'K' in fields.get('flags', ''))):
                raise PostProcessingError(
                    'Stream copy produced overlapping timestamps. Original retained. '
                    'Try --force-keyframes-at-cuts instead of --round-cuts-to-keyframes')
            if dts is not None:
                last_dts[stream] = dts
            if highest is None or pts > highest:
                max_pts[stream] = pts
        if not media or not media.issubset(last_dts):
            raise PostProcessingError('Could not verify output timestamps. Original retained')

    def _align_removals(self, chapters, sponsors, filename, duration, keyframe_index=None):
        # Preserve the chapter under a shortened or skipped removal. Manual ranges and
        # SponsorBlock removals are overlays, so they must never become regular chapters.
        ranges = []
        for chapter in chapters + sponsors:
            if not chapter.get('remove'):
                continue
            start, end = chapter.get('start_time'), chapter.get('end_time')
            if (not isinstance(start, (int, float)) or not isinstance(end, (int, float))
                    or not math.isfinite(start) or math.isnan(end) or end == -math.inf):
                raise PostProcessingError('Invalid removal timestamp. Original retained')
            ranges.append((max(0, start), min(duration, end)))
        ranges.sort()
        for chapter in chapters:
            chapter.pop('remove', None)
        result = chapters + [s for s in sponsors if not s.get('remove')]
        merged = []
        for start, end in ranges:
            if end <= start:
                continue
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))

        keyframes = None
        for start, end in merged:
            # A tail cut never resumes playback.
            if end < duration:
                if keyframes is None:
                    keyframes = (keyframe_index or self._keyframe_times)(filename)
                idx = bisect.bisect_right(keyframes, end)
                if not idx or keyframes[idx - 1] <= start:
                    self.report_warning(f'Skipping removal {start:g}-{end:g}s: no usable resume keyframe')
                    continue
                resume = keyframes[idx - 1]
                if resume != end:
                    self.to_screen(f'Shortening removal {start:g}-{end:g}s to resume at {resume:g}s')
                end = resume
            result.append({'start_time': start, 'end_time': end, 'remove': True})
        return result

    def _mark_chapters_to_remove(self, chapters, sponsor_chapters):
        if self._remove_chapters_patterns:
            warn_no_chapter_to_remove = True
            if not chapters:
                self.to_screen('Chapter information is unavailable')
                warn_no_chapter_to_remove = False
            for c in chapters:
                if any(regex.search(c['title']) for regex in self._remove_chapters_patterns):
                    c['remove'] = True
                    warn_no_chapter_to_remove = False
            if warn_no_chapter_to_remove:
                self.to_screen('There are no chapters matching the regex')

        if self._remove_sponsor_segments:
            warn_no_chapter_to_remove = True
            if not sponsor_chapters:
                self.to_screen('SponsorBlock information is unavailable')
                warn_no_chapter_to_remove = False
            for c in sponsor_chapters:
                if c['category'] in self._remove_sponsor_segments:
                    c['remove'] = True
                    warn_no_chapter_to_remove = False
            if warn_no_chapter_to_remove:
                self.to_screen('There are no matching SponsorBlock chapters')

        sponsor_chapters.extend({
            'start_time': start,
            'end_time': end,
            'category': 'manually_removed',
            '_categories': [('manually_removed', start, end, 'Manually removed')],
            'remove': True,
        } for start, end in self._ranges_to_remove)

        return chapters, sponsor_chapters

    def _get_supported_subs(self, info):
        for sub in (info.get('requested_subtitles') or {}).values():
            sub_file = sub.get('filepath')
            # The file might have been removed by --embed-subs
            if not sub_file or not os.path.exists(sub_file):
                continue
            ext = sub['ext']
            if self._round_to_keyframes and (ext not in ('srt', 'vtt') or not sub_file.lower().endswith(f'.{ext}')):
                raise PostProcessingError('Rounded cuts support external SRT and WebVTT only. Original retained')
            if ext not in FFmpegSubtitlesConvertorPP.SUPPORTED_EXTS:
                self.report_warning(f'Cannot remove chapters from external {ext} subtitles; "{sub_file}" is now out of sync')
                continue
            # TODO: create __real_download for subs?
            yield sub_file

    def _remove_marked_arrange_sponsors(self, chapters):
        # Store cuts separately, since adjacent and overlapping cuts must be merged.
        cuts = []

        def append_cut(c):
            assert 'remove' in c, 'Not a cut is appended to cuts'
            last_to_cut = cuts[-1] if cuts else None
            if last_to_cut and last_to_cut['end_time'] >= c['start_time']:
                last_to_cut['end_time'] = max(last_to_cut['end_time'], c['end_time'])
            else:
                cuts.append(c)
            return len(cuts) - 1

        def excess_duration(c):
            # Cuts that are completely within the chapter reduce chapters' duration.
            # Since cuts can overlap, excess duration may be less that the sum of cuts' durations.
            # To avoid that, chapter stores the index to the fist cut within the chapter,
            # instead of storing excess duration. append_cut ensures that subsequent cuts (if any)
            # will be merged with previous ones (if necessary).
            cut_idx, excess = c.pop('cut_idx', len(cuts)), 0
            while cut_idx < len(cuts):
                cut = cuts[cut_idx]
                if cut['start_time'] >= c['end_time']:
                    break
                if cut['end_time'] > c['start_time']:
                    excess += min(cut['end_time'], c['end_time'])
                    excess -= max(cut['start_time'], c['start_time'])
                cut_idx += 1
            return excess

        new_chapters = []

        def append_chapter(c):
            assert 'remove' not in c, 'Cut is appended to chapters'
            length = c['end_time'] - c['start_time'] - excess_duration(c)
            # Chapter is completely covered by cuts or sponsors.
            if length <= 0:
                return
            start = new_chapters[-1]['end_time'] if new_chapters else 0
            c.update(start_time=start, end_time=start + length)
            new_chapters.append(c)

        # Turn into a priority queue, index is a tie breaker.
        # Plain stack sorted by start_time is not enough: after splitting the chapter,
        # the part returned to the stack is not guaranteed to have start_time
        # less than or equal to the that of the stack's head.
        chapters = [(c['start_time'], i, c) for i, c in enumerate(chapters)]
        heapq.heapify(chapters)

        _, cur_i, cur_chapter = heapq.heappop(chapters)
        while chapters:
            _, i, c = heapq.heappop(chapters)
            # Non-overlapping chapters or cuts can be appended directly. However,
            # adjacent non-overlapping cuts must be merged, which is handled by append_cut.
            if cur_chapter['end_time'] <= c['start_time']:
                (append_chapter if 'remove' not in cur_chapter else append_cut)(cur_chapter)
                cur_i, cur_chapter = i, c
                continue

            # Eight possibilities for overlapping chapters: (cut, cut), (cut, sponsor),
            # (cut, normal), (sponsor, cut), (normal, cut), (sponsor, sponsor),
            # (sponsor, normal), and (normal, sponsor). There is no (normal, normal):
            # normal chapters are assumed not to overlap.
            if 'remove' in cur_chapter:
                # (cut, cut): adjust end_time.
                if 'remove' in c:
                    cur_chapter['end_time'] = max(cur_chapter['end_time'], c['end_time'])
                # (cut, sponsor/normal): chop the beginning of the later chapter
                # (if it's not completely hidden by the cut). Push to the priority queue
                # to restore sorting by start_time: with beginning chopped, c may actually
                # start later than the remaining chapters from the queue.
                elif cur_chapter['end_time'] < c['end_time']:
                    c['start_time'] = cur_chapter['end_time']
                    c['_was_cut'] = True
                    heapq.heappush(chapters, (c['start_time'], i, c))
            # (sponsor/normal, cut).
            elif 'remove' in c:
                cur_chapter['_was_cut'] = True
                # Chop the end of the current chapter if the cut is not contained within it.
                # Chopping the end doesn't break start_time sorting, no PQ push is necessary.
                if cur_chapter['end_time'] <= c['end_time']:
                    cur_chapter['end_time'] = c['start_time']
                    append_chapter(cur_chapter)
                    cur_i, cur_chapter = i, c
                    continue
                # Current chapter contains the cut within it. If the current chapter is
                # a sponsor chapter, check whether the categories before and after the cut differ.
                if '_categories' in cur_chapter:
                    after_c = dict(cur_chapter, start_time=c['end_time'], _categories=[])
                    cur_cats = []
                    for cat_start_end in cur_chapter['_categories']:
                        if cat_start_end[1] < c['start_time']:
                            cur_cats.append(cat_start_end)
                        if cat_start_end[2] > c['end_time']:
                            after_c['_categories'].append(cat_start_end)
                    cur_chapter['_categories'] = cur_cats
                    if cur_chapter['_categories'] != after_c['_categories']:
                        # Categories before and after the cut differ: push the after part to PQ.
                        heapq.heappush(chapters, (after_c['start_time'], cur_i, after_c))
                        cur_chapter['end_time'] = c['start_time']
                        append_chapter(cur_chapter)
                        cur_i, cur_chapter = i, c
                        continue
                # Either sponsor categories before and after the cut are the same or
                # we're dealing with a normal chapter. Just register an outstanding cut:
                # subsequent append_chapter will reduce the duration.
                cur_chapter.setdefault('cut_idx', append_cut(c))
            # (sponsor, normal): if a normal chapter is not completely overlapped,
            # chop the beginning of it and push it to PQ.
            elif '_categories' in cur_chapter and '_categories' not in c:
                if cur_chapter['end_time'] < c['end_time']:
                    c['start_time'] = cur_chapter['end_time']
                    c['_was_cut'] = True
                    heapq.heappush(chapters, (c['start_time'], i, c))
            # (normal, sponsor) and (sponsor, sponsor)
            else:
                assert '_categories' in c, 'Normal chapters overlap'
                cur_chapter['_was_cut'] = True
                c['_was_cut'] = True
                # Push the part after the sponsor to PQ.
                if cur_chapter['end_time'] > c['end_time']:
                    # deepcopy to make categories in after_c and cur_chapter/c refer to different lists.
                    after_c = dict(copy.deepcopy(cur_chapter), start_time=c['end_time'])
                    heapq.heappush(chapters, (after_c['start_time'], cur_i, after_c))
                # Push the part after the overlap to PQ.
                elif c['end_time'] > cur_chapter['end_time']:
                    after_cur = dict(copy.deepcopy(c), start_time=cur_chapter['end_time'])
                    heapq.heappush(chapters, (after_cur['start_time'], cur_i, after_cur))
                    c['end_time'] = cur_chapter['end_time']
                # (sponsor, sponsor): merge categories in the overlap.
                if '_categories' in cur_chapter:
                    c['_categories'] = cur_chapter['_categories'] + c['_categories']
                # Inherit the cuts that the current chapter has accumulated within it.
                if 'cut_idx' in cur_chapter:
                    c['cut_idx'] = cur_chapter['cut_idx']
                cur_chapter['end_time'] = c['start_time']
                append_chapter(cur_chapter)
                cur_i, cur_chapter = i, c
        (append_chapter if 'remove' not in cur_chapter else append_cut)(cur_chapter)
        return self._remove_tiny_rename_sponsors(new_chapters), cuts

    def _remove_tiny_rename_sponsors(self, chapters):
        new_chapters = []
        for i, c in enumerate(chapters):
            # Merge with the previous/next if the chapter is tiny.
            # Only tiny chapters resulting from a cut can be skipped.
            # Chapters that were already tiny in the original list will be preserved.
            if (('_was_cut' in c or '_categories' in c)
                    and c['end_time'] - c['start_time'] < _TINY_CHAPTER_DURATION):
                if not new_chapters:
                    # Prepend tiny chapter to the next one if possible.
                    if i < len(chapters) - 1:
                        chapters[i + 1]['start_time'] = c['start_time']
                        continue
                else:
                    old_c = new_chapters[-1]
                    if i < len(chapters) - 1:
                        next_c = chapters[i + 1]
                        # Not a typo: key names in old_c and next_c are really different.
                        prev_is_sponsor = 'categories' in old_c
                        next_is_sponsor = '_categories' in next_c
                        # Preferentially prepend tiny normals to normals and sponsors to sponsors.
                        if (('_categories' not in c and prev_is_sponsor and not next_is_sponsor)
                                or ('_categories' in c and not prev_is_sponsor and next_is_sponsor)):
                            next_c['start_time'] = c['start_time']
                            continue
                    old_c['end_time'] = c['end_time']
                    continue

            c.pop('_was_cut', None)
            cats = c.pop('_categories', None)
            if cats:
                category, _, _, category_name = min(cats, key=lambda c: c[2] - c[1])
                c.update({
                    'category': category,
                    'categories': orderedSet(x[0] for x in cats),
                    'name': category_name,
                    'category_names': orderedSet(x[3] for x in cats),
                })
                c['title'] = self._downloader.evaluate_outtmpl(self._sponsorblock_chapter_title, c.copy())
                # Merge identically named sponsors.
                if (new_chapters and 'categories' in new_chapters[-1]
                        and new_chapters[-1]['title'] == c['title']):
                    new_chapters[-1]['end_time'] = c['end_time']
                    continue
            new_chapters.append(c)
        return new_chapters

    @staticmethod
    def _tune_decoder_pipe(pipe, size):
        # Let FFmpeg write the next chunk while Python hashes the current one.
        # Resize only the live pipe. A kernel limit must never require restarting FFmpeg.
        with contextlib.suppress(ImportError, OSError, TypeError):
            from fcntl import F_GETPIPE_SZ, F_SETPIPE_SZ, fcntl

            if fcntl(pipe, F_GETPIPE_SZ) < size:
                fcntl(pipe, F_SETPIPE_SZ, size)

    @staticmethod
    def _hash_decoder_output(proc, digest):
        def update(block):
            try:
                digest.update(block)
            except BaseException:
                # Release a reader blocked waiting for the next chunk.
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                raise

        buffer = memoryview(bytearray(2 * 1024 * 1024))
        spare = pending = None
        size = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            while count := proc.stdout.readinto(buffer):
                # Only the read can overlap the previous update. Finish it before
                # reusing that buffer or touching the same SHA-256 state.
                if pending is not None:
                    pending.result()
                    pending = None
                size += count
                if count < len(buffer):
                    # Short reads need no extra buffer or worker and may precede more data.
                    digest.update(buffer[:count])
                    continue
                if spare is None:
                    spare = memoryview(bytearray(len(buffer)))
                pending = pool.submit(update, buffer)
                buffer, spare = spare, buffer
            if pending is not None:
                pending.result()
        return size

    def _decoded_digest(self, filename, select=None, *, cancel=None):
        # Feed the same raw pixel bytes as the FFmpeg hash muxer to hashlib.
        # Bound both decoders' queues and avoid buffering an entire frame in Python.
        cmd = [self.executable, '-v', 'error', '-nostdin', '-xerror', '-copyts',
               '-threads:v', '1', '-thread_queue_size', '1', '-filter_threads', '1',
               '-i', self._ffmpeg_filename_argument(filename), '-map', '0:v:0']
        if select:
            cmd += ['-vf', f"select='not({select})'"]
        cmd += ['-fps_mode', 'passthrough', '-threads:v', '1', '-thread_queue_size', '1',
                '-c:v', 'rawvideo', '-f', 'rawvideo', '-']
        digest = hashlib.sha256()
        with Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                if cancel is not None and cancel.is_set():
                    raise PostProcessingError('Frame verification cancelled. Original retained')
                with cancel.track(proc) if cancel is not None else contextlib.nullcontext():
                    self._tune_decoder_pipe(proc.stdout, 1024 * 1024)
                    size = self._hash_decoder_output(proc, digest)
                    code = proc.wait()
            except BaseException:
                proc.kill(timeout=None)
                raise
        if code or not size:
            raise PostProcessingError('Could not verify decoded frames. Original retained')
        return f'SHA256={digest.hexdigest()}'

    def _verify_retained_frames(self, filename, output, select):
        cancel = _CutVerification()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            try:
                source = pool.submit(self._decoded_digest, filename, select, cancel=cancel)
                rendered = pool.submit(self._decoded_digest, output, cancel=cancel)
                # A bounded wait keeps Ctrl+C responsive on Windows. Either failure stops both readers.
                pending = {source, rendered}
                while pending:
                    done, pending = concurrent.futures.wait(
                        pending, timeout=.25, return_when=concurrent.futures.FIRST_COMPLETED)
                    for future in done:
                        future.result()
                if source.result() != rendered.result():
                    raise PostProcessingError('Retained video frames differ. Original retained')
            finally:
                cancel.abort()

    @staticmethod
    def _opus_preroll(filename, metadata):
        # Some Matroska muxers report the Opus decoder delay as the file start.
        start = float_or_none(metadata.get('format', {}).get('start_time'))
        streams = metadata.get('streams') or []
        videos = [s for s in streams if s.get('codec_type') == 'video']
        audio = [s for s in streams if s.get('codec_type') == 'audio']
        return (start is not None and -.010 <= start < 0 and filename.lower().endswith(('.webm', '.mkv'))
                and len(videos) == 1 and videos[0].get('codec_name') in ('vp9', 'av1')
                and float_or_none(videos[0].get('start_time')) == 0 and bool(audio)
                and all(s.get('codec_name') == 'opus' and float_or_none(s.get('start_time')) == start for s in audio))

    def _mux_verified(self, filename, output, cuts, streams, args):
        # Concat seek can duplicate sparse subtitle packets. Retime each SubRip
        # stream independently and compare the resulting cues after remuxing.
        with tempfile.TemporaryDirectory() as directory:
            inputs = [(filename, ['-copyts'])]
            captions = []
            for i, stream in enumerate(streams):
                if stream['codec_type'] != 'subtitle':
                    args.extend(['-map', f'0:{i}', f'-map_metadata:s:{i}', f'0:s:{i}'])
                    continue
                path = os.path.join(directory, f'{i}.srt')
                self.run_ffmpeg(filename, path, ['-map', f'0:{i}', '-c:s', 'copy'])
                retimed = self._retime_subtitles(path, cuts)
                if not os.path.getsize(retimed):
                    raise PostProcessingError('No retained cues in embedded SubRip stream. Original retained')
                flags = '+'.join(key for key, value in stream.get('disposition', {}).items() if value)
                args.extend(['-map', f'{len(inputs)}:0', f'-map_metadata:s:{i}', f'0:s:{i}',
                             f'-disposition:{i}', flags or '0'])
                inputs.append((retimed, []))
                captions.append((i, retimed))
            self.real_run_ffmpeg(inputs, [(output, args)])
            for i, path in captions:
                check = os.path.join(directory, f'{i}.check.srt')
                self.run_ffmpeg(output, check, ['-map', f'0:{i}', '-c:s', 'copy'])
                if Path(check).read_text(encoding='utf-8').strip() != Path(path).read_text(encoding='utf-8').strip():
                    raise PostProcessingError('Unexpected embedded subtitle timing or text. Original retained')

    def _copy_verified(self, filename, output, cuts, metadata, keyframe_index=None, probe=None):
        # concat uses decode-time outpoints, so reordered frames can leak past a cut.
        # Only drop whole groups of pictures and verify the decoded output before installation.
        streams = metadata['streams']
        videos = [s for s in streams if s['codec_type'] == 'video']
        reordered = any(s.get('has_b_frames') for s in videos)
        subs = [s for s in streams if s['codec_type'] == 'subtitle']
        if subs and (not filename.lower().endswith('.mkv') or any(s.get('codec_name') != 'subrip' for s in subs)):
            raise PostProcessingError('Only embedded SubRip in MKV is supported for rounded cuts. Original retained')
        if (len(videos) != 1 or videos[0].get('codec_name') not in ('h264', 'hevc', 'vp9', 'av1')
                or any(s['codec_type'] not in ('video', 'audio', 'subtitle') for s in streams)
                or not filename.lower().endswith(('.mp4', '.mkv', '.webm')) or len(cuts) > 32
                or (reordered and videos[0]['codec_name'] not in ('h264', 'hevc'))):
            raise PostProcessingError('Unsupported stream layout or cut count for verified copy. Original retained')
        duration = float_or_none(metadata.get('format', {}).get('duration'))
        if not duration or not math.isfinite(duration) or duration < 0:
            raise PostProcessingError('Cannot determine input duration for reordered frames')
        keys = set((keyframe_index or self._keyframe_times)(filename))
        drops, offsets = [], []
        for cut in cuts:
            start, end = cut['start_time'], cut['end_time']
            if (reordered and start not in keys) or (end < duration and end not in keys):
                raise PostProcessingError(
                    'Cannot rule out overlapping timestamps for an unaligned B-frame cut. '
                    'Original retained. Try --force-keyframes-at-cuts')
            lo, hi = round(start * 1_000_000), round(end * 1_000_000)
            drops.append(f'gte(@,{lo})*lt(@,{hi})')
            offsets.append(f'gte(round(PTS*TB*1000000),{hi})*round({hi - lo}/(1000000*TB))')

        drop = '+'.join(drops)
        offset = '+'.join(offsets)
        # Both timestamps must shift by the same amount, determined from the original PTS.
        bsf = (f"noise=drop='{drop.replace('@', 'round(pts*tb*1000000)')}',"
               f"setts=pts='PTS-({offset})':dts='DTS-({offset})'")
        args = ['-map_chapters', '-1', '-c', 'copy', '-bsf:v', bsf]
        if any(s['codec_type'] == 'audio' for s in streams):
            args += ['-bsf:a', bsf]
        self.to_screen('Copying media packets and verifying retained video frames')
        self._mux_verified(filename, output, cuts, streams, args)
        self._verify_retained_frames(filename, output, drop.replace('@', 'round(t*1000000)'))
        out = (probe or self.get_metadata_object)(output)
        expected = duration - sum(c['end_time'] - c['start_time'] for c in cuts)

        def layout(items):
            return [(s.get('codec_type'), s.get('codec_name'), s.get('tags', {}).get('language'),
                     s.get('tags', {}).get('title'), s.get('disposition', {}).get('default'),
                     s.get('disposition', {}).get('forced')) for s in items]

        actual = float_or_none(out.get('format', {}).get('duration'))
        if (actual is None or not math.isfinite(actual) or abs(actual - expected) > .05
                or layout(out.get('streams', [])) != layout(streams)):
            raise PostProcessingError('Unexpected duration or streams after cutting. Original retained')

    def remove_chapters(self, filename, ranges_to_cut, concat_opts, force_keyframes=False, check_reordering=False, keyframe_index=None, probe=None):
        in_file = filename
        out_file = prepend_extension(in_file, 'temp')
        if check_reordering:
            metadata = (probe or self.get_metadata_object)(filename)
            if not metadata.get('streams'):
                raise PostProcessingError('Cannot determine input stream layout')
            if sum(s.get('codec_type') == 'video' for s in metadata['streams']) != 1:
                raise PostProcessingError('Rounded cuts require exactly one video stream. Original retained')
            start = float_or_none(metadata.get('format', {}).get('start_time'))
            preroll = self._opus_preroll(filename, metadata)
            if start != 0 and not preroll:
                raise PostProcessingError('Cannot safely cut a nonzero or unknown start time. Original retained')
            if preroll or any(s.get('has_b_frames') or s['codec_type'] == 'subtitle' for s in metadata['streams']):
                self._copy_verified(filename, out_file, ranges_to_cut, metadata, keyframe_index, probe)
                return out_file
        if force_keyframes:
            in_file = self.force_keyframes(in_file, (t for c in ranges_to_cut for t in (c['start_time'], c['end_time'])))
        self.to_screen(f'Removing chapters from {filename}')
        self.concat_files([in_file] * len(concat_opts), out_file, concat_opts)
        if in_file != filename:
            self._delete_downloaded_files(in_file, msg=None)
        return out_file

    @staticmethod
    def _make_concat_opts(chapters_to_remove, duration):
        opts = [{}]
        for s in chapters_to_remove:
            # Do not create 0 duration chunk at the beginning.
            if s['start_time'] == 0:
                opts[-1]['inpoint'] = f'{s["end_time"]:.6f}'
                continue
            opts[-1]['outpoint'] = f'{s["start_time"]:.6f}'
            # Do not create 0 duration chunk at the end.
            if s['end_time'] < duration:
                opts.append({'inpoint': f'{s["end_time"]:.6f}'})
        return opts
