"""Bound evidence preparation, independent of model transport and business instructions."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import stat
import struct

from video_object_edit.contracts import VideoEditError, non_secret
from video_object_edit.storage import state


def _fail(code='VISION_INPUT_INVALID'):
    raise VideoEditError(code, '附图或证据绑定无效；保留原记录。')


def image_bytes(path, expected, size=None):
    path = Path(path)
    try:
        fd = state._absolute_fd(path)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & stat.S_IWOTH:
                _fail()
            if info.st_size > 8 * 1024 * 1024:
                _fail('VISION_INPUT_LIMIT')
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                data = stream.read(8 * 1024 * 1024 + 1)
            after = os.fstat(fd)
            if (info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                _fail('EVIDENCE_BINDING_MISMATCH')
        finally:
            os.close(fd)
    except OSError:
        _fail()
    if hashlib.sha256(data).hexdigest() != expected:
        _fail('EVIDENCE_BINDING_MISMATCH')
    if not data.startswith(b'\x89PNG\r\n\x1a\n') or len(data) < 33:
        _fail()
    dimensions = list(struct.unpack('>II', data[16:24]))
    if not all(dimensions) or dimensions[0] * dimensions[1] > 32 * 1024 * 1024 or size is not None and dimensions != size:
        _fail('VISION_INPUT_LIMIT')
    import cv2
    import numpy as np
    if cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR) is None:
        _fail()
    return data


def _native_image_metadata(evidence: dict) -> list[dict]:
    if not isinstance(evidence, dict):
        _fail()
    images, frames = evidence.get('native_images'), evidence.get('frames')
    if (not isinstance(images, list) or not images or not isinstance(frames, list)
            or len(images) != len(frames)):
        _fail('EVIDENCE_BINDING_MISMATCH')
    for index, (image, frame) in enumerate(zip(images, frames)):
        if (not isinstance(image, dict)
                or set(image) != {'image_index', 'image_path', 'image_sha256', 'image_size'}
                or type(image['image_index']) is not int or image['image_index'] != index
                or not isinstance(image['image_path'], str) or not Path(image['image_path']).is_absolute()
                or not isinstance(image['image_sha256'], str)
                or not re.fullmatch('[0-9a-f]{64}', image['image_sha256'])
                or not isinstance(frame, dict)):
            _fail('EVIDENCE_BINDING_MISMATCH')
        size, original = image['image_size'], frame.get('original_size')
        if any(not isinstance(value, list) or len(value) != 2
               or any(type(n) is not int or n <= 0 for n in value) for value in (size, original)):
            _fail('EVIDENCE_BINDING_MISMATCH')
        mapping = frame.get('mapping')
        rect = mapping.get('native_rect') if isinstance(mapping, dict) else None
        if (not isinstance(rect, list) or len(rect) != 4 or any(type(n) is not int for n in rect)
                or not 0 <= rect[0] < rect[2] <= original[0]
                or not 0 <= rect[1] < rect[3] <= original[1]
                or size != [rect[2] - rect[0], rect[3] - rect[1]]):
            _fail('EVIDENCE_BINDING_MISMATCH')
    if state.fingerprint([image['image_sha256'] for image in images]) != evidence.get('images_sha256'):
        _fail('EVIDENCE_BINDING_MISMATCH')
    return images


def evidence_images(evidence: dict) -> tuple[bytes, ...]:
    return tuple(image_bytes(image['image_path'], image['image_sha256'], image['image_size'])
                 for image in _native_image_metadata(evidence))


def prepare_evidence(role, payload, evidence):
    required = {'image_path', 'image_sha256', 'image_size', 'frames', 'coverage', 'context'}
    if (role != 'edit_understanding' or not isinstance(payload, dict) or not isinstance(evidence, dict)
            or not required <= evidence.keys()):
        _fail()
    images = _native_image_metadata(evidence)
    ids = []
    for frame in evidence['frames']:
        fid = frame.get('frame_id')
        if fid is not None:
            if not isinstance(fid, str) or not fid:
                _fail()
            ids.append(fid)
        else:
            context = evidence['context']
            assets = context.get('assets') if isinstance(context, dict) else None
            asset = assets.get(frame.get('asset_id')) if isinstance(assets, dict) else None
            sha = frame.get('asset_sha256')
            if (not isinstance(asset, dict) or asset.get('kind') != 'image'
                    or not isinstance(sha, str) or not re.fullmatch('[0-9a-f]{64}', sha)
                    or asset.get('sha256') != sha or frame.get('pts') is not None
                    or frame.get('time_base') is not None or frame.get('elapsed_seconds') is not None):
                _fail()
    if not ids or not isinstance(evidence['coverage'], dict) or not isinstance(evidence['context'], (dict, str)):
        _fail()
    fields = {'asset_id', 'frame_id', 'pts', 'time_base', 'elapsed_seconds', 'region',
              'original_size', 'pixel_source'}
    frames = []
    for image, frame in zip(images, evidence['frames']):
        width, height = image['image_size']
        frames.append({**{k: v for k, v in frame.items()
                          if k in fields or (k == 'asset_sha256' and not frame.get('frame_id'))},
                       'mapping': {'native_rect': frame['mapping']['native_rect'],
                                   'image_index': image['image_index'], 'image_rect': [0, 0, width, height],
                                   'scale': [1, 1], 'coordinates': 'half-open pixel bounds; native to image'}})
    body = {'role': role, 'payload': payload,
            'images': [{k: image[k] for k in ('image_index', 'image_size')} for image in images],
            'images_sha256': evidence['images_sha256'], 'frames': frames,
            'coverage': evidence['coverage'], 'context': evidence['context']}
    non_secret(body)
    return body
