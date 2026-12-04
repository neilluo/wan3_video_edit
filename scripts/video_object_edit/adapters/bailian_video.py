"""Bailian video HTTP/OSS transport; no task state, submission retry or chat SDK."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import urljoin, urlsplit
import uuid

from video_object_edit.contracts import VideoEditError
from video_object_edit.storage import state


def _fail(code, message='百炼视频通信未通过校验；不得据此重发生成请求。', exit_code=4):
    raise VideoEditError(code, message, exit_code=exit_code)


def _url(url, hosts, *, path=None, query=False):
    try:
        parsed = urlsplit(url)
        valid = (parsed.scheme == 'https' and parsed.hostname in hosts and parsed.port in (None, 443)
                 and not parsed.username and not parsed.password and not parsed.fragment
                 and (query or not parsed.query) and (path is None or parsed.path.rstrip('/') == path)
                 and '\\' not in url and not re.search(r'[\x00-\x20]', url)
                 and not re.search(r'(?i)%2e|%2f|%5c', parsed.path) and '..' not in parsed.path.split('/'))
    except (TypeError, ValueError):
        valid = False
    if not valid:
        _fail('ENDPOINT_NOT_VERIFIED', exit_code=3)
    return parsed


def _inference_base(wan, pair):
    if wan.get('endpoint_profile') == 'workspace':
        workspace = wan.get('workspace_id')
        if not isinstance(workspace, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,62}', workspace):
            _fail('ENDPOINT_NOT_VERIFIED', exit_code=3)
        host = pair['workspace_host'].format(workspace_id=workspace)
    elif wan.get('endpoint_profile') == 'legacy' and pair.get('legacy_host'):
        host = pair['legacy_host']
    else:
        _fail('ENDPOINT_NOT_VERIFIED', exit_code=3)
    _url(wan['inference_base_url'], {host}, path=pair['base_path'])
    return wan['inference_base_url'].rstrip('/'), host


class _NoDetails(logging.Filter):
    def filter(self, record):
        return False


def create_client():
    import httpx
    for name in ('httpx', 'httpcore', 'httpcore.connection', 'httpcore.http11', 'httpcore.http2',
                 'httpcore.proxy', 'httpcore.socks'):
        logging.getLogger(name).addFilter(_NoDetails())
    return httpx.Client(verify=True, trust_env=False, follow_redirects=False,
                        transport=httpx.HTTPTransport(verify=True, retries=0), timeout=60)


def key_from_env(ref):
    env = ref.get('env') if isinstance(ref, dict) else None
    if not isinstance(env, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', env):
        _fail('CONFIG_INVALID')
    key = os.environ.get(env)
    if not key or re.search(r'[\x00-\x20\x7f]', key):
        _fail('MISSING_API_KEY', '凭据仅由运行环境注入；不要粘贴密钥。', 3)
    return key


def _contains_key(value, key):
    if isinstance(value, dict):
        return any(_contains_key(v, key) for v in value.values())
    if isinstance(value, list):
        return any(_contains_key(v, key) for v in value)
    return isinstance(value, str) and key in value


def _float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError('non-finite')
    return value


def _json_bytes(content, key, code):
    try:
        if not content or len(content) > 1024 * 1024:
            raise ValueError('size')
        body = json.loads(content, object_pairs_hook=state._pairs, parse_constant=state._bad_constant, parse_float=_float)
        if not isinstance(body, dict) or _contains_key(body, key):
            raise ValueError('object/reflection')
        return body
    except (TypeError, ValueError, UnicodeError):
        _fail(code)


def _response(response, key, code):
    if response.status_code != 200:
        _fail(code)
    return _json_bytes(response.content, key, code)


def _upload_host(pair, host):
    try:
        hostname = urlsplit(host).hostname
        label, _, domain = hostname.partition('.')
        valid = (re.fullmatch(r'[a-z0-9][a-z0-9-]{1,61}[a-z0-9]', label)
                 and domain in {str(v).lower() for v in pair.get('upload_service_domains', ())}
                 and (not pair.get('upload_hosts') or hostname in pair['upload_hosts']))
    except (TypeError, ValueError, AttributeError):
        valid = False
    if not valid:
        _fail('ENDPOINT_NOT_VERIFIED', exit_code=3)
    _url(host, {hostname}, path='')
    return 'https://' + hostname


def upload_asset(client, path, asset, cfg, pair, key):
    wan = cfg['wan']
    url = wan['upload_base_url'].rstrip('/') + '/uploads'
    _url(url, {pair['policy_host']}, path=pair['base_path'] + '/uploads')
    body = _response(client.get(url, headers={'Authorization': 'Bearer ' + key},
                               params={'action': 'getPolicy', 'model': wan['model']}, timeout=60), key, 'UPLOAD_FAILED')
    data = body.get('data')
    try:
        host = _upload_host(pair, data['upload_host'])
        expiry = float(data['expire_in_seconds'])
        directory = data['upload_dir']
        maximum = float(data['max_file_size_mb'])
        valid = (data.get('x_oss_object_acl') == 'private' and data.get('x_oss_forbid_overwrite') == 'true'
                 and isinstance(directory, str) and directory.startswith('dashscope-instant/')
                 and re.fullmatch(r'[A-Za-z0-9_/-]+', directory) and '..' not in directory.split('/')
                 and math.isfinite(expiry) and 0 < expiry <= 3600 and math.isfinite(maximum) and maximum > 0
                 and all(isinstance(data[k], str) and data[k] for k in ('oss_access_key_id', 'signature', 'policy')))
    except (TypeError, ValueError, KeyError, AttributeError):
        valid = False
    if not valid:
        _fail('UPLOAD_FAILED')
    valid_until = time.monotonic() + expiry
    path = Path(path)
    limit = min(100 if asset['kind'] == 'video' else 20, maximum) * 1024 * 1024
    suffix = path.suffix.lower()
    if suffix not in ({'.mp4'} if asset['kind'] == 'video' else {'.jpg', '.jpeg', '.png'}):
        _fail('ASSET_INVALID')
    object_key = directory.rstrip('/') + '/' + uuid.uuid4().hex + suffix
    fields = {'OSSAccessKeyId': (None, data['oss_access_key_id']), 'Signature': (None, data['signature']),
              'policy': (None, data['policy']), 'x-oss-object-acl': (None, 'private'),
              'x-oss-forbid-overwrite': (None, 'true'), 'key': (None, object_key), 'success_action_status': (None, '200')}
    fd = state._absolute_fd(path)
    with os.fdopen(fd, 'rb') as stream:
        if not 0 < os.fstat(stream.fileno()).st_size <= limit:
            _fail('UPLOAD_FAILED')
        if hashlib.file_digest(stream, 'sha256').hexdigest() != asset['sha256']:
            _fail('ASSET_CHANGED', exit_code=3)
        stream.seek(0)
        if time.monotonic() >= valid_until:
            _fail('UPLOAD_FAILED')
        fields['file'] = (object_key.rsplit('/', 1)[1], stream)
        client.cookies.clear()
        if client.post(host, files=fields, timeout=180).status_code != 200:
            _fail('UPLOAD_FAILED')
    return 'oss://' + object_key


def provider_id(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]{0,127}', value) is not None


def submit_video(client, cfg, pair, wire, key):
    base, host = _inference_base(cfg['wan'], pair)
    path = pair['base_path'] + '/services/aigc/video-generation/video-synthesis'
    url = base + '/services/aigc/video-generation/video-synthesis'
    _url(url, {host}, path=path)
    body = _response(client.post(url, json=wire, timeout=120, headers={'Authorization': 'Bearer ' + key,
                     'X-DashScope-Async': 'enable', 'X-DashScope-OssResourceResolve': 'enable'}), key, 'SUBMISSION_UNKNOWN')
    output = body.get('output')
    if not isinstance(output, dict) or not provider_id(output.get('task_id')):
        _fail('SUBMISSION_UNKNOWN', exit_code=5)
    return output['task_id']


class ObservationTimeout(Exception):
    pass


def remaining(deadline, maximum=60):
    value = deadline - time.monotonic()
    if value <= 0:
        raise ObservationTimeout
    return min(maximum, value)


def query_task(client, wan, pair, provider, key, *, timeout=60, deadline=None):
    if not provider_id(provider):
        _fail('SUBMISSION_UNKNOWN', exit_code=5)
    base, host = _inference_base(wan, pair)
    url = base + '/tasks/' + provider
    _url(url, {host}, path=pair['base_path'] + '/tasks/' + provider)
    deadline = time.monotonic() + timeout if deadline is None else deadline
    content = bytearray()
    with client.stream('GET', url, headers={'Authorization': 'Bearer ' + key, 'Accept-Encoding': 'identity'},
                       timeout=remaining(deadline, timeout)) as response:
        if response.status_code != 200 or response.headers.get('content-encoding', 'identity').lower() != 'identity':
            _fail('QUERY_FAILED')
        declared = response.headers.get('content-length')
        if declared is not None and (not re.fullmatch(r'[0-9]{1,10}', declared) or not 0 < int(declared) <= 1024 * 1024):
            _fail('QUERY_FAILED')
        chunks = iter(response.iter_bytes())
        while True:
            response.request.extensions.setdefault('timeout', {})['read'] = remaining(deadline, timeout)
            try:
                chunk = next(chunks)
            except StopIteration:
                break
            remaining(deadline)
            if len(content) + len(chunk) > 1024 * 1024:
                _fail('QUERY_FAILED')
            content.extend(chunk)
    body = _json_bytes(content, key, 'QUERY_FAILED')
    output = body.get('output')
    if (not isinstance(output, dict) or output.get('task_id') != provider
            or output.get('task_status') not in {'PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED', 'CANCELED', 'UNKNOWN'}):
        _fail('QUERY_FAILED')
    return body


def download_hop(client, url, hosts, parent, deadline, maximum):
    _url(url, hosts, query=True)
    temporary = None
    try:
        client.cookies.clear()
        with client.stream('GET', url, timeout=remaining(deadline, 180)) as response:
            remaining(deadline)
            status = response.status_code
            if status in {301, 302, 303, 307, 308}:
                return {'status': status, 'url': urljoin(url, response.headers.get('location', ''))}
            if status != 200:
                return {'status': status}
            if (response.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'video/mp4'
                    or response.headers.get('content-encoding', 'identity').lower() != 'identity'):
                return {'status': 415}
            declared = response.headers.get('content-length')
            if declared is not None:
                digits = declared.lstrip('0')
                if len(digits) > len(str(maximum)) or not re.fullmatch(r'[0-9]+', digits) or not 0 < int(digits) <= maximum:
                    _fail('DOWNLOAD_INVALID')
                declared = int(digits)
            fd, name = tempfile.mkstemp(prefix='.wan-', suffix='.mp4', dir=parent)
            temporary = Path(name)
            size = 0
            with os.fdopen(fd, 'wb') as stream:
                chunks = iter(response.iter_bytes())
                while True:
                    response.request.extensions.setdefault('timeout', {})['read'] = remaining(deadline, 180)
                    try:
                        chunk = next(chunks)
                    except StopIteration:
                        break
                    remaining(deadline)
                    size += len(chunk)
                    if size > maximum:
                        _fail('DOWNLOAD_INVALID')
                    stream.write(chunk)
                if size == 0 or declared is not None and size != declared:
                    _fail('DOWNLOAD_INVALID')
                stream.flush()
                os.fsync(stream.fileno())
            remaining(deadline)
            result = {'status': 200, 'temporary': temporary}
            temporary = None
            return result
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
