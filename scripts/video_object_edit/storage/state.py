"""Private task persistence, immutable asset registration and local-run guards.

All internal I/O uses directory descriptors and O_NOFOLLOW (including parents).
Locks are nonblocking, reentrant within the same thread, and never held for HTTP.
A create-only publication is an irreversible intent even if directory fsync fails.
"""
from __future__ import annotations

from contextlib import contextmanager
import copy
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import threading
import uuid

from video_object_edit.contracts import VideoEditError, non_secret, relative_path

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE = os.O_RDONLY | os.O_NOFOLLOW
_local = threading.local()


def _task_path(task):
    path = os.fspath(task)
    if not isinstance(path, str) or not path.startswith('/') or '\x00' in path or any(p in ('', '.', '..') for p in path.split('/')[1:]):
        raise VideoEditError('UNSAFE_PATH', 'Task boundary must be a normalized absolute directory')
    return path


def _io_error(error, *, code='IO_ERROR'):
    if isinstance(error, FileNotFoundError):
        return VideoEditError('NOT_FOUND', 'Task record or asset is missing', exit_code=2)
    if isinstance(error, FileExistsError):
        return VideoEditError('ALREADY_EXISTS', 'Immutable record or submission intent already exists', exit_code=3)
    if getattr(error, 'errno', None) in (errno.ELOOP, errno.ENOTDIR):
        return VideoEditError('UNSAFE_PATH', 'Symlinks and non-directory path components are forbidden')
    return VideoEditError(code, 'Task persistence failed', exit_code=4)


def _absolute_fd(path, *, directory=False, create_directory=False):
    """Walk from / without following any component. Caller owns returned fd."""
    path = _task_path(path)
    parts = path.split('/')[1:]
    current = os.open('/', _DIRECTORY)
    try:
        for index, part in enumerate(parts):
            last = index == len(parts) - 1
            flags = _DIRECTORY if not last or directory else _FILE
            try:
                next_fd = os.open(part, flags, dir_fd=current)
            except FileNotFoundError:
                if not (last and directory and create_directory):
                    raise
                try:
                    os.mkdir(part, 0o700, dir_fd=current)
                    os.fsync(current)
                except FileExistsError:
                    pass
                next_fd = os.open(part, flags, dir_fd=current)
            os.close(current)
            current = next_fd
        if not directory and not stat.S_ISREG(os.fstat(current).st_mode):
            raise VideoEditError('UNSAFE_PATH', 'Asset must be a regular file')
        return current
    except BaseException:
        os.close(current)
        raise


def _held():
    if not hasattr(_local, 'locks'):
        _local.locks = {}
    return _local.locks


def _inode(info):
    return info.st_dev, info.st_ino


@contextmanager
def locked(task):
    with _locked(task):
        yield


@contextmanager
def _locked(task, *, identity=None):
    path = _task_path(task)
    locks = _held()
    held = locks.get(path)
    if held and held['pid'] == os.getpid():
        yield
        return
    root = lock = None
    try:
        root = _absolute_fd(path, directory=True, create_directory=identity is None)
        if identity is None:
            os.fchmod(root, 0o700)
            try:
                lock = os.open('.lock', os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=root)
            except FileExistsError:
                lock = os.open('.lock', os.O_RDWR | os.O_NOFOLLOW, dir_fd=root)
        else:
            # Reacquiring a session lock must not create or chmod a replacement.
            if _inode(os.fstat(root)) != identity[0]:
                raise VideoEditError('CHECKPOINT_MISMATCH', 'Verified task directory was replaced')
            lock = os.open('.lock', os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
        info = os.fstat(lock)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise VideoEditError('UNSAFE_PATH', 'Lock must be a private regular file')
        if identity is None:
            os.fchmod(lock, 0o600)
        elif _inode(info) != identity[1]:
            raise VideoEditError('CHECKPOINT_MISMATCH', 'Verified task lock was replaced')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise VideoEditError('TASK_BUSY', 'Another process is updating this task', exit_code=6) from None
        locks[path] = {'pid': os.getpid(), 'root': root, 'lock': lock}
        yield
    except OSError as error:
        raise _io_error(error) from None
    finally:
        current = locks.get(path)
        if current and current['root'] == root and current['pid'] == os.getpid():
            locks.pop(path, None)
        if lock is not None:
            os.close(lock)
        if root is not None:
            os.close(root)


@contextmanager
def _parent(task, relative, *, create=False):
    try:
        relative_path(relative)
    except (ValueError, TypeError):
        raise VideoEditError('UNSAFE_PATH', 'Expected a safe relative task path') from None
    path = _task_path(task)
    held = _held().get(path)
    current = os.dup(held['root']) if held and held['pid'] == os.getpid() else _absolute_fd(path, directory=True)
    try:
        parts = relative.split('/')
        for part in parts[:-1]:
            try:
                next_fd = os.open(part, _DIRECTORY, dir_fd=current)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, 0o700, dir_fd=current)
                os.fsync(current)
                next_fd = os.open(part, _DIRECTORY, dir_fd=current)
            if create:
                os.fchmod(next_fd, 0o700)
            os.close(current)
            current = next_fd
        try:
            info = os.stat(parts[-1], dir_fd=current, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1):
                raise VideoEditError('UNSAFE_PATH', 'Symlink and hardlinked records are forbidden')
        except FileNotFoundError:
            pass
        yield current, parts[-1]
    except OSError as error:
        raise _io_error(error) from None
    finally:
        os.close(current)


