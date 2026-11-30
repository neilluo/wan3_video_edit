"""Narrow storage entry for one pipeline job: immutable records, hash binding, progress."""
from __future__ import annotations

import os
from pathlib import Path

from video_object_edit.contracts import VideoEditError, non_secret, validate_frozen_plan
from video_object_edit.storage import state

_CONFIG_FAILURE_LOG_LIMIT = 2 * 1024 * 1024


def _fail(code):
    raise VideoEditError(code, 'Pipeline guard stopped; retain checkpoint and core facts')


def _read(path, default=None):
    try:
        return state._read_json(str(Path(path).parent), Path(path).name)
    except VideoEditError as error:
        if error.code == 'NOT_FOUND':
            return default
        raise


def read_bound_job_record(job, cp, name):
    path = job.root / name
    digest = cp['artifacts'].get(str(path.relative_to(job.project)))
    if digest is None:
        if name == 'generation-config.json':
            raise VideoEditError('CONFIG_REPAIR_REQUIRED',
                                 '原生成作业没有已验证配置绑定；须经批准后用 repair-config 追加修订，不重建任务。',
                                 exit_code=3, details={'request_ref': job.request_ref, 'next_action': 'REPAIR_CONFIG'})
        _fail('CONFIG_REVISION_UNBOUND' if name == 'generation-config-revision-1.json' else 'CONFIRMED_PLAN_REQUIRED')
    value, actual = state._read_json(str(job.root), name, with_hash=True)
    if actual != digest:
        _fail('ARTIFACT_MISMATCH')
    return value


def read_configuration_failure_log(job):
    path = job.root / 'logs' / 'events.jsonl'
    with state._parent(str(path.parent), path.name) as (directory, leaf):
        fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, 'rb') as stream:
            payload = stream.read(_CONFIG_FAILURE_LOG_LIMIT + 1)
    if len(payload) > _CONFIG_FAILURE_LOG_LIMIT:
        _fail('CONFIG_REPAIR_EVIDENCE_REQUIRED')
    return payload


def load_bound_generation_config(job, cp):
    from video_object_edit.engine.configuration import validated_config_from_dict
    revision = _read(job.root / 'generation-config-revision-1.json')
    if revision is None:
        return validated_config_from_dict(read_bound_job_record(job, cp, 'generation-config.json'))
    revision = read_bound_job_record(job, cp, 'generation-config-revision-1.json')
    saved = read_bound_job_record(job, cp, 'spec.json')
    association = read_bound_job_record(job, cp, 'generate-association.json')
    if (revision.get('schema_version') != 'video-edit-config-revision/1'
            or revision.get('request_ref') != job.request_ref
            or revision.get('project') != str(job.project)
            or revision.get('original_spec_sha256') != state.hash_file(str(job.root / 'spec.json'))
            or revision.get('original_association_sha256') != state.hash_file(str(job.root / 'generate-association.json'))
            or revision.get('original_input_hashes') != saved['input_hashes']
            or revision.get('old_config_fingerprint') != association['config_fingerprint']
            or _read(job.root / 'generation-config.json') is not None):
        _fail('CHECKPOINT_MISMATCH')
    validated = validated_config_from_dict(revision['validated_config'])
    if revision.get('new_config_fingerprint') != validated.fingerprint:
        _fail('CHECKPOINT_MISMATCH')
    evidence = revision.get('not_submitted_evidence')
    if not isinstance(evidence, dict) or evidence.get('verdict') != 'FAILED_BEFORE_REQUEST_FREEZE':
        _fail('CONFIG_REPAIR_EVIDENCE_REQUIRED')
    payload = read_configuration_failure_log(job)
    import hashlib
    prefix = payload[:evidence['log_prefix_bytes']]
    if hashlib.sha256(prefix).hexdigest() != evidence['log_prefix_sha256']:
        _fail('ARTIFACT_MISMATCH')
    return validated


def publish_plan(task, plan):
    task = Path(task)
    with state.locked(str(task)):
        previous = _read(task / 'plan.json')
        if _read(task / 'submission.json') and previous != plan:
            raise VideoEditError('GENERATION_FROZEN', '已提交任务不能更换生成 Plan', exit_code=3)
        revision = plan['revision']
        if type(revision) is not int or revision < 1:
            raise VideoEditError('INVALID_PLAN', 'revision 必须为正整数')
        relative = f'plans/v{revision}.json'
        existing = _read(task / relative)
        if existing is not None and existing != plan:
            raise VideoEditError('PLAN_REVISION_EXISTS', '同一 Plan revision 不可覆盖')
        if existing is None:
            state.atomic_json(str(task), relative, plan, create_only=True)
        state.atomic_json(str(task), 'plan.json', plan)
        index = _read(task / 'state.json')
        index['plan_ref'], index['plan_hash'] = relative, state.fingerprint(plan)
        index['phase'] = 'PLANNED'
        state.atomic_json(str(task), 'state.json', index)
    return relative


