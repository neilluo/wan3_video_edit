"""V2 checkpointed CLI: parse arguments and delegate to PipelineController."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
from typing import TYPE_CHECKING
from uuid import uuid4

from video_object_edit.contracts import VideoEditError, non_secret, redact
from video_object_edit.observability import prompt_log
from video_object_edit.storage import state
from video_object_edit.stages.intent_stage import IntentClassifier
from video_object_edit.application.pipeline_state import AnalysisSpec, GenerateSpec, JobSpec, PipelineJob, _UNTIL_ORDER
from video_object_edit.storage.job_store import (JobStore, load_bound_generation_config,
                                                 read_bound_job_record, read_configuration_failure_log)
from video_object_edit.application.confirmed_plan import ConfirmedPlan, load_confirmed_analysis
from video_object_edit.adapters.engine_client import EngineCLI, TaskEngine
from video_object_edit.storage.decision_session import DecisionSession
from video_object_edit.observability.prompt_journal import PromptJournal, log_prompt
from video_object_edit.application.pipeline_controller import PipelineController, _generation_committed, _read, _fail

if TYPE_CHECKING:
    from video_object_edit.engine.configuration import ValidatedConfig

_LIMIT = 2 * 1024 * 1024
_CHOICE_TOKEN = re.compile(r'[A-Za-z0-9_-]{1,64}\Z')
_CONFIG_WAIT_CODES = {'CONFIG_REQUIRED', 'CONFIG_MIGRATION_REQUIRED', 'CONFIG_REPAIR_REQUIRED',
                      'LEGACY_REPAIR_APPROVAL_REQUIRED'}
_INTENT_QUESTION = '无法确定这条要求是否是要修改已有视频。请确认是否按视频编辑处理。'
_INTENT_OPTIONS = (
    {'id': 'edit', 'label': '是，按视频编辑继续', 'description': '继续分析画面并改写成 Wan3 提示词，再按既有保护提交生成'},
    {'id': 'cancel', 'label': '否，取消', 'description': '不处理，结束本任务；不上传、不提交、不扣费'})


def _failure_result(error, code, job, controller):
    prompts = {}
    if controller:
        try:
            prompts = controller.journal.fields()
        except Exception:
            prompts = {}
    return {'completed': False, 'phase': 'RECONCILE' if code == 'SUBMISSION_UNKNOWN' else 'STOPPED',
            'error_code': code, 'message': error.message if isinstance(error, VideoEditError) else '视频编辑流程未完成。',
            'video': None, 'acceptance': 'PENDING',
            'planning_calls': controller.planning_calls if controller else [],
            'request_ref': job.request_ref if job else None,
            'task_id': controller.cp.get('task_id') if controller else None,
            'task_path': str(controller.task) if controller and controller.task else None,
            **(error.details if isinstance(error, VideoEditError) and isinstance(error.details, dict) else {}),
            **(controller.planning_info if controller else {}), **prompts}


def _unclear_result(response, original, *, resumable):
    return {'completed': False, 'phase': 'NEEDS_USER_CHOICE', 'choice_kind': 'INTENT_UNCLEAR',
            'reason_code': 'INTENT_UNCLEAR', 'intent': 'UNCLEAR', 'reason': response['value']['reason'],
            'question': _INTENT_QUESTION, 'options': [dict(option) for option in _INTENT_OPTIONS],
            'image_path': None, 'resumable': resumable, 'original_prompt': original,
            'message': ('需要用户确认意图后才能继续；未上传、未提交、未扣费。' if resumable else
                        '无法确定这是否是视频编辑请求，请向用户确认；确认要编辑后，提供原视频和参考图再运行。'),
            'video': None, 'acceptance': 'PENDING'}


def _intent_stop(data, response, job):
    original = data.get('target')
    verdict = response['value']['intent']
    if verdict == 'NOT_VIDEO_EDIT':
        result = _intent_rejection(response)
        event, status, extra = 'REJECTED', 'REJECTED', {'error_code': 'NOT_VIDEO_EDIT'}
    else:
        result = _unclear_result(response, original, resumable=False)
        event, status = 'NEEDS_USER_CHOICE', 'PENDING'
        extra = {'choice_kind': 'INTENT_UNCLEAR', 'question': _INTENT_QUESTION,
                 'options': [option['id'] for option in _INTENT_OPTIONS]}
    result.update(original_prompt=original, request_ref=job.request_ref if job else None)
    if isinstance(data.get('project'), str):
        project = Path(os.path.abspath(data['project']))
        result['prompt_log'] = str(prompt_log.project_log_path(project))
        error = log_prompt(project, event, status, original, job_root=job.root if job else None, key='intent',
                           request_ref=result['request_ref'], intent=verdict,
                           reason=str(response['value']['reason'])[:4000], **extra)
        if error:
            result['prompt_log_error'] = error
    return result


def _intent_rejection(response):
    return {'completed': False, 'phase': 'REJECTED', 'error_code': 'NOT_VIDEO_EDIT',
            'message': '该请求不是视频编辑任务，不能执行。',
            'reason': response['value']['reason'], 'video': None, 'acceptance': 'PENDING'}


def _intent_accepted(response, request_ref=None):
    return {'completed': True, 'phase': 'INTENT_ACCEPTED', 'stage': 'intent',
            'intent': 'VIDEO_EDIT', 'next_action': 'UNDERSTANDING',
            'message': '已识别为视频编辑请求，可以进入编辑流程。',
            'reason': response['value']['reason'],
            'request_ref': request_ref,
            'video': None, 'acceptance': 'PENDING'}


def _derive_analysis_ref(data):
    """Derive automatic request_ref for analyze; never includes until."""
    base = {'project': data['project'], 'target': data['target']}
    if data.get('source') and data.get('product'):
        base['inputs'] = {name: state.hash_file(data[name])
                          for name in ('source', 'product') if data.get(name)}
    return 'edit-' + state.fingerprint(base)[:24]


def _preflight_generation_config(project, config_path, engine):
    from video_object_edit.engine.configuration import resolve_generation_config, verify_config_source
    validated = resolve_generation_config(project, config_path)
    with tempfile.TemporaryDirectory(prefix='video-edit-config-') as temporary:
        directory = Path(os.path.realpath(temporary))
        state.atomic_json(str(directory), 'validated.json', validated.to_dict(), create_only=True)
        result = engine.call(['doctor', '--project', str(project), '--validated-config',
                              str(directory / 'validated.json'), '--mode', 'generate'])
    if result.get('ok') is not True:
        raise VideoEditError(result.get('error_code') or 'ENGINE_ERROR',
                             result.get('message') or '生成配置预检未通过。', exit_code=3,
                             details={'configuration_status': 'VALID',
                                      'config_source': str(validated.source_path)})
    verify_config_source(validated)
    return validated


def precheck_model(project):
    """Local-only DashScope preflight; no job, materials, llm-config or network."""
    from video_object_edit.adapters.bailian import BailianClient, dependency_status
    from video_object_edit.engine.configuration import resolve_llm_config
    try:
        project = Path(project)
        report = BailianClient(resolve_llm_config(project), project).precheck()
        report['completed'] = report['configuration_status'] == 'READY'
        return report
    except VideoEditError as error:
        details = error.details if isinstance(error.details, dict) else {}
        missing = list(details.get('missing') or [])
        missing.extend(field for field in details.get('required_fields', []) if field not in missing)
        return {'provider': details.get('provider', 'dashscope-bailian'),
                'configuration_status': 'NOT_READY', 'credential_present': False,
                'dependencies': dependency_status(), 'network_checked': False,
                'error_code': error.code, 'message': error.message, 'missing': missing,
                'completed': False}


def _inherit_model_environment(result, args, arguments):
    if (not isinstance(result, dict) or result.get('error_code') != 'MISSING_API_KEY'
            or result.get('provider') != 'dashscope-bailian'
            or result.get('network_checked') is not False
            or os.environ.get('_VIDEO_EDIT_LOGIN_ENV') == '1'):
        return
    shell = os.environ.get('SHELL', '/bin/zsh' if sys.platform == 'darwin' else '')
    if shell not in ('/bin/zsh', '/bin/bash') or not os.path.isfile(shell):
        _fail('ENVIRONMENT_RECOVERY_UNAVAILABLE')
    forwarded = list(arguments)
    if args.command in ('analyze', 'run') and result.get('request_ref'):
        if not any(arg.split('=', 1)[0] == '--request-ref' for arg in forwarded):
            forwarded += ['--request-ref', result['request_ref']]
    entry = str(Path(__file__).resolve().parents[2] / 'video_pipeline.py')
    os.execve(shell, [shell, '-lic', 'exec "$@"', 'video-pipeline', sys.executable,
                      '-B', entry, *forwarded], {**os.environ, '_VIDEO_EDIT_LOGIN_ENV': '1'})


def _derive_run_ref(data, validated=None):
    checked = JobSpec.from_dict({**data, 'request_ref': 'auto'})
    configuration = None
    if checked.mode == 'GENERATE':
        if validated is None:
            _fail('CONFIG_PREFLIGHT_REQUIRED')
        configuration = validated.snapshot
    base = {'project': str(checked.project), 'target': checked.target,
            'configuration': configuration,
            'policy': _read(checked.policy) if checked.policy else None,
            'inputs': {name: state.hash_file(str(getattr(checked, name)))
                       for name in ('source', 'product') if getattr(checked, name)}}
    ref = 'edit-' + state.fingerprint({**base, 'mode': checked.mode})[:24]
    if checked.mode == 'GENERATE':
        legacy_ref = 'edit-' + state.fingerprint(base)[:24]
        if (checked.project / '.video-edit' / 'pipelines' / legacy_ref / 'checkpoint.json').exists():
            raise VideoEditError('LEGACY_JOB_EXISTS', '生成模式对应的旧作业已存在，请用原作业标识恢复。',
                                 details={'legacy_request_ref': legacy_ref})
    return ref


def _run_job(spec, vision_client=None, engine_client=None, semaphore=None, choice=None):
    logger = None
    job = controller = None
    intent_response = None
    try:
        data = spec.to_dict() if isinstance(spec, JobSpec) else dict(spec)
        for name in ('product', 'target', 'config', 'policy'):
            data.setdefault(name, None)
        if data.get('mode') == 'PLAN_ONLY':
            data['config'] = None
        engine = engine_client if engine_client is not None else EngineCLI()
        validated = None
        if data.get('request_ref') is None and data.get('mode') == 'GENERATE':
            validated = _preflight_generation_config(Path(data['project']), data.get('config'), engine)
        if data.get('request_ref') is None:
            if not isinstance(data.get('source'), str) or not isinstance(data.get('product'), str):
                data['request_ref'] = 'edit-' + state.fingerprint({k: data.get(k) for k in ('project', 'target', 'mode')})[:24]
            else:
                data['request_ref'] = _derive_run_ref(data, validated)
        job = PipelineJob(Path(data['project']), data['request_ref'])
        if data.get('mode') == 'GENERATE' and _read(job.root / 'checkpoint.json') is None:
            validated = validated or _preflight_generation_config(job.project, data.get('config'), engine)
        with job.lock():
            cp = job.load_state()
            if cp:
                for relative, digest in cp['artifacts'].items():
                    if state.hash_file(str(job.project / relative)) != digest:
                        _fail('ARTIFACT_MISMATCH')
                saved = _read(job.root / 'spec.json')
                if saved['spec'].get('mode') != data.get('mode'):
                    _fail('MODE_MISMATCH')
                if saved['spec'] != data:
                    _fail('CHECKPOINT_MISMATCH')
                existing_task = Path(cp['task_path']) if cp.get('task_path') else None
                if not _generation_committed(existing_task, cp['phase']):
                    for name, digest in saved['input_hashes'].items():
                        if state.hash_file(data[name]) != digest:
                            _fail('CHECKPOINT_MISMATCH')
            task = Path(cp['task_path']) if cp and cp.get('task_path') else None
            if data.get('mode') == 'GENERATE' and not _generation_committed(task, cp['phase'] if cp else 'CREATED'):
                from video_object_edit.engine.configuration import verify_config_source
                if cp is not None:
                    validated = load_bound_generation_config(job, cp)
                if validated is None:
                    _fail('CONFIG_PREFLIGHT_REQUIRED')
                verify_config_source(validated)
            from video_object_edit.observability.pipeline_log import PipelineLogger
            trace_id = state.fingerprint({'project': str(job.project), 'request_ref': job.request_ref})[:32]
            logger = PipelineLogger(job.root / 'logs', trace_id)
            if not _generation_committed(task, cp['phase'] if cp else 'CREATED'):
                cached_intent = _read(job.root / 'edit-intent.json')
                if cp and cached_intent is not None:
                    read_bound_job_record(job, cp, 'edit-intent.json')
                if cp and (job.root / 'llm-config.json').exists():
                    read_bound_job_record(job, cp, 'llm-config.json')
                if cached_intent is None and data.get('policy') is not None:
                    from video_object_edit.application.pipeline_state import validate_chat_recipient
                    validate_chat_recipient(_read(data['policy']))
                if cached_intent is not None or intent_response is None:
                    intent_response = IntentClassifier(vision_client, semaphore, project=job.project, job_root=job.root,
                        logger=logger, allow_new=cp is None).classify(
                        data.get('target'), cached=cached_intent)
                if intent_response['value']['intent'] == 'NOT_VIDEO_EDIT':
                    return _intent_stop(data, intent_response, job)
                if not isinstance(data.get('source'), str) or not isinstance(data.get('product'), str):
                    if intent_response['value']['intent'] == 'UNCLEAR':
                        return _intent_stop(data, intent_response, job)
                    raise VideoEditError('GENERATION_INPUT_REQUIRED', '已识别为视频编辑，但当前流程需要原视频和参考图。')
                prompt_log.validate_prompt(data.get('target'))
            if _generation_committed(task, cp['phase'] if cp else 'CREATED'):
                spec = JobSpec(**{**data, **{
                    name: Path(data[name]) if data[name] is not None else None
                    for name in ('project', 'source', 'product', 'config', 'policy')}})
            else:
                spec = JobSpec.from_dict(data)
            if isinstance(engine, EngineCLI):
                engine.logger = logger
            cp = cp or {'phase': 'CREATED', 'artifacts': {}}
            store = JobStore(spec, job, cp, logger)
            if (job.root / 'llm-config.json').exists():
                store.bind(job.root / 'llm-config.json')
            task_engine = TaskEngine(store, engine)
            journal = PromptJournal(store)
            decisions = DecisionSession(store, journal, choice=choice)
            controller = PipelineController(store, task_engine, journal, decisions, vision_client,
                                            semaphore or threading.BoundedSemaphore(1))
            if _read(job.root / 'spec.json') is None:
                store.write_job('spec.json', {'spec': spec.to_dict(), 'input_hashes': {
                    name: state.hash_file(str(getattr(spec, name)))
                    for name in ('source', 'product', 'config', 'policy') if getattr(spec, name)}})
            if validated is not None:
                store.write_job('generation-config.json', validated.to_dict())
            result = None
            if intent_response is not None:
                store.write_job('edit-intent.json', intent_response)
                logger.emit('edit_intent', intent=intent_response['value']['intent'])
                if intent_response['value']['intent'] == 'UNCLEAR':
                    result = decisions.intent_question(intent_response)
            logger.emit('job_start', request_ref=spec.request_ref, task_id=cp.get('task_id'))
            if result is None:
                result = controller.run()
            result.update(request_ref=job.request_ref, task_id=controller.cp.get('task_id'),
                          task_path=str(controller.task) if controller.task else None)
            result.update(controller.planning_info)
            result.update(controller.journal.fields())
            logger.emit('job_end', completed=result['completed'], phase=result['phase'])
            logger.close()
            logger = None
            return result
    except Exception as error:
        code = error.code if isinstance(error, VideoEditError) else 'DEPENDENCY_UNAVAILABLE' if isinstance(error, ImportError) else 'LOG_IO_ERROR' if isinstance(error, OSError) else 'PIPELINE_ERROR'
        if logger:
            try:
                logger.emit('job_error', error_code=code, error_type=type(error).__name__)
                logger.close()
            except (OSError, ValueError):
                code = 'LOG_IO_ERROR'
            logger = None
        return _failure_result(error, code, job, controller)
    finally:
        if logger:
            logger.close()


def _run_analysis(spec, vision_client=None, engine_client=None, semaphore=None, choice=None):
    """Execute an analysis job with cumulative stop points (intent/understanding/prompt)."""
    logger = None
    job = controller = None
    intent_response = None
    try:
        data = spec.to_dict() if isinstance(spec, AnalysisSpec) else dict(spec)
        until = data.pop('until', 'prompt')
        if until not in _UNTIL_ORDER:
            raise VideoEditError('INVALID_DATA', 'until must be intent, understanding or prompt')
        if data.pop('mode', 'PLAN_ONLY') != 'PLAN_ONLY':
            _fail('MODE_MISMATCH')
        for name in ('source', 'product', 'config', 'policy'):
            data.setdefault(name, None)
        data['config'] = None
        non_secret(data)
        if data.get('request_ref') is None:
            data['request_ref'] = _derive_analysis_ref(data)
        data = AnalysisSpec.from_dict(data).to_dict()
        job = PipelineJob(Path(data['project']), data['request_ref'])
        with job.lock():
            cp = job.load_state()
            if ((job.root / 'confirmed-plan.json').exists()
                    or (job.root / 'generate-association.json').exists()
                    or ((cp is not None or (job.root / 'spec.json').exists())
                        and _read(job.root / 'analysis-request.json') is None)):
                raise VideoEditError('MODE_MISMATCH', '此标识已关联其他作业，不能用于分析。')
            if cp:
                for relative, digest in cp['artifacts'].items():
                    if state.hash_file(str(job.project / relative)) != digest:
                        _fail('ARTIFACT_MISMATCH')
            _save_analysis_request(job, data)
            _save_analysis_progress(job, until)
            task = Path(cp['task_path']) if cp and cp.get('task_path') else None
            from video_object_edit.observability.pipeline_log import PipelineLogger
            trace_id = state.fingerprint({'project': str(job.project), 'request_ref': job.request_ref})[:32]
            logger = PipelineLogger(job.root / 'logs', trace_id)
            if not _generation_committed(task, cp['phase'] if cp else 'CREATED'):
                cached_intent = _read(job.root / 'edit-intent.json')
                if cp and cached_intent is not None:
                    read_bound_job_record(job, cp, 'edit-intent.json')
                if cp and (job.root / 'llm-config.json').exists():
                    read_bound_job_record(job, cp, 'llm-config.json')
                if cached_intent is None and data.get('policy') is not None:
                    from video_object_edit.application.pipeline_state import validate_chat_recipient
                    validate_chat_recipient(_read(data['policy']))
                if cached_intent is not None or intent_response is None:
                    intent_response = IntentClassifier(vision_client, semaphore, project=job.project, job_root=job.root,
                        logger=logger, allow_new=cp is None).classify(
                        data.get('target'), cached=cached_intent)
                if intent_response['value']['intent'] == 'NOT_VIDEO_EDIT':
                    return _intent_stop(data, intent_response, job)
                if data.get('source'):
                    prompt_log.validate_prompt(data.get('target'))
            if data.get('source') and data.get('product'):
                _save_analysis_materials(job, data)
            cp = cp or {'phase': 'CREATED', 'artifacts': {}}
            if data.get('source') and data.get('product'):
                job_data = {k: v for k, v in data.items()}
                job_data['mode'] = 'PLAN_ONLY'
                job_spec = JobSpec.from_dict(job_data)
            else:
                job_spec = AnalysisSpec.from_dict(data)
            store = JobStore(job_spec, job, cp, logger)
            if (job.root / 'llm-config.json').exists():
                store.bind(job.root / 'llm-config.json')
            store.bind(job.root / 'analysis-request.json')
            if data.get('source') and data.get('product'):
                store.bind(job.root / 'analysis-materials.json')
                store.write_job('spec.json', {'spec': job_spec.to_dict(), 'input_hashes': {
                    name: state.hash_file(str(getattr(job_spec, name)))
                    for name in ('source', 'product', 'config', 'policy') if getattr(job_spec, name)}})
            engine = engine_client if engine_client is not None else EngineCLI(logger=logger)
            task_engine = TaskEngine(store, engine)
            journal = PromptJournal(store)
            decisions = DecisionSession(store, journal, choice=choice)
            controller = PipelineController(store, task_engine, journal, decisions, vision_client,
                                            semaphore or threading.BoundedSemaphore(1))
            if intent_response is not None and intent_response['value']['intent'] == 'UNCLEAR':
                unclear_result = _handle_analysis_unclear(job, data, intent_response, choice, until,
                                                          store, journal, decisions, logger)
                if unclear_result is not None:
                    logger.close()
                    logger = None
                    return unclear_result
                intent_response = _read(job.root / 'edit-intent.json')
            if until == 'intent':
                if intent_response is not None and intent_response['value']['intent'] == 'VIDEO_EDIT':
                    store.write_job('edit-intent.json', intent_response)
                    if store.task is None and cp['phase'] == 'CREATED':
                        store.set_phase('INTENT_ACCEPTED')
                    result = _intent_accepted(intent_response, request_ref=job.request_ref)
                    result.update(journal.fields())
                    logger.emit('job_end', completed=result['completed'], phase=result['phase'])
                    logger.close()
                    logger = None
                    return result
            if not data.get('source') or not data.get('product'):
                raise VideoEditError('GENERATION_INPUT_REQUIRED', '已识别为视频编辑，但当前流程需要原视频和参考图。')
            if intent_response is not None:
                store.write_job('edit-intent.json', intent_response)
                logger.emit('edit_intent', intent=intent_response['value']['intent'])
            logger.emit('job_start', request_ref=job_spec.request_ref, task_id=cp.get('task_id'))
            if store.task is None and cp['phase'] == 'INTENT_ACCEPTED':
                store.set_phase('CREATED')
            result = controller.analyze(until)
            if result is None:
                result = _intent_accepted(intent_response, request_ref=job.request_ref)
            result.update(request_ref=job.request_ref, task_id=controller.cp.get('task_id'),
                          task_path=str(controller.task) if controller.task else None)
            result.update(controller.planning_info)
            result.update(controller.journal.fields())
            logger.emit('job_end', completed=result['completed'], phase=result['phase'])
            logger.close()
            logger = None
            return result
    except Exception as error:
        code = error.code if isinstance(error, VideoEditError) else 'DEPENDENCY_UNAVAILABLE' if isinstance(error, ImportError) else 'LOG_IO_ERROR' if isinstance(error, OSError) else 'PIPELINE_ERROR'
        if logger:
            try:
                logger.emit('job_error', error_code=code, error_type=type(error).__name__)
                logger.close()
            except (OSError, ValueError):
                code = 'LOG_IO_ERROR'
            logger = None
        return _failure_result(error, code, job, controller)
    finally:
        if logger:
            logger.close()


def _save_analysis_request(job, data):
    """Persist immutable analysis request marker (no until, no Wan config)."""
    record = {'project': str(data['project']), 'target': data['target'],
              'request_ref': data['request_ref'], 'mode': 'PLAN_ONLY'}
    if data.get('source'):
        record['source'] = data['source']
    if data.get('product'):
        record['product'] = data['product']
    existing = _read(job.root / 'analysis-request.json')
    if existing is not None:
        if existing.get('target') != record.get('target'):
            _fail('CHECKPOINT_MISMATCH')
        return
    state.atomic_json(str(job.root), 'analysis-request.json', record, create_only=True)


def _save_analysis_materials(job, data):
    """Persist material bindings for analysis (create-only, never overwrite)."""
    if not data.get('source') or not data.get('product'):
        return
    record = {'source': data['source'], 'product': data['product'],
              'source_hash': state.hash_file(data['source']),
              'product_hash': state.hash_file(data['product'])}
    existing = _read(job.root / 'analysis-materials.json')
    if existing is not None:
        if existing.get('source_hash') != record['source_hash'] or existing.get('product_hash') != record['product_hash']:
            _fail('CHECKPOINT_MISMATCH')
        return
    state.atomic_json(str(job.root), 'analysis-materials.json', record, create_only=True)


def _save_analysis_progress(job, until):
    """Update analysis progress (not artifact-bound, mutable under job lock)."""
    record = {'until': until}
    state.atomic_json(str(job.root), 'analysis-progress.json', record)


def _load_analysis_progress(job, default='prompt'):
    """Read current analysis progress; returns until value."""
    progress = _read(job.root / 'analysis-progress.json')
    if progress is None:
        return default
    return progress.get('until', default)


def _handle_analysis_unclear(job, data, intent_response, choice, until, store, journal, decisions, logger):
    """Handle UNCLEAR intent within the same session. Returns result dict to stop, or None to continue."""
    store.write_job('edit-intent.json', intent_response)
    logger.emit('edit_intent', intent=intent_response['value']['intent'])
    result = decisions.intent_question(intent_response)
    if result is None:
        if until == 'intent':
            result = _intent_accepted(intent_response, request_ref=job.request_ref)
            result.update(request_ref=job.request_ref)
            result.update(journal.fields())
            logger.emit('job_end', completed=result['completed'], phase=result['phase'])
            return result
        return None
    result.update(request_ref=job.request_ref)
    result.update(journal.fields())
    logger.emit('job_end', completed=result['completed'], phase=result['phase'])
    return result


def run_job(spec, vision_client=None, engine_client=None, choice=None) -> dict:
    return _run_job(spec, vision_client, engine_client, choice=choice)


def run_analysis(spec, vision_client=None, engine_client=None, choice=None) -> dict:
    return _run_analysis(spec, vision_client, engine_client, choice=choice)


def _run_generate(spec, vision_client=None, engine_client=None, semaphore=None):
    """Execute a generate job that reuses an analysis job's frozen Plan/Prompt."""
    logger = None
    job = controller = None
    try:
        data = spec.to_dict() if isinstance(spec, GenerateSpec) else dict(spec)
        for name in ('config', 'policy'):
            data.setdefault(name, None)
        non_secret(data)
        confirmed = None
        if data.get('request_ref') is None:
            confirmed = load_confirmed_analysis(Path(data['project']), data['analysis_id'])
            data['request_ref'] = confirmed.request_ref
        job = PipelineJob(Path(data['project']), data['request_ref'])
        engine = engine_client if engine_client is not None else EngineCLI()
        validated = None
        if _read(job.root / 'checkpoint.json') is None:
            validated = _preflight_generation_config(job.project, data.get('config'), engine)
        with job.lock():
            cp = job.load_state()
            if cp is not None:
                confirmed, saved, validated = _restore_generate_input(job, cp, data)
                # Hydrate only a verified saved spec: submitted recovery must not reopen
                # original material paths (which may have lived in the deleted analysis).
                job_data = saved['spec']
                job_spec = JobSpec(**{**job_data, **{
                    name: Path(job_data[name]) if job_data[name] is not None else None
                    for name in ('project', 'source', 'product', 'config', 'policy')}})
            else:
                if confirmed is None:
                    confirmed = load_confirmed_analysis(job.project, data['analysis_id'])
                if data['request_ref'] != confirmed.request_ref:
                    _fail('CHECKPOINT_MISMATCH')
                # Never add a snapshot to a pre-existing legacy association.
                if (_read(job.root / 'generate-association.json') is not None
                        and _read(job.root / 'confirmed-plan.json') is None):
                    _fail('CONFIRMED_PLAN_REQUIRED')
                data = GenerateSpec.from_dict(data).to_dict()
                job_spec = JobSpec.from_dict(_generate_job_data(data, confirmed))
                saved = {'spec': job_spec.to_dict(), 'input_hashes': {
                    name: state.hash_file(str(getattr(job_spec, name)))
                    for name in ('source', 'product', 'config', 'policy') if getattr(job_spec, name)}}
                if validated is None:
                    _fail('CONFIG_PREFLIGHT_REQUIRED')
                effective = {
                    'config_fingerprint': validated.fingerprint,
                    'policy_fingerprint': _effective_policy_fingerprint(
                        job_spec.policy, job.project)}
            from video_object_edit.observability.pipeline_log import PipelineLogger
            trace_id = state.fingerprint({'project': str(job.project), 'request_ref': job.request_ref})[:32]
            logger = PipelineLogger(job.root / 'logs', trace_id)
            new_job = cp is None
            cp = cp if cp is not None else {'phase': 'CREATED', 'artifacts': {}}
            store = JobStore(job_spec, job, cp, logger)
            if new_job:
                from video_object_edit.engine.configuration import verify_config_source
                verify_config_source(validated)
                _save_generate_association(store, data, confirmed, saved, effective, validated)
            if isinstance(engine, EngineCLI):
                engine.logger = logger
            task_engine = TaskEngine(store, engine)
            journal = PromptJournal(store)
            decisions = DecisionSession(store, journal, choice=None)
            controller = PipelineController(store, task_engine, journal, decisions, vision_client,
                                            semaphore or threading.BoundedSemaphore(1))
            logger.emit('job_start', request_ref=job_spec.request_ref, task_id=cp.get('task_id'))
            result = controller.generate_from_analysis(confirmed)
            result.update(request_ref=job.request_ref, task_id=controller.cp.get('task_id'),
                          task_path=str(controller.task) if controller.task else None)
            result.update(controller.planning_info)
            result.update(controller.journal.fields())
            logger.emit('job_end', completed=result['completed'], phase=result['phase'])
            logger.close()
            logger = None
            return result
    except Exception as error:
        code = error.code if isinstance(error, VideoEditError) else 'DEPENDENCY_UNAVAILABLE' if isinstance(error, ImportError) else 'LOG_IO_ERROR' if isinstance(error, OSError) else 'PIPELINE_ERROR'
        if logger:
            try:
                logger.emit('job_error', error_code=code, error_type=type(error).__name__)
                logger.close()
            except (OSError, ValueError):
                code = 'LOG_IO_ERROR'
            logger = None
        return _failure_result(error, code, job, controller)
    finally:
        if logger:
            logger.close()


