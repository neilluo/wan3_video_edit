"""Generation configuration selection, binding and local publication."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import tomllib
from urllib.parse import urlsplit
import uuid

from video_object_edit.engine.runtime import _absolute, _error, _module

PLUGIN = Path(__file__).resolve().parents[3]
SECRET_NAME = re.compile(r'api[_-]?key(?!_env)|token|authorization|password|secret|signature', re.I)


def _reject_secrets(data):
    if isinstance(data, dict):
        for key, value in data.items():
            if SECRET_NAME.search(str(key)) and key not in {'api_key_env'}:
                _error('SECRET_FIELD_FORBIDDEN', f'配置不接受秘密字段: {key}')
            _reject_secrets(value)
    elif isinstance(data, list):
        for value in data:
            _reject_secrets(value)


_CONFIG_LIMIT = 8 * 1024 * 1024
_VALIDATED_CONFIG_SCHEMA = 'video-edit-validated-config/1.0'
_CONFIGURATION_REPORT_SCHEMA = 'video-edit-configuration-report/1.0'
_SHA256 = re.compile(r'[0-9a-f]{64}')


def _llm_snapshot(data):
    snapshot = _module('video_object_edit.adapters.bailian').normalize_bailian_config(data)
    _reject_secrets(data)
    _module('video_object_edit.contracts').non_secret(data, _environment=False)
    return snapshot


def llm_config_from_dict(record, project):
    fields = {'schema_version', 'source_path', 'source_file_sha256', 'snapshot', 'fingerprint'}
    if not isinstance(record, dict) or set(record) != fields or record['schema_version'] != 'video-edit-frozen-llm/1':
        _error('LLM_CONFIG_INVALID', '冻结 LLM 配置字段或版本无效', 3)
    source = _config_path(record['source_path'])
    if source != _config_path(Path(project) / '.video-edit' / 'llm.toml'):
        _error('LLM_CONFIG_INVALID', '冻结 LLM 配置来源不属于本项目', 3)
    _sha(record['source_file_sha256'], 'source_file_sha256')
    snapshot = record['snapshot']
    if not isinstance(snapshot, dict) or set(snapshot) != {'schema_version', 'model', 'region', 'workspace_id',
                                                          'api_key_env', 'base_url', 'call_parameters'}:
        _error('LLM_CONFIG_INVALID', '冻结 LLM 有效配置字段无效', 3)
    data = {k: v for k, v in snapshot.items() if k not in {'base_url', 'call_parameters'}}
    expected = _module('video_object_edit.adapters.bailian').normalize_frozen_bailian_config(data)
    _reject_secrets(data)
    _module('video_object_edit.contracts').non_secret(data, _environment=False)
    if snapshot != expected or record['fingerprint'] != _config_fingerprint({k: v for k, v in record.items() if k != 'fingerprint'}):
        _error('LLM_CONFIG_CHANGED', '冻结配置、调用参数或指纹改变；请新建分析', 3)
    return record


def frozen_llm_config(project, job_root, *, create=False):
    source = _config_path(Path(project) / '.video-edit' / 'llm.toml')
    path = _config_path(Path(job_root) / 'llm-config.json')
    payload = _config_bytes(path, optional=True)
    if payload is not None:
        return llm_config_from_dict(_config_json(payload), project)
    if not create:
        _error('LLM_CONFIG_REQUIRED', '作业缺少冻结 LLM 配置；不能迁移旧推理作业，请新建分析', 3)
    raw = _config_bytes(source, optional=True)
    if raw is None:
        _error('LLM_CONFIG_REQUIRED', '请按非秘密模板显式配置项目 .video-edit/llm.toml；不猜业务空间', 3)
    try:
        source_text = raw.decode('utf-8')
    except UnicodeError:
        _error('LLM_CONFIG_INVALID', 'LLM 配置须为 UTF-8 TOML', 3)
    _module('video_object_edit.contracts').non_secret(source_text, _environment=False)
    if re.search(r'(?i)\bsk-[A-Za-z0-9_-]+|\b(?:api_key|authorization|password|secret)\s*[=:]', source_text):
        _error('SECRET_FIELD_FORBIDDEN', 'LLM 源配置包括注释也不能含凭据；不保存源哈希', 3)
    snapshot = _llm_snapshot(_config_toml(raw))
    record = {'schema_version': 'video-edit-frozen-llm/1', 'source_path': str(source),
              'source_file_sha256': hashlib.sha256(raw).hexdigest(), 'snapshot': snapshot}
    record['fingerprint'] = _config_fingerprint(record)
    if _config_bytes(source) != raw:
        _error('LLM_CONFIG_CHANGED', '首次调用前 LLM 配置源发生变化', 3)
    _module('video_object_edit.storage.state').atomic_json(str(job_root), path.name, record, create_only=True)
    return llm_config_from_dict(record, project)


def resolve_llm_config(project) -> dict:
    """Read-only source view for precheck; never publishes job or frozen records."""
    project = _absolute(project, exists=True, directory=True)
    source = _config_path(project / '.video-edit' / 'llm.toml')
    if not source.parent.is_dir():
        _llm_config_missing(source)
    raw = _config_bytes(source, optional=True)
    if raw is None:
        _llm_config_missing(source)
    try:
        source_text = raw.decode('utf-8')
    except UnicodeError:
        _error('LLM_CONFIG_INVALID', 'LLM 配置须为 UTF-8 TOML', 3)
    _module('video_object_edit.contracts').non_secret(source_text, _environment=False)
    if re.search(r'(?i)\bsk-[A-Za-z0-9_-]+|\b(?:api_key|authorization|password|secret)\s*[=:]', source_text):
        _error('SECRET_FIELD_FORBIDDEN', 'LLM 源配置包括注释也不能含凭据；不保存源哈希', 3)
    snapshot = _llm_snapshot(_config_toml(raw))
    record = {'schema_version': 'video-edit-frozen-llm/1', 'source_path': str(source),
              'source_file_sha256': hashlib.sha256(raw).hexdigest(), 'snapshot': snapshot}
    record['fingerprint'] = _config_fingerprint(record)
    if _config_bytes(source) != raw:
        _error('LLM_CONFIG_CHANGED', '读取期间 LLM 配置源发生变化', 3)
    return llm_config_from_dict(record, project)


def _llm_config_missing(source):
    _error('LLM_CONFIG_REQUIRED',
           f'DashScope/百炼聊天配置缺失: {source}；需显式填写 workspace_id、region、api_key_env，不猜业务空间',
           3, {'provider': 'dashscope-bailian', 'source_path': str(source), 'missing': ['llm.toml'],
               'required_fields': ['workspace_id', 'region', 'api_key_env']})


def llm_parameters(config, role):
    return dict(config['snapshot']['call_parameters'][role])


def _config_path(value) -> Path:
    if not isinstance(value, (str, Path)):
        _error('UNSAFE_PATH', '配置路径须为绝对路径字符串或 Path')
    path = _absolute(value)
    _module('video_object_edit.storage.state')._task_path(str(path))
    return path


def _bounded_fd_bytes(fd: int) -> bytes:
    before = os.fstat(fd)
    if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or
            before.st_size > _CONFIG_LIMIT):
        _error('CONFIG_INVALID', '配置记录必须为不超过 8MB 的非硬链接普通文件')
    with os.fdopen(os.dup(fd), 'rb') as stream:
        payload = stream.read(_CONFIG_LIMIT + 1)
    after = os.fstat(fd)
    if (len(payload) > _CONFIG_LIMIT or len(payload) != before.st_size or
            (before.st_size, before.st_mtime_ns, before.st_ctime_ns) !=
            (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
        _error('CONFIG_SOURCE_CHANGED', '读取期间配置记录发生变化', 3)
    return payload


def _config_bytes(path: Path, *, optional=False) -> bytes | None:
    path = _config_path(path)
    state = _module('video_object_edit.storage.state')
    directory = fd = None
    try:
        directory = state._absolute_fd(str(path.parent), directory=True)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=directory)
        return _bounded_fd_bytes(fd)
    except FileNotFoundError:
        if optional:
            return None
        _error('CONFIG_REQUIRED', f'配置记录不存在: {path}；请先运行 configure', 3,
               {'source_path': str(path), 'next_action': 'CONFIGURE_REQUIRED'})
    except OSError as exc:
        raise state._io_error(exc) from None
    finally:
        if fd is not None:
            os.close(fd)
        if directory is not None:
            os.close(directory)


def _config_json(payload: bytes) -> dict:
    try:
        state = _module('video_object_edit.storage.state')
        data = json.loads(payload.decode('utf-8'), object_pairs_hook=state._pairs,
                          parse_constant=state._bad_constant)
        if not isinstance(data, dict):
            raise ValueError('object required')
    except (ValueError, UnicodeError, TypeError):
        _error('CONFIG_INVALID', '配置记录须为字段唯一、有限数值的 JSON 对象')
    _reject_secrets(data)
    _module('video_object_edit.contracts').non_secret(data, _environment=False)
    return data


def _config_json_bytes(data: dict) -> bytes:
    _reject_secrets(data)
    _module('video_object_edit.contracts').non_secret(data, _environment=False)
    try:
        return (json.dumps(data, sort_keys=True, separators=(',', ':'),
                           ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')
    except (TypeError, ValueError, UnicodeError):
        _error('CONFIG_INVALID', '配置记录须为有限、非秘密的 JSON 对象')


def _config_fingerprint(data: dict) -> str:
    return hashlib.sha256(_config_json_bytes(data).rstrip(b'\n')).hexdigest()


def _config_toml(payload: bytes) -> dict:
    try:
        return tomllib.loads(payload.decode('utf-8'))
    except (tomllib.TOMLDecodeError, UnicodeError):
        _error('CONFIG_INVALID', 'TOML 无效；不输出配置原文')


def select_config_path(project: Path, explicit_path: Path | None = None) -> Path:
    """Select once; a missing explicit file never falls back to another file."""
    project = _absolute(project, exists=True, directory=True)
    selected = _config_path(explicit_path if explicit_path is not None else
                            project / '.video-edit' / 'config.toml')
    if selected == PLUGIN / 'config' / 'wan.example.toml':
        _error('CONFIG_REQUIRED', '正式生成不能使用发布模板；请先运行 configure', 3,
               {'source_path': str(selected), 'next_action': 'CONFIGURE_REQUIRED'})
    if selected.exists():
        if not selected.is_file():
            _error('CONFIG_INVALID', f'配置路径不是普通文件: {selected}')
        return selected
    if explicit_path is not None:
        _error('CONFIG_REQUIRED', f'显式配置不存在: {selected}；请先运行 configure', 3,
               {'source_path': str(selected), 'next_action': 'CONFIGURE_REQUIRED'})
    legacy = _config_path(project / '.video-edit' / 'wan.toml')
    migration = legacy.exists()
    code = 'CONFIG_MIGRATION_REQUIRED' if migration else 'CONFIG_REQUIRED'
    message = '发现旧 wan.toml，需要显式迁移' if migration else '缺少正式生成配置'
    _error(code, f'{message}: {selected}；请先运行 configure', 3,
           {'source_path': str(selected), 'legacy_path': str(legacy) if migration else None,
            'next_action': 'CONFIGURE_REQUIRED'})


def _validate_generation_fields(config: dict) -> None:
    """Validate a complete configuration without filling defaults or loading assets."""
    if (not isinstance(config, dict) or set(config) != {'schema_version', 'wan', 'audio'} or
            config['schema_version'] != 'video-edit-config/1.0'):
        _error('CONFIG_INVALID', '配置 schema_version/字段无效')
    sections = {
        'wan': {'region': str, 'workspace_id': str, 'account_id': str, 'api_key_env': str,
                'inference_base_url': str, 'upload_base_url': str, 'endpoint_profile': str,
                'model': str, 'resolution': str, 'ratio': str, 'duration': int, 'audio': bool,
                'prompt_extend': bool, 'watermark': bool, 'seed': int},
        'audio': {'use_wan_audio': bool},
    }
    for section, fields in sections.items():
        values = config[section]
        if not isinstance(values, dict) or set(values) != set(fields):
            _error('CONFIG_INVALID', f'配置字段不完整或包含未知字段: {section}')
        if any(type(values[key]) is not expected for key, expected in fields.items()):
            _error('CONFIG_INVALID', f'配置类型无效: {section}')
    _reject_secrets(config)
    _module('video_object_edit.contracts').non_secret(config, _environment=False)
    wan = config['wan']
    if wan['audio'] != config['audio']['use_wan_audio']:
        _error('CONFIG_INVALID', '配置派生音频字段不一致')
    allowed = {'model': {'wan3.0-video', 'wan3.0-video-prime', 'happywan', 'happywan-prime'},
               'resolution': {'480P', '720P', '1080P'}, 'endpoint_profile': {'workspace', 'legacy'},
               'ratio': {'adaptive', '16:9', '9:16', '1:1', '4:3', '3:4'}}
    if any(wan[key] not in values for key, values in allowed.items()):
        _error('CONFIG_INVALID', '模型、清晰度、画幅或入口档无效')
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', wan['api_key_env']):
        _error('CONFIG_INVALID', 'api_key_env 必须是环境变量名')
    minimum, maximum = (2, 45) if wan['model'] in {'happywan', 'happywan-prime'} else (1, 15)
    if wan['duration'] != -1 and not minimum <= wan['duration'] <= maximum:
        _error('CONFIG_INVALID', f'duration 必须为 -1 或 {minimum}–{maximum} 秒')
    if not 0 <= wan['seed'] <= 2147483647:
        _error('CONFIG_INVALID', 'seed 超出允许范围')


def _normalize_config(selected: dict, *, overrides=None) -> dict:
    """Internal initialization merge; callers must select a real source first."""
    defaults = _config_toml(_config_bytes(PLUGIN / 'config' / 'wan.example.toml'))
    config = json.loads(json.dumps(defaults))
    for patch in (selected, overrides if overrides is not None else {}):
        if not isinstance(patch, dict):
            _error('CONFIG_INVALID', '配置必须为对象')
        _reject_secrets(patch)
        for key, value in patch.items():
            if key not in defaults:
                _error('CONFIG_INVALID', f'未知配置字段: {key}')
            if isinstance(defaults[key], dict):
                if not isinstance(value, dict) or set(value) - set(defaults[key]):
                    _error('CONFIG_INVALID', f'未知配置字段或类型: {key}')
                config[key].update(value)
            else:
                config[key] = value
    config['wan']['audio'] = config['audio']['use_wan_audio']
    _validate_generation_fields(config)
    wan = config['wan']
    for key in ('inference_base_url', 'upload_base_url'):
        url = wan[key]
        if not url:
            continue
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            _error('ENDPOINT_INVALID', '入口 URL 无效')
        if parsed.scheme != 'https' or parsed.username or parsed.password or parsed.query or parsed.fragment:
            _error('ENDPOINT_INVALID', '入口必须为无凭据/查询参数的 HTTPS URL')
        upload_hosts = {'cn-beijing': 'dashscope.aliyuncs.com',
                        'ap-southeast-1': 'dashscope-intl.aliyuncs.com'}
        if key == 'upload_base_url':
            expected = upload_hosts.get(wan['region'])
            if not expected or parsed.hostname != expected or parsed.path.rstrip('/') != '/api/v1':
                _error('ENDPOINT_INVALID', '地域上传入口未核验')
        elif wan['endpoint_profile'] == 'legacy':
            expected = 'dashscope.aliyuncs.com' if wan['region'] == 'cn-beijing' else None
            if parsed.hostname != expected or parsed.path.rstrip('/') != '/api/v1':
                _error('ENDPOINT_INVALID', 'legacy 入口不匹配地域')
        else:
            workspace = wan['workspace_id']
            expected = f'{workspace}.{wan["region"]}.maas.aliyuncs.com'
            # The supplier module performs the final published-profile validation.
            if not workspace or parsed.hostname != expected or parsed.path.rstrip('/') != '/api/v1':
                _error('ENDPOINT_INVALID', 'workspace 入口不匹配已声明空间/地域/路径')
        if port not in (None, 443):
            _error('ENDPOINT_INVALID', '入口不接受非 HTTPS 标准端口')
    return config


@dataclass(frozen=True)
class ConfigReadiness:
    status: str
    reason_code: str | None
    config_fingerprint: str
    configuration_report_sha256: str | None
    # Preserve historical diagnostics without treating them as fee authorization.
    budget_authority_sha256: str | None
    budget_enforcement_sha256: str | None

    def to_dict(self) -> dict:
        return {field: getattr(self, field) for field in self.__dataclass_fields__}


@dataclass(frozen=True)
class ValidatedConfig:
    source_path: Path
    source_file_sha256: str
    snapshot: dict
    fingerprint: str
    capability_sha256: str
    readiness: ConfigReadiness
    # Carry report evidence so an external selection or frozen task cannot lose it.
    configuration_report: dict | None = None

    def to_dict(self) -> dict:
        return {'schema_version': _VALIDATED_CONFIG_SCHEMA,
                'source_path': str(self.source_path),
                'source_file_sha256': self.source_file_sha256,
                'snapshot': json.loads(json.dumps(self.snapshot, allow_nan=False)),
                'fingerprint': self.fingerprint, 'capability_sha256': self.capability_sha256,
                'readiness': self.readiness.to_dict(),
                'configuration_report': (json.loads(json.dumps(self.configuration_report,
                                                               allow_nan=False)))}


def _capability_document() -> tuple[dict, str]:
    path = PLUGIN / 'config' / 'model-capabilities.json'
    payload = _config_bytes(path, optional=True)
    if payload is None:
        _error('RUNTIME_API_UNAVAILABLE', '发布配置资产尚缺: model-capabilities.json', 4)
    return _config_json(payload), hashlib.sha256(payload).hexdigest()


def _snapshot(config: dict, document: dict | None = None) -> dict:
    result = json.loads(_config_json_bytes(config))
    if document is None:
        document, _ = _capability_document()
    result['capability_version'] = document.get('version')
    result['credential_ref'] = config['wan']['api_key_env']
    return result


def validate_frozen_generation_snapshot(snapshot: dict) -> dict:
    """Validate complete frozen facts without source, template or catalogue I/O."""
    fields = {'schema_version', 'wan', 'audio', 'capability_version', 'credential_ref'}
    if not isinstance(snapshot, dict) or set(snapshot) != fields:
        _error('VALIDATED_CONFIG_INVALID', '生成快照字段不完整或包含未知字段', 3)
    result = json.loads(_config_json_bytes(snapshot))
    _validate_generation_fields({key: result[key] for key in ('schema_version', 'wan', 'audio')})
    version = result['capability_version']
    try:
        valid_version = isinstance(version, str) and date.fromisoformat(version).isoformat() == version
    except ValueError:
        valid_version = False
    if not valid_version:
        _error('VALIDATED_CONFIG_INVALID', '冻结 capability_version 必须为原 YYYY-MM-DD 日期版本', 3)
    credential = result['credential_ref']
    if (not isinstance(credential, str) or
            not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', credential) or
            re.fullmatch(r'[0-9a-fA-F]{64}', credential) or
            credential != result['wan']['api_key_env']):
        _error('VALIDATED_CONFIG_INVALID', '冻结 credential_ref 必须与原 api_key_env 一致', 3)
    return result


def _frozen_config_path(value: str) -> Path:
    """Check a recorded path's shape without consulting its current filesystem."""
    if not isinstance(value, str):
        _error('VALIDATED_CONFIG_INVALID', '冻结配置路径须为绝对路径字符串', 3)
    return Path(_module('video_object_edit.storage.state')._task_path(value))


