"""Offline media primitives. Numerical evidence is never semantic approval.

Images passed between tools are RGB uint8; all PTS are presentation timestamps.
Metadata keeps ffprobe streams as well as the rational, decoded PTS index.
"""
from bisect import bisect_left
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


UNKNOWN = {'unknown', 'unspecified', 'reserved', '', None}


def _fail(code, message, *, exit_code=2, details=None):
    from video_object_edit.contracts import VideoEditError
    raise VideoEditError(code, f'{code}: {message}', exit_code=exit_code, details=details)


def _dependency(name):
    try:
        return __import__(name)
    except ImportError:
        _fail('DEPENDENCY_MISSING', f'{name} is required', exit_code=3)


def minimal_env():
    """Do not copy even an arbitrarily named credential from the parent."""
    return {'PATH': '/opt/homebrew/bin:/usr/local/bin:' + os.defpath,
            'LANG': 'C', 'LC_ALL': 'C', 'TMPDIR': tempfile.gettempdir()}


def run_media(args, *, timeout=120, input=None, text=True):
    """Shared non-Wan subprocess boundary. Never expose untrusted stderr."""
    if not isinstance(args, (list, tuple)) or not args or timeout <= 0:
        _fail('MEDIA_ARGUMENT_ERROR', 'argument array and positive timeout required')
    try:
        return subprocess.run([os.fspath(a) for a in args], input=input,
                              capture_output=True, text=text, shell=False,
                              timeout=timeout, env=minimal_env(), check=True)
    except subprocess.TimeoutExpired:
        _fail('MEDIA_TIMEOUT', 'media subprocess exceeded deadline', exit_code=4)
    except (OSError, subprocess.CalledProcessError):
        _fail('MEDIA_EXECUTION_FAILED', 'media subprocess failed', exit_code=4)


def _tool(name):
    executable = shutil.which(name, path=minimal_env()['PATH'])
    if not executable:
        _fail('DEPENDENCY_MISSING', f'{name} not found', exit_code=3)
    return executable


def _local(path):
    # Intentionally differs from wan._path: only caller-supplied inputs may sit under the /tmp or /var system alias.
    path = Path(path)
    if not path.is_absolute():
        _fail('PATH_UNSAFE', 'absolute local path required')
    # System /var and /tmp aliases are resolved at task creation; do not accept
    # a caller-supplied asset symlink or a symlink inside its task boundary.
    if path.is_symlink() or not path.is_file():
        _fail('PATH_UNSAFE', 'regular, non-symlink input required')
    if any(parent.is_symlink() and str(parent) not in {'/tmp', '/var'} for parent in path.parents):
        _fail('PATH_UNSAFE', 'unexpected symlink in input ancestry')
    return path


def _inside(task, relative, *, exists=True):
    task = Path(task)
    if not task.is_absolute() or not task.is_dir() or task.is_symlink():
        _fail('PATH_UNSAFE', 'absolute task directory required')
    relative = Path(relative)
    if relative.is_absolute() or '..' in relative.parts or not relative.parts:
        _fail('PATH_UNSAFE', 'task-relative path required')
    current = task
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            _fail('PATH_UNSAFE', 'symlink within task')
    try:
        current.resolve().relative_to(task.resolve())
    except ValueError:
        _fail('PATH_UNSAFE', 'path escapes task')
    if exists and not current.is_file():
        _fail('ASSET_UNAVAILABLE', 'registered file missing')
    return current


