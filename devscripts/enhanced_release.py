"""Prepare Windows updater files locally or attach missing files to a published -enh release."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

BINARY = 'yt-dlp.exe'
SUMS = 'SHA2-256SUMS'
SPEC = '_update_spec'


def metadata(exe, expected_digest=None):
    if exe.name != BINARY or not exe.stat().st_size:
        raise ValueError(f'Expected a nonempty {BINARY}')
    with exe.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    if expected_digest is not None and expected_digest != f'sha256:{digest}':
        raise ValueError('Executable does not match the GitHub asset digest')
    return {
        SUMS: f'{digest}  {BINARY}\n'.encode(),
        SPEC: b'# yt-dlp-enhanced Windows self-update. No version locks.\n',
    }


def windows_version(directory):
    # Read the PE version resource without executing the downloaded program.
    return subprocess.check_output([
        'powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
        '(Get-Item -LiteralPath ./yt-dlp.exe).VersionInfo.FileVersion',
    ], cwd=directory, text=True).strip()


def publish(tag):
    if not re.fullmatch(r'[0-9]{4}\.[0-9]{2}\.[0-9]{2}(?:\.[0-9]+)?-enh', tag):
        raise ValueError('Expected YYYY.MM.DD[.revision]-enh')
    repo = os.environ['GH_REPO']
    release = json.loads(subprocess.check_output(['gh', 'api', f'repos/{repo}/releases/tags/{tag}']))
    if release['tag_name'] != tag or release['draft'] or release['prerelease']:
        raise ValueError('Expected a published stable release')
    assets = {asset['name']: asset for asset in release['assets']}
    binary = assets.get(BINARY)
    if not binary or binary['state'] != 'uploaded' or not binary.get('digest'):
        raise ValueError('Expected a completed Windows upload with a GitHub digest')

    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)

        def download(name):
            subprocess.run(['gh', 'release', 'download', tag, '--repo', repo, '--pattern', name],
                           cwd=directory, check=True)

        download(BINARY)
        files = metadata(directory / BINARY, binary['digest'])
        if windows_version(directory) != tag.removesuffix('-enh'):
            raise ValueError('Executable version does not match the release tag')

        # Never clobber existing checksums or compatibility locks. Upload the spec last.
        if SUMS in assets:
            download(SUMS)
            lines = (directory / SUMS).read_bytes().splitlines()
            if [line for line in lines if line.endswith(BINARY.encode())] != [files[SUMS].strip()]:
                raise ValueError('Existing checksum manifest conflicts with this executable')
        if SPEC in assets and not assets[SPEC]['size']:
            raise ValueError('Existing update spec is empty')
        for name, data in files.items():
            if name not in assets:
                (directory / name).write_bytes(data)
                subprocess.run(['gh', 'release', 'upload', tag, name, '--repo', repo], cwd=directory, check=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--publish', metavar='TAG', help='Attach missing metadata via gh on Windows')
    group.add_argument('--prepare', type=Path, metavar='EXE', help='Generate files beside a local yt-dlp.exe')
    args = parser.parse_args()
    if args.publish is not None:
        publish(args.publish)
    else:
        for name, data in metadata(args.prepare).items():
            with (args.prepare.parent / name).open('xb') as stream:
                stream.write(data)
