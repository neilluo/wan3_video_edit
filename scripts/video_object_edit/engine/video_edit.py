"""Source-only CLI: local workflow orchestration, never implicit generation.

Runtime imports are deliberately lazy: doctor can explain a missing runtime and
API gaps are execution failures, not successful placeholder commands.
"""
from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import sys
from typing import TYPE_CHECKING
import uuid

from video_object_edit.engine.runtime import _absolute, _error, _module

if TYPE_CHECKING:
    from video_object_edit.engine.configuration import ValidatedConfig

SECRET_NAME = re.compile(r'api[_-]?key(?!_env)|token|authorization|password|secret|signature', re.I)
KEY_MESSAGE = ('未配置 {env}，无法上传或调用 Wan；请在运行 Qoder 的环境中配置，'
               '不要贴到聊天或写入 Skill。也可先使用已有成片进行离线检查。')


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
    return _module('video_object_edit.storage.state').read_json(str(task), relative)


def _write(task, relative, data, *, create_only=False):
    _module('video_object_edit.storage.state').atomic_json(str(task), relative, data, create_only=create_only)


def _hash(path):
    h = hashlib.sha256()
    with _absolute(path, exists=True).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def _fingerprint(data):
    return _module('video_object_edit.storage.state').fingerprint(data)


def _overrides(args):
    result = {}
    for key in ('model', 'resolution', 'region', 'workspace_id', 'inference_base_url',
                'upload_base_url', 'endpoint_profile', 'ratio', 'duration', 'seed'):
        if getattr(args, key, None) is not None:
            result.setdefault('wan', {})[key] = getattr(args, key)
    return result


def _project_config(args):
    from video_object_edit.engine.configuration import resolve_generation_config
    project = _absolute(args.project, exists=True, directory=True)
    if _overrides(args):
        _error('CONFIG_OVERRIDE_FORBIDDEN', '预检不得覆盖已选择配置；请使用 configure 的正式配置', 3)
    return project, resolve_generation_config(project, getattr(args, 'config', None))


def _config_snapshot(task, snapshot: dict, *, validated: ValidatedConfig, bound_record=None) -> None:
    """Bind the exact validated snapshot and record; never rederive task fields."""
    from video_object_edit.engine.configuration import _config_fingerprint, validated_config_from_dict
    checked = validated_config_from_dict(validated.to_dict())
    if _config_fingerprint(snapshot) != checked.fingerprint:
        _error('CONFIG_SNAPSHOT_MISMATCH', '任务快照与生成配置绑定记录指纹不同', 3)
    record = checked.to_dict()
    state = _module('video_object_edit.storage.state')
    with state.locked(str(task)):
        if _module('video_object_edit.adapters.wan')._mode(str(task)) != 'GENERATE':
            _error('MODE_NOT_GENERATE', '只有 GENERATE 模式任务可以写生成配置快照', 3)
        existing = _read(task, 'config.snapshot.json')
        existing_record = _read(task, 'generation-config.json')
        if existing is not None or existing_record is not None:
            if existing == snapshot and existing_record == record:
                return  # Frozen evidence is idempotent even if the source later changes.
            _error('CONFIG_SNAPSHOT_MISMATCH', '任务里已有不同或不完整的生成配置绑定记录', 3)
        bound = False
        if bound_record is not None:
            from video_object_edit.engine.configuration import _config_path
            record_path = _config_path(bound_record)
            project = Path(task).parents[2]
            if (record_path.parent.parent == project / '.video-edit' / 'pipelines'
                    and record_path.name in ('generation-config.json', 'revised-generation-config.json')):
                # The parent pipeline holds its job lock while waiting for this subprocess.
                checkpoint = state._read_json(str(record_path.parent), 'checkpoint.json')
                if (isinstance(checkpoint, dict) and checkpoint.get('task_path') == str(task)
                        and isinstance(checkpoint.get('artifacts'), dict)):
                    original, digest = state._read_json(str(record_path.parent), record_path.name, with_hash=True)
                    bound = (checkpoint['artifacts'].get(str(record_path.relative_to(project))) == digest
                             and original == record)
        if not bound:
            from video_object_edit.engine.configuration import verify_config_source
            verify_config_source(checked)
        _write(task, 'config.snapshot.json', snapshot, create_only=True)
        _write(task, 'generation-config.json', record, create_only=True)


