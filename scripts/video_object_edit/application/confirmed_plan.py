"""Confirmed analysis input and its locked loader; no planning or generation."""
from __future__ import annotations

import copy
from dataclasses import dataclass, replace
import os
from pathlib import Path

from video_object_edit.contracts import VideoEditError, non_secret, relative_path, validate_frozen_plan
from video_object_edit.storage.decision_session import DecisionSession
from video_object_edit.storage.job_store import JobStore
from video_object_edit.application.pipeline_state import AnalysisSpec, PipelineJob, _hash, _identifier
from video_object_edit.storage import state

_VERSION = 'video-edit-confirmed-plan/1'
_BINDING_FIELDS = {'plan_file_sha256', 'image_sha256', 'planning_identity_hash',
                   'user_answers', 'model_identity', 'used_followup'}


def _fail(code: str = 'CHECKPOINT_MISMATCH') -> None:
    raise VideoEditError(code, 'Confirmed analysis facts are missing or inconsistent; retain the original records')


def _read(path: Path) -> dict | None:
    try:
        return state._read_json(str(path.parent), path.name)
    except VideoEditError as error:
        if error.code == 'NOT_FOUND':
            return None
        raise


def verify_file(path: Path, digest: str, size: int | None = None) -> None:
    """Verify real registered bytes without following filesystem aliases."""
    if state.hash_file(str(path)) != digest:
        _fail('ARTIFACT_MISMATCH')
    if size is not None:
        try:
            fd = state._absolute_fd(str(path))
            try:
                if os.fstat(fd).st_size != size:
                    _fail('ARTIFACT_MISMATCH')
            finally:
                os.close(fd)
        except OSError as error:
            raise state._io_error(error) from None