def _generate_job_data(data: dict, confirmed: ConfirmedPlan) -> dict:
    return {'project': confirmed.project, 'source': confirmed.materials['source'],
            'product': confirmed.materials['product'], 'target': confirmed.original_prompt,
            'config': data['config'], 'policy': data['policy'],
            'request_ref': confirmed.request_ref, 'mode': 'GENERATE'}


def _effective_policy_fingerprint(spec_policy, project: Path) -> str:
    """Explicit policy file hash, or a deterministic automatic-policy marker."""
    if spec_policy is not None:
        return state.hash_file(str(spec_policy))
    return state.fingerprint({'automatic_policy': True, 'project': str(project)})


def _generate_association(confirmed: ConfirmedPlan, saved: dict, effective: dict) -> dict:
    hashes = saved['input_hashes']
    binding = confirmed.source_binding
    return {'project': confirmed.project, 'analysis_id': confirmed.analysis_id,
            'analysis_task_id': confirmed.analysis_task_id,
            'analysis_task_path': confirmed.analysis_task_path,
            'request_ref': confirmed.request_ref, 'mode': 'GENERATE',
            'plan_hash': confirmed.plan_hash, 'prompt_hash': confirmed.prompt_hash,
            'confirmed_plan_hash': state.fingerprint(confirmed.to_dict()),
            'source_hash': confirmed.materials['source_hash'],
            'reference_hash': confirmed.materials['product_hash'],
            'config_hash': hashes['config'] if saved['spec']['config'] is not None else None,
            'policy_hash': hashes['policy'] if saved['spec']['policy'] is not None else None,
            'config_fingerprint': effective['config_fingerprint'],
            'policy_fingerprint': effective['policy_fingerprint'],
            'binding_image_sha256': binding['image_sha256'],
            'binding_planning_identity_hash': binding['planning_identity_hash'],
            'binding_model_identity': binding['model_identity']}