def _validated_argument(args) -> ValidatedConfig | None:
    from video_object_edit.engine.configuration import _config_bytes, _config_json, _config_path, validated_config_from_dict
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
        from video_object_edit.engine.configuration import (_capability_document, _config_bytes, _config_json,
                                                             _config_path, _configuration_readiness,
                                                             validate_frozen_generation_snapshot)
        if snapshot_path is not None:
            if getattr(args, 'config', None) or getattr(args, 'validated_config', None) or _overrides(args):
                _error('INVALID_ARGUMENT', '已冻结快照不能与其他配置或覆盖参数混用')
            path = _config_path(snapshot_path)
            if path.name != 'config.snapshot.json' or not path.parent.is_relative_to(project / '.video-edit' / 'tasks'):
                _error('UNSAFE_PATH', '凭据恢复只接受本项目任务里的已冻结配置快照')
            document, _ = _capability_document()
            snapshot = validate_frozen_generation_snapshot(_config_json(_config_bytes(path)))
            _module('video_object_edit.adapters.wan')._endpoint(snapshot, document)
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
    media = _module('video_object_edit.media.media')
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
    inputs = {'source': _absolute(args.source, exists=True),
              'reference': _absolute(args.product, exists=True)}
    media, state = _module('video_object_edit.media.media'), _module('video_object_edit.storage.state')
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
    paths = {}
    for role, original in inputs.items():
        kind = 'image' if role == 'reference' else 'video'
        input_id = role + '_input'
        original_record = state.register_asset(str(task), str(original), kind=kind,
                                               metadata={'asset_id': input_id, 'origin': 'user_input'})
        normalizer = media.normalize_image if kind == 'image' else media.normalize_video
        normalized = normalizer(str(task / original_record['path']), str(task))
        working = Path(normalized['working_path'])
        meta = normalized['metadata']
        provenance = {'input_asset_id': input_id, 'input_sha256': original_record['sha256'],
                      'input_path': original_record['path'], 'conversion': normalized['method'],
                      'input_probe': normalized['input']}
        if kind == 'video':
            provenance['time_source'] = normalized['time_source']
            provenance['original_time_base'] = normalized['input']['time_base']
            provenance['original_origin_pts'] = normalized['input']['origin_pts']
            provenance['working_time_authority'] = 'decoded_working_pts_index'
        state.register_asset(str(task), str(working), kind=kind,
                             metadata={**meta, 'asset_id': role, 'role': role,
                                       'input_provenance': provenance})
        paths[role] = working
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
        'unresolved': ['Qoder 必须阅读真实帧并编写 Plan；切镜/特效邻帧另经 inspect 追加；此文件是上下文，不是冻结 Plan。']}
    with state.locked(str(task)):
        _write(task, 'plan.context.json', context, create_only=True)
    return {'task_id': task_id, 'phase': 'PREPARED', 'artifacts': {'task': str(task),
        'manifest': str(task / 'manifest.json'), 'plan_context': str(task / 'plan.context.json')},
        'next_action': 'PLAN_REQUIRED'}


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
    plan = _module('video_object_edit.contracts').validate('Plan', supplied, context=context)
    relative = _module('video_object_edit.storage.job_store').publish_plan(task, plan)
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
    if _module('video_object_edit.adapters.wan')._mode(str(task)) == 'PLAN_ONLY':
        _error('PLAN_ONLY_TASK', '只看 Prompt 的任务不能等待下载', 3)
    request_ref = getattr(args, 'request_ref', None)
    batch_id = getattr(args, 'batch_id', None)
    for value in (request_ref, batch_id):
        if value is not None and not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value):
            _error('INVALID_ARGUMENT', 'request-ref/batch-id 须为非秘密标识')
    state = _module('video_object_edit.storage.state')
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
        return _module('video_object_edit.adapters.wan').wait(str(task), request_ref=request_ref,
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
    with _module('video_object_edit.storage.state').locked(str(task)):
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
        data = _module('video_object_edit.adapters.wan').reconcile(str(task), provider_task_id, evidence)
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
    return _module('video_object_edit.media.media').frames(str(task), args.asset, pts=args.pts, sample_fps=args.sample_fps)


def _selection_project(args) -> Path:
    if getattr(args, 'project', None) is not None:
        return _absolute(args.project, exists=True, directory=True)
    explicit = getattr(args, 'config', None)
    if explicit is None:
        _error('CONFIG_REQUIRED', 'config-check 须指定 --config、--project 或 --validated-config', 3,
               {'next_action': 'CONFIGURE_REQUIRED'})
    from video_object_edit.engine.configuration import _config_path
    source = _config_path(explicit)
    project = source.parent.parent if source.parent.name == '.video-edit' else source.parent
    return _absolute(project, exists=True, directory=True)


def _config_check(args) -> dict:
    from video_object_edit.engine.configuration import (_config_fingerprint, _config_path, _configuration_readiness,
                                                         resolve_generation_config, validated_config_from_dict)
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
        with _module('video_object_edit.storage.state').locked(str(task)):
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
            from video_object_edit.engine.configuration import verify_config_source
            verify_config_source(validated)
    if task is not None:
        _config_snapshot(task, validated.snapshot, validated=validated,
                         bound_record=getattr(args, 'validated_config', None))
    wan = _module('video_object_edit.adapters.wan')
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
        return _result(data={'artifacts': {'schema': _module('video_object_edit.contracts').schema(args.name)}})
    task = _absolute(args.task, exists=True, directory=True)
    if command == 'plan-check':
        data = _plan_check(task, args)
    elif command == 'submit':
        data = _module('video_object_edit.adapters.wan').submit(str(task))
    elif command == 'freeze-request':
        frozen = _module('video_object_edit.adapters.wan').freeze_request(str(task))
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
