"""Ordering, overlap, bounded memory and cleanup for decoded frame hashing."""
import hashlib
import io
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from yt_dlp import YoutubeDL
from yt_dlp.postprocessor import ModifyChaptersPP
from yt_dlp.utils import Popen, PostProcessingError

_BLOCK = 2 * 1024 * 1024
_MODULE = 'yt_dlp.postprocessor.modify_chapters'


class TestHashPipeline(unittest.TestCase):
    def setUp(self):
        ydl = YoutubeDL({'quiet': True}, auto_init=False)
        self.addCleanup(ydl.close)
        self.pp = ModifyChaptersPP(ydl, round_to_keyframes=True)
        self.child = Mock()
        self.child.wait.return_value = 0
        self.child.stdout = io.BytesIO()
        self.worker = patch(f'{_MODULE}.Popen')
        self.worker.start().return_value.__enter__.return_value = self.child
        self.addCleanup(self.worker.stop)

    def check(self, data, reader=io.BytesIO):
        self.child.stdout = reader(data)
        self.assertEqual(self.pp._decoded_digest('video'), f'SHA256={hashlib.sha256(data).hexdigest()}')
        self.child.wait.assert_called_once_with()

    def test_exact_block(self):
        self.check(b'a' * _BLOCK)

    def test_ordered_distinct_blocks(self):
        self.check(b''.join(bytes([i]) * _BLOCK for i in range(5)) + b'tail')

    def test_partial_reads_between_full_blocks(self):
        lengths = iter([1, _BLOCK, 3, _BLOCK, _BLOCK, 13])

        class Reader(io.BytesIO):
            def readinto(self, buf):
                return super().readinto(buf[:next(lengths, len(buf))])

        self.check(bytes(range(256)) * 32768 + b'tail', Reader)

    def test_two_reused_buffers(self):
        buffers = []

        class Reader(io.BytesIO):
            def readinto(self, buf):
                buffers.append(buf.obj)
                return super().readinto(buf)

        self.check(b'x' * (5 * _BLOCK), Reader)
        self.assertEqual(len(buffers), 6)
        self.assertIsNot(buffers[0], buffers[1])
        for i, buf in enumerate(buffers):
            self.assertIs(buf, buffers[i % 2])

    def test_overlap_without_reuse(self):
        started = threading.Event()
        filled = threading.Event()
        sha = hashlib.sha256()
        reader_thread = threading.get_ident()
        data = b'a' * _BLOCK + b'b' * _BLOCK + b'c' * _BLOCK

        class Reader(io.BytesIO):
            def readinto(self, buf):
                if self.tell() != _BLOCK:
                    return super().readinto(buf)
                if not started.wait(5):
                    raise AssertionError('Hasher did not start')
                count = super().readinto(buf)
                filled.set()
                return count

        def update(buf):
            if not started.is_set():
                self.assertNotEqual(reader_thread, threading.get_ident())
                started.set()
                self.assertTrue(filled.wait(5))
                self.assertEqual(buf[0], ord('a'))
            sha.update(buf)

        digest = SimpleNamespace(update=update, hexdigest=sha.hexdigest)
        with patch(f'{_MODULE}.hashlib', sha256=lambda: digest):
            self.check(data, Reader)

    def test_small_input_stays_inline(self):
        threads = []
        digest = SimpleNamespace(update=lambda _: threads.append(threading.get_ident()), hexdigest=lambda: 'ok')
        self.child.stdout = io.BytesIO(b'short')
        with patch(f'{_MODULE}.hashlib', sha256=lambda: digest):
            self.pp._decoded_digest('video')
        self.assertEqual(threads, [threading.get_ident()])

    def test_single_hash_worker_per_reader(self):
        threads = []
        digest = SimpleNamespace(update=lambda _: threads.append(threading.get_ident()), hexdigest=lambda: 'ok')
        self.child.stdout = io.BytesIO(b'a' * (4 * _BLOCK))
        with patch(f'{_MODULE}.hashlib', sha256=lambda: digest):
            self.pp._decoded_digest('video')
        self.assertEqual(len(threads), 4)
        self.assertEqual(len(set(threads)), 1)
        self.assertNotIn(threading.get_ident(), threads)

    def test_last_block_exception_propagates(self):
        digest = Mock()
        digest.update.side_effect = [None, RuntimeError('final block')]
        self.child.stdout = io.BytesIO(b'x' * (2 * _BLOCK))
        with patch(f'{_MODULE}.hashlib', sha256=lambda: digest), self.assertRaisesRegex(RuntimeError, 'final block'):
            self.pp._decoded_digest('video')
        digest.hexdigest.assert_not_called()
        self.child.kill.assert_called_with(timeout=None)

    def test_hash_interrupt(self):
        digest = Mock()
        digest.update.side_effect = KeyboardInterrupt
        self.child.stdout = io.BytesIO(b'x' * _BLOCK)
        with patch(f'{_MODULE}.hashlib', sha256=lambda: digest), self.assertRaises(KeyboardInterrupt):
            self.pp._decoded_digest('video')
        self.child.kill.assert_called_with(timeout=None)

    def test_failure_wakes_blocked_read(self):
        released = threading.Event()
        reading = threading.Event()
        self.child.kill.side_effect = lambda **kwargs: released.set()

        class Reader(io.BytesIO):
            def readinto(self, buf):
                if not self.tell():
                    return super().readinto(buf)
                reading.set()
                if not released.wait(5):
                    raise AssertionError('Blocked reader was not interrupted')
                return 0

        def fail(_):
            self.assertNotEqual(threading.current_thread(), owner)
            self.assertTrue(reading.wait(5))
            raise RuntimeError('update failed')

        owner = threading.current_thread()
        self.child.stdout = Reader(b'x' * _BLOCK)
        digest = SimpleNamespace(update=fail)
        with patch(f'{_MODULE}.hashlib', sha256=lambda: digest), self.assertRaisesRegex(RuntimeError, 'update failed'):
            self.pp._decoded_digest('video')
        self.assertTrue(released.is_set())

    def test_real_pipe_failure_reaps_child(self):
        children = []

        def spawn(args, **kwargs):
            code = f'import sys, time; sys.stdout.buffer.write(bytes({_BLOCK})); sys.stdout.flush(); time.sleep(8)'
            child = Popen([sys.executable, '-c', code], **kwargs)
            children.append(child)
            return child

        digest = Mock()
        digest.update.side_effect = RuntimeError('bad hash')
        with patch(f'{_MODULE}.Popen', side_effect=spawn), patch(f'{_MODULE}.hashlib', sha256=lambda: digest):
            with self.assertRaisesRegex(RuntimeError, 'bad hash'):
                self.pp._decoded_digest('video')
        self.assertEqual(len(children), 1)
        self.assertTrue(children[0].stdout.closed)
        self.assertIsNotNone(children[0].returncode)
        self.assertNotEqual(children[0].returncode, 0)

    def test_read_error_joins_worker(self):
        workers = []

        class Reader(io.BytesIO):
            def readinto(self, buf):
                if self.tell():
                    raise OSError('failed read')
                return super().readinto(buf)

        digest = SimpleNamespace(update=lambda _: workers.append(threading.current_thread()))
        self.child.stdout = Reader(b'x' * _BLOCK)
        with patch(f'{_MODULE}.hashlib', sha256=lambda: digest), self.assertRaisesRegex(OSError, 'failed read'):
            self.pp._decoded_digest('video')
        self.assertEqual(len(workers), 1)
        self.assertFalse(workers[0].is_alive())
        self.child.kill.assert_called_with(timeout=None)

    def test_failed_decoder_after_full_blocks(self):
        self.child.wait.return_value = 1
        self.child.stdout = io.BytesIO(b'x' * (2 * _BLOCK))
        with self.assertRaisesRegex(PostProcessingError, 'Could not verify'):
            self.pp._decoded_digest('video')

    def test_change_in_last_byte_rejected(self):
        prefix = b'original' * (_BLOCK // 4)
        self.child.stdout = io.BytesIO(prefix + b'a')
        first = self.pp._decoded_digest('video')
        self.child.stdout = io.BytesIO(prefix + b'b')
        self.assertNotEqual(first, self.pp._decoded_digest('video'))
