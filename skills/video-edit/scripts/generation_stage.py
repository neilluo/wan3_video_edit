"""Charged generation stage: freeze, authorize, submit once, wait for the raw asset."""
from __future__ import annotations

import os
from pathlib import Path
import re

from contracts import VideoEditError, non_secret, validate, validate_frozen_plan
import state
from pipeline_state import validate_policy

_IDENTIFIER = re.compile(r'[A-Za-z0-9_-]{1,128}\Z')


def _fail(code):
    raise VideoEditError(code, 'Pipeline guard stopped; retain checkpoint and core facts')


def _read(path, default=None):
    try:
        return state._read_json(str(Path(path).parent), Path(path).name)
    except VideoEditError as error:
        if error.code == 'NOT_FOUND':
            return default
        raise


class GenerationService:
    """Freeze/authorize/submit/wait for an existing task. No understanding, no Prompt rewrite."""

    def __init__(self, store, engine, journal, decisions):
        self.store = store
        self.engine = engine
        self.journal = journal
        self.decisions = decisions
        self._credentials_ready = False

    def _call(self, command, *arguments, timeout_seconds=120):
        return self.engine.call(command, *arguments, timeout_seconds=timeout_seconds)

    def inputs(self):
        store = self.store
        manifest = _read(store.task / 'manifest.json')
        config = _read(store.task / 'config.snapshot.json')
        if not isinstance(manifest, dict) or not isinstance(config, dict):
            _fail('CHECKPOINT_MISMATCH')
        if manifest.get('task_id') != store.state['task_id']:
            _fail('CHECKPOINT_MISMATCH')
        if manifest.get('generation_origin') != 'generated':
            _fail('CHECKPOINT_MISMATCH')
        snapshot = store.task / 'config.snapshot.json'
        if str(snapshot.relative_to(store.spec.project)) not in store.state['artifacts']:
            _fail('CHECKPOINT_MISMATCH')
        for role in ('source', 'reference', 'raw'):
            asset = manifest['assets'].get(role)
            if asset and state.hash_file(str(store.task / asset['path'])) != asset['sha256']:
                _fail('ARTIFACT_MISMATCH')
        return manifest, config

    def _validated_config_record(self):
        from video_pipeline import _load_generation_config
        validated = _load_generation_config(self.store.job, self.store.state)
        if _read(self.store.job.root / 'generation-config-revision-1.json') is not None:
            path = self.store.write('revised-generation-config.json', validated.to_dict(), job_root=True)
        else:
            path = self.store.job.root / 'generation-config.json'
        self.store.require_bound(path)
        return validated, path

    def _generation_config(self):
        from video_edit import verify_config_source
        store = self.store
        existing = _read(store.task / 'config.snapshot.json')
        if existing is not None:
            store.require_bound(store.task / 'config.snapshot.json')
            return existing
        validated, record = self._validated_config_record()
        verify_config_source(validated)
        self._call('config-check', '--validated-config', record, '--task', str(store.task))
        for name in ('config.snapshot.json', 'generation-config.json'):
            store.bind(store.task / name)
        snapshot = _read(store.task / 'config.snapshot.json')
        if state.fingerprint(snapshot) != validated.fingerprint:
            _fail('CHECKPOINT_MISMATCH')
        return snapshot

    def policy(self, manifest, config):
        store = self.store
        if store.spec.policy:
            policy = _read(store.spec.policy)
        else:
            from pipeline_state import automatic_policy
            path = store.task / 'v2' / 'automatic-policy.json'
            policy = _read(path)
            if policy is None:
                policy = automatic_policy(store.spec, manifest, config)
                directory = state._absolute_fd(path.parent, directory=True, create_directory=True)
                os.close(directory)
                store.write('automatic-policy.json', policy)
            else:
                if str(path.relative_to(store.spec.project)) not in store.state['artifacts']:
                    _fail('ARTIFACT_MISMATCH')
                store.bind(path)
        return validate_policy(policy, spec=store.spec, manifest=manifest, config=config)

    def _credential_preflight(self):
        if self._credentials_ready:
            return
        store = self.store
        common = ['--project', str(store.spec.project)]
        snapshot = store.task / 'config.snapshot.json'
        if _read(snapshot) is not None:
            store.require_bound(snapshot)
            common += ['--config-snapshot', str(snapshot)]
        else:
            _, record = self._validated_config_record()
            common += ['--validated-config', str(record)]
        self._call('doctor', *common, '--mode', 'generate')
        self._credentials_ready = True

    def frozen_request(self):
        store = self.store
        request = _read(store.task / 'request.json')
        binding = _read(store.task / 'request-binding.json')
        if request is None and binding is None:
            return None
        if (not isinstance(request, dict) or not isinstance(binding, dict)
                or binding.get('request_hash') != state.fingerprint(request)
                or not isinstance(request.get('input'), dict)
                or not isinstance(request['input'].get('prompt'), str)):
            _fail('REQUEST_CHANGED')
        return request, binding['request_hash']

    def _submit_attempts(self):
        store = self.store
        root = state._absolute_fd(str(store.task / 'v2'), directory=True)
        try:
            present = {name for name in os.listdir(root)
                       if name.startswith(('submit-intent', 'submit-preflight-failure')) and name.endswith('.json')}
        finally:
            os.close(root)
        seen = set()
        attempts = []
        while True:
            number = len(attempts) + 1
            name = 'submit-intent.json' if number == 1 else f'submit-intent-{number}.json'
            path = store.task / 'v2' / name
            intent = _read(path)
            receipt_path = store.task / 'v2' / f'submit-preflight-failure-{number}.json'
            receipt = _read(receipt_path)
            if intent is None:
                if receipt is not None or present != seen:
                    _fail('ARTIFACT_MISMATCH')
                return attempts
            seen.add(name)
            if receipt is not None:
                seen.add(receipt_path.name)
            store.require_bound(path)
            if attempts and attempts[-1][1] is None:
                _fail('ARTIFACT_MISMATCH')
            if receipt is not None:
                store.require_bound(receipt_path)
                if (receipt.get('schema_version') != 'video-edit-submit-preflight/1'
                        or receipt.get('attempt') != number or receipt.get('task_id') != store.state['task_id']
                        or receipt.get('intent_sha256') != state.hash_file(str(path))
                        or receipt.get('error_code') != 'MISSING_API_KEY' or receipt.get('network_started') is not False
                        or receipt.get('evidence', {}).get('engine_exit_code') != 3):
                    _fail('ARTIFACT_MISMATCH')
            attempts.append((intent, receipt))

    def _assert_no_core_submission(self):
        import fcntl
        import stat
        store = self.store
        root = state._absolute_fd(str(store.task), directory=True)
        lock = None
        try:
            lock = os.open('.lock', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
            info = os.fstat(lock)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                _fail('UNSAFE_PATH')
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                _fail('TASK_BUSY')
            for name in ('generation-intent.json', 'submission.json', 'result.json'):
                try:
                    os.stat(name, dir_fd=root, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                _fail('SUBMISSION_UNKNOWN')
            manifest = store.manifest()
            phase = _read(store.task / 'state.json', {}).get('phase')
            if (manifest['assets'].get('raw') is not None
                    or phase in ('SUBMITTING', 'SUBMITTED', 'RECONCILE', 'RAW_READY', 'DELIVERED')):
                _fail('SUBMISSION_UNKNOWN')
        finally:
            if lock is not None:
                os.close(lock)
            os.close(root)

    def _verify_submit_bindings(self, intent, policy):
        store = self.store
        store.verify_artifacts()
        manifest, _ = self.inputs()
        records = self.decisions.load()
        plan = validate_frozen_plan(_read(store.task / 'plan.json'), manifest=manifest)
        frozen = self.frozen_request()
        if (frozen is None or intent != {'task_id': store.state['task_id'], 'plan_hash': state.fingerprint(plan),
                                        'policy_hash': state.fingerprint(policy)}):
            _fail('ARTIFACT_MISMATCH')
        if records:
            answer = records[-1][1]
            if answer is None or answer['choice'] == ['cancel']:
                _fail('ARTIFACT_MISMATCH')
        from wan import _inputs, _freeze_request, _now
        current_manifest, cfg, caps, request, bindings = _inputs(str(store.task))
        _freeze_request(str(store.task), current_manifest, request, bindings, _now(), create=False)
        return frozen

    def _close_preflight(self, number, intent, evidence, frozen):
        store = self.store
        name = 'submit-intent.json' if number == 1 else f'submit-intent-{number}.json'
        receipt = {'schema_version': 'video-edit-submit-preflight/1', 'attempt': number,
                   'task_id': store.state['task_id'], 'error_code': 'MISSING_API_KEY', 'network_started': False,
                   'intent_sha256': state.hash_file(str(store.task / 'v2' / name)),
                   'request_sha256': frozen[1], 'evidence': evidence}
        store.write(f'submit-preflight-failure-{number}.json', receipt)
        store.set_phase('SUBMIT_PREFLIGHT_FAILED')
        self.journal.emit('NOT_SUBMITTED', 'MISSING_API_KEY', key=[frozen[1], number],
                          error_code='MISSING_API_KEY', **self.journal.request_fields(frozen))

    def _record_local_preflight(self, error, number, intent, policy, frozen):
        if not isinstance(error, VideoEditError) or error.code != 'MISSING_API_KEY':
            return False
        details = error.details or {}
        outcome = details.get('engine_outcome')
        if (details.get('core_details') != {'submit_stage': 'preflight'}
                or outcome != {'command': 'submit', 'process_exited': True,
                               'exit_code': 3, 'error_code': 'MISSING_API_KEY'}):
            return False
        try:
            self._assert_no_core_submission()
            self._verify_submit_bindings(intent, policy)
            self._close_preflight(number, intent, {'source': 'engine_response', 'engine_exit_code': 3}, frozen)
        except Exception:
            return False
        return True

    def run(self, manifest):
        store = self.store
        submission = _read(store.task / 'submission.json')
        if manifest['assets'].get('raw'):
            return
        attempts = self._submit_attempts()
        if not submission:
            if (attempts and attempts[-1][1] is None
                    or not attempts and store.state['phase'] in ('SUBMITTING', 'SUBMITTED', 'RECONCILE')):
                store.set_phase('RECONCILE')
                _fail('SUBMISSION_UNKNOWN')
            if attempts:
                try:
                    self._assert_no_core_submission()
                except VideoEditError:
                    store.set_phase('RECONCILE')
                    _fail('SUBMISSION_UNKNOWN')
                policy = self.policy(manifest, self._generation_config())
                self._verify_submit_bindings(attempts[-1][0], policy)
        if submission and not submission.get('provider_task_id'):
            store.set_phase('RECONCILE')
            _fail('SUBMISSION_UNKNOWN')
        if not submission:
            from video_edit import verify_config_source
            validated, _ = self._validated_config_record()
            if self.frozen_request() is None:
                verify_config_source(validated)
            existing_config = _read(store.task / 'config.snapshot.json')
            if existing_config is not None and state.fingerprint(existing_config) != validated.fingerprint:
                _fail('CHECKPOINT_MISMATCH')
        self._credential_preflight()
        if not submission:
            config = self._generation_config()
            policy = self.policy(manifest, config)
            store.job.claim_generation_policy(policy, task_id=store.state['task_id'])
            self._call('freeze-request')
            frozen = self.frozen_request()
            if frozen is None:
                _fail('REQUEST_CHANGED')
            store.bind(store.task / 'request.json')
            store.bind(store.task / 'request-binding.json')
            fields = self.journal.request_fields(frozen)
            # The Wan prompt is logged from the frozen body before the POST; failure blocks submission.
            number = len(attempts) + 1
            log_key = frozen[1] if number == 1 else [frozen[1], number]
            self.journal.emit('SUBMITTING', 'SUBMITTING', key=log_key, strict=True, **fields)
            name = 'submit-intent.json' if number == 1 else f'submit-intent-{number}.json'
            intent = {'task_id': store.state['task_id'],
                      'plan_hash': state.fingerprint(_read(store.task / 'plan.json')),
                      'policy_hash': state.fingerprint(policy)}
            store.write(name, intent)
            store.set_phase('SUBMITTING')
            try:
                self._call('submit', timeout_seconds=180)
            except Exception as error:
                if self._record_local_preflight(error, number, intent, policy, frozen):
                    raise
                store.set_phase('RECONCILE')
                self.journal.emit('SUBMISSION_UNKNOWN', 'SUBMISSION_UNKNOWN', key=log_key, **fields)
                _fail('SUBMISSION_UNKNOWN')
            submission = _read(store.task / 'submission.json')
            if not submission or not submission.get('provider_task_id'):
                store.set_phase('RECONCILE')
                self.journal.emit('SUBMISSION_UNKNOWN', 'SUBMISSION_UNKNOWN', key=log_key, **fields)
                _fail('SUBMISSION_UNKNOWN')
        self.journal.after_submit('SUBMITTED', 'SUBMITTED', provider_task_id=submission['provider_task_id'])
        store.set_phase('SUBMITTED')
        try:
            self._call('wait', '--request-ref', store.spec.request_ref, '--timeout', '1800', timeout_seconds=1830)
        except VideoEditError as error:
            if error.code == 'SUBMISSION_UNKNOWN':
                store.set_phase('RECONCILE')
            raise
        manifest = store.manifest()
        if not manifest['assets'].get('raw'):
            _fail('RAW_REQUIRED')
        store.set_phase('RAW_READY')