def _restore_generate_records(job, cp, data):
    for relative, digest in cp['artifacts'].items():
        if state.hash_file(str(job.project / relative)) != digest:
            _fail('ARTIFACT_MISMATCH')
    confirmed = ConfirmedPlan.from_dict(read_bound_job_record(job, cp, 'confirmed-plan.json'))
    association = read_bound_job_record(job, cp, 'generate-association.json')
    saved = read_bound_job_record(job, cp, 'spec.json')
    if (confirmed.project != str(job.project) or confirmed.analysis_id != data['analysis_id']
            or confirmed.request_ref != job.request_ref
            or saved.get('spec') != _generate_job_data(data, confirmed)):
        _fail('CHECKPOINT_MISMATCH')
    hashes = saved.get('input_hashes')
    required = {'source', 'product'} | {
        name for name in ('config', 'policy') if saved['spec'][name] is not None}
    if (not isinstance(hashes, dict) or set(hashes) != required
            or hashes['source'] != confirmed.materials['source_hash']
            or hashes['product'] != confirmed.materials['product_hash']):
        _fail('CHECKPOINT_MISMATCH')
    effective = {'config_fingerprint': association.get('config_fingerprint'),
                 'policy_fingerprint': association.get('policy_fingerprint')}
    if association != _generate_association(confirmed, saved, effective):
        _fail('CHECKPOINT_MISMATCH')
    task = Path(cp['task_path']) if cp.get('task_path') else None
    if not _generation_committed(task, cp['phase']):
        for name, digest in hashes.items():
            if state.hash_file(saved['spec'][name]) != digest:
                _fail('CHECKPOINT_MISMATCH')
        current_policy_fp = _effective_policy_fingerprint(saved['spec'].get('policy'), job.project)
        if current_policy_fp != association.get('policy_fingerprint'):
            _fail('CHECKPOINT_MISMATCH')
    return confirmed, saved, association


