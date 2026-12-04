"""Thin fixed-order orchestrator: wires concrete stages into the full pipeline."""
from __future__ import annotations

from pathlib import Path

from video_object_edit.contracts import VideoEditError, render_edit_brief, validate_frozen_plan
from video_object_edit.storage import state
from video_object_edit.application.confirmed_plan import ConfirmedPlan, verify_file
from video_object_edit.storage.decision_session import _StopForUser
from video_object_edit.stages.generation_stage import GenerationService
from video_object_edit.stages.delivery_stage import DeliveryService
from video_object_edit.stages.material_stage import MaterialPreparation
from video_object_edit.stages.prompt_stage import PromptCompilationStage
from video_object_edit.stages.understanding_stage import EditUnderstandingService


def _fail(code):
    raise VideoEditError(code, 'Pipeline guard stopped; retain checkpoint and core facts')


def _read(path, default=None):
    try:
        return state._read_json(str(Path(path).parent), Path(path).name)
    except VideoEditError as error:
        if error.code == 'NOT_FOUND':
            return default
        raise


def _generation_committed(task, phase, manifest=None):
    if phase in ('SUBMITTING', 'SUBMITTED', 'RECONCILE', 'RAW_READY', 'DELIVERED'):
        return True
    if task is None:
        return False
    return (_read(task / 'submission.json') is not None
            or _read(task / 'v2' / 'submit-intent.json') is not None
            or (manifest if manifest is not None else _read(task / 'manifest.json', {})).get('assets', {}).get('raw') is not None)