def resolve(task, relative, *, must_exist=True):
    """Compatibility boundary path; internal state reads retain dirfd safety."""
    with _parent(task, relative) as (directory, leaf):
        if must_exist:
            try:
                fd = os.open(leaf, _FILE, dir_fd=directory)
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        raise VideoEditError('UNSAFE_PATH', 'Resolved asset must be a regular file')
                finally:
                    os.close(fd)
            except OSError as error:
                raise _io_error(error) from None
    return Path(_task_path(task)) / relative


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def _bad_constant(value):
    raise ValueError('nonfinite JSON number')


def read_json(task, relative):
    with locked(task):
        return _read_json(task, relative)


def _read_json(task, relative, *, with_hash=False):
    try:
        with _parent(task, relative) as (directory, leaf):
            fd = os.open(leaf, _FILE, dir_fd=directory)
            with os.fdopen(fd, 'rb') as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise VideoEditError('UNSAFE_PATH', 'Record must be a regular file')
                payload = stream.read()
        data = json.loads(payload.decode('utf-8'), object_pairs_hook=_pairs, parse_constant=_bad_constant)
        if not isinstance(data, dict):
            raise ValueError('record must be JSON object')
        non_secret(data)
        if with_hash:
            return data, hashlib.sha256(payload).hexdigest()
        return data
    except VideoEditError:
        raise
    except (ValueError, UnicodeError, TypeError):
        raise VideoEditError('INVALID_JSON', 'Record is not valid, finite, non-secret JSON') from None
    except OSError as error:
        raise _io_error(error) from None


