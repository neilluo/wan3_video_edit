"""One cancellable in-process Bailian request, without retry or repair."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib
import json
import logging
import math
import os
import re
import sys
import struct
import time

from video_object_edit.adapters.model_client import ModelRequest, ModelResult
from video_object_edit.adapters.model_identity import MODEL_VERIFICATION_VERSION, verify_model_identity
from video_object_edit.contracts import VideoEditError, non_secret
from video_object_edit.engine.configuration import llm_config_from_dict, llm_parameters
from video_object_edit.storage import state

_monotonic = time.monotonic

LLM_SCHEMA = 'video-edit-llm/1'
LLM_MODEL = 'qwen4-max'
LLM_REGIONS = frozenset({'cn-beijing', 'ap-southeast-1'})
LLM_PARAMETERS = {
    'edit_intent': {'output_limit': 512, 'timeout_seconds': 90, 'temperature': 0,
                    'enable_thinking': False, 'response_format': 'json_schema'},
    'edit_understanding': {'output_limit': 4096, 'timeout_seconds': 120, 'temperature': 0,
                           'enable_thinking': False, 'response_format': 'json_schema'},
    'TEST_RESPONDER': {'output_limit': 2048, 'timeout_seconds': 120, 'temperature': 0,
                       'enable_thinking': False, 'response_format': 'json_schema'},
}
_PROVIDER = 'dashscope-bailian'
_DEPENDENCIES = ('openai', 'httpx', 'pycares')


def normalize_bailian_config(data):
    """Pure DashScope chat config rules; no key lookup, SDK import or network."""
    fields = {'schema_version', 'model', 'region', 'workspace_id', 'api_key_env'}
    if (not isinstance(data, dict) or set(data) != fields
            or any(type(data[k]) is not str for k in fields)
            or data['schema_version'] != LLM_SCHEMA or data['model'] != LLM_MODEL
            or data['region'] not in LLM_REGIONS
            or not isinstance(data['workspace_id'], str)
            or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,62}', data['workspace_id'])
            or not isinstance(data['api_key_env'], str)
            or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,127}', data['api_key_env'])
            or re.fullmatch(r'[0-9a-fA-F]{64}', data['api_key_env'])):
        raise VideoEditError('LLM_CONFIG_INVALID', 'llm.toml 需要严格 schema、指定模型、区域、显式业务空间及凭据环境变量名',
                             exit_code=3)
    endpoint = f'https://{data["workspace_id"]}.{data["region"]}.maas.aliyuncs.com/compatible-mode/v1'
    return {**data, 'base_url': endpoint, 'call_parameters': json.loads(json.dumps(LLM_PARAMETERS))}


def normalize_frozen_bailian_config(data: dict) -> dict:
    if data.get('model') == LLM_MODEL:
        return normalize_bailian_config(data)
    if data.get('model') != 'deepseek-v4.1-flash-1017':
        raise VideoEditError('LLM_CONFIG_INVALID', '冻结 LLM 模型不受支持', exit_code=3)
    snapshot = normalize_bailian_config({**data, 'model': LLM_MODEL})
    snapshot['model'] = data['model']
    snapshot['call_parameters'] = {
        'edit_intent': {'output_limit': 512, 'timeout_seconds': 90, 'temperature': 0,
                        'enable_thinking': False, 'response_format': 'json_schema'},
        'edit_understanding': {'output_limit': 4096, 'timeout_seconds': 120, 'temperature': 0,
                               'enable_thinking': False, 'response_format': 'json_object'},
        'TEST_RESPONDER': {'output_limit': 2048, 'timeout_seconds': 120, 'temperature': 0,
                           'enable_thinking': False, 'response_format': 'by_image'},
    }
    return snapshot


def dependency_status():
    """Report local importability only; never opens sockets or reads credentials."""
    result = {'python': sys.version_info >= (3, 12)}
    for name in _DEPENDENCIES:
        try:
            importlib.import_module(name)
            result[name] = True
        except Exception:
            result[name] = False
    return result


def _fail(code='VISION_PROTOCOL_ERROR'):
    raise VideoEditError(code, '百炼单次调用未通过严格校验；保留事实，不修正、自动重试或更换模型。')


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError('duplicate key')
        result[key] = value
    return result


def _constant(value):
    raise ValueError('non-finite number')


def _float(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError('non-finite number')
    return result


def strict_object(text):
    try:
        value = json.loads(text, object_pairs_hook=_pairs, parse_constant=_constant, parse_float=_float)
        if not isinstance(value, dict):
            raise ValueError('object required')
        return value
    except (TypeError, ValueError, UnicodeError):
        _fail()


def _counter(value):
    return value if type(value) is int and value >= 0 else None


def _identifier(value, key=None):
    if (not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value)
            or re.search(r'(?i)\bsk-|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\bLTAI[A-Za-z0-9]{8,}\b', value)
            or key and key in value):
        return None
    return value


def _remaining(deadline):
    remaining = deadline - _monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _dns_lookup(deadline):
    import pycares
    import socket

    loop = asyncio.get_running_loop()
    readers, writers = set(), set()
    closed = False
    timer = None

    def socket_state(fd, readable, writable):
        if closed:
            return
        if readable:
            loop.add_reader(fd, channel.process_fd, fd, pycares.ARES_SOCKET_BAD)
            readers.add(fd)
        else:
            loop.remove_reader(fd)
            readers.discard(fd)
        if writable:
            loop.add_writer(fd, channel.process_fd, pycares.ARES_SOCKET_BAD, fd)
            writers.add(fd)
        else:
            loop.remove_writer(fd)
            writers.discard(fd)

    channel = pycares.Channel(sock_state_cb=socket_state, event_thread=False, tries=1, timeout=_remaining(deadline))

    def tick():
        nonlocal timer
        if closed:
            return
        if _monotonic() >= deadline:
            channel.cancel()
            return
        channel.process_fd(pycares.ARES_SOCKET_BAD, pycares.ARES_SOCKET_BAD)
        remaining = deadline - _monotonic()
        if remaining > 0:
            timer = loop.call_later(min(1, remaining), tick)
        else:
            channel.cancel()

    async def lookup(host, port, *, family=0, type=0, proto=0, flags=0):
        _remaining(deadline)
        future = loop.create_future()
        def result(value, error):
            if future.done():
                return
            if error:
                future.set_exception(socket.gaierror(socket.EAI_NONAME, 'DNS lookup failed'))
            else:
                future.set_result([(n.family, n.socktype, n.protocol, '', n.addr) for n in value.nodes])
        channel.getaddrinfo(host, port, result, family=family, type=type, proto=proto, flags=flags)
        return await future

    def close():
        nonlocal closed
        closed = True
        channel.cancel()
        channel.close()
        if timer is not None:
            timer.cancel()
        for fd in readers:
            loop.remove_reader(fd)
        for fd in writers:
            loop.remove_writer(fd)

    timer = loop.call_later(min(1, _remaining(deadline)), tick)
    return lookup, close


def _tls_transport(ssl_context=None):
    import httpcore
    import httpx
    import ssl

    if ssl_context is not None and (not ssl_context.check_hostname or ssl_context.verify_mode != ssl.CERT_REQUIRED):
        raise ValueError('TLS verification is required')

    class OwnedStream(httpcore.AsyncNetworkStream):
        def __init__(self, stream):
            self.stream, self.closed = stream, False

        async def read(self, max_bytes, timeout=None):
            return await self.stream.read(max_bytes, timeout)

        async def write(self, buffer, timeout=None):
            await self.stream.write(buffer, timeout)

        def get_extra_info(self, info):
            return self.stream.get_extra_info(info)

        async def aclose(self):
            if not self.closed:
                self.closed = True
                await self.stream.aclose()

        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            try:
                self.stream = await self.stream.start_tls(ssl_context, server_hostname, timeout)
                return self
            except BaseException as error:
                try:
                    await self.aclose()
                finally:
                    raise error

    class OwnedBackend(httpcore.AsyncNetworkBackend):
        def __init__(self, backend):
            self.backend, self.streams = backend, []

        async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            raw = await self.backend.connect_tcp(host, port, timeout, local_address, socket_options)
            stream = OwnedStream(raw)
            self.streams.append(stream)
            return stream

        async def aclose(self):
            for stream in self.streams:
                await stream.aclose()

    class TLSTransport(httpx.AsyncHTTPTransport):
        def __init__(self):
            super().__init__(verify=ssl_context if ssl_context is not None else True, trust_env=False, retries=0)
            # HTTPX has no network_backend argument; adapt only this owned, locked-version pool.
            self.backend = OwnedBackend(self._pool._network_backend)
            self._pool._network_backend = self.backend

        async def aclose(self):
            try:
                await super().aclose()
            finally:
                await self.backend.aclose()

    return TLSTransport()


def _http_client(deadline, metrics, key):
    import httpx

    def limit(request):
        request.extensions['timeout'] = dict.fromkeys(('connect', 'read', 'write', 'pool'), _remaining(deadline))

    class DeadlineStream(httpx.AsyncByteStream):
        def __init__(self, stream, request):
            self.stream, self.request = stream, request

        async def __aiter__(self):
            chunks = self.stream.__aiter__()
            while True:
                limit(self.request)
                try:
                    async with asyncio.timeout(_remaining(deadline)):
                        chunk = await anext(chunks)
                except StopAsyncIteration:
                    break
                _remaining(deadline)
                yield chunk

        async def aclose(self):
            await self.stream.aclose()

    class DeadlineTransport(httpx.AsyncBaseTransport):
        def __init__(self):
            self.transport = _tls_transport()
            self.response = None

        async def handle_async_request(self, request):
            limit(request)
            request.stream = DeadlineStream(request.stream, request)
            response = await self.transport.handle_async_request(request)
            self.response = response
            metrics['request_id'] = _identifier(response.headers.get('x-request-id'), key)
            try:
                limit(request)
                response.stream = DeadlineStream(response.stream, request)
                return response
            except BaseException:
                await response.aclose()
                raise

        async def aclose(self):
            try:
                if self.response is not None:
                    await self.response.aclose()
            finally:
                await self.transport.aclose()

    return httpx.AsyncClient(verify=True, trust_env=False, follow_redirects=False,
                             transport=DeadlineTransport(), timeout=_remaining(deadline))


class _NoDetails(logging.Filter):
    def filter(self, record):
        return False


class BailianClient:
    def __init__(self, config, project, *, logger=None, sdk=None):
        self.config = llm_config_from_dict(config, project)
        self.model = self.config['snapshot']['model']
        self.logger = logger
        self.sdk = sdk

    def _credential_key(self):
        if self.sdk is not None:
            key = getattr(self.sdk, 'api_key', None)
        else:
            key = os.environ.get(self.config['snapshot']['api_key_env'])
        if isinstance(key, str) and key and not re.search(r'[\x00-\x20\x7f]', key):
            return key
        return None

    def precheck(self):
        """Local-only DashScope preflight; reports presence, never values or network."""
        snapshot = self.config['snapshot']
        dependencies = (dependency_status() if self.sdk is None else
                        {name: True for name in ('python', *_DEPENDENCIES)})
        credential_present = self._credential_key() is not None
        missing = [name for name, ok in dependencies.items() if not ok]
        if not credential_present:
            missing.append(snapshot['api_key_env'])
        if credential_present and not missing:
            error_code = message = None
        else:
            parts = []
            if not credential_present:
                parts.append(f'凭据环境变量 {snapshot["api_key_env"]} 未注入')
            unavailable = [name for name in missing if name != snapshot['api_key_env']]
            if unavailable:
                parts.append('运行依赖不可用: ' + ', '.join(unavailable))
            error_code = 'MISSING_API_KEY' if not credential_present else 'DEPENDENCY_UNAVAILABLE'
            message = 'DashScope/百炼预检未通过: ' + '；'.join(parts) + f'；配置来源 {self.config["source_path"]}'
        return {'provider': _PROVIDER,
                'configuration_status': 'NOT_READY' if missing else 'READY',
                'credential_present': credential_present, 'dependencies': dependencies,
                'network_checked': False, 'error_code': error_code, 'missing': missing,
                'message': message or 'DashScope/百炼聊天配置、运行依赖与凭据预检通过。'}

    def _precheck_guard(self):
        report = self.precheck()
        if report['configuration_status'] == 'READY':
            return
        code = report['error_code']
        raise VideoEditError(code, report['message'],
                             exit_code=4 if code == 'DEPENDENCY_UNAVAILABLE' else 2 if code == 'MISSING_API_KEY' else 3,
                             details={'provider': report['provider'], 'configuration_status': report['configuration_status'],
                                      'missing': report['missing'], 'network_checked': False})

    async def _request(self, kwargs, deadline, metrics, key):
        from openai import APIStatusError, APITimeoutError, AsyncOpenAI

        async def read(sdk):
            kwargs['timeout'] = _remaining(deadline)
            async with sdk.chat.completions.with_streaming_response.create(**kwargs) as raw:
                metrics['request_id'] = _identifier(raw.headers.get('x-request-id'), key)
                if raw.status_code != 200:
                    _fail('VISION_API_FAILED')
                body = bytearray()
                async for chunk in raw.iter_bytes():
                    _remaining(deadline)
                    if len(body) + len(chunk) > 2 * 1024 * 1024:
                        _fail('VISION_OUTPUT_LIMIT')
                    body.extend(chunk)
                _remaining(deadline)
                if key and key.encode() in body:
                    _fail()
                return bytes(body)

        started = _monotonic()
        try:
            async with asyncio.timeout(_remaining(deadline)):
                if self.sdk is not None:
                    return await read(self.sdk.with_options(max_retries=0, timeout=_remaining(deadline)))
                loop = asyncio.get_running_loop()
                previous_lookup = loop.getaddrinfo
                lookup, close_dns = _dns_lookup(deadline)
                loop.getaddrinfo = lookup
                try:
                    async with _http_client(deadline, metrics, key) as http:
                        async with AsyncOpenAI(api_key=key, base_url=self.config['snapshot']['base_url'],
                                               max_retries=0, timeout=_remaining(deadline), http_client=http) as sdk:
                            return await read(sdk)
                finally:
                    loop.getaddrinfo = previous_lookup
                    close_dns()
        except APIStatusError as error:
            candidate = error.request_id
            if candidate is None:
                candidate = error.response.headers.get('x-request-id')
            metrics['request_id'] = _identifier(candidate, key)
            _remaining(deadline)
            _fail('VISION_API_FAILED')
        except APITimeoutError:
            raise TimeoutError from None
        finally:
            metrics['http_wall_ms'] = round((_monotonic() - started) * 1000)

    def call(self, request: ModelRequest) -> ModelResult:
        started = _monotonic()
        if self.model != LLM_MODEL:
            raise VideoEditError('LLM_CONFIG_CHANGED', '旧模型冻结作业仅支持只读恢复；新在线分析请新建 Qwen4 作业。', exit_code=3)
        self._precheck_guard()
        expected = llm_parameters(self.config, request.role)
        deadline = started + expected['timeout_seconds']
        metrics = {'configured_model': self.model, 'max_output_tokens': expected['output_limit'],
                   'http_wall_ms': None, 'request_id': None, 'response_id': None,
                   'input_tokens': None, 'output_tokens': None, 'total_tokens': None,
                   'cache_tokens': None, 'thinking_tokens': None,
                   'image_count': 0, 'image_bytes': 0, 'image_bytes_per_image': [], 'image_base64_bytes': 0}
        succeeded = False
        try:
            if request.parameters != expected or not request.instructions or not isinstance(request.output_schema, dict):
                _fail('LLM_CONFIG_CHANGED')
            _remaining(deadline)
            binding = request.binding()
            non_secret([request.instructions, request.payload, request.output_schema, binding])
            text = state._json_bytes(request.payload).decode().strip()
            _remaining(deadline)
            if len(text) + len(request.instructions) > 32000:
                _fail('VISION_INPUT_LIMIT')
            if not isinstance(request.images, tuple):
                _fail('VISION_INPUT_INVALID')
            hashes = []
            for image in request.images:
                if not isinstance(image, bytes) or len(image) < 33:
                    _fail('VISION_INPUT_INVALID')
                if len(image) > 8 * 1024 * 1024:
                    _fail('VISION_INPUT_LIMIT')
                if not image.startswith(b'\x89PNG\r\n\x1a\n') or image[12:16] != b'IHDR':
                    _fail('VISION_INPUT_INVALID')
                width, height = struct.unpack('>II', image[16:24])
                if not width or not height or width * height > 32 * 1024 * 1024:
                    _fail('VISION_INPUT_LIMIT')
                import cv2
                import numpy as np
                decoded = cv2.imdecode(np.frombuffer(image, dtype=np.uint8), cv2.IMREAD_COLOR)
                if decoded is None or list(decoded.shape[:2][::-1]) != [width, height]:
                    _fail('VISION_INPUT_INVALID')
                hashes.append(hashlib.sha256(image).hexdigest())
                _remaining(deadline)
            if ((state.fingerprint(hashes) if hashes else None) != request.evidence_sha256):
                _fail('EVIDENCE_BINDING_MISMATCH')
            metrics.update(image_count=len(request.images), image_bytes=sum(map(len, request.images)),
                           image_bytes_per_image=[len(image) for image in request.images])
            content = [{'type': 'text', 'text': text}]
            for image in request.images:
                encoded = base64.b64encode(image).decode('ascii')
                metrics['image_base64_bytes'] += len(encoded)
                content.append({'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + encoded}})
            _remaining(deadline)
            fmt = {'type': 'json_schema', 'json_schema': {'name': request.role, 'strict': True,
                                                        'schema': request.output_schema}}
            kwargs = {'model': self.model, 'messages': [{'role': 'system', 'content': request.instructions},
                       {'role': 'user', 'content': content}], 'response_format': fmt,
                      'max_tokens': expected['output_limit'], 'temperature': expected['temperature'],
                      'extra_body': {'enable_thinking': False}, 'stream': False, 'tool_choice': 'none'}
            key = self._credential_key()
            if key is None:
                _fail('MISSING_API_KEY')
            for name in ('openai', 'openai._base_client', 'openai._client', 'httpx', 'httpcore',
                         'httpcore.connection', 'httpcore.http11', 'httpcore.http2', 'httpcore.proxy', 'httpcore.socks'):
                logger = logging.getLogger(name)
                if not any(isinstance(f, _NoDetails) for f in logger.filters):
                    logger.addFilter(_NoDetails())
            if self.logger:
                self.logger.emit('model_start', **binding, configured_model=self.model)
            _remaining(deadline)
            body = asyncio.run(self._request(kwargs, deadline, metrics, key))
            _remaining(deadline)
            response = strict_object(body)
            metrics['response_id'] = _identifier(response.get('id'), key)
            usage = response.get('usage')
            if isinstance(usage, dict):
                for field, source in (('input_tokens', 'prompt_tokens'), ('output_tokens', 'completion_tokens'),
                                      ('total_tokens', 'total_tokens')):
                    metrics[field] = _counter(usage.get(source))
                for field, detail, source in (('cache_tokens', 'prompt_tokens_details', 'cached_tokens'),
                                              ('thinking_tokens', 'completion_tokens_details', 'reasoning_tokens')):
                    details = usage.get(detail)
                    metrics[field] = _counter(details.get(source)) if isinstance(details, dict) else None
            identity = {'verification': MODEL_VERIFICATION_VERSION, 'config_fingerprint': self.config['fingerprint'],
                        'requested_model': self.model, 'declared_model': response.get('model'),
                        'response_id': metrics['response_id'], 'request_binding': binding,
                        'request_fingerprint': state.fingerprint(binding)}
            verify_model_identity(identity, self.model, binding=binding, config_fingerprint=self.config['fingerprint'])
            choices = response.get('choices')
            if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
                _fail()
            choice = choices[0]
            message = choice.get('message')
            if (choice.get('finish_reason') != 'stop' or not isinstance(message, dict)
                    or message.get('role') != 'assistant' or message.get('refusal') is not None
                    or message.get('tool_calls') not in (None, []) or message.get('function_call') is not None
                    or not isinstance(message.get('content'), str)
                    or message.get('reasoning_content') not in (None, '')):
                _fail()
            value = strict_object(message['content'])
            non_secret(value)
            _remaining(deadline)
            succeeded = True
            return ModelResult(value, metrics, {**binding, 'model_identity': identity})
        except TimeoutError:
            _fail('VISION_TIMEOUT')
        except VideoEditError:
            raise
        except Exception:
            if _monotonic() >= deadline:
                _fail('VISION_TIMEOUT')
            _fail('VISION_API_FAILED')
        finally:
            if self.logger:
                self.logger.emit('model_end', role=request.role, ok=succeeded, **metrics)