def file_hash(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def resolve_asset(task, asset_id):
    from video_object_edit.storage.state import read_json
    assets = read_json(task, 'manifest.json').get('assets', {})
    if asset_id not in assets:
        _fail('ASSET_UNAVAILABLE', 'unknown asset ID')
    asset = assets[asset_id]
    path = _inside(task, asset['path'])
    if file_hash(path) != asset['sha256']:
        _fail('ASSET_CHANGED', 'registered asset bytes changed')
    return asset, path


def _fraction(value, default='0'):
    try:
        return Fraction(str(value if value not in (None, 'N/A', '0/0') else default).replace(':', '/'))
    except (ValueError, ZeroDivisionError):
        _fail('MEDIA_METADATA_INVALID', 'invalid rational metadata')


def _ffprobe(path, *args):
    result = run_media([_tool('ffprobe'), '-v', 'error', '-protocol_whitelist', 'file,pipe',
                        '-print_format', 'json', *args, str(path)])
    try:
        return json.loads(result.stdout)
    except (ValueError, TypeError):
        _fail('MEDIA_METADATA_INVALID', 'invalid ffprobe JSON')


def _color(stream):
    return {'primaries': stream.get('color_primaries', 'unknown'),
            'transfer': stream.get('color_transfer', 'unknown'),
            'space': stream.get('color_space', 'unknown'),
            'range': stream.get('color_range', 'unknown')}


def _reject_hdr(color):
    if color.get('transfer') in {'smpte2084', 'arib-std-b67'} or any(
            str(color.get(k, '')).startswith('bt2020') for k in ('primaries', 'space')):
        _fail('HDR_UNSUPPORTED', 'HDR/wide-gamut input is outside the supported domain')


def _require_color(metadata, *, allow_unknown=False):
    color = metadata.get('color', {})
    _reject_hdr(color)
    expected = {'primaries': 'bt709', 'transfer': 'bt709', 'space': 'bt709', 'range': 'tv'}
    for key, value in expected.items():
        actual = color.get(key, 'unknown')
        if actual not in UNKNOWN and actual != value:
            _fail('COLOR_UNSUPPORTED', 'explicit color tags conflict with BT.709 limited')
    if any(color.get(k) in UNKNOWN for k in expected):
        assumption = metadata.get('color_assumption', {})
        if not allow_unknown and not (assumption.get('consent_ref') and all(
                assumption.get(k) == v for k, v in expected.items())):
            _fail('COLOR_CONFIRMATION_REQUIRED', 'unknown tags require BT.709 limited confirmation', exit_code=3)


def _pts_index(path):
    av = _dependency('av')
    index = []
    try:
        with av.open(str(path), options={'protocol_whitelist': 'file,pipe'}) as container:
            stream = container.streams.video[0]
            tb = stream.time_base
            for frame in container.decode(stream):
                if frame.pts is None or frame.time_base != tb:
                    _fail('PTS_UNSUPPORTED', 'missing or changing frame time_base')
                if index and frame.pts <= index[-1]['pts']:
                    _fail('PTS_UNSUPPORTED', 'nonmonotonic presentation PTS')
                if getattr(frame, 'interlaced_frame', False):
                    _fail('INTERLACE_UNSUPPORTED', 'interlaced decoded frame')
                index.append({'pts': frame.pts, 'time_base': [tb.numerator, tb.denominator],
                              'key_frame': bool(frame.key_frame)})
    except (OSError, ValueError) as exc:
        _fail('MEDIA_DECODE_FAILED', 'cannot fully decode video', exit_code=4)
    if len(index) < 2:
        _fail('MEDIA_UNSUPPORTED', 'at least two decoded frames required')
    deltas = [b['pts'] - a['pts'] for a, b in zip(index, index[1:])]
    # CFR timestamps may alternate by one tick when the time base is rounded.
    step = Fraction(index[-1]['pts'] - index[0]['pts'], len(index) - 1)
    if max(deltas) - min(deltas) > 1 or any(abs(Fraction(d) - step) > 1 for d in deltas):
        _fail('VFR_UNSUPPORTED', 'actual presentation frame intervals are variable')
    origin = index[0]['pts']
    for i, item in enumerate(index):
        if abs(Fraction(item['pts'] - origin) - i * step) > 1:
            _fail('VFR_UNSUPPORTED', 'presentation timeline drifts from CFR')
        item['time'] = float((item['pts'] - origin) * tb)
        item['duration'] = float(step * tb)
    return index, tb, step


def _audio_info(path, stream):
    tb = _fraction(stream.get('time_base'))
    rate = int(stream.get('sample_rate', 0))
    if not rate or not tb:
        _fail('AUDIO_METADATA_INVALID', 'missing audio sample rate or time_base')
    packets = []
    priming = padding = 0
    for packet in _ffprobe(path, '-select_streams', 'a:0', '-show_packets').get('packets', []):
        if 'pts' not in packet or 'duration' not in packet:
            _fail('AUDIO_METADATA_INVALID', 'audio packet has no PTS/duration')
        skip = discard = 0
        for side in packet.get('side_data_list', []):
            skip += int(side.get('skip_samples', 0))
            discard += int(side.get('discard_padding', 0))
        priming += skip
        padding += discard
        start = int(packet['pts']) * tb + Fraction(skip, rate)
        end = (int(packet['pts']) + int(packet['duration'])) * tb - Fraction(discard, rate)
        packets.append({'pts': int(packet['pts']), 'dts': packet.get('dts'),
                        'duration': int(packet['duration']), 'skip_samples': skip,
                        'discard_padding': discard, 'effective_start': float(start),
                        'effective_end': float(max(start, end))})
    valid = [p for p in packets if p['effective_end'] > p['effective_start']]
    if not valid:
        return {'status': 'UNAVAILABLE', 'packets': packets}
    start, end = valid[0]['effective_start'], max(p['effective_end'] for p in valid)
    declared_start = float(_fraction(stream.get('start_time'), str(start)))
    declared_end = declared_start + float(_fraction(stream.get('duration'), str(end - declared_start)))
    # ffprobe has already applied MP4 edit lists; register the additional trim
    # rather than treating container duration as proof of decoded coverage.
    edit_start, edit_end = max(0, declared_start - start), max(0, end - declared_end)
    start, end = max(start, declared_start), min(end, declared_end)
    return {'status': 'AVAILABLE', 'codec_name': stream.get('codec_name'), 'sample_rate': rate,
            'channels': stream.get('channels'), 'time_base': [tb.numerator, tb.denominator],
            'priming_samples': priming, 'padding_samples': padding,
            'edit_list_start_trim': edit_start, 'edit_list_end_trim': edit_end,
            'effective_start': start, 'effective_end': end, 'packets': packets,
            'duration': max(0, end - start)}


def _stream_geometry(stream):
    sar = _fraction(stream.get('sample_aspect_ratio'), '1')
    rotation = float(stream.get('tags', {}).get('rotate', 0))
    for side in stream.get('side_data_list', []):
        rotation = float(side.get('rotation', rotation))
        if 'Mastering display' in side.get('side_data_type', '') or 'Content light' in side.get('side_data_type', ''):
            _fail('HDR_UNSUPPORTED', 'HDR side data not supported')
    return sar, rotation


def _probe_file(path, kind, mode):
    if mode not in {'offline', 'generate', 'source'} or kind not in {'video', 'image'}:
        _fail('MEDIA_ARGUMENT_ERROR', 'unknown probe kind/mode')
    limit = (20 if kind == 'image' else 100) * 1024 * 1024
    if path.stat().st_size > limit:
        _fail('RESOURCE_LIMIT', 'input exceeds supported byte limit')
    with open(path, 'rb') as handle:
        signature = handle.read(16)
    if kind == 'video' and (path.suffix.lower() != '.mp4' or signature[4:8] != b'ftyp'):
        _fail('MEDIA_UNSUPPORTED', 'local file is not an MP4 input')
    if kind == 'image' and not (signature.startswith(b'\xff\xd8\xff') or signature[:8] == b'\x89PNG\r\n\x1a\n'):
        _fail('IMAGE_UNSUPPORTED', 'local file is not a JPEG/PNG input')


def _probe_basic(data, size, kind):
    streams = data.get('streams', [])
    videos = [s for s in streams if s.get('codec_type') == 'video']
    if len(videos) != 1:
        _fail('MEDIA_UNSUPPORTED', 'exactly one video/image stream required')
    stream = videos[0]
    width, height = int(stream.get('width', 0)), int(stream.get('height', 0))
    lower, upper = (240, 8000) if kind == 'image' else (240, 4096)
    if not (lower <= width <= upper and lower <= height <= upper) or max(width / height, height / width) > 8:
        _fail('RESOURCE_LIMIT', 'unsupported dimensions or aspect ratio')
    return {'kind': kind, 'width': width, 'height': height, 'streams': streams,
            'size_bytes': size, 'format': data.get('format', {})}


def _working_video_geometry(path, basic):
    width, height = basic['width'], basic['height']
    stream = next(s for s in basic['streams'] if s.get('codec_type') == 'video')
    if width * height > 4096 ** 2 or width % 2 or height % 2:
        _fail('RESOURCE_LIMIT', 'video must have even supported dimensions')
    if path.suffix.lower() != '.mp4' or stream.get('codec_name') != 'h264' or 'mp4' not in basic['format'].get('format_name', ''):
        _fail('MEDIA_UNSUPPORTED', 'input must be actual MP4/H.264')
    sar, rotation = _stream_geometry(stream)
    if sar != 1 or rotation != 0:
        _fail('NORMALIZATION_REQUIRED', 'SAR/rotation requires separately consented new asset', exit_code=3)
    if stream.get('field_order') not in (None, 'unknown', 'progressive'):
        _fail('INTERLACE_UNSUPPORTED', 'interlaced stream not supported')
    color = _color(stream)
    _reject_hdr(color)
    return {'color': color, 'sar': [sar.numerator, sar.denominator], 'rotation': rotation}


def _video_timing(index, tb, step, mode):
    fps = 1 / (step * tb)
    duration = float(len(index) * step * tb)
    if not 16 <= fps <= 60 or not 1 <= duration <= (15 if mode in {'generate', 'source'} else 30):
        _fail('RESOURCE_LIMIT', 'unsupported duration or presentation fps')
    return {'pts_index': index, 'pts': [f['pts'] for f in index],
            'time_base': [tb.numerator, tb.denominator], 'origin_pts': index[0]['pts'],
            'fps': float(fps), 'fps_fraction': [fps.numerator, fps.denominator],
            'duration': duration, 'frame_count': len(index)}


def probe(path, *, kind='video', mode='offline'):
    path = _local(path)
    _probe_file(path, kind, mode)
    data = _ffprobe(path, '-show_streams', '-show_format')
    basic = _probe_basic(data, path.stat().st_size, kind)
    width, height = basic['width'], basic['height']
    if kind == 'image':
        with open(path, 'rb') as handle:
            signature = handle.read(8)
        if not (signature.startswith(b'\xff\xd8\xff') or signature == b'\x89PNG\r\n\x1a\n'):
            _fail('IMAGE_UNSUPPORTED', 'only actual JPEG/PNG accepted')
        cv2 = _dependency('cv2')
        image = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
        if image is None or image.shape[:2] != (height, width):
            _fail('MEDIA_DECODE_FAILED', 'image decode failed')
        if image.ndim == 3 and image.shape[2] == 4 and (image[:, :, 3] != 2 ** (image.dtype.itemsize * 8) - 1).any():
            _fail('IMAGE_UNSUPPORTED', 'product image must be opaque')
        return basic
    geometry = _working_video_geometry(path, basic)
    index, tb, step = _pts_index(path)
    basic.update(_video_timing(index, tb, step, mode))
    basic.update(geometry)
    audio = next((s for s in basic['streams'] if s.get('codec_type') == 'audio'), None)
    basic['audio'] = _audio_info(path, audio) if audio else None
    return basic


def _input_probe(path, kind):
    """Return input info, raw probe data and decoded timing; never working metadata."""
    path = _local(path)
    limit = (20 if kind == 'image' else 100) * 1024 * 1024
    size = path.stat().st_size
    if not 0 < size <= limit:
        _fail('RESOURCE_LIMIT', 'input exceeds supported byte limit')
    with open(path, 'rb') as handle:
        signature = handle.read(64)
    heif = signature[4:8] == b'ftyp' and any(
        brand in signature[8:] for brand in (b'heic', b'heix', b'heif', b'mif1', b'msf1'))
    if kind == 'video':
        if not (signature[4:8] in {b'ftyp', b'moov', b'mdat', b'wide', b'free'}
                or signature.startswith(b'\x1a\x45\xdf\xa3')
                or signature[:4] == b'RIFF' and signature[8:12] == b'AVI '):
            _fail('MEDIA_UNSUPPORTED', 'video input must use a supported self-contained container')
    elif not (signature.startswith((b'\xff\xd8\xff', b'\x89PNG\r\n\x1a\n', b'BM',
                                   b'II*\x00', b'MM\x00*', b'II+\x00', b'MM\x00+', b'GIF87a', b'GIF89a'))
              or signature[:4] == b'RIFF' and signature[8:12] == b'WEBP' or heif):
        _fail('IMAGE_UNSUPPORTED', 'image input must use a supported self-contained container')
    data = _ffprobe(path, '-show_streams', '-show_format')
    streams = data.get('streams', [])
    videos = [s for s in streams if s.get('codec_type') == 'video']
    if len(videos) != 1 or videos[0].get('disposition', {}).get('attached_pic'):
        _fail('MEDIA_UNSUPPORTED', 'exactly one real video/image stream required')
    stream = videos[0]
    codec = stream.get('codec_name')
    width, height = int(stream.get('width', 0)), int(stream.get('height', 0))
    info = {'path': str(path), 'size_bytes': size, 'codec_name': codec,
            'format_name': data.get('format', {}).get('format_name', ''),
            'width': width, 'height': height, 'streams': streams}
    formats = set(info['format_name'].split(','))
    if kind == 'image':
        if (not formats.intersection({'image2', 'jpeg_pipe', 'png_pipe', 'webp_pipe', 'bmp_pipe',
                                     'tiff_pipe', 'gif', 'apng', 'heif'}) and not heif
                or any(stream.get('codec_type') == 'audio' for stream in streams)):
            _fail('IMAGE_UNSUPPORTED', 'input must be a self-contained still image')
        if codec not in {'mjpeg', 'png', 'webp', 'bmp', 'tiff', 'hevc', 'gif', 'apng'}:
            _fail('IMAGE_UNSUPPORTED', 'image codec is outside the supported input domain')
        if codec == 'hevc' and not ('heif' in info['format_name']
                                    or path.suffix.lower() in {'.heic', '.heif'}):
            _fail('IMAGE_UNSUPPORTED', 'HEVC still requires an actual HEIF/HEIC input')
        av = _dependency('av')
        try:
            with av.open(str(path), options={'protocol_whitelist': 'file,pipe'}) as container:
                decoded = 0
                for frame in container.decode(container.streams.video[0]):
                    decoded += 1
                    if decoded > 1:
                        break
        except (OSError, ValueError):
            _fail('MEDIA_DECODE_FAILED', 'image cannot be fully decoded locally', exit_code=4)
        if decoded != 1:
            _fail('ANIMATED_IMAGE_UNSUPPORTED', 'multi-frame image input requires an explicit still choice')
        if stream.get('pix_fmt', '').startswith(('rgba', 'bgra', 'argb', 'abgr', 'ya', 'gbrap')):
            info['has_alpha'] = True
        if codec == 'png':
            with open(path, 'rb') as handle:
                header = handle.read(33)
            if len(header) >= 26 and header[12:16] == b'IHDR' and header[25] in (4, 6):
                info['has_alpha'] = True
        orientation = 0
        for side in stream.get('side_data_list', []):
            if 'Display Matrix' in side.get('side_data_type', ''):
                orientation = float(side.get('rotation', 0))
        if orientation:
            info['orientation'] = orientation
        if not (240 <= width <= 8000 and 240 <= height <= 8000) or max(width / height, height / width) > 8:
            _fail('RESOURCE_LIMIT', 'unsupported dimensions or aspect ratio')
        return info, data, None
    if not formats.intersection({'mov', 'mp4', 'matroska', 'webm', 'avi'}):
        _fail('MEDIA_UNSUPPORTED', 'video input must use a supported self-contained container')
    if codec not in {'h264', 'hevc', 'vp8', 'vp9', 'av1', 'mpeg4', 'mpeg2video', 'mjpeg'}:
        _fail('CODEC_UNSUPPORTED', 'video codec cannot be reliably normalized with local decoders')
    if not (240 <= width <= 4096 and 240 <= height <= 4096) or max(width / height, height / width) > 8:
        _fail('RESOURCE_LIMIT', 'unsupported dimensions or aspect ratio')
    sar, rotation = _stream_geometry(stream)
    color = _color(stream)
    _reject_hdr(color)
    if stream.get('field_order') not in (None, 'unknown', 'progressive'):
        _fail('INTERLACE_UNSUPPORTED', 'interlaced stream not supported')
    index, tb, step = _pts_index(path)
    fps = 1 / (step * tb)
    duration = float(len(index) * step * tb)
    if not 16 <= fps <= 60 or not 1 <= duration <= 30:
        _fail('RESOURCE_LIMIT', 'unsupported duration or presentation fps')
    audio = next((s for s in streams if s.get('codec_type') == 'audio'), None)
    info.update({'sar': [sar.numerator, sar.denominator], 'rotation': rotation, 'color': color,
                 'time_base': [tb.numerator, tb.denominator], 'origin_pts': index[0]['pts'],
                 'frame_count': len(index), 'fps': float(fps), 'duration': duration,
                 'pts_index': index,
                 'audio_codec': audio.get('codec_name') if audio else None})
    return info, data, (index, tb, step)


def _stage_output(task, name):
    directory = _inside(task, 'normalize', exists=False)
    directory.mkdir(exist_ok=True, mode=0o700)
    destination = _inside(task, f'normalize/{name}', exists=False)
    if destination.exists():
        _fail('ALREADY_EXISTS', 'normalization output already exists; never overwrite')
    fd, temporary = tempfile.mkstemp(prefix='.norm-', suffix=destination.suffix, dir=directory)
    os.close(fd)
    return destination, Path(temporary)


def _publish_output(destination, temporary):
    try:
        os.chmod(temporary, 0o600)
        os.link(temporary, destination)
    except OSError:
        _fail('MEDIA_EXECUTION_FAILED', 'cannot publish normalized working file', exit_code=4)
    finally:
        temporary.unlink(missing_ok=True)


def normalize_video(input_path, task):
    """Normalize into a task-local MP4 without modifying the registered input."""
    info, data, timing = _input_probe(input_path, 'video')
    path = Path(info['path'])
    copy_stream = info['codec_name'] == 'h264'
    needs_geometry = info['sar'] != [1, 1] or info['rotation'] != 0
    mp4_native = (path.suffix.lower() == '.mp4' and 'mp4' in info['format_name']
                  and info['width'] % 2 == 0 and info['height'] % 2 == 0)
    if copy_stream and mp4_native and not needs_geometry:
        path = _local(path)
        _probe_file(path, 'video', 'source')
        working = _probe_basic(data, path.stat().st_size, 'video')
        geometry = _working_video_geometry(path, working)
        index, tb, step = timing
        working.update(_video_timing(index, tb, step, 'source'))
        working.update(geometry)
        audio = next((s for s in working['streams'] if s.get('codec_type') == 'audio'), None)
        working['audio'] = _audio_info(path, audio) if audio else None
        return {'method': 'identity', 'working_path': str(path), 'input': info,
                'metadata': working, 'time_source': 'original_decoded_pts'}
    destination, temporary = _stage_output(task, 'source.mp4')
    args = [_tool('ffmpeg'), '-nostdin', '-v', 'error', '-y', '-noautorotate',
            '-protocol_whitelist', 'file,pipe', '-i', str(path)]
    filters = []
    if needs_geometry:
        if info['rotation'] in (90, -270):
            filters.append('transpose=1')
        elif info['rotation'] in (180, -180):
            filters.append('transpose=1,transpose=1')
        elif info['rotation'] in (270, -90):
            filters.append('transpose=2')
        elif info['rotation'] != 0:
            _fail('NORMALIZATION_UNSUPPORTED', 'only right-angle display rotation can be normalized')
        if info['sar'] != [1, 1]:
            sar = Fraction(*info['sar'])
            filters.append('scale=trunc(iw*sar/2)*2:ih,setsar=1' if sar >= 1
                           else 'scale=iw:trunc(ih/sar/2)*2,setsar=1')
    if info['width'] % 2 or info['height'] % 2:
        filters.append('pad=ceil(iw/2)*2:ceil(ih/2)*2')
    if copy_stream and not filters:
        args += ['-copyts', '-map', '0:v:0', '-map', '0:a?', '-c', 'copy',
                 '-video_track_timescale', str(info['time_base'][1])]
        method = 'remux_copy'
    else:
        color_known = all(info['color'].get(k) not in UNKNOWN for k in ('primaries', 'transfer', 'space'))
        untagged = all(info['color'].get(k) in UNKNOWN for k in ('primaries', 'transfer', 'space'))
        if not color_known and not untagged:
            _fail('COLOR_CONFIRMATION_REQUIRED', 'partially tagged color requires BT.709 limited confirmation', exit_code=3)
        chain = list(filters)
        if untagged:
            # Untagged SDR is assumed BT.709; recorded as an assumption, not user consent.
            chain.append('scale=in_color_matrix=bt709:out_color_matrix=bt709')
        if chain:
            args += ['-vf', ','.join(chain)]
        args += ['-map', '0:v:0', '-map', '0:a?', '-c:v', 'libx264', '-preset', 'medium',
                 '-crf', '0', '-pix_fmt', 'yuv420p']
        audio = next((s for s in info['streams'] if s.get('codec_type') == 'audio'), None)
        if audio is not None:
            if audio.get('codec_name') in {'aac', 'mp3'}:
                args += ['-c:a', 'copy']
            else:
                args += ['-c:a', 'aac', '-b:a', '192k']
        if untagged:
            args += ['-color_primaries', 'bt709', '-color_trc', 'bt709', '-colorspace', 'bt709',
                     '-color_range', 'tv']
        method = 'transcode_h264' + ('_geometry' if filters else '') + ('_assume_bt709' if untagged else '')
    args += ['-movflags', '+faststart', '-f', 'mp4', str(temporary)]
    try:
        run_media(args, timeout=540)
        working = probe(temporary, kind='video', mode='source')
        if copy_stream and not filters:
            original_times = [Fraction(frame['pts']) * Fraction(*info['time_base'])
                              for frame in info['pts_index']]
            working_times = [Fraction(frame['pts']) * Fraction(*working['time_base'])
                             for frame in working['pts_index']]
            if original_times != working_times:
                _fail('NORMALIZATION_MISMATCH', 'stream copy changed the decoded presentation timeline')
        if abs(working['duration'] - info['duration']) > 1.0 / info['fps']:
            _fail('NORMALIZATION_MISMATCH', 'normalized duration drifted from the original timeline')
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    _publish_output(destination, temporary)
    working['format']['filename'] = str(destination)
    return {'method': method, 'working_path': str(destination), 'input': info,
            'metadata': working,
            'time_source': ('original_decoded_pts' if copy_stream and not filters
                            else 'reencoded_cfr_from_original_duration')}


def normalize_image(input_path, task):
    """Flatten alpha onto white into an opaque working PNG; JPEG/PNG pass through unchanged."""
    from video_object_edit.contracts import VideoEditError
    info, _, _ = _input_probe(input_path, 'image')
    path = Path(info['path'])
    if (path.suffix.lower() in {'.jpg', '.jpeg'} and info['codec_name'] == 'mjpeg') or (
            path.suffix.lower() == '.png' and info['codec_name'] == 'png' and not info.get('has_alpha')):
        if 'orientation' not in info:
            try:
                metadata = probe(path, kind='image')
            except VideoEditError as exc:
                if exc.code != 'IMAGE_UNSUPPORTED':
                    raise
            else:
                return {'method': 'identity', 'working_path': str(path), 'input': info,
                        'metadata': metadata}
    if info['codec_name'] == 'hevc':
        # OpenCV builds without HEIF support return None; ffmpeg is the local decoder of record.
        cv2 = _dependency('cv2')
        destination, temporary = _stage_output(task, 'reference.png')
        try:
            run_media([_tool('ffmpeg'), '-nostdin', '-v', 'error',
                       '-protocol_whitelist', 'file,pipe', '-i', str(path),
                       '-frames:v', '1', '-f', 'image2', '-c:v', 'png', '-y', str(temporary)], timeout=120)
            image = cv2.imread(str(temporary), cv2.IMREAD_UNCHANGED)
            if image is None:
                _fail('MEDIA_DECODE_FAILED', 'HEIF/HEIC decode failed', exit_code=4)
            if image.shape[:2] not in {(info['height'], info['width']), (info['width'], info['height'])}:
                _fail('NORMALIZATION_MISMATCH', 'decoded HEIF dimensions differ from probe')
            metadata = probe(temporary, kind='image')
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        _publish_output(destination, temporary)
        metadata['format']['filename'] = str(destination)
        return {'method': 'heif_decode_png', 'working_path': str(destination), 'input': info,
                'metadata': metadata}
    cv2 = _dependency('cv2')
    image = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
    if image is None:
        av = _dependency('av')
        with av.open(str(path), options={'protocol_whitelist': 'file,pipe'}) as container:
            image = next(container.decode(container.streams.video[0])).to_ndarray(format='bgra')
    if image.shape[:2] != (info['height'], info['width']):
        _fail('MEDIA_DECODE_FAILED', 'image decode failed', exit_code=4)
    orientation = info.get('orientation', 0)
    if orientation in (90, -270):
        image = cv2.rotate(image, cv2.ROTATE_90_CLOCKWISE)
    elif orientation in (180, -180):
        image = cv2.rotate(image, cv2.ROTATE_180)
    elif orientation in (270, -90):
        image = cv2.rotate(image, cv2.ROTATE_90_COUNTERCLOCKWISE)
    elif orientation:
        _fail('NORMALIZATION_UNSUPPORTED', 'only right-angle image orientation can be normalized')
    flattened = False
    if image.ndim == 3 and image.shape[2] == 4:
        alpha_max = float(2 ** (image.dtype.itemsize * 8) - 1)
        if (image[:, :, 3] != alpha_max).any():
            alpha = image[:, :, 3:4].astype('float64') / alpha_max
            rgb = image[:, :, :3].astype('float64') / alpha_max
            image = ((rgb * alpha + (1.0 - alpha)) * 255).round().astype('uint8')
            flattened = True
        else:
            image = image[:, :, :3]
    if image.ndim == 2:
        image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
    if image.dtype.itemsize != 1:
        image = (image.astype('float64') / (2 ** (image.dtype.itemsize * 8) - 1) * 255).round().astype('uint8')
    destination, temporary = _stage_output(task, 'reference.png')
    ok, encoded = cv2.imencode('.png', image)
    if not ok:
        temporary.unlink(missing_ok=True)
        _fail('MEDIA_ENCODE_FAILED', 'PNG encode failed', exit_code=4)
    temporary.write_bytes(encoded.tobytes())
    try:
        metadata = probe(temporary, kind='image')
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    _publish_output(destination, temporary)
    metadata['format']['filename'] = str(destination)
    method = 'flatten_alpha_white_png' if flattened else 'decode_opaque_png'
    if orientation:
        method += '_orientation'
    return {'method': method, 'working_path': str(destination), 'input': info,
            'metadata': metadata}


def iter_frames(task, asset_id):
    """Decode the hash-bound original at native resolution, never a display PNG.

    Untagged, unconfirmed input remains readable for preview only; pixel
    workflows must pass the same color gate as geometry().
    """
    from video_object_edit.contracts import VideoEditError
    asset, path = resolve_asset(task, asset_id)
    av = _dependency('av')
    try:
        _require_color(asset.get('metadata') or {})
        bt709_limited = True
    except VideoEditError as exc:
        if exc.code not in {'COLOR_CONFIRMATION_REQUIRED', 'COLOR_UNSUPPORTED', 'HDR_UNSUPPORTED'}:
            raise
        bt709_limited = False
    previous = None
    with av.open(str(path), options={'protocol_whitelist': 'file,pipe'}) as container:
        stream = container.streams.video[0]
        for frame in container.decode(stream):
            if frame.pts is None or previous is not None and frame.pts <= previous:
                _fail('PTS_UNSUPPORTED', 'nonmonotonic decoded PTS')
            previous = frame.pts
            tb = frame.time_base
            # RGB (including native RGB FFV1) must not be interpreted as YUV.
            if bt709_limited and not frame.format.is_rgb and any(c.is_chroma for c in frame.format.components):
                image = frame.to_ndarray(format='rgb24', src_colorspace='ITU709',
                                         src_color_range='MPEG', dst_color_range='JPEG')
                conversion = 'bt709_limited_to_rgb_full'
            else:
                image = frame.to_ndarray(format='rgb24')
                conversion = 'native_rgb' if frame.format.is_rgb else 'preview_default'
            yield {'pts': frame.pts, 'time_base': [tb.numerator, tb.denominator],
                   'image': image, 'rgb_conversion': conversion,
                   'id': f"{asset['sha256']}:{frame.pts}", 'asset_id': asset_id}


def nearest_pts(index, time, *, time_base, origin_pts=0, interval=None):
    target = Fraction(str(time)) / Fraction(*time_base) + origin_pts
    values = [f['pts'] if isinstance(f, dict) else f for f in index]
    if interval is not None:
        values = [p for p in values if interval[0] <= p < interval[1]]
    if not values:
        _fail('ALIGNMENT_UNCERTAIN', 'no PTS inside the matched shot')
    i = bisect_left(values, target)
    options = values[max(0, i - 1):i + 1]
    return min(options, key=lambda p: (abs(p - target), p))


def frames(task, asset_id, *, pts=None, sample_fps=None):
    """Register immutable display overviews, not native color evidence.

    A legacy record without display_color keeps its original, unspecified
    display transform even after consent. Use iter_frames for native pixels.
    """
    from video_object_edit.storage.state import locked, read_json, atomic_json
    asset, path = resolve_asset(task, asset_id)
    meta = asset.get('metadata') or probe(path)
    index = meta['pts_index']
    valid = {f['pts'] for f in index}
    if pts is not None and sample_fps is not None:
        _fail('MEDIA_ARGUMENT_ERROR', 'PTS and sample_fps are mutually exclusive')
    if pts is None:
        sample_fps = 1 if sample_fps is None else sample_fps
        if not isinstance(sample_fps, (int, float)) or not math.isfinite(sample_fps) or not 0 < sample_fps <= 60:
            _fail('MEDIA_ARGUMENT_ERROR', 'sample_fps must be in (0,60]')
        pts = [nearest_pts(index, i / sample_fps, time_base=meta['time_base'], origin_pts=meta['origin_pts'])
               for i in range(math.ceil(meta['duration'] * sample_fps))]
    requested = list(dict.fromkeys(pts))
    if any(type(p) is not int or p not in valid for p in requested):
        _fail('FRAME_UNAVAILABLE', 'requested PTS is not an actual frame')
    selected, remaining = requested[:32], requested[32:]
    records, staged = {}, {}
    cv2 = _dependency('cv2')
    directory = _inside(task, 'frames', exists=False)
    directory.mkdir(exist_ok=True, mode=0o700)
    try:
        # Decode and PNG-encode outside the task lock into this call's private temporaries.
        for frame in iter_frames(task, asset_id):
            if frame['pts'] not in selected or frame['pts'] in records:
                continue
            if frame['id'] != f"{asset['sha256']}:{frame['pts']}":
                _fail('ASSET_CHANGED', 'asset changed while frames were decoded')
            image = frame['image']
            scale = min(1, 720 / max(image.shape[:2]))
            if scale < 1:
                image = cv2.resize(image, (round(image.shape[1] * scale), round(image.shape[0] * scale)), interpolation=cv2.INTER_AREA)
            relative = f"frames/{asset['sha256']}-{frame['pts']}.png"
            record = {'id': frame['id'], 'asset_id': asset_id, 'asset_hash': asset['sha256'],
                      'pts': frame['pts'], 'time_base': frame['time_base'], 'path': relative,
                      'width': image.shape[1], 'height': image.shape[0], 'display_scale': scale,
                      'display_color': frame['rgb_conversion']}
            ok, encoded = cv2.imencode('.png', cv2.cvtColor(image, cv2.COLOR_RGB2BGR))
            if not ok:
                _fail('MEDIA_ENCODE_FAILED', 'PNG encode failed', exit_code=4)
            payload = encoded.tobytes()
            fd, temporary = tempfile.mkstemp(prefix='.frame-', suffix='.png', dir=directory)
            staged[frame['pts']] = Path(temporary)
            with os.fdopen(fd, 'wb') as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            record['sha256'] = hashlib.sha256(payload).hexdigest()
            records[frame['pts']] = record
            if len(records) == len(selected):
                break
        if len(records) != len(selected):
            _fail('FRAME_UNAVAILABLE', 'decoded frames missing requested PTS')
        with locked(task):
            # Re-validate against the current manifest, then merge-register (never a stale overwrite).
            manifest = read_json(task, 'manifest.json')
            current = manifest.get('assets', {}).get(asset_id) or {}
            if (current.get('sha256') != asset['sha256'] or current.get('path') != asset['path']
                    or file_hash(path) != asset['sha256']):
                _fail('ASSET_CHANGED', 'asset changed while frames were decoded')
            destinations = {p: _inside(task, records[p]['path'], exists=False) for p in selected}
            index_records = manifest.setdefault('frames', {})
            for p in selected:
                record, destination = records[p], destinations[p]
                if record['id'] in index_records:
                    registered = index_records[record['id']]
                    # The registered digest protects the original overview, not a
                    # fresh RGB conversion of the same asset and PTS.
                    if (not isinstance(registered, dict) or any(registered.get(k) != record[k] for k in
                            ('id', 'asset_hash', 'pts', 'time_base', 'path', 'width', 'height', 'display_scale'))
                            or not destination.is_file() or file_hash(destination) != registered.get('sha256')):
                        _fail('ASSET_CHANGED', 'registered evidence PNG is missing or changed')
                    # Identical asset bytes may be registered under another role.
                    records[p] = {**registered, 'asset_id': asset_id}
                elif destination.exists() and (not destination.is_file() or file_hash(destination) != record['sha256']):
                    _fail('ASSET_CHANGED', 'unregistered evidence PNG differs from decoded source')
            linked = []
            try:
                for p in selected:
                    if not destinations[p].exists():
                        os.link(staged[p], destinations[p])
                        linked.append(destinations[p])
                for p in selected:
                    index_records[records[p]['id']] = records[p]
                atomic_json(task, 'manifest.json', manifest)
            except BaseException:
                for created in linked:  # Only files this call published; still under the lock.
                    created.unlink(missing_ok=True)
                raise
    finally:
        for temporary in staged.values():
            temporary.unlink(missing_ok=True)
    return {'frames': [records[p] for p in selected], 'frame_ids': [records[p]['id'] for p in selected],
            'remaining_pts': remaining, 'batch_limit': 32, 'asset_id': asset_id}