def publish_frozen_plan(task, plan):
    task = Path(task)
    if not isinstance(plan, dict):
        raise VideoEditError('INVALID_PLAN', 'Frozen plan must be an object')
    manifest = _read(task / 'manifest.json')
    if not isinstance(manifest, dict):
        raise VideoEditError('CHECKPOINT_MISMATCH', 'Task manifest is missing or invalid')
    context = _read(task / 'plan.context.json', {}) or {}
    if context.get('mode') != 'GENERATE':
        raise VideoEditError('MODE_NOT_GENERATE', '只有 GENERATE 模式任务可以发布冻结 Plan', exit_code=3)
    source_hash = manifest.get('assets', {}).get('source', {}).get('sha256')
    if not source_hash or plan.get('source_hash') != source_hash:
        raise VideoEditError('ASSET_HASH_MISMATCH', 'Frozen plan source hash differs from registered source')
    frames = manifest.get('frames', {})
    for fid in plan.get('evidence_frame_ids', []):
        if fid not in frames:
            raise VideoEditError('FRAME_NOT_REGISTERED', f'Evidence frame {fid} is not registered in manifest')
    validated = validate_frozen_plan(plan, manifest=manifest)
    relative = publish_plan(task, validated)
    return {'phase': 'PLANNED', 'artifacts': {'plan': str(task / relative)},
            'next_action': 'GENERATE_REQUIRED'}


class JobStore:
    """Concrete per-job storage: spec/job/task/state plus bind/write/manifest helpers."""

    def __init__(self, spec, job, checkpoint, logger):
        self.spec = spec
        self.job = job
        self.state = checkpoint
        self.logger = logger
        self.task = Path(checkpoint['task_path']) if checkpoint.get('task_path') else None

    @property
    def project(self):
        return self.spec.project

    def set_phase(self, phase=None):
        if phase:
            self.state['phase'] = phase
        self.logger.emit('checkpoint_before', phase=self.state['phase'],
                         artifact_count=len(self.state['artifacts']))
        self.job.save_state(self.state)
        self.logger.emit('checkpoint_after', phase=self.state['phase'], task_id=self.state.get('task_id'))
        self.logger.flush()

    def bind(self, path):
        path = Path(path)
        relative = str(path.relative_to(self.spec.project))
        digest = state.hash_file(str(path))
        previous = self.state['artifacts'].get(relative)
        if previous is not None and previous != digest:
            _fail('ARTIFACT_MISMATCH')
        self.state['artifacts'][relative] = digest
        self.set_phase()
        self.logger.emit('artifact_bound', task_id=self.state.get('task_id'), path=relative,
                         sha256=digest, bytes=os.stat(path, follow_symlinks=False).st_size)

    def require_bound(self, path):
        path = Path(path)
        if self.state['artifacts'].get(str(path.relative_to(self.spec.project))) != state.hash_file(str(path)):
            _fail('ARTIFACT_MISMATCH')

    def verify_artifacts(self):
        for relative, digest in self.state['artifacts'].items():
            if state.hash_file(str(self.spec.project / relative)) != digest:
                _fail('ARTIFACT_MISMATCH')

    def bind_task(self, path, task_id):
        """Atomically record the prepared task path/id before any planning or submit."""
        self.task = Path(path)
        self.state.update(task_path=str(self.task), task_id=task_id)
        self.set_phase('PREPARED')

    def write(self, name, data):
        return self._create_and_bind(self.task, 'v2/' + name, data)

    def write_job(self, name, data):
        return self._create_and_bind(self.job.root, name, data)

    def _create_and_bind(self, root, relative, data):
        non_secret(data)
        existing = _read(root / relative)
        if existing is not None and existing != data:
            _fail('ARTIFACT_MISMATCH')
        if existing is None:
            state.atomic_json(str(root), relative, data, create_only=True)
        self.bind(root / relative)
        return root / relative

    def generation_config_binding(self):
        validated = load_bound_generation_config(self.job, self.state)
        if _read(self.job.root / 'generation-config-revision-1.json') is not None:
            path = self.write_job('revised-generation-config.json', validated.to_dict())
        else:
            path = self.job.root / 'generation-config.json'
        self.require_bound(path)
        return validated, path

    def manifest(self):
        """Planning manifest: never reads config.snapshot.json, never needs a Wan key."""
        manifest = _read(self.task / 'manifest.json')
        if not isinstance(manifest, dict) or manifest.get('task_id') != self.state['task_id']:
            _fail('CHECKPOINT_MISMATCH')
        if manifest.get('generation_origin') != 'generated':
            _fail('IMPORTED_INPUT_UNSUPPORTED')
        for role in ('source', 'reference'):
            asset = manifest['assets'].get(role)
            if asset and state.hash_file(str(self.task / asset['path'])) != asset['sha256']:
                _fail('ARTIFACT_MISMATCH')
        context = _read(self.task / 'plan.context.json')
        relative = str((self.task / 'plan.context.json').relative_to(self.spec.project))
        if not isinstance(context, dict) or relative not in self.state['artifacts']:
            _fail('MODE_MISMATCH')
        if context.get('mode') != self.spec.mode:
            _fail('MODE_MISMATCH')
        return manifest
