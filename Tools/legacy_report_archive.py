"""Lossless, local, content-addressed archive of approved Scout export pairs.

Archives are self-contained ZIP files, with SHA-256-addressed compressed chunks
and a manifest that describes the exact byte stream of every original. No live
journal writes, provider acquisition, network access, or automatic retirement.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import uuid
import zipfile
import zlib
from collections import defaultdict
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

import sys
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from Tools.storage_audit import _git_classification, _handle_matches, _linked

SCHEMA = 'athena.scout_legacy_archive.v1'
ARCHIVE = re.compile(r'scout_legacy_archive_\d{8}T\d{12}Z_[0-9a-f]{32}\.zip\Z', re.ASCII)
HEX = re.compile(r'[0-9a-f]{64}\Z', re.ASCII)
MIN_CHUNK = 16 * 1024
MAX_CHUNK = 256 * 1024
MAX_MANIFEST = 128 * 1024 * 1024
README = '''Athena lossless Scout legacy archive (v1)
This is private local evidence, not a provider response or release package.
Each original Reports/scout_session_log_*.json/.txt is described by manifest.json.
Its exact bytes are the concatenation, in order, of ZIP members chunks/<SHA256>.
Every chunk name is the SHA-256 of its uncompressed bytes. The original SHA-256
and size are also in the manifest. Validate both before using recovered files.
Use Studio Storage Cleanup -> Restore Legacy Archive or Tools/legacy_report_archive.py
for verified extraction into a separate empty or non-conflicting directory.
No archive member is an executable instruction. Do not upload private contents.
'''


def _life():
    # The lifecycle module imports this module only inside preview/apply/restore.
    from Tools import report_lifecycle
    return report_lifecycle


def _root(root):
    return Path(root).absolute()


def _archive_rel(rel):
    path = Path(rel)
    if len(path.parts) != 2 or path.parts[0] != 'Reports' or not ARCHIVE.fullmatch(path.name):
        raise ValueError('unrecognized legacy archive path')
    return path.as_posix()


def _source_rel(rel):
    life = _life()
    if not isinstance(rel, str) or not (match := life.classify(rel)) or match[:2] != ('scout_exports', 'scout'):
        raise ValueError('unrecognized Scout export')
    # A manifest contains canonical relative paths, not alternative separators.
    if Path(rel).as_posix() != rel:
        raise ValueError('noncanonical source path')
    return match[2]


def _check_pairs(paths):
    groups = defaultdict(set)
    for rel in paths:
        stamp = _source_rel(rel)
        groups[stamp].add(Path(rel).suffix)
    if not groups or len(set(paths)) != len(paths) or any(x != {'.json', '.txt'} for x in groups.values()):
        raise ValueError('complete unique Scout export pairs required')


def _same_file(first, second):
    # Compare path stat identities; unlike a handle stat, Windows path stat
    # generally exposes the file index. Fail closed when unavailable.
    return first is not None and bool(first.st_ino) and (first.st_dev,first.st_ino)==(second.st_dev,second.st_ino)


def _check_ignored(root, paths):
    tracked, ignored, status = _git_classification(root, paths)
    if status != 'available' or any(p in tracked or p not in ignored for p in paths):
        raise ValueError('archive/source Git protection')


def _chunks(handle):
    """Stable line-boundary chunks; fixed bound also supports minified/long lines.

    Content-derived boundaries align overlapping cumulative JSON/TXT generations.
    Byte identity, rather than a parsed record schema, defines preservation.
    """
    buf = bytearray()
    while True:
        part = handle.readline(MAX_CHUNK)
        if not part:
            break
        if len(buf) + len(part) > MAX_CHUNK and buf:
            yield bytes(buf)
            buf.clear()
        buf.extend(part)
        if len(buf) >= MAX_CHUNK or (len(buf) >= MIN_CHUNK and zlib.crc32(part) & 63 == 0):
            yield bytes(buf)
            buf.clear()
    if buf:
        yield bytes(buf)


def _check_source(root, item):
    life = _life()
    rel = item['path']
    _source_rel(rel)
    p, st = life.safe_file(root, rel)
    if life.pinned(root, rel) or life.fingerprint(st) != tuple(item['fingerprint']) or st.st_size != item['size']:
        raise ValueError('source changed or pinned')
    return p, st


def source_hash(root, item):
    """Verify current source bytes against the approved metadata snapshot."""
    root = _root(root)
    p, st = _check_source(root, item)
    digest = hashlib.sha256()
    with p.open('rb') as handle:
        if not _handle_matches(os.fstat(handle.fileno()), st):
            raise ValueError('source handle changed')
        for block in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(block)
        if not _handle_matches(os.fstat(handle.fileno()), st):
            raise ValueError('source handle changed')
    _check_source(root, item)
    return digest.hexdigest()


def _read_member(zf, name, limit):
    info = zf.getinfo(name)
    if info.file_size > limit:
        raise ValueError('archive member exceeds bound')
    with zf.open(info) as member:
        data = member.read(limit + 1)
    if len(data) != info.file_size or len(data) > limit:
        raise ValueError('archive member size mismatch')
    return data


def _manifest(zf):
    names = zf.namelist()
    if len(names) != len(set(names)):
        raise ValueError('duplicate archive member names')
    manifest = json.loads(_read_member(zf, 'manifest.json', MAX_MANIFEST))
    if not isinstance(manifest, dict) or manifest.get('schema') != SCHEMA or not isinstance(manifest.get('files'), list):
        raise ValueError('invalid archive manifest')
    entries = manifest['files']
    paths = []
    referenced = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError('invalid file entry')
        rel = entry['path']
        _source_rel(rel)
        paths.append(rel)
        if type(entry.get('size')) is not int or entry['size'] < 0 or not isinstance(entry.get('sha256'), str) or not HEX.fullmatch(entry['sha256']):
            raise ValueError('invalid original size or digest')
        chunks = entry.get('chunks')
        if not isinstance(chunks, list) or any(not isinstance(x, str) or not HEX.fullmatch(x) for x in chunks):
            raise ValueError('invalid chunk references')
        if len(chunks) > entry['size'] or (entry['size'] and not chunks):
            raise ValueError('invalid chunk count')
        referenced.update(chunks)
    _check_pairs(paths)
    if set(names) != {'README.txt', 'manifest.json', *('chunks/' + x for x in referenced)}:
        raise ValueError('missing or unexpected archive members')
    return manifest


def _reader(zf):
    @lru_cache(maxsize=128)
    def read_chunk(digest):
        data = _read_member(zf, 'chunks/' + digest, MAX_CHUNK)
        if not data or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError('chunk verification failed')
        return data
    return read_chunk


def _reconstruct(entry, read_chunk, output=None):
    digest = hashlib.sha256()
    size = 0
    for key in entry['chunks']:
        data = read_chunk(key)
        size += len(data)
        if size > entry['size']:
            raise ValueError('reconstructed file exceeds original size')
        digest.update(data)
        if output is not None:
            output.write(data)
    if size != entry['size'] or digest.hexdigest() != entry['sha256']:
        raise ValueError('original byte coverage verification failed')


def verify_archive(root, rel, *, progress=lambda _: None):
    """Verify every source byte stream, not just ZIP CRC or manifest existence."""
    root = _root(root)
    rel = _archive_rel(rel)
    life = _life()
    p, st = life.safe_file(root, rel)
    with p.open('rb') as handle:
        if not _handle_matches(os.fstat(handle.fileno()), st):
            raise ValueError('archive handle changed')
        with zipfile.ZipFile(handle, 'r') as zf:
            manifest = _manifest(zf)
            reader = _reader(zf)
            for i, entry in enumerate(manifest['files'], 1):
                _reconstruct(entry, reader)
                if i == 1 or i % 10 == 0 or i == len(manifest['files']):
                    progress(f'Verifying archived originals: {i}/{len(manifest["files"])}')
        if not _handle_matches(os.fstat(handle.fileno()), st):
            raise ValueError('archive handle changed')
    if life.fingerprint(life.safe_file(root, rel)[1]) != life.fingerprint(st):
        raise ValueError('archive changed during verification')
    return manifest, life.fingerprint(st)


def create_archive(root, items, *, progress=lambda _: None):
    """Write a self-contained archive and verify each reconstructed original.

    Returns an internal verification token; never deletes source files. A
    failed write/verification cannot authorize removal. Only a strictly smaller
    archive is usable for cleanup. Each apply creates a new independent archive.
    """
    root = _root(root)
    life = _life()
    paths = [x['path'] for x in items]
    _check_pairs(paths)
    if any(x.get('action') != 'archive' for x in items):
        raise ValueError('explicit archive action required')
    for item in items:
        _check_source(root, item)
    rel = 'Reports/scout_legacy_archive_' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '_' + uuid.uuid4().hex + '.zip'
    _check_ignored(root, [*paths, rel])
    p = root / rel
    entries = []
    seen = set()
    total = sum(x['size'] for x in items)
    # Exclusive staging and no-overwrite publication. On failure the source
    # pairs stay intact; clean up only our own identifiable staging file.
    stage_rel=rel+'.partial'; stage=root/stage_rel
    _check_ignored(root,[stage_rel])
    created=None
    try:
        with stage.open('xb') as output:
            created = life.safe_file(root,stage_rel)[1]
            with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as zf:
                zf.writestr('README.txt', README)
                for i, item in enumerate(items, 1):
                    source, st = _check_source(root, item)
                    digest = hashlib.sha256()
                    keys = []
                    size = 0
                    with source.open('rb') as handle:
                        if not _handle_matches(os.fstat(handle.fileno()), st):
                            raise ValueError('source handle changed')
                        for data in _chunks(handle):
                            key = hashlib.sha256(data).hexdigest()
                            if key not in seen:
                                zf.writestr('chunks/' + key, data)
                                seen.add(key)
                            keys.append(key)
                            digest.update(data)
                            size += len(data)
                        if not _handle_matches(os.fstat(handle.fileno()), st):
                            raise ValueError('source handle changed')
                    _check_source(root, item)
                    if size != item['size']:
                        raise ValueError('source size changed')
                    entries.append({'path': item['path'], 'size': size, 'sha256': digest.hexdigest(), 'chunks': keys})
                    progress(f'Consolidating Scout originals: {i}/{len(items)}; {len(seen):,} unique chunks')
                manifest = {'schema': SCHEMA, 'created_utc': datetime.now(timezone.utc).isoformat(), 'files': entries}
                encoded = json.dumps(manifest, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                if len(encoded) > MAX_MANIFEST:
                    raise ValueError('archive manifest exceeds bound')
                zf.writestr('manifest.json', encoded)
            output.flush()
            os.fsync(output.fileno())
        staged=life.safe_file(root,stage_rel)[1]
        if not _same_file(created,staged): raise ValueError('staging identity changed')
        _check_ignored(root,[stage_rel,rel])
        if os.name=='nt':
            # Windows rename refuses an existing destination.
            stage.rename(p)
        else:
            # A hard-link publication is exclusive on POSIX; remove the
            # staging link before treating the archive as an ordinary file.
            os.link(stage,p); stage.unlink()
        verified, archive_fp = verify_archive(root, rel, progress=progress)
        if verified != manifest:
            raise ValueError('archive manifest changed')
        archive_size = life.safe_file(root, rel)[1].st_size
        if archive_size >= total:
            # A valid but non-saving archive is not authorization to retire.
            if life.fingerprint(life.safe_file(root, rel)[1]) == archive_fp and not life.pinned(root, rel):
                _check_ignored(root, [rel]); p.unlink()
            raise ValueError('archive would not reduce storage')
    finally:
        if created is not None and os.path.lexists(str(stage)):
            try:
                _,current=life.safe_file(root,stage_rel)
                if _same_file(created,current) and not life.pinned(root,stage_rel):
                    _check_ignored(root,[stage_rel]); stage.unlink()
            except (OSError,ValueError): pass
    return {'path': rel, 'bytes': archive_size, 'original_bytes': total,
            'original_files': len(entries), 'unique_chunks': len(seen), 'verified': True,
            'fingerprint': archive_fp, 'hashes': {x['path']: x['sha256'] for x in entries}}


def archive_catalog(root, rel, *, progress=lambda _: None):
    """Verified metadata-only catalog; no private turn content in diagnostics."""
    manifest, _ = verify_archive(root, rel, progress=progress)
    return [{'path': x['path'], 'size': x['size']} for x in manifest['files']]


def restore_pair(root, rel, stamp, destination, *, progress=lambda _: None):
    """Restore an exact generation to a chosen existing real folder, no overwrite.

    The archive is verified first. Restoration is local and never merges the
    archived records into the canonical live journal.
    """
    root = _root(root)
    life = _life()
    rel = _archive_rel(rel)
    manifest, archive_fp = verify_archive(root, rel, progress=progress)
    entries = [x for x in manifest['files'] if _source_rel(x['path']) == stamp]
    if len(entries) != 2:
        raise ValueError('generation not present')
    dest = Path(destination).absolute()
    if dest.resolve().is_relative_to(root.resolve()):
        raise ValueError("restore outside the active workspace")
    # No reparse/symlink anywhere in the destination chain; no overwrite even
    # when a restore target exists as a dangling link.
    for parent in [dest, *dest.parents]:
        st = parent.lstat()
        if _linked(st) or not stat.S_ISDIR(st.st_mode):
            raise ValueError('invalid restore directory')
    targets = [dest / Path(x['path']).name for x in entries]
    if any(os.path.lexists(str(x)) for x in targets):
        raise FileExistsError('restore target already exists')
    p, st = life.safe_file(root, rel)
    if life.fingerprint(st) != archive_fp:
        raise ValueError('archive changed')
    restored = []; stages=[]
    try:
        with p.open('rb') as handle:
            if not _handle_matches(os.fstat(handle.fileno()), st):
                raise ValueError('archive handle changed')
            with zipfile.ZipFile(handle) as zf:
                reader = _reader(zf)
                for entry, target in zip(entries, targets):
                    stage=dest/('.athena-restore-'+uuid.uuid4().hex+'.partial')
                    with stage.open('xb') as output:
                        created=stage.lstat(); stages.append((stage,created,target))
                        _reconstruct(entry, reader, output)
                        output.flush(); os.fsync(output.fileno())
        if life.fingerprint(life.safe_file(root, rel)[1]) != archive_fp:
            raise ValueError('archive changed during restore')
        for stage,created,target in stages:
            current=stage.lstat()
            if _linked(current) or not stat.S_ISREG(current.st_mode) or current.st_nlink!=1 or not _same_file(created,current):
                raise ValueError('restore staging file changed')
            for parent in [dest,*dest.parents]:
                parent_st=parent.lstat()
                if _linked(parent_st) or not stat.S_ISDIR(parent_st.st_mode): raise ValueError('restore directory changed')
            if os.name=='nt': stage.rename(target)
            else: os.link(stage,target); stage.unlink()
            restored.append(target.name)
    finally:
        for stage,created,_ in stages:
            try:
                current=stage.lstat()
                if not _linked(current) and stat.S_ISREG(current.st_mode) and current.st_nlink==1 and _same_file(created,current): stage.unlink()
            except OSError: pass
    return {'schema': SCHEMA, 'status': 'restored', 'archive_path': rel, 'generation': stamp, 'files': restored}


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', help='Path to an Athena legacy archive under Reports')
    parser.add_argument('--restore', metavar='GENERATION')
    parser.add_argument('--destination', type=Path)
    args = parser.parse_args()
    path = Path(args.archive).absolute()
    root = path.parent.parent
    rel = path.relative_to(root).as_posix()
    if args.restore:
        if args.destination is None:
            parser.error('--destination is required for restore')
        result = restore_pair(root, rel, args.restore, args.destination)
    else:
        result = archive_catalog(root, rel)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