def _sha(value, field: str) -> str:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        _error('VALIDATED_CONFIG_INVALID', f'{field} 必须为 SHA-256', 3)
    return value


def _validate_configuration_report(report: dict, fingerprint: str, capability_sha256: str) -> None:
    fields = {'schema_version', 'source_path', 'source_file_sha256', 'target_config_path',
              'target_config_sha256', 'target_snapshot_fingerprint', 'capability_sha256',
              'removed_legacy_fields', 'legacy_repair_approved', 'budget',
              'configuration_status', 'budget_enforced'}
    if (not isinstance(report, dict) or set(report) != fields or
            report['schema_version'] != _CONFIGURATION_REPORT_SCHEMA):
        _error('CONFIGURATION_REPORT_INVALID', '配置迁移报告 schema/字段无效', 3)
    _config_json_bytes(report)
    source = _frozen_config_path(report['source_path'])
    target = _frozen_config_path(report['target_config_path'])
    if source == target or target.name != 'config.toml' or target.parent.name != '.video-edit':
        _error('CONFIGURATION_REPORT_INVALID', '配置迁移报告来源/正式目标路径无效', 3)
    for field in ('source_file_sha256', 'target_config_sha256',
                  'target_snapshot_fingerprint', 'capability_sha256'):
        _sha(report[field], field)
    removed = report['removed_legacy_fields']
    allowed = {'repair.output_size', 'repair.max_local_rounds', 'repair.allow_task_scripts'}
    if (not isinstance(removed, list) or any(not isinstance(field, str) for field in removed) or
            not set(removed) <= allowed or removed != sorted(set(removed)) or
            type(report['legacy_repair_approved']) is not bool or
            report['legacy_repair_approved'] != bool(removed) or
            report['configuration_status'] != 'VALID'):
        _error('CONFIGURATION_REPORT_INVALID', '配置迁移报告的旧功能授权或配置状态无效', 3)
    if (report['target_snapshot_fingerprint'] != fingerprint or
            report['capability_sha256'] != capability_sha256):
        _error('CONFIGURATION_REPORT_MISMATCH', '迁移报告与配置快照/能力目录不匹配', 3)


