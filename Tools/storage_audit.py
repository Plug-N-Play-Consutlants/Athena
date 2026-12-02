"""Read-only workspace storage inventory, exposed by Studio.

No provider calls, deletion, relocation, or persistence. Hashes are computed
only for equal-size candidates and never included in the shareable report.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import threading
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = 'athena.local_storage_audit.v1'
REPARSE_POINT = 0x400
CHUNK = 1024 * 1024


def _linked(st):
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, 'st_file_attributes', 0) & REPARSE_POINT)


def _sensitive(path):
    return any(any(word in part.lower() for word in ('secret', 'credential', 'cookie', 'token', '.env', 'password', 'auth'))
               for part in path.split('/'))


def _safe_path(path):
    return '[restricted path]' if _sensitive(path) else path


def _day(ts):
    return datetime.fromtimestamp(ts, timezone.utc).date().isoformat()


def _bucket(mapping, key, size):
    row = mapping.setdefault(key, {'files': 0, 'bytes': 0})
    row['files'] += 1
    row['bytes'] += size


def _rank(mapping, limit=None):
    rows = [{'name': name, **values} for name, values in mapping.items()]
    return sorted(rows, key=lambda row: (-row['bytes'], row['name']))[:limit]


def _git_classification(root, paths):
    """Use Git's actual index and ignore rules only when this is its worktree root."""
    env = dict(os.environ, GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0')
    # Do not let an inherited Git environment redirect the repository.
    for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR'):
        env.pop(key, None)
    def run(args, data=None):
        return subprocess.run(['git', '-C', str(root), *args], input=data,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              env=env, timeout=25, check=False)
    try:
        probe = run(['rev-parse', '--show-toplevel'])
        if probe.returncode or Path(os.fsdecode(probe.stdout.rstrip(b'\r\n'))).resolve() != root.resolve():
            return None, None, 'not_a_git_worktree_root'
        index = run(['ls-files', '-z', '--cached'])
        if index.returncode:
            return None, None, 'index_unavailable'
        tracked = set(os.fsdecode(x) for x in index.stdout.split(b'\0') if x)
        pending = [p for p in paths if p not in tracked and p != '.git' and not p.startswith('.git/')]
        ignored = set()
        if pending:
            result = run(['check-ignore', '--stdin', '-z'], b'\0'.join(os.fsencode(x) for x in pending) + b'\0')
            if result.returncode not in (0, 1):
                return tracked, None, 'ignore_rules_unavailable'
            ignored = set(os.fsdecode(x) for x in result.stdout.split(b'\0') if x)
        return tracked, ignored, 'available'
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None, None, 'git_unavailable'


def _fingerprint(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _handle_matches(st, original, *, windows=None):
    if windows is None: windows = os.name == 'nt'
    if windows:
        # Windows fstat can lack path-stat inode/device/birth time. Recheck
        # path identity independently and compare size and mtime on handle.
        return (st.st_size, st.st_mtime_ns) == (original.st_size, original.st_mtime_ns)
    return _fingerprint(st) == _fingerprint(original)


def scan_storage(root: Path, *, cancel=None, progress=None, hash_duplicates=True):
    """Inventory logical bytes. A cancelled/partial scan is explicitly marked."""
    root = Path(root).absolute()
    if _linked(root.lstat()) or not root.is_dir():
        raise ValueError('Workspace root must be a real directory')
    cancel = cancel or threading.Event()
    progress = progress or (lambda _: None)
    errors = Counter(); samples = []; skipped_links = []; link_count = 0
    files = []; dirs = 0; groups = defaultdict(list)
    top = {}; nested = {}; extensions = {}; modified = {}; created = {}; category = {}; git_totals = {}
    repeated_names = {}; allocated = 0; allocation_known = 0; identities = set()
    shared_links = 0; hash_bytes = 0; hash_files = 0; restricted = 0
    def issue(kind, path):
        errors[kind] += 1
        if len(samples) < 30:
            samples.append({'kind': kind, 'path': _safe_path(path)})
    todo = [(root, '')]
    progress('Enumerating workspace metadata…')
    while todo and not cancel.is_set():
        parent, prefix = todo.pop()
        try:
            if any(_linked(p.lstat()) for p in (parent, *parent.parents) if p == root or root in p.parents):
                issue("directory_link_changed", prefix or "[root]"); continue
            with os.scandir(parent) as entries:
                for entry in entries:
                    if cancel.is_set():
                        break
                    rel = f'{prefix}/{entry.name}' if prefix else entry.name
                    try:
                        st = os.stat(entry.path, follow_symlinks=False) if os.name == "nt" else entry.stat(follow_symlinks=False)
                        if _linked(st):
                            link_count += 1
                            if len(skipped_links) < 30:
                                skipped_links.append(_safe_path(rel))
                            continue
                        if stat.S_ISDIR(st.st_mode):
                            dirs += 1; todo.append((Path(entry.path), rel)); continue
                        if not stat.S_ISREG(st.st_mode):
                            issue('special_file_skipped', rel); continue
                    except OSError:
                        issue('stat_failed', rel); continue
                    size = st.st_size; parts = rel.split('/')
                    files.append((rel, st))
                    _bucket(top, parts[0] if len(parts) > 1 else '[root files]', size)
                    for depth in range(1, len(parts)):
                        _bucket(nested, '/'.join(parts[:depth]), size)
                    _bucket(extensions, Path(rel).suffix.lower() or '[none]', size)
                    _bucket(modified, _day(st.st_mtime), size)
                    birth = getattr(st, 'st_birthtime', st.st_ctime if os.name == 'nt' else None)
                    if birth is not None:
                        _bucket(created, _day(birth), size)
                    if rel.startswith('.git/') or rel == '.git':
                        label = 'git_metadata'
                    elif rel.startswith('Archive/runtime_quarantine/'):
                        label = 'quarantine_review'
                    elif any(p in ('__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache') for p in parts) or Path(rel).suffix.lower() in ('.pyc', '.pyo'):
                        label = 'reproducible_cache_candidate'
                    elif parts[0] in ('Raw', 'Output'):
                        label = 'provider_or_derived_evidence_preserve_pending_review'
                    elif parts[0] in ('Reports', 'Logs', 'Runtime'):
                        label = 'operational_artifacts_review'
                    elif parts[0] == 'Archive':
                        label = 'historical_archive_review'
                    elif any(p in ('.venv', 'venv', 'node_modules') for p in parts):
                        label = 'local_dependencies_review'
                    else:
                        label = 'source_or_other_preserve_pending_review'
                    _bucket(category, label, size)
                    if not _sensitive(rel):
                        _bucket(repeated_names, parts[-1], size)
                    identity = (st.st_dev, st.st_ino) if st.st_ino else None
                    if identity and identity in identities:
                        shared_links += 1
                    else:
                        if identity: identities.add(identity)
                        if hasattr(st, 'st_blocks'):
                            allocated += st.st_blocks * 512; allocation_known += 1
                        if _sensitive(rel) or label == 'git_metadata':
                            restricted += 1
                        elif size and hash_duplicates:
                            groups[size].append((rel, st))
                    if len(files) % 1000 == 0:
                        progress(f'Inventoried {len(files):,} files…')
        except OSError:
            issue('directory_read_failed', prefix or '[root]')
    progress('Classifying tracked and ignored files…')
    tracked, ignored, git_status = (None, None, 'cancelled') if cancel.is_set() else _git_classification(root, [p for p, _ in files])
    for rel, st in files:
        kind = ('git_metadata' if rel == '.git' or rel.startswith('.git/') else
                'tracked' if tracked is not None and rel in tracked else
                'ignored' if ignored is not None and rel in ignored else
                'untracked' if ignored is not None else 'unknown')
        _bucket(git_totals, kind, st.st_size)
    duplicates = []; duplicate_bytes = 0; duplicate_groups = 0; duplicate_files = 0
    candidates = sum(len(items) for items in groups.values() if len(items) > 1)
    progress(f'Checking {candidates:,} equal-size candidates for exact duplicates…')
    for size, items in sorted(groups.items(), reverse=True):
        if cancel.is_set(): break
        if len(items) < 2: continue
        matching = defaultdict(list)
        for rel, original in items:
            if cancel.is_set(): break
            path = root / rel
            try:
                # Recheck every ancestor before reading; never descend into junctions.
                if any(_linked(p.lstat()) for p in path.parents if p != root and root in p.parents):
                    issue('link_changed', rel); continue
                current = path.lstat()
                if _linked(current) or _fingerprint(current) != _fingerprint(original):
                    issue('file_changed', rel); continue
                digest = hashlib.sha256()
                with path.open('rb') as handle:
                    if not _handle_matches(os.fstat(handle.fileno()), original):
                        issue('file_changed', rel); continue
                    while not cancel.is_set():
                        chunk = handle.read(CHUNK)
                        if not chunk: break
                        digest.update(chunk); hash_bytes += len(chunk)
                    if cancel.is_set(): break
                    if not _handle_matches(os.fstat(handle.fileno()), original) or _fingerprint(path.lstat()) != _fingerprint(original):
                        issue('file_changed', rel); continue
                hash_files += 1; matching[digest.digest()].append(rel)
                if hash_files % 100 == 0:
                    progress(f'Hashed {hash_files:,}/{candidates:,} candidates ({hash_bytes/1e9:.2f} GB read)…')
            except OSError:
                issue('hash_read_failed', rel)
        for paths in matching.values():
            if len(paths) > 1:
                excess = size * (len(paths)-1)
                duplicate_bytes += excess; duplicate_groups += 1; duplicate_files += len(paths)
                duplicates.append({'file_bytes': size, 'copies': len(paths), 'additional_logical_bytes': excess,
                                   'paths': sorted(paths)[:20], 'omitted_paths': max(0, len(paths)-20)})
    def public_rows(mapping, limit):
        return [{**r, 'name': _safe_path(r['name'])} for r in _rank(mapping, limit)]
    total = sum(st.st_size for _, st in files)
    largest = [{'path': _safe_path(rel), 'bytes': st.st_size, 'modified_utc': datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(),
                'created_utc': datetime.fromtimestamp(birth, timezone.utc).isoformat() if (birth := getattr(st, 'st_birthtime', st.st_ctime if os.name=='nt' else None)) is not None else None}
               for rel, st in sorted(files, key=lambda item: (-item[1].st_size, item[0]))[:50]]
    return {'schema': SCHEMA, 'build': _build(), 'generated_utc': datetime.now(timezone.utc).isoformat(),
            'status': 'cancelled_partial' if cancel.is_set() else 'completed_with_skips' if errors or link_count else 'complete',
            'read_only': True, 'cleanup_applied': False, 'root_name': root.name,
            'totals': {'logical_bytes': total, 'files': len(files), 'folders_excluding_root': dirs,
                       'allocated_bytes_where_supported': allocated if allocation_known else None,
                       'unique_files_with_allocation_metadata': allocation_known, 'additional_hardlink_paths': shared_links},
            'git_status': git_status, 'git_classification': _rank(git_totals), 'storage_categories': _rank(category),
            'top_level': public_rows(top, None), 'largest_directories_inclusive': public_rows(nested, 100),
            'extensions': public_rows(extensions, 40), 'largest_files': largest,
            'modified_dates_utc': [{'date': k, **v} for k,v in sorted(modified.items(), reverse=True)],
            'creation_dates_utc': [{'date': k, **v} for k,v in sorted(created.items(), reverse=True)],
            'creation_time_basis': 'birthtime_or_windows_ctime' if created else 'unavailable',
            'repeated_filenames': public_rows({k:v for k,v in repeated_names.items() if v['files'] > 1}, 30),
            'duplicates': {'enabled': hash_duplicates, 'candidate_files': candidates, 'hashed_files': hash_files,
                           'bytes_read': hash_bytes, 'groups_found': duplicate_groups, 'files_in_groups': duplicate_files,
                           'additional_logical_bytes_not_approved_reclaim': duplicate_bytes,
                           'largest_groups': sorted(duplicates, key=lambda d:-d['additional_logical_bytes'])[:40],
                           'excluded_unique_git_or_sensitive_files': restricted},
            'skipped_links_or_reparse_points': link_count, 'skipped_link_examples': skipped_links,
            'errors': dict(errors), 'error_examples': samples,
            'limitations': ['Logical bytes are not Windows size on disk; allocation unavailable on some platforms.',
                            'Directory totals are inclusive; do not sum nested rows.',
                            'Creation/modified times are not proof of the generating process or time of growth.',
                            'Duplicate content is not authorization to delete; paths can serve distinct roles.',
                            'Live writes may change totals; hashing skips detected changes. No file contents or digests exported.',
                            'Sensitive filenames are redacted heuristically; review report before sharing.']}


def _build():
    try:
        from Core.version import ATHENA_BUILD
        return ATHENA_BUILD
    except ImportError:
        return 'unknown'
