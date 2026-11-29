"""Source-only CLI: local workflow orchestration, never implicit generation.

Runtime imports are deliberately lazy: doctor can explain a missing runtime and
API gaps are execution failures, not successful placeholder commands.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass
import fcntl
from fractions import Fraction
import hashlib
import importlib
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tomllib
from urllib.parse import urlsplit
import uuid

PLUGIN = Path(__file__).resolve().parents[3]
SECRET_NAME = re.compile(r'api[_-]?key(?!_env)|token|authorization|password|secret|signature', re.I)
KEY_MESSAGE = ('未配置 {env}，无法上传或调用 Wan；请在运行 Qoder 的环境中配置，'
               '不要贴到聊天或写入 Skill。也可先使用已有成片进行离线检查。')


class _BoundaryError(Exception):
    def __init__(self, code, message, *, exit_code=2, details=None):
        super().__init__(message)
        self.code, self.exit_code, self.details = code, exit_code, details


def _error(code, message, exit_code=2, details=None):
    try:
        cls = importlib.import_module('contracts').VideoEditError
    except (ImportError, AttributeError):
        cls = _BoundaryError
    raise cls(code, message, exit_code=exit_code, details=details)


def _module(name):
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        _error('RUNTIME_API_UNAVAILABLE', f'{name} 模块或依赖尚不可用: {exc}', 4)


def _absolute(value, *, exists=False, directory=False):
    path = Path(value)
    if not path.is_absolute():
        _error('UNSAFE_PATH', 'CLI 路径必须为绝对路径')
    if any(p.is_symlink() for p in (path, *path.parents)):
        _error('UNSAFE_PATH', '不接受符号链接路径')
    if exists and not path.exists():
        _error('FILE_NOT_FOUND', f'文件不存在: {path}')
    if directory and not path.is_dir():
        _error('UNSAFE_PATH', f'不是已有目录: {path}')
    return path


def _inside(task, relative, *, exists=True):
    rel = Path(relative)
    if rel.is_absolute() or '..' in rel.parts:
        _error('UNSAFE_PATH', '内部资产路径越界')
    return _absolute(Path(task) / rel, exists=exists)


def _external_json(path, *, unique_keys=False):
    file = _absolute(path, exists=True)
    if not file.is_file() or file.stat().st_size > 8 * 1024 * 1024:
        _error('INVALID_DATA', 'JSON 必须为不超过 8MB 的普通文件')
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('JSON 字段不可重复')
            result[key] = value
        return result
    try:
        return json.loads(file.read_text(encoding='utf-8'),
                          object_pairs_hook=unique_object if unique_keys else None)
    except (ValueError, UnicodeError) as exc:
        _error('INVALID_DATA', f'JSON 无效: {exc}')


def _read(task, relative, default=None):
    if not _inside(task, relative, exists=False).exists():
        return default
    return _module('state').read_json(str(task), relative)


def _write(task, relative, data, *, create_only=False):
    _module('state').atomic_json(str(task), relative, data, create_only=create_only)


def _hash(path):
    h = hashlib.sha256()
    with _absolute(path, exists=True).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def _fingerprint(data):
    return _module('state').fingerprint(data)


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


def _config_path(value) -> Path:
    if not isinstance(value, (str, Path)):
        _error('UNSAFE_PATH', '配置路径须为绝对路径字符串或 Path')
    path = _absolute(value)
    _module('state')._task_path(str(path))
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
    state = _module('state')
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
        state = _module('state')
        data = json.loads(payload.decode('utf-8'), object_pairs_hook=state._pairs,
                          parse_constant=state._bad_constant)
        if not isinstance(data, dict):
            raise ValueError('object required')
    except (ValueError, UnicodeError, TypeError):
        _error('CONFIG_INVALID', '配置记录须为字段唯一、有限数值的 JSON 对象')
    _reject_secrets(data)
    _module('contracts').non_secret(data, _environment=False)
    return data


def _config_json_bytes(data: dict) -> bytes:
    _reject_secrets(data)
    _module('contracts').non_secret(data, _environment=False)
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


def load_config(path, *, overrides=None):
    """Explicit file -> internal defaults merge; never generate from a template."""
    if path is None:
        _error('CONFIG_REQUIRED', '必须指定正式配置文件；请先运行 configure', 3,
               {'next_action': 'CONFIGURE_REQUIRED'})
    selected = _config_path(path)
    if selected == PLUGIN / 'config' / 'wan.example.toml':
        _error('CONFIG_REQUIRED', '发布模板只供 configure 初始化，不能作为生成默认', 3)
    return _normalize_config(_config_toml(_config_bytes(selected)), overrides=overrides)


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
    if config['schema_version'] != 'video-edit-config/1.0':
        _error('CONFIG_INVALID', '不支持的配置 schema_version')
    for section in ('wan', 'audio'):
        for key, value in config[section].items():
            expected = defaults[section][key]
            valid = type(value) is type(expected)
            if not valid:
                _error('CONFIG_INVALID', f'配置类型/值无效: {section}.{key}')
    config['wan']['audio'] = config['audio']['use_wan_audio']
    wan = config['wan']
    _module('contracts').non_secret(config, _environment=False)
    allowed = {'model': {'wan3.0-video', 'wan3.0-video-prime'},
               'resolution': {'480P', '720P', '1080P'}, 'endpoint_profile': {'workspace', 'legacy'},
               'ratio': {'adaptive', '16:9', '9:16', '1:1', '4:3', '3:4'}}
    if any(wan[key] not in values for key, values in allowed.items()):
        _error('CONFIG_INVALID', '模型、清晰度、画幅或入口档无效')
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', wan['api_key_env']):
        _error('CONFIG_INVALID', 'api_key_env 必须是环境变量名')
    if wan['duration'] != -1 and not 1 <= wan['duration'] <= 15:
        _error('CONFIG_INVALID', 'duration 必须为 -1 或 1–15 秒')
    if not 0 <= wan['seed'] <= 2147483647:
        _error('CONFIG_INVALID', 'seed 超出允许范围')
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


def _normalized_snapshot(snapshot: dict, document: dict) -> dict:
    fields = {'schema_version', 'wan', 'audio', 'capability_version', 'credential_ref'}
    if not isinstance(snapshot, dict) or set(snapshot) != fields:
        _error('VALIDATED_CONFIG_INVALID', '生成快照字段不完整或包含未知字段', 3)
    selected = json.loads(_config_json_bytes(snapshot))
    version, credential = selected.pop('capability_version'), selected.pop('credential_ref')
    if not isinstance(selected['wan'], dict) or 'audio' not in selected['wan']:
        _error('VALIDATED_CONFIG_INVALID', '生成快照缺少派生音频字段', 3)
    audio = selected['wan'].pop('audio')
    normalized = _normalize_config(selected)
    if (type(audio) is not bool or audio != normalized['wan']['audio'] or
            version != document.get('version') or credential != normalized['wan']['api_key_env']):
        _error('VALIDATED_CONFIG_INVALID', '生成快照的派生字段与规范配置不一致', 3)
    result = _snapshot(normalized, document)
    if _config_fingerprint(result) != _config_fingerprint(snapshot):
        _error('VALIDATED_CONFIG_INVALID', '生成快照不是完整规范化配置', 3)
    _module('wan').validate_configuration(result, document)
    return result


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
    source = _config_path(report['source_path'])
    target = _config_path(report['target_config_path'])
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
    """Bind source bytes, normalized snapshot, catalogue bytes and report once."""
    project = _absolute(project, exists=True, directory=True)
    source = select_config_path(project, explicit_path)
    payload = _config_bytes(source)
    source_sha256 = hashlib.sha256(payload).hexdigest()
    document, capability_sha256 = _capability_document()
    snapshot = _snapshot(_normalize_config(_config_toml(payload)), document)
    _module('wan').validate_configuration(snapshot, document)
    fingerprint = _config_fingerprint(snapshot)
    official = _config_path(project / '.video-edit' / 'config.toml')
    report_path = project / '.video-edit' / 'configuration-report.json'
    report_payload = _config_bytes(report_path, optional=True) if source == official else None
    report = report_sha256 = None
    if report_payload is not None:
        report = _config_json(report_payload)
        _validate_configuration_report(report, fingerprint, capability_sha256)
        if report['target_config_path'] != str(official):
            _error('CONFIGURATION_REPORT_MISMATCH', '迁移报告不属于当前项目的正式配置', 3)
        if source_sha256 != report['target_config_sha256']:
            _error('CONFIGURATION_REPORT_MISMATCH', '正式配置源文件与迁移报告 SHA-256 不匹配', 3)
        if report_payload != _config_json_bytes(report):
            _error('CONFIGURATION_REPORT_INVALID', '迁移报告须保持 configure 发布的确定性格式', 3)
        report_sha256 = hashlib.sha256(report_payload).hexdigest()
    return ValidatedConfig(source, source_sha256, snapshot, fingerprint, capability_sha256,
                           _configuration_readiness(fingerprint, report_sha256), report)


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
    source = _config_path(record['source_path'])
    if source == PLUGIN / 'config' / 'wan.example.toml':
        _error('CONFIG_REQUIRED', '生成配置绑定记录不能指向发布模板；请先运行 configure', 3)
    source_sha256 = _sha(record['source_file_sha256'], 'source_file_sha256')
    fingerprint = _sha(record['fingerprint'], 'fingerprint')
    capability_sha256 = _sha(record['capability_sha256'], 'capability_sha256')
    document, actual_capability_sha256 = _capability_document()
    if capability_sha256 != actual_capability_sha256:
        _error('CAPABILITY_CATALOG_CHANGED', '绑定的能力目录 SHA-256 已改变', 3)
    snapshot = _normalized_snapshot(record['snapshot'], document)
    if _config_fingerprint(snapshot) != fingerprint:
        _error('VALIDATED_CONFIG_INVALID', '生成配置绑定记录的快照指纹无效', 3)
    readiness = record['readiness']
    if not isinstance(readiness, dict) or set(readiness) != set(ConfigReadiness.__dataclass_fields__):
        _error('VALIDATED_CONFIG_INVALID', '生成配置 readiness 字段无效', 3)
    report = record['configuration_report']
    report_sha256 = None
    if report is not None:
        _validate_configuration_report(report, fingerprint, capability_sha256)
        if source == Path(report['target_config_path']) and source_sha256 != report['target_config_sha256']:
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
    state = _module('state')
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
        raise _module('state')._io_error(exc) from None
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
        raise _module('state')._io_error(exc) from None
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
    _module('contracts').non_secret(selected, _environment=False)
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
    _module('wan').validate_configuration(snapshot, document)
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


def _overrides(args):
    result = {}
    for key in ('model', 'resolution', 'region', 'workspace_id', 'inference_base_url',
                'upload_base_url', 'endpoint_profile', 'ratio', 'duration', 'seed'):
        if getattr(args, key, None) is not None:
            result.setdefault('wan', {})[key] = getattr(args, key)
    return result


def _project_config(args):
    project = _absolute(args.project, exists=True, directory=True)
    if _overrides(args):
        _error('CONFIG_OVERRIDE_FORBIDDEN', '预检不得覆盖已选择配置；请使用 configure 的正式配置', 3)
    return project, resolve_generation_config(project, getattr(args, 'config', None))


def _snapshot(config: dict, document: dict | None = None) -> dict:
    result = json.loads(_config_json_bytes(config))
    if document is None:
        document, _ = _capability_document()
    result['capability_version'] = document.get('version')
    result['credential_ref'] = config['wan']['api_key_env']
    return result


def _config_snapshot(task, snapshot: dict, *, validated: ValidatedConfig) -> None:
    """Bind the exact validated snapshot and record; never rederive task fields."""
    checked = validated_config_from_dict(validated.to_dict())
    if _config_fingerprint(snapshot) != checked.fingerprint:
        _error('CONFIG_SNAPSHOT_MISMATCH', '任务快照与生成配置绑定记录指纹不同', 3)
    record = checked.to_dict()
    state = _module('state')
    with state.locked(str(task)):
        if _module('wan')._mode(str(task)) != 'GENERATE':
            _error('MODE_NOT_GENERATE', '只有 GENERATE 模式任务可以写生成配置快照', 3)
        existing = _read(task, 'config.snapshot.json')
        existing_record = _read(task, 'generation-config.json')
        if existing is not None or existing_record is not None:
            if existing == snapshot and existing_record == record:
                return  # Frozen evidence is idempotent even if the source later changes.
            _error('CONFIG_SNAPSHOT_MISMATCH', '任务里已有不同或不完整的生成配置绑定记录', 3)
        verify_config_source(checked)
        _write(task, 'config.snapshot.json', snapshot, create_only=True)
        _write(task, 'generation-config.json', record, create_only=True)


def _validated_argument(args) -> ValidatedConfig | None:
    path = getattr(args, 'validated_config', None)
    if path is None:
        return None
    if getattr(args, 'config', None) is not None or _overrides(args):
        _error('INVALID_ARGUMENT', '--validated-config 不得与显式配置或覆盖字段混用')
    return validated_config_from_dict(_config_json(_config_bytes(_config_path(path))))


def _doctor(args):
    project = _absolute(args.project, exists=True, directory=True)
    validated = None
    present = None
    notices = []
    snapshot_path = getattr(args, 'config_snapshot', None)
    if args.mode == 'generate':
        if snapshot_path is not None:
            if getattr(args, 'config', None) or getattr(args, 'validated_config', None) or _overrides(args):
                _error('INVALID_ARGUMENT', '已冻结快照不能与其他配置或覆盖参数混用')
            path = _config_path(snapshot_path)
            if path.name != 'config.snapshot.json' or not path.parent.is_relative_to(project / '.video-edit' / 'tasks'):
                _error('UNSAFE_PATH', '凭据恢复只接受本项目任务里的已冻结配置快照')
            document, _ = _capability_document()
            snapshot = _normalized_snapshot(_config_json(_config_bytes(path)), document)
            config_source = str(path)
        else:
            validated = _validated_argument(args)
            if validated is None:
                _, validated = _project_config(args)
            snapshot = validated.snapshot
            config_source = str(validated.source_path)
        env = snapshot['wan']['api_key_env']
        present = bool(os.environ.get(env))
        if not present:
            _error('MISSING_API_KEY', KEY_MESSAGE.format(env=env), 3,
                   {'configuration_status': 'VALID', 'source_path': config_source,
                    'credential_present': False})
    # Offline mode deliberately never selects/loads any generation configuration.
    packages = {name: importlib.util.find_spec(name) is not None
                for name in ('av', 'cv2', 'numpy', 'pydantic', 'httpx')}
    tools = {name: shutil.which(name) for name in ('ffmpeg', 'ffprobe')}
    writable = os.access(project, os.W_OK | os.X_OK)
    diagnostics = {'python': list(sys.version_info[:3]), 'python_3_12': sys.version_info[:2] == (3, 12),
        'dependencies': packages, 'tools': tools, 'project_writable': writable,
        'credential_present': present, 'network_checked': False, 'notices': notices}
    if validated is not None:
        diagnostics.update(configuration_status='VALID', source_path=str(validated.source_path),
                           config_fingerprint=validated.fingerprint,
                           readiness=_configuration_readiness(validated.fingerprint,
                               validated.readiness.configuration_report_sha256).to_dict())
    if not all(packages.values()) or not all(tools.values()) or not writable or sys.version_info[:2] != (3, 12):
        _error('RUNTIME_UNAVAILABLE', '需要 Python 3.12、已声明依赖、FFmpeg/ffprobe 与目录写权限；不自动安装',
               4, diagnostics)
    # Probe codec support with an empty local encode; no network or shell.
    media = _module('media')
    import subprocess
    check = subprocess.run([tools['ffmpeg'], '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
        'color=s=16x16:d=0.1', '-frames:v', '1', '-c:v', 'libx264', '-f', 'null', '-'],
        capture_output=True, env=media.minimal_env(), timeout=20, shell=False)
    if check.returncode:
        _error('CODEC_UNAVAILABLE', 'H.264 编码器检查失败', 4)
    return {'artifacts': {'diagnostics': diagnostics}, 'next_action': 'PREPARE',
            'notices': diagnostics['notices']}


def _prepare(args):
    project = _absolute(args.project, exists=True, directory=True)
    origin = 'generated'
    paths = {'source': _absolute(args.source, exists=True),
             'reference': _absolute(args.product, exists=True)}
    media, state = _module('media'), _module('state')
    metadata = {key: media.probe(str(path), kind='image' if key == 'reference' else 'video',
                mode='offline') for key, path in paths.items()}
    task_id = str(uuid.uuid4())
    root = _absolute(project / '.video-edit' / 'tasks')
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    task = root / task_id
    task.mkdir(mode=0o700)
    manifest = {'schema_version': 'video-edit-manifest/1.0', 'task_id': task_id,
                'generation_origin': origin, 'assets': {}, 'frames': {}}
    with state.locked(str(task)):
        _write(task, 'manifest.json', manifest, create_only=True)
        _write(task, 'state.json', {'task_id': task_id, 'phase': 'PREPARED',
            'technical_status': None, 'technical_status_reason': 'NOT_CHECKED',
            'visual_status': 'NOT_REVIEWED', 'acceptance': 'PENDING', 'provider_status': None},
            create_only=True)
        for role, path in paths.items():
            record = state.register_asset(str(task), str(path), kind='image' if role == 'reference' else 'video',
                                          metadata={**metadata[role], 'asset_id': role, 'role': role})
            current = _read(task, 'manifest.json')
            current['assets'].pop(record['id'], None)
            record['id'] = role
            current['assets'][role] = record
            _write(task, 'manifest.json', current)
    pending = []
    video_roles = [role for role in paths if role != 'reference']
    batch_size = (32 - int('reference' in paths)) // len(video_roles)
    for role in video_roles:
        meta = metadata[role]
        index = [frame['pts'] if isinstance(frame, dict) else frame for frame in meta['pts_index']]
        tb = Fraction(*meta['time_base'])
        requested = [min(index, key=lambda p: abs((p - meta['origin_pts']) * tb - second))
                     for second in range(math.ceil(meta['duration']))]
        requested = list(dict.fromkeys(requested))
        media.frames(str(task), role, pts=requested[:batch_size])
        if requested[batch_size:]:
            pending.append({'asset_id': role, 'pts': requested[batch_size:]})
    import cv2
    image = cv2.imread(str(paths['reference']))
    scale = min(1, 720 / max(image.shape[:2]))
    if scale < 1:
        image = cv2.resize(image, (round(image.shape[1] * scale), round(image.shape[0] * scale)))
    with state.locked(str(task)):
        manifest = _read(task, 'manifest.json')
        asset = manifest['assets']['reference']
        relative = f'frames/{asset["sha256"]}-0.png'
        destination = _inside(task, relative, exists=False)
        destination.parent.mkdir(exist_ok=True, mode=0o700)
        if not cv2.imwrite(str(destination), image):
            _error('FRAME_WRITE_FAILED', '产品真实帧写入失败', 4)
        destination.chmod(0o600)
        fid = asset['sha256'] + ':0'
        manifest['frames'][fid] = {'id': fid, 'asset_id': 'reference', 'asset_hash': asset['sha256'],
            'pts': 0, 'time_base': [1, 1], 'path': relative, 'sha256': _hash(destination)}
        _write(task, 'manifest.json', manifest)
    manifest = _read(task, 'manifest.json')
    context = {'schema_version': 'video-edit/2.0', 'generation_origin': origin,
        'mode': args.mode,
        'source_hash': manifest['assets']['source']['sha256'],
        'target_description': args.target, 'target': None,
        'target_reason': 'QODER_PLAN_REQUIRED',
        'reference': manifest['assets']['reference'], 'reference_reason': None,
        'assets': manifest['assets'], 'evidence_frame_ids': list(manifest['frames']),
        'pending_frame_batches': pending, 'initial_batch_limit': 32,
        'unresolved': ['Qoder 必须阅读真实帧并编写 Plan；切镜/特效邻帧另经 inspect 追加；此文件是上下文，不是冻结 Plan。']}
    with state.locked(str(task)):
        _write(task, 'plan.context.json', context, create_only=True)
    return {'task_id': task_id, 'phase': 'PREPARED', 'artifacts': {'task': str(task),
        'manifest': str(task / 'manifest.json'), 'plan_context': str(task / 'plan.context.json')},
        'next_action': 'PLAN_REQUIRED'}


def _current_plan(task):
    index = _read(task, 'plan.json')
    return index


def _publish_plan_to_task(task, plan, manifest):
    state_mod = _module('state')
    with state_mod.locked(str(task)):
        previous = _current_plan(task)
        if _read(task, 'submission.json') and previous != plan:
            _error('GENERATION_FROZEN', '已提交任务不能更换生成 Plan', 3)
        revision = plan['revision']
        if type(revision) is not int or revision < 1:
            _error('INVALID_PLAN', 'revision 必须为正整数')
        relative = f'plans/v{revision}.json'
        existing = _read(task, relative)
        if existing is not None and existing != plan:
            _error('PLAN_REVISION_EXISTS', '同一 Plan revision 不可覆盖')
        if existing is None:
            _write(task, relative, plan, create_only=True)
        _write(task, 'plan.json', plan)
        index = _read(task, 'state.json')
        index['plan_ref'], index['plan_hash'] = relative, _fingerprint(plan)
        index['phase'] = 'PLANNED'
        _write(task, 'state.json', index)
    return relative


def _plan_check(task, args):
    supplied = _external_json(args.plan)
    manifest = _read(task, 'manifest.json')
    if not isinstance(supplied, dict):
        _error('INVALID_PLAN', 'Plan 必须为 JSON 对象')
    if supplied.get('generation_origin', manifest['generation_origin']) != manifest['generation_origin']:
        _error('PLAN_ORIGIN_MISMATCH', 'Plan 来源必须与实际登记任务一致')
    supplied.setdefault('generation_origin', manifest['generation_origin'])
    supplied.setdefault('source_hash', manifest['assets']['source']['sha256'])
    context = {**manifest, 'manifest': manifest, 'assets': manifest['assets'],
               'frames': manifest['frames'], 'source_hash': manifest['assets']['source']['sha256'],
               'generation_origin': manifest['generation_origin'],
               'target_present': bool((_read(task, 'plan.context.json', {}) or {}).get('target_description')),
               'original_prompt': (_read(task, 'plan.context.json', {}) or {}).get('target_description')}
    plan = _module('contracts').validate('Plan', supplied, context=context)
    relative = _publish_plan_to_task(task, plan, manifest)
    return {'phase': 'PLANNED', 'artifacts': {'plan': str(task / relative)},
            'next_action': 'GENERATE_REQUIRED'}


def publish_frozen_plan(task, plan):
    task = Path(task)
    if not isinstance(plan, dict):
        _error('INVALID_PLAN', 'Frozen plan must be an object')
    manifest = _read(task, 'manifest.json')
    if not isinstance(manifest, dict):
        _error('CHECKPOINT_MISMATCH', 'Task manifest is missing or invalid')
    context = _read(task, 'plan.context.json', {}) or {}
    if context.get('mode') != 'GENERATE':
        _error('MODE_NOT_GENERATE', '只有 GENERATE 模式任务可以发布冻结 Plan', 3)
    source_hash = manifest.get('assets', {}).get('source', {}).get('sha256')
    if not source_hash or plan.get('source_hash') != source_hash:
        _error('ASSET_HASH_MISMATCH', 'Frozen plan source hash differs from registered source')
    frames = manifest.get('frames', {})
    for fid in plan.get('evidence_frame_ids', []):
        if fid not in frames:
            _error('FRAME_NOT_REGISTERED', f'Evidence frame {fid} is not registered in manifest')
    validated = _module('contracts').validate_frozen_plan(plan, manifest=manifest)
    relative = _publish_plan_to_task(task, validated, manifest)
    return {'phase': 'PLANNED', 'artifacts': {'plan': str(task / relative)},
            'next_action': 'GENERATE_REQUIRED'}


def _result(task=None, data=None):
    current = _read(task, 'state.json', {}) if task else {}
    result = {'ok': True, 'task_id': current.get('task_id'), 'phase': current.get('phase'),
        'technical_status': current.get('technical_status'),
        'visual_status': current.get('visual_status', 'NOT_REVIEWED'),
        'acceptance': current.get('acceptance', 'PENDING'), 'artifacts': {},
        'next_action': None, 'error_code': None}
    if result['technical_status'] is None:
        result['technical_status_reason'] = 'NOT_CHECKED'
    if data:
        result.update(data)
    if result['visual_status'] == 'UNAVAILABLE' and result['error_code'] is None:
        result['error_code'] = 'VISION_UNAVAILABLE'
    return result


def _wait(task, args):
    # Gate before any write: PLAN_ONLY tasks never download; legacy tasks without a mode pass.
    if _module('wan')._mode(str(task)) == 'PLAN_ONLY':
        _error('PLAN_ONLY_TASK', '只看 Prompt 的任务不能等待下载', 3)
    request_ref = getattr(args, 'request_ref', None)
    batch_id = getattr(args, 'batch_id', None)
    for value in (request_ref, batch_id):
        if value is not None and not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value):
            _error('INVALID_ARGUMENT', 'request-ref/batch-id 须为非秘密标识')
    state = _module('state')
    with state.locked(str(task)):
        submission = _read(task, 'submission.json')
        if not submission or not submission.get('provider_task_id'):
            _error('SUBMISSION_UNKNOWN', '缺少冻结供应商 task ID；先对账，不重新提交', 5)
        index = _read(task, 'state.json')
        batches = _read(task, 'result.json', {}).get('download_batches', {})
        if batch_id is None:
            ref = request_ref if request_ref is not None else index.get('current_wait_request_ref')
            if ref is not None:
                batch_id = next((bid for bid, batch in batches.items() if batch['request_ref'] == ref), None)
            else:
                batch_id = index.get('current_wait_batch_id')
                if batch_id is None and len(batches) == 1:
                    batch_id = next(iter(batches))
        if request_ref is None and batch_id is None:
            return {'ok': False, 'error_code': 'BATCH_REQUIRED', '_exit_code': 3,
                    'next_action': 'USER_WAIT_REQUEST_REQUIRED'}
        if batch_id is not None:
            batch = batches.get(batch_id)
            if not batch or request_ref is not None and batch['request_ref'] != request_ref:
                _error('BATCH_INVALID', '恢复 batch/request 标识不存在或不匹配')
            selected_ref = batch['request_ref']
            index['current_wait_batch_id'] = batch_id
        else:
            selected_ref = request_ref  # Only an explicitly supplied ref may start a batch.
            index.pop('current_wait_batch_id', None)
        # Persist the REAL explicit request before HTTP. If the process dies
        # after Wan creates its batch, resume can recover that exact ref/ID.
        index['current_wait_request_ref'] = selected_ref
        _write(task, 'state.json', index)
    try:
        return _module('wan').wait(str(task), request_ref=request_ref,
                                   batch_id=batch_id, timeout_s=args.timeout)
    finally:
        with state.locked(str(task)):
            batches = _read(task, 'result.json', {}).get('download_batches', {})
            saved_id = next((bid for bid, batch in batches.items() if batch['request_ref'] == selected_ref), None)
            index = _read(task, 'state.json')
            if saved_id is not None and index.get('current_wait_request_ref') == selected_ref:
                index['current_wait_batch_id'] = saved_id
                _write(task, 'state.json', index)


def _reconcile(task, provider_task_id, evidence_path):
    if '..' in Path(evidence_path).parts:
        _error('UNSAFE_PATH', '对账 evidence 路径不接受 ..')
    evidence = _external_json(evidence_path, unique_keys=True)
    if not isinstance(evidence, dict) or set(evidence) != {'consent_ref'}:
        _error('INVALID_DATA', '对账 evidence 仅接受非秘密 consent_ref，供应商字段必须由查询核验')
    consent = evidence['consent_ref']
    if not isinstance(consent, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', consent) or consent.lower().startswith('sk-'):
        _error('INVALID_DATA', '对账 consent_ref 须为 1–128 位非秘密字母/数字/下划线/连字符标识')
    unknown = {'ok': False, 'phase': 'SUBMISSION_UNKNOWN', 'provider_task_id': None,
               'error_code': 'SUBMISSION_UNKNOWN', 'next_action': 'RECONCILE', '_exit_code': 5}
    # Reconciliation can bind ONLY an existing generated-task intent and its
    # immutable request. It cannot mint intent/approval or reset unknown state.
    with _module('state').locked(str(task)):
        manifest = _read(task, 'manifest.json', {})
        submission = _read(task, 'submission.json', {})
        request = _read(task, 'request.json', {})
        if (manifest.get('generation_origin') != 'generated' or not isinstance(submission, dict) or
                submission.get('status') not in {'SUBMITTING', 'SUBMITTED'} or
                not isinstance(submission.get('wan'), dict) or not submission['wan'].get('model') or
                not isinstance(submission.get('credential_ref'), dict) or
                not isinstance(submission.get('network'), dict) or not submission.get('created_at')):
            return {**unknown, 'missing_evidence': ['persisted_generated_submission_intent']}
        if (not isinstance(request, dict) or not isinstance(request.get('input'), dict) or
                not isinstance(request['input'].get('prompt'), str) or not request['input']['prompt'] or
                submission.get('request_hash') != _fingerprint(request)):
            return {**unknown, 'missing_evidence': ['frozen_original_request']}
    try:
        data = _module('wan').reconcile(str(task), provider_task_id, evidence)
    except Exception as exc:
        if getattr(exc, 'code', None) == 'RECONCILE_MISMATCH':
            return {**unknown, 'missing_evidence': ['provider_task_identity']}
        raise
    if data.get('phase') != 'SUBMITTED' or data.get('provider_task_id') != provider_task_id:
        return {**data, **unknown}
    # No fallthrough to wait: even a successful bind creates no download batch.
    return {**data, 'next_action': 'WAIT'}


def _resume(task, args):
    provider_task_id = getattr(args, 'provider_task_id', None)
    evidence_path = getattr(args, 'reconcile_evidence', None)
    if provider_task_id is not None or evidence_path is not None:
        if (not isinstance(provider_task_id, str) or
                not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]{0,127}', provider_task_id) or
                provider_task_id.lower().startswith('sk-') or not isinstance(evidence_path, str) or not evidence_path or
                any(getattr(args, name, None) is not None for name in ('request_ref', 'batch_id'))):
            _error('INVALID_ARGUMENT', '对账须配对 --provider-task-id ID --reconcile-evidence FILE；不与 wait flags 混用')
        return _reconcile(task, provider_task_id, evidence_path)
    # Facts, not a stale phase, choose the next NON-CHARGING action.
    submission = _read(task, 'submission.json') or {}
    manifest = _read(task, 'manifest.json', {})
    raw = manifest.get('assets', {}).get('raw')
    raw_path = (_inside(task, raw['path'], exists=False)
                if isinstance(raw, dict) and raw.get('path') else None)
    if raw_path is not None and raw_path.is_file():
        if _hash(raw_path) != raw['sha256']:
            _error('CHECKPOINT_INVALID', '登记 raw 的实际文件 hash 不匹配；不能当作已下载事实')
        return {'artifacts': {'raw': str(raw_path)}, 'next_action': 'DELIVERY_REQUIRED'}
    identifiers = [submission.get(key) for key in ('provider_task_id', 'task_id')]
    if any(isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]{0,127}', value)
           and not value.lower().startswith('sk-') for value in identifiers):
        return _wait(task, args)
    if (submission or _read(task, 'request.json')
            or _inside(task, 'generation-intent.json', exists=False).exists()):
        # A persisted intent without a verified supplier identity is never re-POSTed.
        return {'ok': False, 'error_code': 'SUBMISSION_UNKNOWN', 'next_action': 'RECONCILE', '_exit_code': 5}
    return {'next_action': 'PLAN_REQUIRED'}


def _inspect(task, args):
    if not args.asset:
        _error('INVALID_ARGUMENT', 'inspect 须指定 --asset')
    return _module('media').frames(str(task), args.asset, pts=args.pts, sample_fps=args.sample_fps)


def _selection_project(args) -> Path:
    if getattr(args, 'project', None) is not None:
        return _absolute(args.project, exists=True, directory=True)
    explicit = getattr(args, 'config', None)
    if explicit is None:
        _error('CONFIG_REQUIRED', 'config-check 须指定 --config、--project 或 --validated-config', 3,
               {'next_action': 'CONFIGURE_REQUIRED'})
    source = _config_path(explicit)
    project = source.parent.parent if source.parent.name == '.video-edit' else source.parent
    return _absolute(project, exists=True, directory=True)


def _config_check(args) -> dict:
    if getattr(args, 'config', None) is not None and getattr(args, 'validated_config', None) is not None:
        _error('INVALID_ARGUMENT', '--config 与 --validated-config 互斥')
    task = (_absolute(args.task, exists=True, directory=True)
            if getattr(args, 'task', None) else None)
    if task is not None and getattr(args, 'project', None) is not None:
        project = _absolute(args.project, exists=True, directory=True)
        tasks = project / '.video-edit' / 'tasks'
        if task == tasks or not task.is_relative_to(tasks):
            _error('CONFIG_SNAPSHOT_MISMATCH', '任务不属于指定项目', 3)
    validated = None
    if task is not None:
        with _module('state').locked(str(task)):
            existing = _read(task, 'config.snapshot.json')
            existing_record = _read(task, 'generation-config.json')
            if existing is not None or existing_record is not None:
                if existing is None or existing_record is None:
                    _error('CONFIG_SNAPSHOT_MISMATCH', '已有不完整的生成配置绑定；不按来源路径补齐', 3)
                validated = validated_config_from_dict(existing_record)
                if _config_fingerprint(existing) != validated.fingerprint:
                    _error('CONFIG_SNAPSHOT_MISMATCH', '任务快照与冻结生成配置记录不同', 3)
                incoming = _validated_argument(args)
                if incoming is not None and incoming.to_dict() != validated.to_dict():
                    _error('CONFIG_SNAPSHOT_MISMATCH', '显式绑定记录与已冻结任务不同', 3)
                explicit = getattr(args, 'config', None)
                if explicit is not None and _config_path(explicit) != validated.source_path:
                    _error('CONFIG_SNAPSHOT_MISMATCH', '显式路径与已冻结配置来源不同', 3)
    if validated is None:
        validated = _validated_argument(args)
        if validated is None:
            validated = resolve_generation_config(_selection_project(args), getattr(args, 'config', None))
    if task is not None:
        _config_snapshot(task, validated.snapshot, validated=validated)
    wan = _module('wan')
    selection = ('model', 'region', 'endpoint_profile') + wan.PARAMETERS
    snapshot = validated.snapshot
    report = {'schema_version': snapshot['schema_version'], 'audio': snapshot['audio'],
              'capability_version': snapshot['capability_version'],
              'wan': {field: snapshot['wan'][field] for field in selection}}
    artifacts = {'config': report, 'validated_config': validated.to_dict(),
                 'catalogs': {'model-capabilities.json': {'sha256': validated.capability_sha256,
                    'schema_version': 'wan-capabilities/1.0', 'version': snapshot['capability_version']}}}
    if task is not None:
        artifacts.update(snapshot=str(task / 'config.snapshot.json'),
                         generation_config=str(task / 'generation-config.json'))
    return {'configuration_status': 'VALID', 'source_path': str(validated.source_path),
            'source_file_sha256': validated.source_file_sha256,
            'config_fingerprint': validated.fingerprint,
            'readiness': _configuration_readiness(validated.fingerprint,
                validated.readiness.configuration_report_sha256).to_dict(),
            'artifacts': artifacts, 'next_action': 'PREPARE'}


def dispatch(command, args):
    """Frozen programmatic entry; args is an argparse Namespace or a dict."""
    if isinstance(args, dict):
        args = argparse.Namespace(**args)
    if command == 'doctor':
        return _result(data=_doctor(args))
    if command == 'config-check':
        return _result(data=_config_check(args))
    if command == 'prepare':
        return _result(data=_prepare(args))
    if command == 'schema':
        return _result(data={'artifacts': {'schema': _module('contracts').schema(args.name)}})
    task = _absolute(args.task, exists=True, directory=True)
    if command == 'plan-check':
        data = _plan_check(task, args)
    elif command == 'submit':
        data = _module('wan').submit(str(task))
    elif command == 'freeze-request':
        frozen = _module('wan').freeze_request(str(task))
        data = {'request_hash': frozen['request_hash'], 'bindings_hash': frozen['bindings_hash'],
                'artifacts': {'request': str(task / 'request.json'),
                              'request_binding': str(task / 'request-binding.json')}}
    elif command == 'wait':
        data = _wait(task, args)
    elif command == 'inspect':
        data = _inspect(task, args)
    elif command == 'status':
        data = {'artifacts': {'manifest': _read(task, 'manifest.json'),
            'state': _read(task, 'state.json'), 'submission': _read(task, 'submission.json'),
            'result': _read(task, 'result.json')}, 'next_action': 'RESUME'}
    elif command == 'resume':
        data = _resume(task, args)
    else:
        _error('INVALID_ARGUMENT', f'未知命令: {command}')
    return _result(task, data)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        _error('INVALID_ARGUMENT', message)

    def exit(self, status=0, message=None):
        if status:
            _error('INVALID_ARGUMENT', message or '参数错误')
        _error('HELP_REQUESTED', '请使用 schema 导出数据契约；可用命令: ' + ', '.join(COMMANDS), 0)

    def print_help(self, file=None):
        return


COMMANDS = ('doctor', 'config-check', 'prepare', 'schema', 'plan-check',
            'submit', 'wait', 'inspect', 'status', 'resume', 'freeze-request')


def _parser():
    parser = _Parser(prog='video_edit.py', allow_abbrev=False)
    sub = parser.add_subparsers(dest='command', required=True, parser_class=_Parser)
    for name in COMMANDS:
        cmd = sub.add_parser(name, allow_abbrev=False)
        if name not in {'doctor', 'config-check', 'prepare', 'schema'}:
            cmd.add_argument('--task', required=True)
        if name in {'doctor', 'prepare'}:
            cmd.add_argument('--project', required=True)
        if name in {'doctor', 'config-check'}:
            selection = cmd.add_mutually_exclusive_group()
            selection.add_argument('--config')
            selection.add_argument('--validated-config')
            if name == 'doctor':
                selection.add_argument('--config-snapshot')
        if name == 'config-check':
            cmd.add_argument('--project')
        if name == 'doctor':
            for flag in ('model', 'resolution', 'region', 'workspace-id', 'inference-base-url',
                         'upload-base-url', 'endpoint-profile', 'ratio'):
                cmd.add_argument('--' + flag)
            for flag in ('duration', 'seed'):
                cmd.add_argument('--' + flag, type=int)
            cmd.add_argument('--mode', choices=('generate', 'offline'), required=True)
        if name == 'prepare':
            cmd.add_argument('--mode', choices=('PLAN_ONLY', 'GENERATE'), required=True)
            cmd.add_argument('--source', required=True)
            cmd.add_argument('--product', '--reference', dest='product', required=True)
            cmd.add_argument('--target', required=True)
        if name == 'config-check':
            cmd.add_argument('--task')
        if name == 'schema':
            cmd.add_argument('name', choices=('Plan',))
        if name == 'plan-check':
            cmd.add_argument('--plan', required=True)
        if name in {'wait', 'resume'}:
            cmd.add_argument('--timeout', type=int, default=1800)
            cmd.add_argument('--request-ref')
            cmd.add_argument('--batch-id')
        if name == 'resume':
            cmd.add_argument('--provider-task-id')
            cmd.add_argument('--reconcile-evidence')
        if name == 'inspect':
            cmd.add_argument('--frames-only', action='store_true')
            cmd.add_argument('--asset')
            cmd.add_argument('--pts', type=int, nargs='+')
            cmd.add_argument('--sample-fps', type=float)
    return parser


class _Redactor:
    def __init__(self):
        self.values = {v for k, v in os.environ.items() if len(v) >= 8 and
                       (SECRET_NAME.search(k) or k == 'DASHSCOPE_API_KEY')}

    def text(self, value):
        for secret in sorted(self.values, key=len, reverse=True):
            value = value.replace(secret, '[REDACTED]')
        value = re.sub(r'(?i)Bearer\s+[^\s\"\']+', 'Bearer [REDACTED]', value)
        value = re.sub(r'https?://[^\s\"<>]+', lambda m: m.group().split('?')[0].split('#')[0]
                       + ('?[REDACTED]' if '?' in m.group() else ''), value)
        value = re.sub(r'(?i)(api[_-]?key|token|authorization|secret|signature)\s*[=:]\s*[^\s,;]+',
                       r'\1=[REDACTED]', value)
        return value

    def data(self, value):
        if isinstance(value, dict):
            return {self.text(str(k)): ('[REDACTED]' if SECRET_NAME.search(str(k)) and
                k not in {'api_key_env', 'credential_present'} else self.data(v)) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.data(v) for v in value]
        if isinstance(value, str):
            return self.text(value)
        return value


class _Log(io.TextIOBase):
    def __init__(self, target, redactor):
        self.target, self.redactor = target, redactor
        self.pending = ''

    def write(self, value):
        self.pending += value
        while '\n' in self.pending:
            line, self.pending = self.pending.split('\n', 1)
            self.target.write(self.redactor.text(line) + '\n')
        return len(value)

    def flush(self):
        if self.pending:
            self.target.write(self.redactor.text(self.pending))
            self.pending = ''
        self.target.flush()


def main(argv=None):
    redactor = _Redactor()
    stdout, stderr = sys.stdout, sys.stderr
    logs = _Log(stderr, redactor)
    task = None
    with redirect_stdout(logs), redirect_stderr(logs):
        try:
            args = _parser().parse_args(argv)
            cfg = None
            if getattr(args, 'task', None):
                task = _absolute(args.task, exists=True, directory=True)
                # Redaction reference only; absent for PLAN_ONLY tasks. Never select
                # a project/source configuration merely to initialize logging.
                cfg = _read(task, 'config.snapshot.json')
            if cfg:
                # Resolve the explicitly configured reference for log redaction only;
                # never persist a credential value or credential-derived hash.
                env_name = cfg.get('wan', {}).get('api_key_env')
                credential_ref = cfg.get('credential_ref')
                if not env_name:
                    env_name = credential_ref.get('env') if isinstance(credential_ref, dict) else credential_ref
                key = os.environ.get(env_name) if env_name else None
                if key:
                    redactor.values.add(key)
            result = dispatch(args.command, args)
            code = result.pop('_exit_code', 0)
        except Exception as exc:
            code = getattr(exc, 'exit_code', 4)
            if code not in (0, 2, 3, 4, 5, 6):
                code = 4
            try:
                result = _result(task)
            except Exception:
                result = _result()
            result.update(ok=code == 0, error_code=getattr(exc, 'code', 'EXECUTION_FAILED'),
                          message=str(exc))
            if getattr(exc, 'details', None) is not None:
                result['details'] = exc.details
            if result['error_code'] == 'SUBMISSION_UNKNOWN':
                result['next_action'] = 'RECONCILE'
            logs.write(f'{result["error_code"]}: {exc}\n')
        finally:
            logs.flush()
    stdout.write(json.dumps(redactor.data(result), ensure_ascii=False, allow_nan=False, default=str) + '\n')
    stdout.flush()
    return code


if __name__ == '__main__':
    raise SystemExit(main())