@dataclass(frozen=True, slots=True)
class ConfirmedPlan:
    """Only the confirmed business input; task paths are provenance, not live dependencies."""

    project: str
    analysis_id: str
    analysis_task_id: str
    analysis_task_path: str
    original_prompt: str
    materials: dict
    source_manifest: dict
    plan: dict
    source_binding: dict
    provenance_hashes: dict

    @property
    def plan_hash(self) -> str:
        return state.fingerprint(self.plan)

    @property
    def prompt_hash(self) -> str:
        return state.fingerprint({'prompt': self.plan['prompt']})

    @property
    def request_ref(self) -> str:
        return 'gen-' + state.fingerprint({'project': self.project,
                                          'analysis_id': self.analysis_id,
                                          'plan_hash': self.plan_hash})[:24]

    def to_dict(self) -> dict:
        return copy.deepcopy({'schema_version': _VERSION, 'project': self.project,
                              'analysis_id': self.analysis_id,
                              'analysis_task_id': self.analysis_task_id,
                              'analysis_task_path': self.analysis_task_path,
                              'original_prompt': self.original_prompt,
                              'materials': self.materials, 'source_manifest': self.source_manifest,
                              'plan': self.plan, 'source_binding': self.source_binding,
                              'provenance_hashes': self.provenance_hashes})

    @classmethod
    def from_dict(cls, data: dict) -> ConfirmedPlan:
        """Validate saved facts without reopening the analysis directory or compiling Prompt."""
        fields = {'schema_version', 'project', 'analysis_id', 'analysis_task_id',
                  'analysis_task_path', 'original_prompt', 'materials', 'source_manifest',
                  'plan', 'source_binding', 'provenance_hashes'}
        non_secret(data)
        if not isinstance(data, dict) or set(data) != fields or data['schema_version'] != _VERSION:
            _fail()
        state._task_path(data['project'])
        state._task_path(data['analysis_task_path'])
        _identifier(data['analysis_id'], code='CHECKPOINT_MISMATCH')
        _identifier(data['analysis_task_id'], code='CHECKPOINT_MISMATCH')
        task = Path(data['analysis_task_path'])
        tasks = Path(data['project']) / '.video-edit' / 'tasks'
        if not task.is_relative_to(tasks) or task.name != data['analysis_task_id']:
            _fail()
        if not isinstance(data['original_prompt'], str) or not data['original_prompt'].strip():
            _fail()
        materials, manifest, binding = data['materials'], data['source_manifest'], data['source_binding']
        if (not isinstance(materials, dict)
                or set(materials) != {'source', 'product', 'source_hash', 'product_hash'}
                or not isinstance(manifest, dict) or manifest.get('task_id') != data['analysis_task_id']
                or manifest.get('generation_origin') != 'generated'
                or not isinstance(binding, dict) or not _BINDING_FIELDS <= set(binding)):
            _fail()
        for key in ('source', 'product'):
            state._task_path(materials[key])
        for key in ('source_hash', 'product_hash'):
            _hash(materials[key], code='CHECKPOINT_MISMATCH')
        for key in ('plan_file_sha256', 'image_sha256', 'planning_identity_hash'):
            _hash(binding[key], code='CHECKPOINT_MISMATCH')
        if (not isinstance(binding['user_answers'], list) or type(binding['used_followup']) is not bool
                or not isinstance(binding['model_identity'], dict) or not binding['model_identity']):
            _fail()
        from video_object_edit.adapters.model_identity import verify_model_identity
        model_identity = binding['model_identity']
        verify_model_identity(model_identity, model_identity.get('requested_model', model_identity.get('configured_model')))
        for answer in binding['user_answers']:
            if (not isinstance(answer, dict)
                    or set(answer) != {'question', 'option_id', 'label', 'description'}
                    or any(not isinstance(value, str) or not value.strip() for value in answer.values())):
                _fail()
        assets = manifest.get('assets')
        if not isinstance(assets, dict) or not isinstance(manifest.get('frames'), dict):
            _fail()
        for role, kind, hash_key in (('source', 'video', 'source_hash'),
                                      ('reference', 'image', 'product_hash')):
            asset = assets.get(role)
            if (not isinstance(asset, dict) or asset.get('id') != role or asset.get('kind') != kind
                    or asset.get('sha256') != materials[hash_key]
                    or not isinstance(asset.get('metadata'), dict)):
                _fail()
            relative_path(asset['path'])
        plan = data['plan']
        validate_frozen_plan(plan, manifest)
        if (plan['source_hash'] != materials['source_hash']
                or plan['reference']['asset_id'] != 'reference'
                or plan['reference']['sha256'] != materials['product_hash']):
            _fail()
        hashes = data['provenance_hashes']
        required_hashes = {'plan.json', 'v2/plan-r1.json', 'v2/edit-plan-binding-r1.json',
                           'manifest.json', 'plan.context.json', 'v2/planning-context.json'}
        if not isinstance(hashes, dict) or not required_hashes <= set(hashes):
            _fail()
        for digest in hashes.values():
            _hash(digest, code='CHECKPOINT_MISMATCH')
        if hashes['v2/plan-r1.json'] != binding['plan_file_sha256']:
            _fail()
        return cls(**copy.deepcopy({key: data[key] for key in fields - {'schema_version'}}))

    def verify_materials(self) -> None:
        for name, role, hash_key in (('source', 'source', 'source_hash'),
                                      ('product', 'reference', 'product_hash')):
            size = self.source_manifest['assets'][role]['metadata'].get('size_bytes')
            verify_file(Path(self.materials[name]), self.materials[hash_key], size)