def _restore_generate_input(job: PipelineJob, cp: dict, data: dict) -> tuple[ConfirmedPlan, dict, ValidatedConfig | None]:
    confirmed, saved, association = _restore_generate_records(job, cp, data)
    validated = None
    task = Path(cp['task_path']) if cp.get('task_path') else None
    if not _generation_committed(task, cp['phase']):
        from video_object_edit.engine.configuration import verify_config_source
        validated = load_bound_generation_config(job, cp)
        verify_config_source(validated)
        if _read(job.root / 'generation-config-revision-1.json') is None:
            if validated.fingerprint != association['config_fingerprint']:
                _fail('CHECKPOINT_MISMATCH')
    return confirmed, saved, validated


def _save_generate_association(store: JobStore, data: dict, confirmed: ConfirmedPlan, saved: dict,
                               effective: dict, validated) -> None:
    """Create-only source/spec records, then bind the complete set in one checkpoint."""
    if (data['request_ref'] != confirmed.request_ref or data['analysis_id'] != confirmed.analysis_id
            or str(store.project) != confirmed.project
            or saved['input_hashes']['source'] != confirmed.materials['source_hash']
            or saved['input_hashes']['product'] != confirmed.materials['product_hash']):
        _fail('CHECKPOINT_MISMATCH')
    records = {'confirmed-plan.json': confirmed.to_dict(),
               'generate-association.json': _generate_association(confirmed, saved, effective),
               'spec.json': saved, 'generation-config.json': validated.to_dict()}
    digests = {}
    for name, record in records.items():
        path = store.job.root / name
        existing = _read(path)
        if existing is not None and existing != record:
            _fail('CHECKPOINT_MISMATCH')
        if existing is None:
            state.atomic_json(str(store.job.root), name, record, create_only=True)
        digests[str(path.relative_to(store.project))] = state.hash_file(str(path))
    # No task may be prepared until all three records are durably bound together.
    store.state['artifacts'].update(digests)
    store.set_phase()


