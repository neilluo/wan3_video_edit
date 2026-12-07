"""Hash-bound native V2 visual evidence with a compact preview.

Only the supplied engine callback registers missing frames. This module never
writes a manifest, confirms action alignment, or supplies native repair donors.
Still references retain asset identity; they do not invent video FrameIDs.
"""
from bisect import bisect_left
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from fractions import Fraction
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import threading
import uuid

import cv2
import numpy as np

from video_object_edit.media import media
from video_object_edit.storage import state
from video_object_edit.contracts import VideoEditError


_READ_LOCK = threading.RLock()
_ROLES = {'edit_understanding'}
_RESERVED = {'engine', 'assets', 'frames', 'runs', 'manifest.json', '.lock',
             'state.json', 'plan.json', 'config.snapshot.json', 'ledger.json',
             'inspect.json', 'repair.json'}
_PNG = b'\x89PNG\r\n\x1a\n'
_VERSION = 'v2-evidence/3'
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def _sha(payload):
    return hashlib.sha256(payload).hexdigest()


def _json(data):
    return (json.dumps(data, sort_keys=True, separators=(',', ':'),
                       ensure_ascii=True, allow_nan=False) + '\n').encode('utf-8')


def _png_size(payload):
    """Read actual encoded IHDR dimensions, including titles and padding."""
    if (len(payload) < 33 or payload[:8] != _PNG
            or payload[8:16] != b'\x00\x00\x00\rIHDR'):
        raise ValueError('encoded evidence PNG requires an IHDR')
    size = [int.from_bytes(payload[16:20], 'big'), int.from_bytes(payload[20:24], 'big')]
    if any(n <= 0 for n in size):
        raise ValueError('encoded evidence PNG dimensions must be positive')
    return size


def _absolute(path):
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts or '\x00' in str(path):
        raise ValueError('normalized absolute paths required')
    return path


@contextmanager
def _directory(path, *, create_below=None, missing_ok=False, output=False):
    """Never follow symlinks; output ancestors must not be other-writable."""
    path = _absolute(path)
    fd = os.open('/', _DIR_FLAGS)
    current = Path('/')
    try:
        for part in path.parts[1:]:
            if output and os.fstat(fd).st_mode & stat.S_IWOTH:
                raise VideoEditError('UNSAFE_PATH', 'other-writable evidence output path component')
            current /= part
            try:
                child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if create_below is not None and current.is_relative_to(create_below):
                    try:
                        os.mkdir(part, mode=0o700, dir_fd=fd)
                    except FileExistsError:
                        pass  # A concurrent evidence call may have created it.
                    child = os.open(part, _DIR_FLAGS, dir_fd=fd)
                elif missing_ok:
                    yield None
                    return
                else:
                    raise ValueError('directory is missing') from None
            except OSError:
                raise VideoEditError('UNSAFE_PATH', 'symlink or non-directory path component') from None
            os.close(fd)
            fd = child
        if output and os.fstat(fd).st_mode & stat.S_IWOTH:
            raise VideoEditError('UNSAFE_PATH', 'other-writable evidence output path component')
        yield fd
    finally:
        os.close(fd)


def _bytes_at(directory, name, *, private=False):
    try:
        fd = os.open(name, _FILE_FLAGS, dir_fd=directory)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise VideoEditError('UNSAFE_PATH', 'regular, non-linked file required')
            if private and stat.S_IMODE(info.st_mode) != 0o600:
                raise VideoEditError('UNSAFE_PATH', 'evidence file must remain private (0600)')
            return stream.read()
    except OSError:
        raise VideoEditError('UNSAFE_PATH', 'missing or unsafe file') from None


def _read_bytes(path):
    with _directory(path.parent) as fd:
        return _bytes_at(fd, path.name)


