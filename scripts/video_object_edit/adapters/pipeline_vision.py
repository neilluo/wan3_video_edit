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
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & stat.S_IWOTH
                    or info.st_size > 8 * 1024 * 1024):
                _fail()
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


def prepare_evidence(role, payload, evidence):
    required = {'image_path', 'image_sha256', 'image_size', 'frames', 'coverage', 'context'}
    if (role != 'edit_understanding' or not isinstance(payload, dict) or not isinstance(evidence, dict)
            or not required <= evidence.keys() or not isinstance(evidence['frames'], list) or not evidence['frames']):
        _fail()
    size = evidence['image_size']
    if not isinstance(size, list) or len(size) != 2 or any(type(n) is not int or n <= 0 for n in size):
        _fail()
    ids = []
    for frame in evidence['frames']:
        if isinstance(frame, str) and frame:
            ids.append(frame)
        elif isinstance(frame, dict):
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
        else:
            _fail()
    if not ids or not isinstance(evidence['coverage'], dict) or not isinstance(evidence['context'], (dict, str)):
        _fail()
    fields = {'asset_id', 'frame_id', 'pts', 'time_base', 'elapsed_seconds', 'region',
              'original_size', 'mapping', 'pixel_source'}
    frames = [{k: v for k, v in f.items() if k in fields or (k == 'asset_sha256' and not f.get('frame_id'))}
              if isinstance(f, dict) else f for f in evidence['frames']]
    body = {'role': role, 'payload': payload, 'image_size': size, 'frames': frames,
            'coverage': evidence['coverage'], 'context': evidence['context']}
    non_secret(body)
    return body