def _working_materials(task: Path, manifest: dict, materials: dict) -> dict:
    """Resolve converted inputs without replacing their original analysis binding."""
    if not isinstance(materials, dict) or set(materials) != {'source', 'product', 'source_hash', 'product_hash'}:
        _fail()
    assets = manifest.get('assets')
    if not isinstance(assets, dict):
        _fail()
    working = dict(materials)
    for name, role, hash_key in (('source', 'source', 'source_hash'),
                                  ('product', 'reference', 'product_hash')):
        asset = assets.get(role)
        if not isinstance(asset, dict) or not isinstance(asset.get('metadata'), dict):
            _fail()
        provenance = asset['metadata'].get('input_provenance')
        if provenance is None:
            if asset.get('sha256') != materials[hash_key]:
                _fail()
            continue
        if (not isinstance(provenance, dict)
                or provenance.get('input_sha256') != materials[hash_key]
                or provenance.get('input_asset_id') != role + '_input'):
            _fail()
        original = assets.get(provenance['input_asset_id'])
        if (not isinstance(original, dict) or original.get('id') != role + '_input'
                or original.get('sha256') != materials[hash_key]
                or original.get('kind') != asset.get('kind')
                or original.get('metadata', {}).get('origin') != 'user_input'
                or provenance.get('input_path') != original.get('path')
                or asset.get('id') != role or asset['metadata'].get('role') != role):
            _fail()
        relative_path(original['path'])
        verify_file(state.resolve(str(task), original['path']), original['sha256'])
        working[name] = str(state.resolve(str(task), asset['path']))
        working[hash_key] = asset['sha256']
        verify_file(Path(working[name]), working[hash_key], asset['metadata'].get('size_bytes'))
    return working