def _wait_for_cli(task):
    """Wait on the existing CLI lock, without sleeps, new locks or state writes."""
    with _directory(task) as directory:
        fd = os.open('.lock', _FILE_FLAGS, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError('unsafe CLI lock')
            fcntl.flock(fd, fcntl.LOCK_SH)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _retry_busy(task, operation, on_busy=None):
    # Existing state.locked uses LOCK_NB. Retry ONLY that explicit contention,
    # after waiting for its lock, not arbitrary failures or a sleep/poll loop.
    for attempt in range(8):
        try:
            result = operation()
            if (isinstance(result, dict) and result.get('ok') is False
                    and isinstance(result.get('error'), dict)
                    and result['error'].get('code') == 'TASK_BUSY'):
                raise VideoEditError('TASK_BUSY', 'CLI lock contention', exit_code=6)
            return result
        except VideoEditError as error:
            if error.code != 'TASK_BUSY' or attempt == 7:
                raise
            if on_busy is not None:
                on_busy()
            _wait_for_cli(task)


def _manifest(task):
    # Serialize just our short reads, not asset decoding or CLI execution.
    with _READ_LOCK:
        return _retry_busy(task, lambda: state.read_json(task, 'manifest.json'))


def _output_boundary(task, output_dir):
    task, output_dir = _absolute(task), _absolute(output_dir)
    with _directory(task) as directory:
        # A genuinely registered task already has the CLI lock. Do not let a
        # read_json call create an engine-reserved file for an incomplete task.
        _bytes_at(directory, '.lock', private=True)
    v2 = task / 'v2'
    if not output_dir.is_relative_to(v2):
        raise ValueError('evidence output must stay under task/v2')
    if any(part in _RESERVED or part.startswith('.')
           for part in output_dir.relative_to(v2).parts):
        raise ValueError('engine-reserved output path')
    with _directory(output_dir, missing_ok=True, output=True):
        pass
    return task, output_dir


def _hash_string(value):
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{64}', value):
        raise VideoEditError('ARTIFACT_MISMATCH', 'registered SHA256 is invalid')
    return value


def _time_base(value):
    if (not isinstance(value, list) or len(value) != 2
            or any(type(n) is not int or n <= 0 for n in value)):
        raise VideoEditError('ARTIFACT_MISMATCH', 'invalid registered time_base')
    return value


def _role(asset_id, asset):
    metadata = asset.get('metadata', {})
    if not isinstance(metadata, dict):
        raise VideoEditError('ARTIFACT_MISMATCH', 'registered asset metadata must be an object')
    for value in (asset.get('role'), metadata.get('role')):
        if value is not None and not isinstance(value, str):
            raise VideoEditError('ARTIFACT_MISMATCH', 'registered asset role must be a string')
    explicit = asset.get('role') or metadata.get('role')
    if explicit in {'source', 'reference'}:
        return explicit
    if asset_id in {'source', 'reference'}:
        return asset_id
    return None


def _role_assets(manifest, role):
    if role not in _ROLES:
        raise ValueError('invalid evidence role')
    assets = manifest.get('assets')
    if not isinstance(assets, dict) or not isinstance(manifest.get('frames', {}), dict):
        raise VideoEditError('ARTIFACT_MISMATCH', 'invalid manifest catalog')
    found = {name: [] for name in ('source', 'reference')}
    for identifier, asset in assets.items():
        if not isinstance(identifier, str) or not isinstance(asset, dict):
            raise VideoEditError('ARTIFACT_MISMATCH', 'invalid registered asset')
        asset_role = _role(identifier, asset)
        if asset_role is not None:
            found[asset_role].append(identifier)
    if len(found['source']) != 1:
        raise ValueError('exactly one registered source asset required')
    return found['source'], sorted(found['reference'])


def _asset_info(task, manifest, identifier):
    if (not isinstance(identifier, str) or not identifier
            or any(c in identifier for c in '/\\:') or identifier in {'.', '..'}):
        raise ValueError('actual internal asset_id required')
    if identifier not in manifest['assets']:
        raise ValueError('requested asset_id is not registered')
    asset = manifest['assets'][identifier]
    if not isinstance(asset, dict) or asset.get('id') != identifier:
        raise VideoEditError('ARTIFACT_MISMATCH', 'unknown or inconsistent registered asset_id')
    expected_hash = _hash_string(asset.get('sha256'))
    path = state.resolve(task, asset.get('path'))
    if state.hash_file(path) != expected_hash:
        raise VideoEditError('ARTIFACT_MISMATCH', 'registered input SHA256 mismatch')
    metadata = asset.get('metadata')
    if not isinstance(metadata, dict) or asset.get('kind') not in {'video', 'image'}:
        raise VideoEditError('ARTIFACT_MISMATCH', 'registered visual metadata required')
    size = [metadata.get('width'), metadata.get('height')]
    if any(type(n) is not int or not 0 < n <= 8000 for n in size):
        raise VideoEditError('ARTIFACT_MISMATCH', 'invalid registered native dimensions')
    pts, tb, origin = [], None, None
    if asset['kind'] == 'video':
        tb = _time_base(metadata.get('time_base'))
        index = metadata.get('pts_index')
        if not isinstance(index, list) or not index:
            raise VideoEditError('ARTIFACT_MISMATCH', 'actual registered PTS catalog required; no probing fallback')
        for frame in index:
            if (not isinstance(frame, dict) or type(frame.get('pts')) is not int
                    or frame.get('time_base', tb) != tb):
                raise VideoEditError('ARTIFACT_MISMATCH', 'invalid registered PTS entry')
            pts.append(frame['pts'])
        if pts != sorted(set(pts)) or metadata.get('pts', pts) != pts:
            raise VideoEditError('ARTIFACT_MISMATCH', 'inconsistent or nonmonotonic registered PTS catalog')
        origin = metadata.get('origin_pts')
        if type(origin) is not int or origin != pts[0]:
            raise VideoEditError('ARTIFACT_MISMATCH', 'inconsistent registered PTS origin')
        for name in ('duration', 'fps'):
            value = metadata.get(name)
            if type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
                raise VideoEditError('ARTIFACT_MISMATCH', 'invalid registered ' + name)
    return {'asset': asset, 'path': path, 'pts': pts, 'time_base': tb,
            'origin_pts': origin, 'original_size': size}


def _region(value, size):
    if value is None:
        return None
    if (not isinstance(value, list) or len(value) != 4
            or any(type(n) not in (float, int) or not math.isfinite(n) for n in value)):
        raise ValueError('region must contain four finite normalized numbers')
    x0, y0, x1, y1 = value
    if not 0 <= x0 < x1 <= 1 or not 0 <= y0 < y1 <= 1:
        raise ValueError('region is outside normalized native bounds')
    native = [math.floor(x0 * size[0]), math.floor(y0 * size[1]),
              math.ceil(x1 * size[0]), math.ceil(y1 * size[1])]
    if native[0] >= native[2] or native[1] >= native[3]:
        raise ValueError('empty native crop')
    return [float(n) for n in value]


def _nearest(pts, target):
    i = bisect_left(pts, target)
    return min(pts[max(0, i - 1):i + 1], key=lambda p: (abs(p - target), p))


def _selection(main, references, infos, requests, max_frames, *, registered_frames=None):
    reference_specs = []
    for identifier in references:
        pts = infos[identifier]['pts']
        for p in (list(dict.fromkeys((pts[0], pts[-1]))) if pts else [None]):
            reference_specs.append({'asset_id': identifier, 'pts': p, 'region': None})
    specs = []
    if requests is not None:
        for request in requests:
            identifier = request['asset_id']
            info = infos[identifier]
            pts = request['pts']
            if info['asset']['kind'] == 'image' and identifier in references and pts == 0:
                region = _region(request.get('region'), info['original_size'])
                # The full still is already attached. Zero is only an input
                # sentinel; neither a full image nor its crop gets video time.
                if region is None or region == [0.0, 0.0, 1.0, 1.0]:
                    continue
                pts = None
            else:
                if pts not in info['pts']:
                    raise ValueError('requested PTS is not a real registered video frame')
                region = _region(request.get('region'), info['original_size'])
            specs.append({'asset_id': identifier, 'pts': pts, 'region': region})
        # Explicit requests are never silently truncated or coalesced, except
        # redundant full still references above. Anchors use only spare budget.
        if len(specs) + len(reference_specs) > max_frames:
            raise VideoEditError('NEEDS_EVIDENCE', 'requests plus references exceed max_frames')
        anchors = []
        for identifier in main:
            info = infos[identifier]
            for p in dict.fromkeys((info['pts'][0], info['pts'][-1])):
                anchor = {'asset_id': identifier, 'pts': p, 'region': None}
                if (f"{info['asset']['sha256']}:{p}" in (registered_frames or {})
                        and anchor not in specs):
                    anchors.append(anchor)
        if len(specs) + len(reference_specs) + len(anchors) <= max_frames:
            specs.extend(anchors)
    else:
        minimum = sum(min(2, len(infos[a]['pts'])) for a in main)
        budget = max_frames - len(reference_specs)
        if budget < minimum:
            raise ValueError('max_frames cannot fit endpoint samples and references')
        count = max(2, budget // len(main)) if minimum > len(main) else max(1, budget // len(main))
        end = max(Fraction(infos[a]['pts'][-1] - infos[a]['origin_pts'])
                  * Fraction(*infos[a]['time_base']) for a in main)
        times = [end * i / (count - 1) for i in range(count)] if count > 1 else [Fraction(0)]
        for identifier in main:
            info = infos[identifier]
            sampled = sorted({_nearest(info['pts'], t / Fraction(*info['time_base'])
                                       + info['origin_pts']) for t in times})
            specs.extend({'asset_id': identifier, 'pts': p, 'region': None} for p in sampled)
    specs.extend(reference_specs)
    if len(specs) > max_frames or not specs:
        raise ValueError('evidence frame budget exceeded')
    order = {a: i for i, a in enumerate(main + references)}
    return sorted(specs, key=lambda s: (order.get(s['asset_id'], len(order)), s['asset_id'],
                                       s['pts'] if s['pts'] is not None else -1,
                                       tuple(s['region'] or [])))


def _frame_record(task, manifest, identifier, pts, info, *, required=False):
    expected_id = f"{info['asset']['sha256']}:{pts}"
    catalog = manifest.get('frames', {})
    if not isinstance(catalog, dict):
        raise VideoEditError('ARTIFACT_MISMATCH', 'registered frame catalog must be an object')
    record = catalog.get(expected_id)
    if record is None:
        if any(isinstance(f, dict) and f.get('asset_hash') == info['asset']['sha256']
               and f.get('pts') == pts for f in catalog.values()):
            raise VideoEditError('ARTIFACT_MISMATCH', 'registered FrameID key was changed')
        if required:
            raise ValueError('engine did not register requested FrameID')
        return None
    if not isinstance(record, dict):
        raise VideoEditError('ARTIFACT_MISMATCH', 'invalid registered frame record')
    asset_id, frame_path = record.get('asset_id'), record.get('path')
    if not isinstance(asset_id, str) or not asset_id or not isinstance(frame_path, str) or not frame_path:
        raise VideoEditError('ARTIFACT_MISMATCH', 'registered frame identity and path must be strings')
    alias = manifest['assets'].get(asset_id, {})
    if not isinstance(alias, dict):
        raise VideoEditError('ARTIFACT_MISMATCH', 'registered frame asset binding must be an object')
    if (record.get('id') != expected_id or record.get('asset_hash') != info['asset']['sha256']
            or alias.get('sha256') != info['asset']['sha256'] or type(record.get('pts')) is not int
            or record['pts'] != pts or record.get('time_base') != info['time_base']):
        raise VideoEditError('ARTIFACT_MISMATCH', 'FrameID, asset, PTS or time_base binding mismatch')
    png_hash = _hash_string(record.get('sha256'))
    try:
        path = state.resolve(task, record.get('path'))
        payload = _read_bytes(path)
    except VideoEditError as error:
        if error.code == 'NOT_FOUND':
            raise VideoEditError('ARTIFACT_MISMATCH', 'registered evidence PNG is missing') from None
        raise
    if _sha(payload) != png_hash or not payload.startswith(_PNG):
        raise VideoEditError('ARTIFACT_MISMATCH', 'registered evidence PNG SHA256 or format mismatch')
    image = cv2.imdecode(np.frombuffer(payload, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise VideoEditError('ARTIFACT_MISMATCH', 'registered PNG cannot be decoded')
    width, height = record.get('width'), record.get('height')
    scale = record.get('display_scale')
    if (type(width) is not int or type(height) is not int or image.shape[:2] != (height, width)
            or type(scale) not in (int, float) or not math.isfinite(scale) or not 0 < scale <= 1
            or [round(n * scale) for n in info['original_size']] != [width, height]):
        raise VideoEditError('ARTIFACT_MISMATCH', 'registered PNG dimensions or display scale mismatch')
    return record, cv2.cvtColor(image, cv2.COLOR_BGR2RGB)


def _register_missing(task, role, manifest, infos, specs, engine_run, workers, emit):
    missing = {}
    for spec in specs:
        identifier, pts = spec['asset_id'], spec['pts']
        if pts is not None and _frame_record(task, manifest, identifier, pts, infos[identifier]) is None:
            missing.setdefault(identifier, set()).add(pts)

    def register(identifier):
        pending = sorted(missing[identifier])
        while pending:
            batch, tail = pending[:32], pending[32:]
            emit('inspect_start', asset_id=identifier, pts=batch)
            args = ['inspect', '--task', str(task), '--frames-only', '--asset', identifier,
                    '--pts', *[str(p) for p in batch]]
            try:
                response = _retry_busy(task, lambda: engine_run(args),
                                       lambda: emit('inspect_busy', asset_id=identifier, pts=batch))
                if not isinstance(response, dict) or response.get('ok') is False:
                    raise ValueError('inspect callback failed')
                data = response.get('data', response.get('result', response))
                if not isinstance(data, dict):
                    raise ValueError('invalid inspect response')
                remaining = data.get('remaining_pts')
                if (not isinstance(remaining, list) or any(type(p) is not int for p in remaining)
                        or len(remaining) != len(set(remaining)) or not set(remaining) <= set(batch)
                        or len(remaining) == len(batch)):
                    raise ValueError('invalid or nonprogressing remaining_pts')
                current = _manifest(task)
                if current.get('assets', {}).get(identifier) != infos[identifier]['asset']:
                    raise VideoEditError('ARTIFACT_MISMATCH', 'registered input changed during inspect')
                done = [p for p in batch if p not in remaining]
                for p in done:
                    _frame_record(task, current, identifier, p, infos[identifier], required=True)
                emit('inspect_complete', asset_id=identifier, pts=done, remaining_pts=remaining)
                pending = sorted(remaining) + tail
            except Exception as error:
                emit('inspect_failed', asset_id=identifier, pts=batch, error_type=type(error).__name__)
                raise

    if missing:
        # Each worker owns one asset's queue and CLI I/O. CLI locks merge the
        # registrations; this module never performs a concurrent manifest write.
        with ThreadPoolExecutor(max_workers=min(workers, len(missing))) as pool:
            list(pool.map(register, sorted(missing)))


def _native_crops(task, specs, infos):
    requested = {}
    for spec in specs:
        if spec['region'] is not None and spec['pts'] is not None:
            requested.setdefault(spec['asset_id'], set()).add(spec['pts'])
    decoded = {}
    for identifier, pts in requested.items():
        info = infos[identifier]
        iterator = media.iter_frames(task, identifier)
        try:
            for frame in iterator:
                if frame['pts'] not in pts:
                    continue
                if (frame.get('id') != f"{info['asset']['sha256']}:{frame['pts']}"
                        or frame.get('asset_id') != identifier or frame.get('time_base') != info['time_base']
                        or list(frame['image'].shape[:2][::-1]) != info['original_size']
                        or frame['image'].dtype != np.uint8 or frame['image'].ndim != 3
                        or frame['image'].shape[2] != 3):
                    raise VideoEditError('ARTIFACT_MISMATCH', 'native decoded frame does not match registered input')
                decoded[identifier, frame['pts']] = frame
                if all((identifier, p) in decoded for p in pts):
                    break
        finally:
            iterator.close()
        if any((identifier, p) not in decoded for p in pts):
            raise VideoEditError('ARTIFACT_MISMATCH', 'registered native PTS not decoded')
    return decoded


def _panels(task, manifest, infos, specs):
    # The full rect requests native decoding, not a target box.
    decode_specs = [{**spec, 'region': spec['region'] if spec['region'] is not None
                     else [0.0, 0.0, 1.0, 1.0]} for spec in specs if spec['pts'] is not None]
    decoded = _native_crops(task, decode_specs, infos)
    panels, frames = [], []
    for spec in specs:
        identifier, pts, region = spec['asset_id'], spec['pts'], spec['region']
        info = infos[identifier]
        native_w, native_h = info['original_size']
        frame = None
        if pts is None:
            payload = _read_bytes(info['path'])
            if _sha(payload) != info['asset']['sha256']:
                raise VideoEditError('ARTIFACT_MISMATCH', 'reference image changed')
            image = cv2.imdecode(np.frombuffer(payload, dtype=np.uint8), cv2.IMREAD_COLOR)
            if image is None or list(image.shape[:2][::-1]) != info['original_size']:
                raise VideoEditError('ARTIFACT_MISMATCH', 'reference native image dimensions mismatch')
            image = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
            record = {'id': None, 'sha256': info['asset']['sha256'],
                      'width': native_w, 'height': native_h}
            png_hash = record['sha256'] if payload.startswith(_PNG) else None
            pixel_source = 'registered_image'
        else:
            record, _ = _frame_record(task, manifest, identifier, pts, info, required=True)
            png_hash = record['sha256']
            frame = decoded[identifier, pts]
            image = frame['image']
            pixel_source = 'native_decode'
        native_rect = [0, 0, native_w, native_h]
        item = {'frame_id': record['id'], 'asset_id': identifier, 'asset_sha256': info['asset']['sha256'],
                'pts': pts, 'time_base': info['time_base'], 'png_sha256': png_hash,
                'registered_sha256': record['sha256'], 'original_size': info['original_size'],
                'preview_size': [record['width'], record['height']], 'region': region}
        if region is not None:
            x0, y0, x1, y1 = region
            native_rect = [math.floor(x0 * native_w), math.floor(y0 * native_h),
                           math.ceil(x1 * native_w), math.ceil(y1 * native_h)]
            if pts is not None:
                item['rgb_conversion'] = frame['rgb_conversion']
            else:
                item['rgb_conversion'] = 'opencv_bgr_to_rgb'
            nx0, ny0, nx1, ny1 = native_rect
            image = image[ny0:ny1, nx0:nx1].copy()
            item['native_pixels_sha256'] = _sha(image.tobytes())
        elif pts is not None:
            item['rgb_conversion'] = frame['rgb_conversion']
        item['pixel_source'] = pixel_source
        item['elapsed_seconds'] = (float(Fraction(pts - info['origin_pts']) * Fraction(*info['time_base']))
                                   if pts is not None else None)
        item['mapping'] = {'native_rect': native_rect, 'mosaic_rect': None,
                           'scale': [1.0, 1.0],
                           'panel_resize_scale': 1.0,
                           'coordinates': 'half-open pixel bounds; native to mosaic'}
        panels.append(image)
        frames.append(item)
    return panels, frames


def _native_png(panel: np.ndarray) -> bytes:
    ok, encoded = cv2.imencode('.png', cv2.cvtColor(panel, cv2.COLOR_RGB2BGR),
                              [cv2.IMWRITE_PNG_COMPRESSION, 3])
    if not ok:
        raise ValueError('native evidence PNG encode failed')
    return encoded.tobytes()


def _context(manifest, infos):
    assets = {}
    for identifier, info in sorted(infos.items()):
        asset = info['asset']
        meta = asset['metadata']
        assets[identifier] = {'sha256': asset['sha256'], 'kind': asset['kind'], 'path': asset['path'],
                              'role': _role(identifier, asset),
                              'duration': meta.get('duration'), 'fps': meta.get('fps'),
                              'time_base': info['time_base'], 'origin_pts': info['origin_pts'],
                              'original_size': info['original_size'], 'pts': info['pts']}
    return {'task_id': manifest.get('task_id'), 'generation_origin': manifest.get('generation_origin'),
            'assets': assets, 'temporal_correspondence': (
                'UNCONFIRMED' if 'source' in assets and 'raw' in assets else 'NOT_APPLICABLE_SOURCE_ONLY'),
            'purpose': ('visual preview only; same elapsed time is not confirmed inter-video action alignment'
                if 'source' in assets and 'raw' in assets else
                'timestamped source observations for a generation plan; inter-video alignment is not applicable')}


def _coverage(main, infos, specs, explicit):
    per_asset = {}
    for identifier, info in sorted(infos.items()):
        if not info['pts']:
            continue
        selected = sorted({s['pts'] for s in specs if s['asset_id'] == identifier and s['pts'] is not None})
        per_asset[identifier] = {'sampled_pts': selected, 'catalog_count': len(info['pts']),
                                 'first_pts': info['pts'][0], 'last_pts': info['pts'][-1],
                                 'endpoints_sampled': bool(selected) and selected[0] == info['pts'][0]
                                 and selected[-1] == info['pts'][-1]}
    overview = not explicit and all(per_asset[a]['endpoints_sampled'] for a in main)
    return {'status': 'FULL_TIMESPAN_SAMPLED' if overview else 'PARTIAL',
            'frame_level': 'SAMPLED_ONLY', 'mode': 'requested' if explicit else 'uniform_overview',
            'per_asset': per_asset, 'temporal_correspondence': (
                'UNCONFIRMED' if len(main) > 1 else 'NOT_APPLICABLE_SOURCE_ONLY')}


def _publish(directory, name, payload):
    """Atomic, private, create-only publication; changed cached bytes are fatal."""
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        if _bytes_at(directory, name, private=True) != payload:
            raise VideoEditError('ARTIFACT_MISMATCH', 'immutable evidence output was changed; refusing overwrite')
        return
    temporary = '.evidence-' + uuid.uuid4().hex
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, 'wb') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        except FileExistsError:
            # Wait-free same-input concurrency: complete bytes were linked by
            # another writer, never a partially written destination.
            if _bytes_at(directory, name, private=True) != payload:
                raise VideoEditError('ARTIFACT_MISMATCH', 'conflicting immutable evidence output') from None
    finally:
        os.unlink(temporary, dir_fd=directory)
    os.fsync(directory)


def _check_output_binding(package, directory):
    """Re-walk the returned path while the published package inode stays held."""
    with _directory(package, output=True) as reopened:
        held, bound = os.fstat(directory), os.fstat(reopened)
        if (held.st_dev, held.st_ino) != (bound.st_dev, bound.st_ino):
            raise VideoEditError('ARTIFACT_MISMATCH', 'evidence output directory path binding changed')
        if stat.S_IMODE(bound.st_mode) != 0o700:
            raise VideoEditError('UNSAFE_PATH', 'evidence package must remain private (0700)')


def _publication(package, task, image, result, *, native_pngs: list[bytes], logger, emit_ready):
    """Create-only publish under an exclusive lock held across every callback.

    Different input hashes have independent package inodes; same-input writers
    cannot observe temporary hardlink counts. A caller-supplied logger is also a
    callback boundary, so the inode and lock stay held through its last chance to
    change paths.
    """
    with _directory(package, create_below=task / 'v2', output=True) as fd:
        if stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
            raise VideoEditError('UNSAFE_PATH', 'evidence package must be private (0700)')
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            for image_index, native_png in enumerate(native_pngs):
                _publish(fd, f'native-{image_index:03d}.png', native_png)
            _publish(fd, 'image.png', image)
            _publish(fd, 'metadata.json', _json(result))
            _check_output_binding(package, fd)
            emit_ready()
            if logger is not None:
                _check_output_binding(package, fd)
            return result
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)


def build_evidence(task: Path, role: str, output_dir: Path, *,
                   engine_run: Callable[[list[str]], dict], max_frames: int = 8,
                   workers: int = 2, requests: list[dict] | None = None, logger=None,
                   sampling: dict | None = None) -> dict:
    """Return immutable native PNGs, a compact preview and FrameID-bound coverage.

    Invalid arguments raise ValueError; existing state/media boundary errors
    propagate. Explicit request/reference overflow raises NEEDS_EVIDENCE.
    Requests always include references and retain registered full
    video endpoints when spare budget fits them, never evicting explicit requests.
    Still reference pts=0 is an input sentinel only: full requests are redundant,
    regions crop the native image without video time or a FrameID. Video crops
    are decoded at the exact registered PTS without resizing; only the preview
    mosaic has display-scaled mappings.
    """
    if role not in _ROLES or type(max_frames) is not int or max_frames <= 0:
        raise ValueError('invalid evidence role or max_frames')
    if type(workers) is not int or workers <= 0 or not callable(engine_run):
        raise ValueError('positive workers and an inspect callback required')
    if logger is not None and not callable(getattr(logger, 'emit', None)):
        raise ValueError('logger must support emit(event, **fields)')
    if requests is not None:
        if not isinstance(requests, list):
            raise ValueError('requests must be a list')
        for request in requests:
            if (not isinstance(request, dict) or not {'asset_id', 'pts'} <= request.keys()
                    or not request.keys() <= {'asset_id', 'pts', 'region'}
                    or type(request['pts']) is not int or not isinstance(request['asset_id'], str)
                    or ('region' in request and request['region'] is None)):
                raise ValueError('requests accept only actual asset_id, integer pts and optional region')
    task, output_dir = _output_boundary(task, output_dir)
    log_lock = threading.Lock()
    def emit(event, **fields):
        if logger is not None:
            with log_lock:
                logger.emit(event, task=str(task), role=role, **fields)

    manifest = _manifest(task)
    main, references = _role_assets(manifest, role)
    identifiers = set(main + references + [r['asset_id'] for r in requests or []])
    infos = {identifier: _asset_info(task, manifest, identifier) for identifier in sorted(identifiers)}
    if any(not infos[a]['pts'] for a in main):
        raise ValueError('source role must be a registered video')
    specs = _selection(main, references, infos, requests, max_frames,
                       registered_frames=manifest.get('frames', {}))
    emit('evidence_start', asset_ids=sorted(infos), frame_count=len(specs))
    _register_missing(task, role, manifest, infos, specs, engine_run, workers, emit)
    current = _manifest(task)
    for identifier, info in infos.items():
        if current.get('assets', {}).get(identifier) != info['asset']:
            raise VideoEditError('ARTIFACT_MISMATCH', 'manifest input changed during evidence construction')
        if state.hash_file(info['path']) != info['asset']['sha256']:
            raise VideoEditError('ARTIFACT_MISMATCH', 'input bytes changed during evidence construction')
    context = _context(current, infos)
    coverage = _coverage(main, infos, specs, requests is not None)
    if sampling is not None:
        selected_pts = coverage['per_asset']['source']['sampled_pts']
        segments = [{**segment, 'sampled_pts': [point for point in selected_pts
                     if segment['first_pts'] <= point <= segment['last_pts']]}
                    for segment in sampling['segments']]
        coverage['visual_segment_sampling'] = {
            **sampling, 'segments': segments,
            'covered_segments': sum(bool(segment['sampled_pts']) for segment in segments),
            'omitted_segments': sum(not segment['sampled_pts'] for segment in segments)}
        coverage['mode'] = 'visual_change_overview'
    panels, frames = _panels(task, current, infos, specs)
    native_pngs = [_native_png(panel) for panel in panels]
    native_images = [{'image_index': image_index, 'image_sha256': _sha(native_png),
                      'image_size': _png_size(native_png)}
                     for image_index, native_png in enumerate(native_pngs)]
    image = _mosaic_compact(panels, frames)
    bindings = {'schema_version': _VERSION, 'role': role, 'max_frames': max_frames,
                'image_size': _png_size(image), 'native_images': native_images,
                'images_sha256': state.fingerprint([item['image_sha256'] for item in native_images]),
                'context': context, 'coverage': coverage, 'frames': frames}
    input_hash = _sha(_json(bindings))
    package = output_dir / ('evidence-' + input_hash)
    result = {**bindings, 'input_sha256': input_hash, 'image_path': str(package / 'image.png'),
              'image_sha256': _sha(image), 'metadata_path': str(package / 'metadata.json'),
              'native_images': [{**item, 'image_path': str(package / f"native-{item['image_index']:03d}.png")}
                                for item in native_images]}
    # Recheck all inputs after native decoding and before publishing artifacts.
    for info in infos.values():
        if state.hash_file(info['path']) != info['asset']['sha256']:
            raise VideoEditError('ARTIFACT_MISMATCH', 'input bytes changed during decoding')
    return _publication(
        package, task, image, result, native_pngs=native_pngs, logger=logger,
        emit_ready=lambda: emit('evidence_ready', input_sha256=input_hash,
                                images_sha256=result['images_sha256'],
                                image_sha256=result['image_sha256'],
                                image_path=result['image_path'], frame_count=len(frames),
                                coverage=coverage['status']))


def _mosaic_compact(panels, frames, *, max_long_edge=2000):
    n = len(panels)
    if n == 0:
        raise ValueError('compact mosaic requires at least one panel')
    header_h = 50
    raw_tile_w = max(image.shape[1] for image in panels)
    raw_tile_h = max(image.shape[0] for image in panels) + header_h
    columns = min(range(1, n + 1), key=lambda count: (
        abs(math.log(count * raw_tile_w / (math.ceil(n / count) * raw_tile_h)))
        + 0.1 * (count * math.ceil(n / count) - n) / n, count))
    rows = math.ceil(n / columns)
    grid_w0 = columns * raw_tile_w
    grid_h0 = rows * raw_tile_h
    scale = min(1.0, max_long_edge / grid_h0 if grid_h0 > 0 else 1.0,
                max_long_edge / grid_w0 if grid_w0 > 0 else 1.0)
    tile_w = max(1, math.floor(raw_tile_w * scale))
    tile_h = max(header_h + 1, math.floor(raw_tile_h * scale))
    avail_h = tile_h - header_h
    grid_w = columns * tile_w
    grid_h = rows * tile_h
    canvas_w, canvas_h = grid_w, grid_h
    if canvas_w > max_long_edge or canvas_h > max_long_edge:
        raise ValueError('compact mosaic exceeds max_long_edge')
    canvas = np.full((canvas_h, canvas_w, 3), 24, np.uint8)
    for i, (image, item) in enumerate(zip(panels, frames)):
        col, row = i % columns, i // columns
        x, y = col * tile_w, row * tile_h
        ih, iw = image.shape[:2]
        fit_scale = min(1.0, avail_h / ih, tile_w / iw) if ih > 0 and iw > 0 else 1.0
        dw = max(1, round(iw * fit_scale))
        dh = max(1, round(ih * fit_scale))
        display = cv2.resize(image, (dw, dh), interpolation=cv2.INTER_AREA) if fit_scale < 1.0 else image
        label_lines = [f"#{i + 1} {item.get('label', item['asset_id'])}",
                       (f"PTS {item['pts']}" if item['pts'] is not None else 'STILL')]
        for li, line in enumerate(label_lines):
            cv2.putText(canvas, line[:max(32, tile_w // 8)], (x + 4, y + 14 + 16 * li),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.38, (235, 235, 235), 1, cv2.LINE_AA)
        top = y + header_h
        canvas[top:top + dh, x:x + dw] = display
        native_rect = item['mapping']['native_rect']
        nw = native_rect[2] - native_rect[0]
        nh = native_rect[3] - native_rect[1]
        item['mapping']['mosaic_rect'] = [x, top, x + dw, top + dh]
        item['mapping']['scale'] = [dw / nw, dh / nh] if nw > 0 and nh > 0 else [1.0, 1.0]
        item['mapping']['panel_resize_scale'] = fit_scale * item['mapping'].get('panel_resize_scale', 1.0)
    ok, encoded = cv2.imencode('.png', cv2.cvtColor(canvas, cv2.COLOR_RGB2BGR),
                              [cv2.IMWRITE_PNG_COMPRESSION, 3])
    if not ok:
        raise ValueError('compact evidence PNG encode failed')
    return encoded.tobytes()