def _json_bytes(data):
    non_secret(data)
    try:
        return (json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')
    except (ValueError, TypeError, UnicodeError):
        raise VideoEditError('INVALID_DATA', 'Data must be finite, JSON serializable, and non-secret') from None


def atomic_json(task, relative, data, *, create_only=False):
    if not isinstance(data, dict):
        raise VideoEditError('INVALID_DATA', 'Task records must be JSON objects')
    payload = _json_bytes(data)
    with locked(task):
        _atomic_payload(task, relative, payload, create_only=create_only)


def _atomic_payload(task, relative, payload, *, create_only=False):
    with _parent(task, relative, create=True) as (directory, leaf):
        temp = '.' + leaf + '.' + uuid.uuid4().hex + '.tmp'
        created = False
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            created = True
            with os.fdopen(fd, 'wb') as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            if create_only:
                # link publishes a complete fsynced file with O_EXCL semantics.
                os.link(temp, leaf, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
                os.unlink(temp, dir_fd=directory)
                created = False
            else:
                os.replace(temp, leaf, src_dir_fd=directory, dst_dir_fd=directory)
                created = False
            os.fsync(directory)
        except OSError as error:
            raise _io_error(error) from None
        finally:
            if created:
                os.unlink(temp, dir_fd=directory)


def fingerprint(bindings):
    return hashlib.sha256(_json_bytes(bindings).rstrip(b'\n')).hexdigest()


def hash_file(path):
    """Hash a regular absolute file without following any symlink component."""
    try:
        fd = _absolute_fd(os.fspath(path))
        with os.fdopen(fd, 'rb') as stream:
            digest = hashlib.sha256()
            while block := stream.read(1024 * 1024):
                digest.update(block)
            return digest.hexdigest()
    except OSError as error:
        raise _io_error(error) from None


def _task_hash(task, relative):
    with _parent(task, relative) as (directory, leaf):
        try:
            fd = os.open(leaf, _FILE, dir_fd=directory)
            with os.fdopen(fd, 'rb') as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise VideoEditError('UNSAFE_PATH', 'Registered asset must be a regular file')
                digest = hashlib.sha256()
                while block := stream.read(1024 * 1024):
                    digest.update(block)
                return digest.hexdigest()
        except OSError as error:
            raise _io_error(error) from None


def _optional(task, relative):
    try:
        return read_json(task, relative)
    except VideoEditError as error:
        if error.code == 'NOT_FOUND':
            return None
        raise


def register_asset(task, path, *, kind, metadata):
    if kind not in ('video', 'image') or not isinstance(metadata, dict):
        raise VideoEditError('INVALID_ASSET', 'Asset kind or metadata is invalid')
    non_secret(metadata)
    absolute = _task_path(os.fspath(path))
    metadata = copy.deepcopy(metadata)
    identifier = metadata.pop('asset_id', metadata.pop('id', None))
    if identifier is None:
        stem = Path(absolute).stem
        identifier = stem if stem in ('source', 'raw', 'reference') else ('reference' if stem == 'product' else str(uuid.uuid4()))
    if not isinstance(identifier, str) or '/' in identifier or '\\' in identifier or identifier in ('', '.', '..') or ':' in identifier:
        raise VideoEditError('INVALID_ASSET', 'Asset ID must be an internal identifier')
    try:
        incoming = _absolute_fd(absolute)
    except OSError as error:
        raise _io_error(error) from None
    with os.fdopen(incoming, 'rb') as stream:
        digest = hashlib.sha256()
        while block := stream.read(1024 * 1024):
            digest.update(block)
        sha256 = digest.hexdigest()
        stream.seek(0)
        with locked(task):
            manifest = _optional(task, 'manifest.json') or {
                'schema_version': 'video-edit-manifest/1.0', 'task_id': str(uuid.uuid4()),
                'generation_origin': 'generated', 'assets': {}, 'frames': {}}
            old = manifest['assets'].get(identifier)
            if old:
                if old['sha256'] != sha256 or old['kind'] != kind or old.get('metadata', {}) != metadata or _task_hash(task, old['path']) != sha256:
                    raise VideoEditError('IMMUTABLE_ASSET', 'Registered assets cannot be replaced')
                return copy.deepcopy(old)
            relative = 'assets/' + identifier + '/' + Path(absolute).name
            with _parent(task, relative, create=True) as (directory, leaf):
                try:
                    existing = os.stat(leaf, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    existing = None
                if existing is not None:
                    if not stat.S_ISREG(existing.st_mode) or _task_hash(task, relative) != sha256:
                        raise VideoEditError('IMMUTABLE_ASSET', 'An existing asset path contains different bytes')
                    # A previous failure may have published bytes but not manifest.
                    # Recover only exactly matching content; never replace it.
                    asset = {'id': identifier, 'path': relative, 'sha256': sha256, 'kind': kind, 'metadata': metadata}
                    manifest['assets'][identifier] = asset
                    atomic_json(task, 'manifest.json', manifest)
                    return copy.deepcopy(asset)
                temp = '.' + leaf + '.' + uuid.uuid4().hex + '.tmp'
                created = False
                published = False
                try:
                    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
                    created = True
                    copied_hash = hashlib.sha256()
                    with os.fdopen(fd, 'wb') as output:
                        while block := stream.read(1024 * 1024):
                            output.write(block)
                            copied_hash.update(block)
                        output.flush()
                        os.fsync(output.fileno())
                    if copied_hash.hexdigest() != sha256:
                        raise VideoEditError('ASSET_CHANGED', 'Input changed during registration')
                    os.link(temp, leaf, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
                    published = True
                    os.unlink(temp, dir_fd=directory)
                    created = False
                    os.fsync(directory)
                    asset = {'id': identifier, 'path': relative, 'sha256': sha256, 'kind': kind, 'metadata': metadata}
                    manifest['assets'][identifier] = asset
                    atomic_json(task, 'manifest.json', manifest)
                    return copy.deepcopy(asset)
                except OSError as error:
                    raise _io_error(error) from None
                finally:
                    if created:
                        os.unlink(temp, dir_fd=directory)
                    # Never remove a published file on unknown manifest durability.
                    # A failure leaves an orphan, not a mutable registered alias.