def _configuration_readiness(fingerprint: str, report_sha256: str | None = None) -> ConfigReadiness:
    return ConfigReadiness('READY', None, fingerprint, report_sha256, None, None)


def resolve_generation_config(project: Path, explicit_path: Path | None = None) -> ValidatedConfig:
    """Select source bytes and current capabilities without a historical report gate."""
    project = _absolute(project, exists=True, directory=True)
    source = select_config_path(project, explicit_path)
    payload = _config_bytes(source)
    source_sha256 = hashlib.sha256(payload).hexdigest()
    document, capability_sha256 = _capability_document()
    snapshot = _snapshot(_normalize_config(_config_toml(payload)), document)
    _module('video_object_edit.adapters.wan').validate_configuration(snapshot, document)
    fingerprint = _config_fingerprint(snapshot)
    return ValidatedConfig(source, source_sha256, snapshot, fingerprint, capability_sha256,
                           _configuration_readiness(fingerprint), None)


def validated_config_from_dict(record: dict) -> ValidatedConfig:
    """Validate frozen evidence without reopening the original TOML source."""
    fields = {'schema_version', 'source_path', 'source_file_sha256', 'snapshot', 'fingerprint',
              'capability_sha256', 'readiness', 'configuration_report'}
    if (not isinstance(record, dict) or set(record) != fields or
            record['schema_version'] != _VALIDATED_CONFIG_SCHEMA):
        _error('VALIDATED_CONFIG_INVALID', '生成配置绑定记录 schema/字段无效', 3)
    record = _config_json(_config_json_bytes(record))
    if not isinstance(record['source_path'], str):
        _error('VALIDATED_CONFIG_INVALID', '生成配置来源路径须为绝对路径', 3)
    source = _frozen_config_path(record['source_path'])
    if source == PLUGIN / 'config' / 'wan.example.toml':
        _error('CONFIG_REQUIRED', '生成配置绑定记录不能指向发布模板；请先运行 configure', 3)
    source_sha256 = _sha(record['source_file_sha256'], 'source_file_sha256')
    fingerprint = _sha(record['fingerprint'], 'fingerprint')
    capability_sha256 = _sha(record['capability_sha256'], 'capability_sha256')
    snapshot = validate_frozen_generation_snapshot(record['snapshot'])
    if _config_fingerprint(snapshot) != fingerprint:
        _error('VALIDATED_CONFIG_INVALID', '生成配置绑定记录的快照指纹无效', 3)
    readiness = record['readiness']
    if not isinstance(readiness, dict) or set(readiness) != set(ConfigReadiness.__dataclass_fields__):
        _error('VALIDATED_CONFIG_INVALID', '生成配置 readiness 字段无效', 3)
    report = record['configuration_report']
    report_sha256 = None
    if report is not None:
        _validate_configuration_report(report, fingerprint, capability_sha256)
        if source != _frozen_config_path(report['target_config_path']):
            _error('CONFIGURATION_REPORT_MISMATCH', '冻结迁移报告不属于绑定来源的目标项目', 3)
        if source_sha256 != report['target_config_sha256']:
            _error('CONFIGURATION_REPORT_MISMATCH', '绑定源 SHA-256 与正式配置报告不匹配', 3)
        report_sha256 = hashlib.sha256(_config_json_bytes(report)).hexdigest()
    if readiness['configuration_report_sha256'] != report_sha256:
        _error('CONFIGURATION_REPORT_MISMATCH', 'readiness 缺少或改变了绑定迁移报告', 3)
    if readiness['config_fingerprint'] != fingerprint:
        _error('VALIDATED_CONFIG_INVALID', 'readiness 与生成快照指纹不一致', 3)
    if (readiness['status'] not in ('READY', 'BLOCKED')
            or readiness['reason_code'] is not None and not isinstance(readiness['reason_code'], str)):
        _error('VALIDATED_CONFIG_INVALID', '配置诊断记录状态或原因无效', 3)
    for field in ('budget_authority_sha256', 'budget_enforcement_sha256'):
        if readiness[field] is not None:
            _sha(readiness[field], field)
    return ValidatedConfig(source, source_sha256, snapshot, fingerprint, capability_sha256,
                           ConfigReadiness(**readiness), report)


