import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from devscripts import enhanced_release as release
from yt_dlp.networking.exceptions import HTTPError
from yt_dlp.update import REPOSITORY, Updater

TAG = '2026.12.25-enh'
EXE = b'Windows executable fixture'
DIGEST = hashlib.sha256(EXE).hexdigest()


class TestEnhancedRelease(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.exe = Path(tmp.name) / 'yt-dlp.exe'
        self.exe.write_bytes(EXE)
        self.files = release.metadata(self.exe)
        self.assets = {'yt-dlp.exe': EXE}
        self.enterContext(patch.dict(os.environ, GH_REPO='owner/repo'))

    def publish(self, *, tag=TAG, version='2026.12.25', **changes):
        response = {
            'tag_name': tag, 'draft': False, 'prerelease': False,
            'assets': [{'name': name, 'size': len(data), 'state': 'uploaded', 'digest': f'sha256:{DIGEST}'}
                       for name, data in self.assets.items()],
            **changes,
        }

        def gh(args, *, cwd, check):
            self.assertTrue(check)
            self.assertEqual(args[:2], ['gh', 'release'])
            self.assertEqual(args[3], tag)
            if args[2] == 'download':
                self.assertEqual(args[4:7], ['--repo', 'owner/repo', '--pattern'])
                (cwd / args[-1]).write_bytes(self.assets[args[-1]])
            else:
                self.assertEqual(args[2], 'upload')
                self.assertEqual(args[5:], ['--repo', 'owner/repo'])
                self.assertNotIn(args[4], self.assets)
                self.assets[args[4]] = (cwd / args[4]).read_bytes()

        with patch.object(release.subprocess, 'check_output', return_value=json.dumps(response)), \
                patch.object(release.subprocess, 'run', side_effect=gh), \
                patch.object(release, 'windows_version', return_value=version):
            release.publish(tag)

    def test_publish_and_retry(self):
        self.publish()
        self.assertEqual(list(self.assets), ['yt-dlp.exe', 'SHA2-256SUMS', '_update_spec'])
        self.assertEqual(self.assets['SHA2-256SUMS'], f'{DIGEST}  yt-dlp.exe\n'.encode())
        self.assertTrue(self.assets['_update_spec'].strip())
        del self.assets['_update_spec']
        self.publish()
        self.assets['_update_spec'] = b'# existing policy\n'
        self.publish()
        self.assertEqual(self.assets['_update_spec'], b'# existing policy\n')

    def test_reject_wrong_release_or_executable(self):
        for kwargs in ({'draft': True}, {'prerelease': True}, {'version': '2026.12.24'},
                       {'tag': 'nightly'}, {'tag_name': 'other'}, {'assets': []}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.publish(**kwargs)
        self.assets['yt-dlp.exe'] = b'different bytes'
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual(list(self.assets), ['yt-dlp.exe'])

    def test_reject_conflicting_checksum(self):
        self.assets['SHA2-256SUMS'] = b'wrong  yt-dlp.exe\n'
        with self.assertRaises(ValueError):
            self.publish()
        self.assertNotIn('_update_spec', self.assets)

    def updater(self, current, tag=TAG, target=None):
        self.enterContext(patch('yt_dlp.update.detect_variant', return_value='win_exe'))
        self.enterContext(patch('yt_dlp.update.__version__', current))
        updater = Updater(Mock(), target)
        updater.filename = str(self.exe)
        updater._origin = REPOSITORY
        updater._call_api = Mock(return_value={'tag_name': tag, 'target_commitish': 'master'})
        updater._download_asset = Mock(side_effect=lambda name, tag: self.assets[name])
        return updater

    def test_windows_upgrade_and_second_run(self):
        self.publish()
        self.exe.write_bytes(b'old')
        updater = self.updater('2026.11.23')
        with patch('yt_dlp.update.atexit.register'):
            self.assertTrue(updater.update())
        self.assertEqual(updater._download_asset.call_args_list, [
            call('_update_spec', tag='latest'), call('SHA2-256SUMS', TAG), call('yt-dlp.exe', TAG)])
        self.assertEqual(self.exe.read_bytes(), EXE)
        self.assertEqual(Path(f'{self.exe}.old').read_bytes(), b'old')
        for current in ('2026.12.25', '2026.12.26', '2027.01.01'):
            with self.subTest(current=current):
                updater = self.updater(current)
                self.assertFalse(updater.update())
                updater._download_asset.assert_not_called()

    def test_explicit_tag_and_revision_order(self):
        self.assets.update(self.files)
        tag = '2026.12.25.10-enh'
        for target in (None, f'stable@{tag}'):
            updater = self.updater('2026.12.25.2', tag, target)
            info = updater.query_update()
            self.assertEqual((info.tag, info.version, info.requested_version), (tag, '2026.12.25.10', '2026.12.25.10'))
            self.assertEqual(info.checksum, DIGEST)
        self.assertIsNone(self.updater('2026.12.25.10', '2026.12.25.2-enh').query_update())

    def test_bad_manifest_or_binary_cannot_replace_original(self):
        self.assets.update(self.files)
        self.exe.write_bytes(b'old')
        for manifest in (b'', f'{DIGEST}  other-yt-dlp.exe\n'.encode(), self.files['SHA2-256SUMS'] * 2,
                         b'bad  yt-dlp.exe\n', b'0' * 64 + b'  yt-dlp.exe\n'):
            with self.subTest(manifest=manifest):
                self.assets['SHA2-256SUMS'] = manifest
                self.assertFalse(self.updater('2026.11.23').update())
                self.assertEqual(self.exe.read_bytes(), b'old')

    def test_missing_metadata_and_version_locks(self):
        for missing in ('_update_spec', 'SHA2-256SUMS'):
            with self.subTest(missing=missing):
                updater = self.updater('2026.11.23')

                def download(name, tag):
                    if name == missing:
                        raise HTTPError(Mock(status=404, reason='Not Found'))
                    return self.files[name]

                updater._download_asset.side_effect = download
                self.assertFalse(updater.update())
                self.assertTrue(updater.ydl.report_error.called)
        self.assets['_update_spec'] = b'lock 2026.10.01 win_exe .+\n'
        self.assertIsNone(self.updater('2026.11.23').query_update())

    def test_custom_repo_tags_are_opaque(self):
        self.assets.update(self.files)
        updater = self.updater('2026.12.25', target='fork/other')
        self.assertEqual(updater.query_update().version, TAG)
