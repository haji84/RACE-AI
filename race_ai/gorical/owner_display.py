"""Seal and restore the exact three-file GORICAL preview using its owner key."""

import argparse
from base64 import b64decode, b64encode
from hashlib import sha256
import os
from pathlib import Path
import re
from secrets import token_hex
from shutil import rmtree
from stat import S_ISREG

from race_ai.keirin_official_run_history import decrypt_evidence, seal_evidence
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest


FILENAME = 'gorical-owner-display.sealed.json'
SCHEMA = 'GORICAL_OWNER_DISPLAY_V1'
_PAGE = 'gorical/index.html'
_FILES = {_PAGE: 2 * 1024 * 1024, 'gorical/gorical.css': 512 * 1024, 'style.css': 512 * 1024}
_CIPHER_LIMIT = 6 * 1024 * 1024
_BINDINGS = ('code_sha', 'archive_commit', 'odds_commit', 'observed_at', 'official_originals',
             'rendered_races', 'rendered_results', 'rendered_quotes', 'rendered_files', 'pages_path',
             'packet_sha256', 'html_sha256', 'published')


def _require(ok):
    if not ok:
        raise ValueError('GORICAL_OWNER_DISPLAY_INVALID')


def _binding(binding):
    _require(type(binding) is dict and binding.keys() == {'schema', 'day_jst', *_BINDINGS}
             and binding['schema'] == SCHEMA and binding['published'] is False and binding['pages_path'] == _PAGE)
    checked_day(binding['day_jst'])
    clock(binding['observed_at'])
    commits = [binding['code_sha'], binding['archive_commit']]
    if binding['odds_commit'] is not None:
        commits.append(binding['odds_commit'])
    _require(all(type(commit) is str and re.fullmatch('[0-9a-f]{40}', commit) for commit in commits))
    for key in ('packet_sha256', 'html_sha256'):
        checked_sha(binding[key])
    races, results, quotes, officials, files = (binding[key] for key in (
        'rendered_races', 'rendered_results', 'rendered_quotes', 'official_originals', 'rendered_files'))
    _require(all(type(n) is int for n in (races, results, quotes, officials, files))
             and 0 <= results <= races <= officials <= 256 and 0 <= quotes <= races * 32 and files == len(_FILES))
    return binding


def _read_regular(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        stat = os.fstat(stream.fileno())
        _require(S_ISREG(stat.st_mode) and 0 < stat.st_size <= limit)
        data = stream.read(limit + 1)
    _require(0 < len(data) == stat.st_size <= limit)
    return data


def _file_bytes(payload, binding_sha256):
    _require(type(payload) is dict and payload.keys() == {'day_jst', 'safe_report', 'files', 'nonce'})
    _require(type(payload['nonce']) is str and re.fullmatch('[0-9a-f]{32}', payload['nonce']))
    binding = _binding(payload['safe_report'])
    _require(payload['day_jst'] == binding['day_jst'] and digest(binding) == checked_sha(binding_sha256))
    manifest = payload['files']
    _require(type(manifest) is dict and manifest.keys() == _FILES.keys())
    files = {}
    for name, limit in _FILES.items():
        member = manifest[name]
        _require(type(member) is dict and member.keys() == {'sha256', 'base64'})
        text = member['base64']
        _require(type(text) is str and 0 < len(text) <= 4 * ((limit + 2) // 3))
        raw = b64decode(text, validate=True)
        _require(0 < len(raw) <= limit and b64encode(raw).decode('ascii') == text
                 and sha256(raw).hexdigest() == checked_sha(member['sha256']))
        files[name] = raw
    _require(sha256(files[_PAGE]).hexdigest() == binding['html_sha256'])
    return files


def seal_preview(stage, report, owner_public_pem, owner_private_pem):
    """Package the checked stage, then decrypt in memory to verify exact readback."""
    _require(report['schema'] == 'GORICAL_PAGES_PREVIEW_PROOF_V1')
    binding = _binding(dict(schema=SCHEMA, day_jst=report['day'], **{key: report[key] for key in _BINDINGS}))
    _require({path.name for path in stage.iterdir()} == {'gorical', 'style.css'}
             and not (stage / 'gorical').is_symlink()
             and {path.name for path in (stage / 'gorical').iterdir()} == {'index.html', 'gorical.css'})
    files = {name: _read_regular(stage / name, limit) for name, limit in _FILES.items()}
    _require(sha256(files[_PAGE]).hexdigest() == binding['html_sha256'])
    manifest = {name: dict(sha256=sha256(raw).hexdigest(), base64=b64encode(raw).decode('ascii'))
                for name, raw in files.items()}
    payload = dict(day_jst=binding['day_jst'], safe_report=binding, files=manifest, nonce=token_hex(16))
    binding_sha = digest(binding)
    sealed = seal_evidence(payload, owner_public_pem, binding['day_jst'], binding['observed_at'])
    _require(len(sealed) <= _CIPHER_LIMIT and _file_bytes(decrypt_evidence(sealed, owner_private_pem),
                                                         binding_sha) == files)
    manifest_sha = digest({name: info['sha256'] for name, info in manifest.items()})
    return sealed, dict(schema=SCHEMA, cipher_sha256=sha256(sealed).hexdigest(),
                        render_binding_sha256=binding_sha, file_manifest_sha256=manifest_sha,
                        files_verified=len(_FILES), private_readback=True)


def _write_new(path, data):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), 'wb') as stream:
        stream.write(data)


def write_bundle(runner_temp, raw):
    """Write only ciphertext at the fixed artifact path of the existing runner."""
    path = runner_temp / FILENAME
    _require(type(raw) is bytes and 0 < len(raw) <= _CIPHER_LIMIT)
    _write_new(path, raw)
    _require(_read_regular(path, _CIPHER_LIMIT) == raw)


def restore_preview(raw, owner_private_pem, destination, *, cipher_sha256, render_binding_sha256):
    """Verify trusted producer digests before restoring to a new private tree."""
    _require(type(raw) is bytes and 0 < len(raw) <= _CIPHER_LIMIT
             and sha256(raw).hexdigest() == checked_sha(cipher_sha256))
    files = _file_bytes(decrypt_evidence(raw, owner_private_pem), render_binding_sha256)
    out = Path(destination).absolute()
    parent = out.parent
    _require(out.name not in ('', '.', '..') and parent.resolve(strict=True) == parent
             and not any((ancestor / '.git').exists() for ancestor in (parent, *parent.parents)))
    parent_stat = parent.stat()
    _require(parent_stat.st_uid == os.geteuid() and not parent_stat.st_mode & 0o022)
    out.mkdir(mode=0o700)
    try:
        (out / 'gorical').mkdir(mode=0o700)
        for name, body in files.items():
            _write_new(out / name, body)
            _require(_read_regular(out / name, _FILES[name]) == body)
    except (OSError, ValueError):
        rmtree(out)
        raise
    return out / _PAGE


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cipher', type=Path, required=True)
    parser.add_argument('--cipher-sha256', required=True)
    parser.add_argument('--render-binding-sha256', required=True)
    parser.add_argument('--private-key', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        path = restore_preview(_read_regular(args.cipher, _CIPHER_LIMIT), _read_regular(args.private_key, 20_000),
                               args.out, cipher_sha256=args.cipher_sha256,
                               render_binding_sha256=args.render_binding_sha256)
    except (OSError, TypeError, ValueError):
        print('GORICAL_OWNER_DISPLAY_RESTORE_HELD')
        return 2
    print(path)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