def verify_config_source(validated: ValidatedConfig) -> None:
    """Only before first task binding, verify that the original source is unchanged."""
    checked = validated_config_from_dict(validated.to_dict())
    payload = _config_bytes(checked.source_path)
    if hashlib.sha256(payload).hexdigest() != checked.source_file_sha256:
        _error('CONFIG_SOURCE_CHANGED', '原配置源文件 SHA-256 已改变，不能创建任务快照', 3,
               {'source_path': str(checked.source_path)})


def _toml_bytes(config: dict) -> bytes:
    """Serialize only normalized scalar fields with stdlib TOML-safe quoting."""
    def scalar(value):
        if type(value) is bool:
            return 'true' if value else 'false'
        if type(value) is str:
            # ensure_ascii=False avoids JSON surrogate pairs, which TOML forbids.
            return json.dumps(value, ensure_ascii=False)
        if type(value) is int or (type(value) is float and math.isfinite(value)):
            return repr(value)
        _error('CONFIG_INVALID', '正式 TOML 仅支持 bool、str 与有限 int/float 字段')

    lines = ['schema_version = ' + scalar(config['schema_version'])]
    for section in ('wan', 'audio'):
        lines.extend(['', '[' + section + ']'])
        for field, value in config[section].items():
            if section == 'wan' and field == 'audio':
                continue  # Derived only in the frozen snapshot, not the source TOML.
            lines.append(field + ' = ' + scalar(value))
    try:
        return ('\n'.join(lines) + '\n').encode('utf-8')
    except UnicodeError:
        _error('CONFIG_INVALID', '配置字符串须为合法 Unicode')