def _configuration_repair_evidence(job, cp, confirmed, association):
    if cp['phase'] != 'PLANNED' or not cp.get('task_path'):
        _fail('CONFIG_REPAIR_EVIDENCE_REQUIRED')
    task = Path(cp['task_path'])
    from video_object_edit.engine.configuration import _normalize_config, _snapshot
    template_fingerprint = state.fingerprint(_snapshot(_normalize_config({})))
    saved = read_bound_job_record(job, cp, 'spec.json')
    if saved['spec']['config'] is not None or association['config_fingerprint'] != template_fingerprint:
        _fail('CONFIG_REPAIR_EVIDENCE_REQUIRED')
    forbidden = ('config.snapshot.json', 'generation-config.json', 'request.json', 'request-binding.json',
                 'generation-intent.json', 'submission.json', 'result.json')
    if any((task / name).exists() or (task / name).is_symlink() for name in forbidden):
        _fail('CONFIG_REPAIR_NOT_ALLOWED')
    directory = state._absolute_fd(str(task / 'v2'), directory=True)
    try:
        names = os.listdir(directory)
    finally:
        os.close(directory)
    if any(name.startswith(('submit-', 'run-', 'local-')) or name.endswith(('.py', '.sh')) for name in names):
        _fail('CONFIG_REPAIR_NOT_ALLOWED')
    task_state = _read(task / 'state.json')
    manifest = _read(task / 'manifest.json')
    plan = _read(task / 'plan.json')
    if not isinstance(task_state, dict) or not isinstance(manifest, dict) or not isinstance(manifest.get('assets'), dict):
        _fail('CONFIG_REPAIR_EVIDENCE_REQUIRED')
    from video_object_edit.contracts import validate_frozen_plan
    validate_frozen_plan(plan, manifest)
    if (task_state.get('phase') != 'PLANNED' or task_state.get('provider_status') is not None
            or task_state.get('task_id') != cp['task_id'] or manifest.get('task_id') != cp['task_id']
            or manifest.get('generation_origin') != 'generated' or manifest['assets'].get('raw') is not None
            or state.fingerprint(plan) != confirmed.plan_hash
            or task_state.get('plan_hash') != confirmed.plan_hash):
        _fail('CONFIG_REPAIR_EVIDENCE_REQUIRED')
    for role in ('source', 'reference'):
        asset = manifest['assets'][role]
        if state.hash_file(str(task / asset['path'])) != asset['sha256']:
            _fail('ARTIFACT_MISMATCH')
    payload = read_configuration_failure_log(job)
    try:
        events = [json.loads(line, object_pairs_hook=state._pairs, parse_constant=state._bad_constant)
                  for line in payload.splitlines()]
    except (ValueError, UnicodeError):
        _fail('CONFIG_REPAIR_EVIDENCE_REQUIRED')
    trace = state.fingerprint({'project': str(job.project), 'request_ref': job.request_ref})[:32]
    if (not events or any(event.get('seq') != number or event.get('trace_id') != trace
                          for number, event in enumerate(events, 1))
            or len([event for event in events if event.get('event') == 'job_start'
                    and event.get('request_ref') == job.request_ref]) != 1
            or events[-1].get('event') != 'job_error'
            or events[-1].get('error_code') != 'ENDPOINT_NOT_VERIFIED'):
        _fail('CONFIG_REPAIR_EVIDENCE_REQUIRED')
    allowed = {'doctor', 'prepare', 'config-check'}
    if any(event.get('command') not in allowed for event in events
           if event.get('event') in ('engine_start', 'engine_end')):
        _fail('CONFIG_REPAIR_NOT_ALLOWED')
    failure = events[-2] if len(events) > 2 else {}
    ended = events[-3] if len(events) > 3 else {}
    started = events[-4] if len(events) > 4 else {}
    if (failure.get('event') != 'span_end' or failure.get('stage') != 'config-check'
            or failure.get('ok') is not False or failure.get('error_code') != 'ENDPOINT_NOT_VERIFIED'
            or ended.get('event') != 'engine_end' or ended.get('command') != 'config-check'
            or ended.get('exit_code') != 3 or ended.get('timed_out') is not False
            or started.get('event') != 'engine_start' or started.get('command') != 'config-check'
            or len({event.get('span_id') for event in (failure, ended, started)}) != 1):
        _fail('CONFIG_REPAIR_EVIDENCE_REQUIRED')
    import hashlib
    return {'verdict': 'FAILED_BEFORE_REQUEST_FREEZE', 'task_id': cp['task_id'],
            'log_prefix_bytes': len(payload), 'log_prefix_sha256': hashlib.sha256(payload).hexdigest(),
            'failure_events': [started, ended, failure, events[-1]],
            'task_state': task_state, 'manifest_sha256': state.hash_file(str(task / 'manifest.json')),
            'plan_sha256': state.hash_file(str(task / 'plan.json'))}