class PipelineController:
    """Concrete fixed-order orchestrator. No inheritance, no generic Stage base."""

    def __init__(self, store, task_engine, journal, decisions, vision, semaphore):
        self.store = store
        self.task_engine = task_engine
        self.journal = journal
        self.decisions = decisions
        self.vision = vision
        self.semaphore = semaphore
        self.planning_info = {}
        self.planning_calls = []

    @property
    def spec(self):
        return self.store.spec

    @property
    def cp(self):
        return self.store.state

    @property
    def logger(self):
        return self.store.logger

    @property
    def task(self):
        return self.store.task

    def plan(self, manifest):
        self.store.verify_artifacts()
        self.decisions.consume()
        frozen = _read(self.task / 'plan.json')
        if _generation_committed(self.task, self.cp['phase'], manifest):
            if frozen is None:
                _fail('CHECKPOINT_MISMATCH')
            self.store.require_bound(self.task / 'plan.json')
            return validate_frozen_plan(frozen, manifest=manifest)
        if isinstance(frozen, dict):
            self.store.require_bound(self.task / 'plan.json')
            from video_object_edit.adapters.model_identity import MODEL_VERIFICATION_VERSION
            context_path = self.task / 'v2' / 'planning-context.json'
            context = _read(context_path, {})
            if context.get('model_verification') == MODEL_VERIFICATION_VERSION:
                from video_object_edit.stages.understanding_stage import _planning_identity
                service = EditUnderstandingService(self.store, self.task_engine, self.decisions, self.journal)
                self.store.require_bound(context_path)
                if context != _planning_identity(service._llm_config()):
                    _fail('PLANNING_CACHE_MISMATCH')
            return validate_frozen_plan(frozen, manifest=manifest)
        understanding = EditUnderstandingService(
            self.store, self.task_engine, self.decisions, self.journal,
            vision=self.vision, semaphore=self.semaphore)
        try:
            result = understanding.run(manifest)
        finally:
            self.planning_calls = understanding.planning_calls
        return self.compile_prompt(manifest, result)

    def understand(self, manifest):
        """Run understanding only; return UnderstandingResult without compiling Prompt."""
        self.store.verify_artifacts()
        self.decisions.consume()
        understanding = EditUnderstandingService(
            self.store, self.task_engine, self.decisions, self.journal,
            vision=self.vision, semaphore=self.semaphore)
        try:
            result = understanding.run(manifest)
        finally:
            self.planning_calls = understanding.planning_calls
        return result

    def compile_prompt(self, manifest, understanding_result):
        """Compile Prompt from an existing understanding result; no model calls."""
        manifest = self.store.manifest()
        plan = PromptCompilationStage().build_plan(manifest, understanding_result.contract)
        plan_file = self.store.write('plan-r1.json', plan)
        binding = {'plan_file_sha256': state.hash_file(str(plan_file)),
                   'image_sha256': understanding_result.evidence['image_sha256'],
                   'planning_identity_hash': understanding_result.planning_identity_hash,
                   'user_answers': understanding_result.user_answers,
                   'used_followup': understanding_result.used_followup,
                   'model_identity': understanding_result.model_identity}
        self.store.write('edit-plan-binding-r1.json', binding)
        frozen = _read(self.task / 'plan.json')
        if frozen is None:
            self.task_engine.call('plan-check', '--plan', plan_file)
        elif frozen != plan:
            _fail('CHECKPOINT_MISMATCH')
        self.store.bind(self.task / 'plan.json')
        self.store.bind(self.task / 'plans' / 'v1.json')
        self.store.set_phase('PLANNED')
        return plan

    def _planned(self, plan):
        answers = self.decisions.answers()
        self.journal.emit('PLANNED', 'PLANNED', mode=self.spec.mode,
                          planning_mode=plan.get('planning_mode'), grounding=plan.get('grounding'),
                          edit_brief=plan.get('edit_brief'), prompt_draft=plan.get('prompt'),
                          user_choice=[answer['label'] for answer in answers] or None)
        result = {'completed': True, 'phase': 'PLANNED', 'mode': self.spec.mode,
                  'stage': 'prompt', 'next_action': 'GENERATE',
                  'edit_brief': plan.get('edit_brief'), 'prompt_draft': plan.get('prompt'),
                  'user_answers': answers, 'planning_calls': self.planning_calls,
                  'video': None, 'acceptance': 'PENDING',
                  'message': '只看 Prompt：已生成编辑理解和 Wan3 Prompt 草稿；未上传、未提交、未生成视频。'}
        result.update(self.journal.fields())
        return result

    def _understood(self, understanding_result):
        answers = self.decisions.answers()
        result = {'completed': True, 'phase': 'UNDERSTOOD', 'mode': self.spec.mode,
                  'stage': 'understanding', 'next_action': 'PROMPT',
                  'edit_contract': understanding_result.contract,
                  'edit_brief': render_edit_brief(understanding_result.contract),
                  'evidence': understanding_result.evidence,
                  'model_identity': understanding_result.model_identity,
                  'user_answers': answers, 'planning_calls': self.planning_calls,
                  'prompt_draft': None,
                  'video': None, 'acceptance': 'PENDING',
                  'message': '编辑理解完成；未编译 Prompt、未上传、未提交、未生成视频。'}
        result.update(self.journal.fields())
        return result

    def run(self):
        """Full pipeline: intent -> material -> understanding -> prompt -> generate -> deliver."""
        if self.spec.mode is None:
            if self.task is None:
                raise VideoEditError('LEGACY_RESTORE_ONLY', _LEGACY_RESTORE_MESSAGE)
            return self._legacy_restore()
        if self.task is None and self.decisions.pending_choice is not None:
            _fail('CHOICE_NOT_PENDING')
        manifest = MaterialPreparation(self.store, self.task_engine).run()
        self.decisions.consume()
        if self.cp['phase'] == 'DELIVERED':
            return self._generate_and_deliver(manifest)
        stopped = self.decisions.decision_stop(planning_calls=self.planning_calls)
        if stopped is not None:
            return stopped
        try:
            plan = self.plan(manifest)
        except _StopForUser as stop:
            return stop.result
        self.planning_info = {'planning_mode': plan.get('planning_mode') or 'GROUNDED',
                              'grounding': plan.get('grounding') or 'SEMANTIC'}
        if self.spec.mode == 'PLAN_ONLY':
            return self._planned(plan)
        return self._generate_and_deliver(manifest)

    def analyze(self, until):
        """Cumulative analysis: intent -> [material -> understanding] -> [prompt].

        until: 'intent' | 'understanding' | 'prompt'
        """
        if self.task is None and self.decisions.pending_choice is not None:
            _fail('CHOICE_NOT_PENDING')
        if until == 'intent':
            return None
        manifest = MaterialPreparation(self.store, self.task_engine).run()
        self.decisions.consume()
        stopped = self.decisions.decision_stop(planning_calls=self.planning_calls)
        if stopped is not None:
            return stopped
        try:
            if until == 'understanding':
                result = self.understand(manifest)
                return self._understood(result)
            plan = self.plan(manifest)
        except _StopForUser as stop:
            return stop.result
        self.planning_info = {'planning_mode': plan.get('planning_mode') or 'GROUNDED',
                              'grounding': plan.get('grounding') or 'SEMANTIC'}
        return self._planned(plan)

    def generate_from_analysis(self, confirmed: ConfirmedPlan) -> dict:
        """Generate from bound confirmed input; no live analysis or model dependency."""
        self.store.verify_artifacts()
        if self.task is None:
            self._prepare_from_analysis(confirmed)
        manifest = self.store.manifest()
        self._verify_confirmed_assets(confirmed, manifest)
        # Existing Plan/raw/submission paths only restore and validate frozen facts.
        self._publish_frozen_plan(confirmed)
        manifest = self.store.manifest()
        return self._generate_and_deliver(manifest)

    def _generate_and_deliver(self, manifest):
        if self.cp['phase'] == 'DELIVERED':
            gen = GenerationService(self.store, self.task_engine, self.journal, self.decisions)
            manifest, config = gen.inputs()
            with self.logger.span('delivery'):
                result = DeliveryService(self.store).run(manifest, config)
            self.journal.final(result.get('phase'))
            return result
        if self.cp['phase'] in ('SUBMITTING', 'RECONCILE'):
            self.store.set_phase('RECONCILE')
        gen = GenerationService(self.store, self.task_engine, self.journal, self.decisions)
        try:
            gen.run(manifest)
            manifest, config = gen.inputs()
            with self.logger.span('delivery'):
                result = DeliveryService(self.store).run(manifest, config)
        except VideoEditError as error:
            self.journal.final(error.code)
            raise
        self.journal.final(result.get('phase'))
        return result

    def _prepare_from_analysis(self, confirmed: ConfirmedPlan) -> None:
        """Prepare only a genuinely new task; PREPARING without a task is ambiguous."""
        if self.cp['phase'] != 'CREATED':
            _fail('PREPARE_RECONCILIATION_REQUIRED')
        confirmed.verify_materials()
        common = ['--project', str(self.spec.project)]
        if self.spec.config:
            common += ['--config', str(self.spec.config)]
        self.task_engine.call('doctor', *common, '--mode', 'offline')
        self.store.set_phase('PREPARING')
        prepared = self.task_engine.call(
            'prepare', '--project', str(self.spec.project),
            '--source', confirmed.materials['source'], '--product', confirmed.materials['product'],
            '--target', confirmed.original_prompt, '--mode', 'GENERATE', timeout_seconds=600)
        self.store.bind_task(Path(prepared['artifacts']['task']), prepared['task_id'])
        self.store.bind(self.task / 'plan.context.json')

    def _verify_confirmed_assets(self, confirmed: ConfirmedPlan, manifest: dict) -> None:
        for role in ('source', 'reference'):
            expected = confirmed.source_manifest['assets'][role]
            current = manifest['assets'].get(role)
            if (not isinstance(current, dict) or current.get('sha256') != expected['sha256']
                    or current.get('kind') != expected['kind']):
                _fail('ARTIFACT_MISMATCH')
            verify_file(state.resolve(str(self.task), current['path']), expected['sha256'],
                        expected['metadata'].get('size_bytes'))
        source = manifest['assets']['source']['metadata']
        old_source = confirmed.source_manifest['assets']['source']['metadata']
        if any(source.get(key) != old_source.get(key) for key in ('time_base', 'origin_pts', 'pts_index')):
            _fail('FRAME_BINDING_MISMATCH')

    def _ensure_analysis_frames(self, confirmed: ConfirmedPlan, *, restore_only: bool = False) -> None:
        """Register missing source PTS only before publication; restoration checks existing bytes."""
        manifest = self.store.manifest()
        self._verify_confirmed_assets(confirmed, manifest)
        frame_ids = confirmed.plan['evidence_frame_ids']
        for fid in frame_ids:
            old = confirmed.source_manifest['frames'][fid]
            if old['asset_id'] != 'source' or old['asset_hash'] != manifest['assets']['source']['sha256']:
                _fail('FRAME_BINDING_MISMATCH')
            if fid not in manifest['frames']:
                if restore_only:
                    _fail('FRAME_NOT_REGISTERED')
                from video_object_edit.media.media import frames as extract_frames
                extract_frames(str(self.task), 'source', pts=[old['pts']])
        manifest = self.store.manifest()
        validate_frozen_plan(confirmed.plan, manifest)
        for fid in frame_ids:
            current = manifest['frames'][fid]
            old = confirmed.source_manifest['frames'][fid]
            if any(current.get(key) != old[key] for key in ('id', 'asset_id', 'asset_hash', 'pts', 'time_base')):
                _fail('FRAME_BINDING_MISMATCH')
            verify_file(state.resolve(str(self.task), current['path']), current['sha256'])

    def _publish_frozen_plan(self, confirmed: ConfirmedPlan) -> None:
        """Copy real binding before publication; never recompile an inspected Prompt."""
        manifest = self.store.manifest()
        committed = _generation_committed(self.task, self.cp['phase'], manifest)
        frozen = _read(self.task / 'plan.json')
        if frozen is not None:
            self._ensure_analysis_frames(confirmed, restore_only=True)
        if frozen is None:
            if committed:
                _fail('CHECKPOINT_MISMATCH')
            self._ensure_analysis_frames(confirmed)
            manifest = self.store.manifest()
            validated = validate_frozen_plan(confirmed.plan, manifest)
            if state.fingerprint(validated) != confirmed.plan_hash:
                _fail('CHECKPOINT_MISMATCH')
            plan_file = self.store.write('plan-r1.json', confirmed.plan)
            binding = {**confirmed.source_binding, 'plan_file_sha256': state.hash_file(str(plan_file))}
            self.store.write('edit-plan-binding-r1.json', binding)
            from video_object_edit.storage.job_store import publish_frozen_plan
            publish_frozen_plan(str(self.task), confirmed.plan)
            frozen = _read(self.task / 'plan.json')
        validate_frozen_plan(frozen, self.store.manifest())
        if state.fingerprint(frozen) != confirmed.plan_hash or frozen['prompt'] != confirmed.plan['prompt']:
            _fail('CHECKPOINT_MISMATCH')
        plan_file = self.task / 'v2' / 'plan-r1.json'
        binding_file = self.task / 'v2' / 'edit-plan-binding-r1.json'
        self.store.require_bound(plan_file)
        self.store.require_bound(binding_file)
        if (state.fingerprint(_read(plan_file)) != confirmed.plan_hash
                or _read(binding_file) != {**confirmed.source_binding,
                                          'plan_file_sha256': state.hash_file(str(plan_file))}):
            _fail('CHECKPOINT_MISMATCH')
        revision_file = self.task / 'plans' / f"v{confirmed.plan['revision']}.json"
        if state.fingerprint(_read(revision_file)) != confirmed.plan_hash:
            _fail('CHECKPOINT_MISMATCH')
        task_state = _read(self.task / 'state.json')
        if (task_state.get('task_id') != self.cp['task_id']
                or task_state.get('plan_hash') != confirmed.plan_hash):
            _fail('CHECKPOINT_MISMATCH')
        for path in (self.task / 'plan.json', revision_file):
            if committed:
                self.store.require_bound(path)
            else:
                # Complete a publication whose checkpoint bind was interrupted;
                # existing content has been checked, and is never republished.
                self.store.bind(path)
        if not committed and self.cp['phase'] in ('PREPARED', 'UNDERSTOOD'):
            self.store.set_phase('PLANNED')

    def _legacy_restore(self):
        """Read-only restore for jobs created before mode existed; never plan or submit anew."""
        gen = GenerationService(self.store, self.task_engine, self.journal, self.decisions)
        submission = _read(self.task / 'submission.json')
        provider_id = submission.get('provider_task_id') if isinstance(submission, dict) else None
        intended = (isinstance(submission, dict)
                    or _read(self.task / 'v2' / 'submit-intent.json') is not None
                    or _read(self.task / 'generation-intent.json') is not None)
        if intended and not provider_id:
            self.store.set_phase('RECONCILE')
            _fail('SUBMISSION_UNKNOWN')
        manifest, config = gen.inputs()
        if manifest['assets'].get('raw') is None:
            if not provider_id:
                raise VideoEditError('LEGACY_RESTORE_ONLY', _LEGACY_RESTORE_MESSAGE)
            gen._credential_preflight()
            try:
                self.task_engine.call('wait', '--request-ref', self.spec.request_ref, '--timeout', '1800', timeout_seconds=1830)
            except VideoEditError as error:
                if error.code == 'SUBMISSION_UNKNOWN':
                    self.store.set_phase('RECONCILE')
                raise
            manifest, config = gen.inputs()
            if manifest['assets'].get('raw') is None:
                _fail('RAW_REQUIRED')
        with self.logger.span('delivery'):
            result = DeliveryService(self.store).run(manifest, config)
        self.journal.final(result.get('phase'))
        return result


_LEGACY_RESTORE_MESSAGE = '升级前创建、尚未提交的作业不再继续，请用新请求重新运行'