@contextmanager
def _configuration_lock(project: Path):
    """Lock the existing safe directory identity; never chmod an existing directory."""
    state = _module('video_object_edit.storage.state')
    root = lock = None
    path = _config_path(project / '.video-edit')
    try:
        root = state._absolute_fd(str(path), directory=True, create_directory=True)
        root_info = os.fstat(root)
        if root_info.st_uid != os.getuid() or root_info.st_mode & 0o022:
            _error('UNSAFE_PATH', '.video-edit 必须由当前用户持有且不可被其他用户写入')
        try:
            lock = os.open('.lock', os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                           0o600, dir_fd=root)
            os.fsync(root)
        except FileExistsError:
            lock = os.open('.lock', os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
        info = os.fstat(lock)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                info.st_uid != os.getuid() or info.st_mode & 0o077):
            _error('UNSAFE_PATH', '配置锁必须为当前用户持有的私有普通文件')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _error('TASK_BUSY', '另一个进程正在更新项目配置', 6)
        # Do not publish into a directory renamed/replaced during lock acquisition.
        check = state._absolute_fd(str(path), directory=True)
        try:
            if state._inode(os.fstat(check)) != state._inode(root_info):
                _error('CONFIG_SOURCE_CHANGED', '.video-edit 目录在锁定期间被替换', 3)
        finally:
            os.close(check)
        yield root
    except OSError as exc:
        raise state._io_error(exc) from None
    finally:
        if lock is not None:
            os.close(lock)
        if root is not None:
            os.close(root)