def repair_generation_config(project, request_ref, config_path):
    from video_object_edit.engine.configuration import (resolve_generation_config, verify_config_source,
                                                         _configuration_readiness)
    job = PipelineJob(Path(project), request_ref)
    if _read(job.root / 'checkpoint.json') is None:
        _fail('NOT_FOUND')
    with job.lock():
        cp = job.load_state()
        saved = read_bound_job_record(job, cp, 'spec.json')
        association = read_bound_job_record(job, cp, 'generate-association.json')
        data = {'project': str(job.project), 'analysis_id': association['analysis_id'],
                'config': saved['spec']['config'], 'policy': saved['spec']['policy'],
                'request_ref': job.request_ref}
        confirmed, saved, association = _restore_generate_records(job, cp, data)
        task = Path(cp['task_path']) if cp.get('task_path') else None
        if task is None or cp['phase'] != 'PLANNED':
            _fail('CONFIG_REPAIR_EVIDENCE_REQUIRED')
        if _generation_committed(task, cp['phase']) or any(
                (task / name).exists() or (task / name).is_symlink()
                for name in ('config.snapshot.json', 'generation-config.json', 'request.json',
                             'request-binding.json', 'generation-intent.json', 'submission.json', 'result.json')):
            _fail('CONFIG_REPAIR_NOT_ALLOWED')
        validated = resolve_generation_config(job.project, config_path)
        revision_path = job.root / 'generation-config-revision-1.json'
        existing = _read(revision_path)
        if existing is not None:
            previous = load_bound_generation_config(job, cp).to_dict()
            selected = validated.to_dict()
            previous.pop('readiness')
            selected.pop('readiness')
            if previous != selected:
                _fail('CONFIG_REVISION_CONFLICT')
        else:
            if _read(job.root / 'generation-config.json') is not None:
                _fail('CONFIG_REPAIR_NOT_ALLOWED')
            with state.locked(str(task)):
                evidence = _configuration_repair_evidence(job, cp, confirmed, association)
                verify_config_source(validated)
                revision = {'schema_version': 'video-edit-config-revision/1',
                            'project': str(job.project), 'request_ref': job.request_ref,
                            'original_spec_sha256': state.hash_file(str(job.root / 'spec.json')),
                            'original_association_sha256': state.hash_file(str(job.root / 'generate-association.json')),
                            'original_input_hashes': saved['input_hashes'],
                            'old_config_fingerprint': association['config_fingerprint'],
                            'new_config_fingerprint': validated.fingerprint,
                            'validated_config': validated.to_dict(), 'not_submitted_evidence': evidence}
                state.atomic_json(str(job.root), revision_path.name, revision, create_only=True)
                cp['artifacts'][str(revision_path.relative_to(job.project))] = state.hash_file(str(revision_path))
                job.save_state(cp)
    return {'completed': True, 'phase': 'CONFIG_REPAIRED', 'request_ref': job.request_ref,
            'config_source': str(validated.source_path),
            'readiness': _configuration_readiness(validated.fingerprint,
                validated.readiness.configuration_report_sha256).to_dict(),
            'video': None, 'acceptance': 'PENDING', 'next_action': 'RESUME',
            'message': '配置修订已追加，原标识、Prompt 和历史记录未改写；此入口不上传、不提交。'}