def load_confirmed_analysis(project: Path, analysis_id: str) -> ConfirmedPlan:
    """Read all confirmed source facts under the analysis lock, including legacy PLAN_ONLY runs."""
    job = PipelineJob(project, analysis_id)
    with job.lock():
        cp = job.load_state()
        if cp is None:
            raise VideoEditError('NOT_FOUND', '分析作业不存在或尚未创建检查点。')
        if cp['phase'] != 'PLANNED':
            raise VideoEditError('PROMPT_REQUIRED', '分析作业尚未确认 Prompt，或已取消/等待回答，不能生成。')
        if not cp.get('task_path') or not cp.get('task_id'):
            raise VideoEditError('PROMPT_REQUIRED', '分析作业缺少已发布 Plan 的任务边界。')
        task = Path(cp['task_path'])
        if _read(task / 'plan.json') is None:
            raise VideoEditError('PROMPT_REQUIRED', '分析任务尚未发布已确认 Plan/Prompt。')
        for relative, digest in cp['artifacts'].items():
            verify_file(job.project / relative, digest)
        hashes = {}

        def bound(path: Path, name: str) -> dict:
            relative = str(path.relative_to(job.project))
            digest = cp['artifacts'].get(relative)
            if digest is None:
                _fail('ARTIFACT_MISMATCH')
            value, actual = state._read_json(str(path.parent), path.name, with_hash=True)
            if actual != digest:
                _fail('ARTIFACT_MISMATCH')
            hashes[name] = actual
            return value

        marker = _read(job.root / 'analysis-request.json')
        saved = _read(job.root / 'spec.json')
        if marker is not None:
            marker = bound(job.root / 'analysis-request.json', 'analysis-request.json')
            request = marker
        elif saved is not None:
            saved = bound(job.root / 'spec.json', 'spec.json')
            request = saved['spec']
        else:
            _fail()
        if request.get('mode') != 'PLAN_ONLY':
            _fail('MODE_MISMATCH')
        if request.get('project') != str(job.project) or request.get('request_ref') != job.request_ref:
            _fail()
        original = request['target']
        plan = bound(task / 'plan.json', 'plan.json')
        plan_r1 = bound(task / 'v2' / 'plan-r1.json', 'v2/plan-r1.json')
        binding = bound(task / 'v2' / 'edit-plan-binding-r1.json', 'v2/edit-plan-binding-r1.json')
        if state.fingerprint(plan) != state.fingerprint(plan_r1):
            _fail()
        manifest, hashes['manifest.json'] = state._read_json(str(task), 'manifest.json', with_hash=True)
        task_state = state._read_json(str(task), 'state.json')
        if (task_state.get('task_id') != cp['task_id'] or task_state.get('phase') != 'PLANNED'
                or task_state.get('plan_hash') != state.fingerprint(plan)):
            _fail()
        context = bound(task / 'plan.context.json', 'plan.context.json')
        if context.get('mode') != 'PLAN_ONLY' or context.get('target_description') != original:
            _fail('MODE_MISMATCH')
        materials = _read(job.root / 'analysis-materials.json')
        if materials is not None:
            materials = bound(job.root / 'analysis-materials.json', 'analysis-materials.json')
        elif marker is None and saved is not None:
            materials = {'source': saved['spec']['source'], 'product': saved['spec']['product'],
                         'source_hash': saved['input_hashes']['source'],
                         'product_hash': saved['input_hashes']['product']}
        else:
            _fail('GENERATION_INPUT_REQUIRED')
        materials = _working_materials(task, manifest, materials)
        identity = bound(task / 'v2' / 'planning-context.json', 'v2/planning-context.json')
        confirmed = ConfirmedPlan.from_dict({
            'schema_version': _VERSION, 'project': str(job.project), 'analysis_id': job.request_ref,
            'analysis_task_id': cp['task_id'], 'analysis_task_path': str(task),
            'original_prompt': original, 'materials': materials, 'source_manifest': manifest,
            'plan': plan, 'source_binding': binding, 'provenance_hashes': hashes})
        if binding['planning_identity_hash'] != state.fingerprint(identity):
            _fail()
        from video_object_edit.adapters.model_identity import verify_model_identity, MODEL_VERIFICATION_VERSION
        verify_model_identity(binding['model_identity'], identity['model'])
        if binding['model_identity'].get('verification') == MODEL_VERIFICATION_VERSION:
            from video_object_edit.engine.configuration import llm_config_from_dict
            config = llm_config_from_dict(bound(job.root / 'llm-config.json', 'llm-config.json'), job.project)
            if identity.get('config_fingerprint') != config['fingerprint']:
                _fail('ARTIFACT_MISMATCH')
            verify_model_identity(binding['model_identity'], config['snapshot']['model'],
                                  config_fingerprint=config['fingerprint'])
        if binding['image_sha256'] not in cp['artifacts'].values():
            _fail('ARTIFACT_MISMATCH')
        followup = _read(task / 'v2' / 'planning-followup.json')
        if followup is not None:
            bound(task / 'v2' / 'planning-followup.json', 'v2/planning-followup.json')
        if binding['used_followup'] is not (followup is not None):
            _fail()
        store = JobStore(AnalysisSpec(job.project, original, request_ref=job.request_ref), job, cp, None)
        decisions = DecisionSession(store, None)
        records = decisions.load()
        if (any(answer is None or answer['choice'] == ['cancel'] for _, answer in records)
                or _read(task / 'v2' / f'pending-choice-{len(records) + 1}.json') is not None):
            _fail('PROMPT_REQUIRED')
        if binding['user_answers'] != decisions.answers():
            _fail()
        question_path = job.root / 'intent-question.json'
        answer_path = job.root / 'intent-answer.json'
        question = _read(question_path)
        if question is not None:
            question = bound(question_path, 'intent-question.json')
            answer = decisions._checked_answer(question, question_path, answer_path)
            if answer is None or answer['choice'] != ['edit']:
                _fail('PROMPT_REQUIRED')
            bound(answer_path, 'intent-answer.json')
        elif _read(answer_path) is not None:
            _fail('ARTIFACT_MISMATCH')
        confirmed.verify_materials()
        for role in ('source', 'reference'):
            asset = manifest['assets'][role]
            verify_file(state.resolve(str(task), asset['path']), asset['sha256'],
                        asset['metadata'].get('size_bytes'))
        for fid in plan['evidence_frame_ids']:
            frame = manifest['frames'][fid]
            if frame['asset_id'] != 'source':
                _fail('FRAME_BINDING_MISMATCH')
            verify_file(state.resolve(str(task), frame['path']), frame['sha256'])
        return replace(confirmed, provenance_hashes=copy.deepcopy(hashes))