def _configuration_member(directory: int, name: str) -> bytes | None:
    fd = None
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        return _bounded_fd_bytes(fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _module('video_object_edit.storage.state')._io_error(exc) from None
    finally:
        if fd is not None:
            os.close(fd)


def _publish_configuration(directory: int, name: str, payload: bytes) -> None:
    temp = '.' + name + '.' + uuid.uuid4().hex + '.tmp'
    created = False
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
        created = True
        with os.fdopen(fd, 'wb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temp, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        os.unlink(temp, dir_fd=directory)
        created = False
        os.fsync(directory)
    except OSError as exc:
        raise _module('video_object_edit.storage.state')._io_error(exc) from None
    finally:
        if created:
            os.unlink(temp, dir_fd=directory)


def configure_project(project: Path, from_config: Path, *, approve_legacy_repair=False) -> dict:
    """Local, create-only migration; a budget declaration is never enforcement."""
    project = _absolute(project, exists=True, directory=True)
    source = _config_path(from_config)
    target = _config_path(project / '.video-edit' / 'config.toml')
    report_path = _config_path(project / '.video-edit' / 'configuration-report.json')
    if source in (target, report_path) or type(approve_legacy_repair) is not bool:
        _error('CONFIG_INVALID', 'configure 须使用独立来源与布尔旧功能授权，不修改正式配置')
    payload = _config_bytes(source)
    source_sha256 = hashlib.sha256(payload).hexdigest()
    selected = _config_toml(payload)
    _reject_secrets(selected)
    _module('video_object_edit.contracts').non_secret(selected, _environment=False)
    repair = selected.pop('repair', {})
    allowed = {'output_size': str, 'max_local_rounds': int, 'allow_task_scripts': bool}
    if (not isinstance(repair, dict) or set(repair) - set(allowed) or
            any(type(value) is not allowed[field] for field, value in repair.items())):
        _error('CONFIG_INVALID', 'repair 仅接受旧 output_size/max_local_rounds/allow_task_scripts 字段及原类型')
    removed = sorted('repair.' + field for field in repair)
    if removed and not approve_legacy_repair:
        _error('LEGACY_REPAIR_APPROVAL_REQUIRED', '剥离已声明旧 repair 功能须显式授权', 3,
               {'removed_legacy_fields': removed, 'next_action': 'APPROVE_LEGACY_REPAIR'})
    budget = selected.pop('budget', None)
    config = _normalize_config(selected)
    document, capability_sha256 = _capability_document()
    snapshot = _snapshot(config, document)
    _module('video_object_edit.adapters.wan').validate_configuration(snapshot, document)
    fingerprint = _config_fingerprint(snapshot)
    target_payload = _toml_bytes(config)
    target_sha256 = hashlib.sha256(target_payload).hexdigest()
    report = {'schema_version': _CONFIGURATION_REPORT_SCHEMA,
              'source_path': str(source), 'source_file_sha256': source_sha256,
              'target_config_path': str(target), 'target_config_sha256': target_sha256,
              'target_snapshot_fingerprint': fingerprint, 'capability_sha256': capability_sha256,
              'removed_legacy_fields': removed, 'legacy_repair_approved': bool(removed),
              'budget': budget, 'configuration_status': 'VALID', 'budget_enforced': False}
    _validate_configuration_report(report, fingerprint, capability_sha256)
    report_payload = _config_json_bytes(report)
    report_sha256 = hashlib.sha256(report_payload).hexdigest()
    with _configuration_lock(project) as directory:
        if any(name.startswith(('.config.toml.', '.configuration-report.json.')) and
               name.endswith('.tmp') for name in os.listdir(directory)):
            _error('CONFIGURATION_INCOMPLETE', '配置发布存在残留记录；不自动清理或补齐', 3)
        existing = _configuration_member(directory, 'config.toml')
        existing_report = _configuration_member(directory, 'configuration-report.json')
        if (existing is None) != (existing_report is None):
            _error('CONFIGURATION_INCOMPLETE', '正式配置/迁移报告缺失其一；不自动补齐', 3)
        if existing is not None:
            if existing != target_payload or existing_report != report_payload:
                _error('CONFIGURATION_CONFLICT', '已有不同正式配置或报告；禁止覆盖', 3,
                       {'source_path': str(target), 'report_path': str(report_path)})
        else:
            _publish_configuration(directory, 'config.toml', target_payload)
            _publish_configuration(directory, 'configuration-report.json', report_payload)
    return {'configuration_status': 'VALID', 'source_path': str(source),
            'source_file_sha256': source_sha256, 'target_config_path': str(target),
            'target_config_sha256': target_sha256, 'target_snapshot_fingerprint': fingerprint,
            'configuration_report_path': str(report_path),
            'configuration_report_sha256': report_sha256, 'removed_legacy_fields': removed,
            'budget': budget, 'budget_enforced': False,
            'readiness': _configuration_readiness(fingerprint, report_sha256).to_dict()}