def run_generate(spec, vision_client=None, engine_client=None) -> dict:
    return _run_generate(spec, vision_client, engine_client)


def run_batch(specs, workers=2, vision_workers=2) -> list[dict]:
    if type(workers) is not int or type(vision_workers) is not int or not 1 <= workers <= 32 or not 1 <= vision_workers <= 32:
        _fail('INVALID_ARGUMENT')
    semaphore = threading.BoundedSemaphore(vision_workers)
    jobs = []
    for spec in specs:
        data = spec.to_dict() if isinstance(spec, JobSpec) else dict(spec)
        if 'mode' not in data:
            data.pop('generated', None)
            data['mode'] = 'GENERATE'
        jobs.append(data)
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix='video-pipeline') as pool:
        return list(pool.map(lambda item: _run_job(item, semaphore=semaphore), jobs))


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    sub = parser.add_subparsers(dest='command', required=True)
    configure = sub.add_parser('configure', allow_abbrev=False)
    configure.add_argument('--project', required=True)
    configure.add_argument('--from-config', required=True)
    configure.add_argument('--approve-legacy-repair', action='store_true')
    repair = sub.add_parser('repair-config', allow_abbrev=False)
    repair.add_argument('--project', required=True)
    repair.add_argument('--request-ref', required=True)
    repair.add_argument('--config', required=True)
    intent = sub.add_parser('classify-intent', allow_abbrev=False)
    intent.add_argument('--target', required=True)
    intent.add_argument('--project', required=True)
    precheck = sub.add_parser('precheck-model', allow_abbrev=False,
                              help='只读核对百炼聊天配置、本地依赖与 api_key_env 是否存在；不联网')
    precheck.add_argument('--project', required=True)
    analyze = sub.add_parser('analyze', allow_abbrev=False)
    analyze.add_argument('--project', required=True)
    analyze.add_argument('--target', required=True)
    analyze.add_argument('--source')
    analyze.add_argument('--product')
    analyze.add_argument('--until', choices=tuple(_UNTIL_ORDER), default='prompt')
    analyze.add_argument('--request-ref')
    prompt_tests = sub.add_parser('prompt-tests', allow_abbrev=False,
                                  help='并行运行鞋盒、香水、锅三组 Prompt-only 业务测试，不调用 Wan3')
    prompt_tests.add_argument('--project', required=True, help='技能发布目录之外的私有工作根（绝对路径）')
    prompt_tests.add_argument('--cases', required=True, help='显式 JSON 清单；相对素材路径以清单父目录为准')
    prompt_tests.add_argument('--run-id', help='本次唯一运行标识；省略时创建新 UUID')
    generate = sub.add_parser('generate', allow_abbrev=False)
    generate.add_argument('--project', required=True)
    generate.add_argument('--analysis-id', required=True)
    generate.add_argument('--config')
    generate.add_argument('--policy')
    generate.add_argument('--request-ref')
    run = sub.add_parser('run', allow_abbrev=False)
    for name in ('project', 'source', 'product', 'target', 'config', 'policy', 'request-ref'):
        run.add_argument('--' + name, required=name in ('project', 'target'))
    run.add_argument('--plan-only', action='store_true')
    for command in ('resume', 'status'):
        cmd = sub.add_parser(command, allow_abbrev=False)
        cmd.add_argument('--project', required=True)
        cmd.add_argument('--request-ref', required=True)
        if command == 'resume':
            cmd.add_argument('--choice')
            cmd.add_argument('--until', choices=tuple(_UNTIL_ORDER))
            cmd.add_argument('--source')
            cmd.add_argument('--product')
    batch = sub.add_parser('batch', allow_abbrev=False)
    batch.add_argument('--jobs', required=True)
    batch.add_argument('--workers', type=int, default=2)
    batch.add_argument('--vision-workers', type=int, default=2)
    timings = sub.add_parser('timings', allow_abbrev=False)
    timings.add_argument('--log', required=True)
    arguments = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(arguments)
    try:
        for field in ('source', 'product'):
            value = getattr(args, field, None)
            if value and not os.path.isabs(value):
                setattr(args, field, os.path.join(os.getcwd(), value))
        if args.command == 'configure':
            from video_object_edit.engine.configuration import configure_project
            result = configure_project(Path(args.project), Path(args.from_config),
                                       approve_legacy_repair=args.approve_legacy_repair)
            result.update(completed=True, phase='CONFIGURED', video=None, acceptance='PENDING')
        elif args.command == 'repair-config':
            result = repair_generation_config(args.project, args.request_ref, args.config)
        elif args.command == 'classify-intent':
            result = run_analysis({'project': args.project, 'target': args.target, 'until': 'intent',
                                   'request_ref': 'intent-' + uuid4().hex})
        elif args.command == 'precheck-model':
            result = precheck_model(args.project)
        elif args.command == 'analyze':
            data = {'project': args.project, 'target': args.target,
                    'source': args.source, 'product': args.product,
                    'until': args.until, 'request_ref': args.request_ref}
            result = run_analysis(data)
        elif args.command == 'prompt-tests':
            from video_object_edit.application.prompt_evaluation import run_prompt_tests
            result = run_prompt_tests(args.project, args.cases, args.run_id)
        elif args.command == 'generate':
            data = {'project': args.project, 'analysis_id': args.analysis_id,
                    'config': args.config, 'policy': args.policy, 'request_ref': args.request_ref}
            result = run_generate(data)
        elif args.command == 'run':
            data = {key: value for key, value in vars(args).items()
                    if key not in ('command', 'plan_only')}
            data['mode'] = 'PLAN_ONLY' if args.plan_only else 'GENERATE'
            result = run_job(data)
        elif args.command == 'batch':
            path = Path(args.jobs)
            with state._parent(str(path.parent), path.name) as (directory, leaf):
                fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(fd, 'rb') as stream:
                    payload = stream.read(_LIMIT + 1)
            if len(payload) > _LIMIT:
                _fail('INPUT_LIMIT')
            jobs = json.loads(payload, object_pairs_hook=state._pairs, parse_constant=state._bad_constant)
            non_secret(jobs)
            result = run_batch(jobs, args.workers, args.vision_workers)
        elif args.command == 'timings':
            from video_object_edit.observability.pipeline_log import summarize_events
            result = summarize_events(Path(args.log))
        else:
            choice = None
            if args.command == 'resume' and args.choice is not None:
                if not _CHOICE_TOKEN.fullmatch(args.choice):
                    _fail('CHOICE_INVALID')
                choice = [args.choice]
            job = PipelineJob(Path(args.project), args.request_ref)
            with job.lock():
                cp = job.load_state()
                if cp is None:
                    _fail('NOT_FOUND')
                analysis_marker = _read(job.root / 'analysis-request.json')
                saved = _read(job.root / 'spec.json')
                generate_marker = _read(job.root / 'generate-association.json')
            if args.command == 'status':
                result = cp
            else:
                if analysis_marker is not None:
                    until = getattr(args, 'until', None) or _load_analysis_progress(job, 'prompt')
                    resume_data = dict(analysis_marker)
                    materials = _read(job.root / 'analysis-materials.json')
                    if materials is not None:
                        resume_data['source'] = materials.get('source')
                        resume_data['product'] = materials.get('product')
                    for name in ('source', 'product'):
                        supplied = getattr(args, name, None)
                        if supplied is not None:
                            resume_data[name] = supplied
                    resume_data['until'] = until
                    result = run_analysis(resume_data, choice=choice)
                elif generate_marker is not None:
                    if args.until is not None or args.source is not None or args.product is not None:
                        _fail('MODE_MISMATCH')
                    if choice is not None:
                        _fail('CHOICE_NOT_PENDING')
                    resume_data = {'project': str(job.project), 'analysis_id': generate_marker['analysis_id'],
                                   'config': saved['spec'].get('config'), 'policy': saved['spec'].get('policy'),
                                   'request_ref': job.request_ref}
                    result = run_generate(resume_data)
                else:
                    if args.until is not None or args.source is not None or args.product is not None:
                        _fail('MODE_MISMATCH')
                    result = run_job(saved['spec'], choice=choice)
        _inherit_model_environment(result, args, arguments)
        successful = all(item.get('completed', False) for item in result) if isinstance(result, list) else result.get('completed', True)
        if isinstance(result, dict) and hasattr(args, 'project'):
            result['project'] = args.project
        print(json.dumps(redact(result), ensure_ascii=False, allow_nan=False))
        if successful or (args.command in ('run', 'analyze', 'resume')
                          and isinstance(result, dict) and result.get('phase') == 'NEEDS_USER_CHOICE'):
            return 0
        return 3 if isinstance(result, dict) and (result.get('phase') == 'NEEDS_USER_CHOICE'
                    or result.get('error_code') in _CONFIG_WAIT_CODES) else 2
    except Exception as error:
        code = error.code if isinstance(error, VideoEditError) else 'PIPELINE_ERROR'
        result = {'completed': False, 'error_code': code, 'video': None, 'acceptance': 'PENDING'}
        if isinstance(error, VideoEditError):
            result['message'] = error.message
            if isinstance(error.details, dict):
                result.update(error.details)
        if hasattr(args, 'project'):
            result['project'] = args.project
        print(json.dumps(redact(result), ensure_ascii=False, allow_nan=False))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
