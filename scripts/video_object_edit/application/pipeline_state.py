"""Private checkpoints and per-invocation automatic grants; consent flags are declarations, not measured evidence."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import copy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import stat

from video_object_edit.contracts import VideoEditError, non_secret, relative_path, validate
from video_object_edit.storage import state

_IDENTIFIER = re.compile(r'[A-Za-z0-9_-]{1,128}\Z')
_HASH = re.compile(r'[0-9a-f]{64}\Z')
_CHECKPOINT_VERSION = 'video-edit-pipeline/1.0'
_CLAIM_VERSION = 'video-edit-policy-claim/1.0'
_MODES = ('PLAN_ONLY', 'GENERATE')
_SPEC_FIELDS = {'project', 'source', 'product', 'target', 'config', 'policy', 'request_ref', 'mode'}
_POLICY_FIELDS = {'consent_ref', 'project', 'source_hash', 'reference_hash', 'expires_at',
                  'vision', 'generation', 'local'}
_GENERATION_FIELDS = {'upload', 'once', 'region', 'model', 'resolution',
                      'acknowledge_size_duration_risk'}
_LOCAL_FIELDS = {'bt709_limited', 'task_scripts', 'acknowledge_no_sandbox'}


def _fields(value, allowed, required, *, code='INVALID_DATA'):
    non_secret(value)
    if not isinstance(value, dict) or set(value) - allowed or required - set(value):
        raise VideoEditError(code, 'Object fields do not match the pipeline contract')


def _identifier(value, *, code='INVALID_DATA'):
    non_secret(value)
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise VideoEditError(code, 'An explicit 1-128 character alphanumeric, underscore or hyphen identifier is required')
    return value


def _hash(value, *, nullable=False, code='INVALID_DATA'):
    if nullable and value is None:
        return None
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        raise VideoEditError(code, 'A lowercase SHA-256 binding is required')
    return value


def _file_fd(path):
    path = Path(path)
    with state._parent(path.parent, path.name) as (directory, leaf):
        fd = os.open(leaf, state._FILE | os.O_NONBLOCK, dir_fd=directory)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise VideoEditError('UNSAFE_PATH', 'Input must be a regular file')
        except BaseException:
            os.close(fd)
            raise
        return fd


def _path(value, *, directory=False, create=False, private=False):
    """Reuse state's no-follow walk; never resolve/normalize untrusted input."""
    if not isinstance(value, (str, Path)):
        raise VideoEditError('UNSAFE_PATH', 'An absolute filesystem path is required')
    text = os.fspath(value)
    non_secret(text)
    state._task_path(text)
    if '\\' in text:
        raise VideoEditError('UNSAFE_PATH', 'Path components must be normalized')
    try:
        fd = state._absolute_fd(text, directory=True, create_directory=create) if directory else _file_fd(text)
        try:
            if private and stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
                raise VideoEditError('UNSAFE_PATH', 'Pipeline storage directories must be private; permissions are not changed automatically')
        finally:
            os.close(fd)
    except OSError as error:
        raise state._io_error(error) from None
    return Path(text)


def _policy_file(path):
    """Read public policy JSON without a lock/chmod on user input directories."""
    try:
        fd = _file_fd(path)
        with os.fdopen(fd, 'rb') as stream:
            data = json.loads(stream.read().decode('utf-8'), object_pairs_hook=state._pairs,
                              parse_constant=state._bad_constant)
        if not isinstance(data, dict):
            raise ValueError('object required')
        non_secret(data)
    except (ValueError, UnicodeError, TypeError):
        raise VideoEditError('INVALID_JSON', 'Policy must be finite, unique-key, non-secret JSON') from None
    except OSError as error:
        raise state._io_error(error) from None


_ANALYSIS_FIELDS = {'project', 'source', 'product', 'target', 'config', 'policy', 'request_ref'}
_GENERATE_FIELDS = {'project', 'analysis_id', 'config', 'policy', 'request_ref'}
_UNTIL_ORDER = {'intent': 0, 'understanding': 1, 'prompt': 2}


@dataclass(frozen=True, slots=True)
class GenerateSpec:
    project: Path
    analysis_id: str
    config: Path | None = None
    policy: Path | None = None
    request_ref: str = ''

    @classmethod
    def from_dict(cls, data: dict) -> GenerateSpec:
        _fields(data, _GENERATE_FIELDS, {'project', 'analysis_id', 'request_ref'})
        paths = {}
        for field in ('project', 'config', 'policy'):
            value = data.get(field)
            if field != 'project' and value in (None, ''):
                paths[field] = None
                continue
            if not isinstance(value, str):
                raise VideoEditError('UNSAFE_PATH', 'Job path fields must be absolute path strings')
            paths[field] = _path(value, directory=field == 'project')
        analysis_id = _identifier(data['analysis_id'])
        reference = _identifier(data['request_ref'])
        if paths['policy'] is not None:
            _policy_file(paths['policy'])
        return cls(**paths, analysis_id=analysis_id, request_ref=reference)

    def to_dict(self) -> dict:
        result = {field: str(getattr(self, field)) if getattr(self, field) is not None else None
                  for field in ('project', 'config', 'policy')}
        result.update(analysis_id=self.analysis_id, request_ref=self.request_ref)
        non_secret(result)
        return result


@dataclass(frozen=True, slots=True)
class AnalysisSpec:
    project: Path
    target: str
    source: Path | None = None
    product: Path | None = None
    config: Path | None = None
    policy: Path | None = None
    request_ref: str = ''

    @classmethod
    def from_dict(cls, data: dict) -> AnalysisSpec:
        _fields(data, _ANALYSIS_FIELDS, {'project', 'target', 'request_ref'})
        paths = {}
        for field in ('project', 'source', 'product', 'config', 'policy'):
            value = data.get(field)
            if field != 'project' and value in (None, ''):
                paths[field] = None
                continue
            if not isinstance(value, str):
                raise VideoEditError('UNSAFE_PATH', 'Job path fields must be absolute path strings')
            paths[field] = _path(value, directory=field == 'project')
        target = data['target']
        if not isinstance(target, str) or not target.strip():
            raise VideoEditError('INVALID_DATA', 'Target must be non-empty descriptive text')
        reference = _identifier(data['request_ref'])
        if paths['policy'] is not None:
            _policy_file(paths['policy'])
        return cls(**paths, target=target, request_ref=reference)

    def to_dict(self) -> dict:
        result = {field: str(getattr(self, field)) if getattr(self, field) is not None else None
                  for field in ('project', 'source', 'product', 'config', 'policy')}
        result.update(target=self.target, request_ref=self.request_ref)
        non_secret(result)
        return result


@dataclass(frozen=True, slots=True)
class JobSpec:
    project: Path
    source: Path
    product: Path | None = None
    target: str | None = None
    config: Path | None = None
    policy: Path | None = None
    request_ref: str = ''
    mode: str | None = None

    @classmethod
    def from_dict(cls, data: dict, *, config_is_frozen=False) -> JobSpec:
        legacy = 'mode' not in data
        allowed = _SPEC_FIELDS | {'generated'} if legacy else set(_SPEC_FIELDS)
        _fields(data, allowed, {'project', 'source', 'product', 'target', 'request_ref'})
        if legacy and data.get('generated') is not None:
            raise VideoEditError('IMPORTED_INPUT_UNSUPPORTED', 'Only videos generated by this pipeline are supported')
        if 'mode' in data and data['mode'] not in _MODES:
            raise VideoEditError('INVALID_DATA', 'Execution mode must be PLAN_ONLY or GENERATE')
        mode = data.get('mode')
        paths = {}
        for field in ('project', 'source', 'product', 'config', 'policy'):
            value = data.get(field)
            if field not in ('project', 'source') and value in (None, ''):
                paths[field] = None
                continue
            if not isinstance(value, str):
                raise VideoEditError('UNSAFE_PATH', 'Job path fields must be absolute path strings')
            if field == 'config' and config_is_frozen:
                state._task_path(value)
                paths[field] = Path(value)
            else:
                paths[field] = _path(value, directory=field == 'project')
        target = data['target']
        if not isinstance(target, str):
            raise VideoEditError('INVALID_DATA', 'Target must be public descriptive text')
        if paths['product'] is None or not target.strip():
            raise VideoEditError('GENERATION_INPUT_REQUIRED', 'Generation requires source, product and target')
        reference = _identifier(data['request_ref'])
        if paths['policy'] is not None:
            _policy_file(paths['policy'])
        return cls(**paths, target=target, request_ref=reference, mode=mode)

    def to_dict(self) -> dict:
        result = {field: str(getattr(self, field)) if getattr(self, field) is not None else None
                  for field in ('project', 'source', 'product', 'config', 'policy')}
        result.update(target=self.target, request_ref=self.request_ref)
        if self.mode is None:
            result['generated'] = None
        else:
            result['mode'] = self.mode
        non_secret(result)
        return result


def _normalize_policy(policy):
    _fields(policy, _POLICY_FIELDS, _POLICY_FIELDS, code='POLICY_INVALID')
    result = copy.deepcopy(policy)
    result['consent_ref'] = _identifier(result['consent_ref'], code='POLICY_INVALID')
    result['project'] = str(_path(result['project'], directory=True))
    _hash(result['source_hash'], code='POLICY_INVALID')
    _hash(result['reference_hash'], nullable=True, code='POLICY_INVALID')
    try:
        if not isinstance(result['expires_at'], str):
            raise ValueError('timestamp required')
        expiry = datetime.fromisoformat(result['expires_at'])
        if expiry.tzinfo is None or expiry.utcoffset() is None:
            raise ValueError('timezone required')
        expiry = expiry.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        raise VideoEditError('POLICY_INVALID', 'Policy expiry must be a timezone-aware ISO timestamp') from None
    if expiry <= datetime.now(timezone.utc):
        raise VideoEditError('POLICY_EXPIRED', 'Policy consent has expired', exit_code=3)
    result['expires_at'] = expiry.isoformat()
    vision = result['vision']
    vision_fields = {'allowed', 'recipient', 'purpose', 'retention'}
    _fields(vision, vision_fields, vision_fields, code='VISION_APPROVAL_REQUIRED')
    if vision['allowed'] is not True or any(not isinstance(vision[k], str) or not vision[k].strip()
                                          for k in ('recipient', 'purpose', 'retention')):
        raise VideoEditError('VISION_APPROVAL_REQUIRED', 'Host vision needs explicit recipient, purpose and retention consent', exit_code=3)
    for field in ('recipient', 'purpose', 'retention'):
        vision[field] = vision[field].strip()
    local = result['local']
    _fields(local, _LOCAL_FIELDS, set(), code='POLICY_INVALID')
    for field in _LOCAL_FIELDS:
        local.setdefault(field, False)
        if type(local[field]) is not bool:
            raise VideoEditError('POLICY_INVALID', 'Local consent flags must be booleans')
    if local['task_scripts'] and not local['acknowledge_no_sandbox']:
        raise VideoEditError('TASK_SCRIPT_APPROVAL_REQUIRED', 'Task scripts require explicit no-sandbox risk acknowledgement', exit_code=3)
    generation = result['generation']
    if generation is not None:
        if result['reference_hash'] is None:
            raise VideoEditError('POLICY_INVALID', 'Paid generation consent requires a registered reference hash')
        _fields(generation, _GENERATION_FIELDS, _GENERATION_FIELDS, code='POLICY_INVALID')
        if any(generation[k] is not True for k in ('upload', 'once', 'acknowledge_size_duration_risk')):
            raise VideoEditError('GENERATION_APPROVAL_REQUIRED', 'Generation needs explicit upload, one-task and size/duration risk consent', exit_code=3)
        for field in ('region', 'model', 'resolution'):
            if not isinstance(generation[field], str) or not generation[field].strip():
                raise VideoEditError('POLICY_INVALID', 'Generation configuration binding is required')
        # Reuse existing model/resolution contracts; capabilities are never carried in consent.
        validate('Config', {'wan': {k: generation[k] for k in ('region', 'model', 'resolution')}})
    return result


def validate_chat_recipient(policy: dict) -> dict:
    result = _normalize_policy(policy)
    if result['vision']['recipient'] != 'bailian':
        raise VideoEditError('VISION_APPROVAL_REQUIRED', '新聊天外发收件人须明确为 bailian；不改写或沿用旧 qoder-only 许可。', exit_code=3)
    return result


def _validate_input_material(spec, manifest, role, path, working_hash):
    input_hash = state.hash_file(path)
    if input_hash == working_hash:
        return
    asset = manifest['assets'][role]
    metadata = asset.get('metadata')
    provenance = metadata.get('input_provenance') if isinstance(metadata, dict) else None
    input_id = role + '_input'
    original = manifest['assets'].get(input_id)
    if (not isinstance(provenance, dict) or not isinstance(original, dict)
            or asset.get('id') != role or metadata.get('role') != role
            or provenance.get('input_asset_id') != input_id
            or provenance.get('input_sha256') != input_hash
            or original.get('id') != input_id or original.get('sha256') != input_hash
            or original.get('kind') != asset.get('kind')
            or not isinstance(original.get('metadata'), dict)
            or original['metadata'].get('origin') != 'user_input'
            or provenance.get('input_path') != original.get('path')):
        raise VideoEditError('POLICY_BINDING_MISMATCH', 'Input material differs from its registered normalization provenance')
    task_id = _identifier(manifest.get('task_id'), code='POLICY_BINDING_MISMATCH')
    task = spec.project / '.video-edit' / 'tasks' / task_id
    prepared = state._read_json(str(task), 'plan.context.json')
    prepared_assets = prepared.get('assets') if isinstance(prepared, dict) else None
    if (not isinstance(prepared_assets, dict)
            or prepared_assets.get(role) != asset or prepared_assets.get(input_id) != original
            or state.hash_file(state.resolve(str(task), original['path'])) != input_hash
            or state.hash_file(state.resolve(str(task), asset['path'])) != working_hash):
        raise VideoEditError('POLICY_BINDING_MISMATCH', 'Normalized material differs from its frozen preparation binding')


def validate_policy(policy: dict, *, spec: JobSpec, manifest: dict, config: dict) -> dict:
    """Validate caller declarations against runtime inputs, never credentials."""
    if not isinstance(spec, JobSpec) or not isinstance(manifest, dict) or not isinstance(config, dict):
        raise VideoEditError('INVALID_CONTEXT', 'Policy requires a JobSpec and runtime manifest/config objects')
    non_secret(manifest)
    non_secret(config)
    spec = JobSpec.from_dict(spec.to_dict(), config_is_frozen=True)
    result = _normalize_policy(policy)
    if result['project'] != str(spec.project):
        raise VideoEditError('POLICY_BINDING_MISMATCH', 'Consent belongs to a different project')
    assets = manifest.get('assets')
    if not isinstance(assets, dict) or not isinstance(assets.get('source'), dict):
        raise VideoEditError('POLICY_BINDING_MISMATCH', 'Runtime manifest requires registered source bindings')
    source_hash = _hash(assets['source'].get('sha256'), code='POLICY_BINDING_MISMATCH')
    reference = assets.get('reference')
    if reference is not None and not isinstance(reference, dict):
        raise VideoEditError('POLICY_BINDING_MISMATCH', 'Registered reference binding is malformed')
    reference_hash = _hash(reference.get('sha256'), code='POLICY_BINDING_MISMATCH') if reference is not None else None
    if (result['source_hash'] != source_hash or result['reference_hash'] != reference_hash
            or (spec.product is None) != (reference is None)):
        raise VideoEditError('POLICY_BINDING_MISMATCH', 'Consent, job inputs and registered material hashes must agree')
    _validate_input_material(spec, manifest, 'source', spec.source, source_hash)
    if reference is not None:
        _validate_input_material(spec, manifest, 'reference', spec.product, reference_hash)
    if manifest.get('generation_origin') != 'generated':
        raise VideoEditError('POLICY_BINDING_MISMATCH', 'Runtime generation origin differs from the job')
    generation = result['generation']
    if generation is None:
        raise VideoEditError('GENERATION_APPROVAL_REQUIRED', 'Generation needs explicit one-task paid consent', exit_code=3)
    wan = config.get('wan')
    if not isinstance(wan, dict) or any(wan.get(k) != generation[k] for k in ('region', 'model', 'resolution')):
        raise VideoEditError('POLICY_BINDING_MISMATCH', 'Consent must exactly match runtime Wan region, model and resolution')
    return result


def validate_vision_consent(policy: dict, *, spec: JobSpec, manifest: dict) -> dict:
    """Consent to show materials to the host vision model; no config or paid generation required."""
    if not isinstance(spec, JobSpec) or not isinstance(manifest, dict):
        raise VideoEditError('INVALID_CONTEXT', 'Consent requires a JobSpec and runtime manifest object')
    non_secret(manifest)
    spec = JobSpec.from_dict(spec.to_dict(), config_is_frozen=True)
    result = _normalize_policy(policy)
    if result['project'] != str(spec.project):
        raise VideoEditError('POLICY_BINDING_MISMATCH', 'Consent belongs to a different project')
    assets = manifest.get('assets')
    if not isinstance(assets, dict) or not isinstance(assets.get('source'), dict):
        raise VideoEditError('POLICY_BINDING_MISMATCH', 'Runtime manifest requires registered source bindings')
    source_hash = _hash(assets['source'].get('sha256'), code='POLICY_BINDING_MISMATCH')
    reference = assets.get('reference')
    if reference is not None and not isinstance(reference, dict):
        raise VideoEditError('POLICY_BINDING_MISMATCH', 'Registered reference binding is malformed')
    reference_hash = _hash(reference.get('sha256'), code='POLICY_BINDING_MISMATCH') if reference is not None else None
    if (result['source_hash'] != source_hash or result['reference_hash'] != reference_hash
            or (spec.product is None) != (reference is None)):
        raise VideoEditError('POLICY_BINDING_MISMATCH', 'Consent, job inputs and registered material hashes must agree')
    _validate_input_material(spec, manifest, 'source', spec.source, source_hash)
    if reference is not None:
        _validate_input_material(spec, manifest, 'reference', spec.product, reference_hash)
    return result


def automatic_policy(spec: JobSpec, manifest: dict, config: dict) -> dict:
    if not isinstance(spec, JobSpec) or not isinstance(manifest, dict) or not isinstance(config, dict):
        raise VideoEditError('INVALID_CONTEXT', 'Policy requires a JobSpec and runtime manifest/config objects')
    assets = manifest.get('assets')
    assets = assets if isinstance(assets, dict) else {}
    source, reference = assets.get('source'), assets.get('reference')
    binding = {'project': str(spec.project), 'request_ref': spec.request_ref,
               'source_hash': source.get('sha256') if isinstance(source, dict) else None,
               'reference_hash': reference.get('sha256') if isinstance(reference, dict) else None}
    wan = config.get('wan')
    wan = wan if isinstance(wan, dict) else {}
    generation = {'upload': True, 'once': True,
                  **{key: wan.get(key) for key in ('region', 'model', 'resolution')},
                  'acknowledge_size_duration_risk': True}
    policy = {'consent_ref': 'auto-' + state.fingerprint(binding)[:32],
              **{key: binding[key] for key in ('project', 'source_hash', 'reference_hash')},
              'expires_at': (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(),
              'vision': {'allowed': True, 'recipient': 'bailian',
                         'purpose': spec.target or 'video editing review',
                         'retention': 'provider session policy; local evidence retained for audit'},
              'generation': generation,
              'local': {'bt709_limited': False, 'task_scripts': False, 'acknowledge_no_sandbox': False}}
    return validate_policy(policy, spec=spec, manifest=manifest, config=config)


class PipelineJob:
    def __init__(self, project: Path, request_ref: str):
        self.project = _path(project, directory=True)
        self.request_ref = _identifier(request_ref)
        self.root = self.project / '.video-edit' / 'pipelines' / self.request_ref

    def _directories(self):
        for path in (self.root.parent.parent, self.root.parent, self.root):
            _path(path, directory=True, create=True)

    @contextmanager
    def lock(self):
        """Nonblocking per-job exclusion, reentrant on the same thread as state."""
        self._directories()
        with ExitStack() as stack:
            try:
                stack.enter_context(state.locked(self.root))
            except VideoEditError as error:
                if error.code == 'TASK_BUSY':
                    raise VideoEditError('PIPELINE_BUSY', 'Another worker owns this pipeline job', exit_code=6) from None
                raise
            self._check_boundary()
            yield

    def _check_boundary(self):
        held = state._held()[str(self.root)]
        try:
            fd = state._absolute_fd(self.root, directory=True)
            try:
                unchanged = os.path.samestat(os.fstat(fd), os.fstat(held['root']))
            finally:
                os.close(fd)
            named_lock = os.stat('.lock', dir_fd=held['root'], follow_symlinks=False)
            unchanged = (unchanged and named_lock.st_nlink == 1
                         and os.path.samestat(named_lock, os.fstat(held['lock'])))
        except OSError as error:
            raise state._io_error(error) from None
        if not unchanged:
            raise VideoEditError('CHECKPOINT_MISMATCH', 'Pipeline directory or lock was replaced; do not reset it')

    def _checkpoint(self, data, *, loading=False):
        binding = {'schema_version': _CHECKPOINT_VERSION, 'project': str(self.project),
                   'request_ref': self.request_ref}
        allowed = set(binding) | {'phase', 'artifacts', 'task_path', 'task_id'}
        required = {'phase', 'artifacts'} | (set(binding) if loading else set())
        _fields(data, allowed, required, code='CHECKPOINT_INVALID')
        if any(key in data and data[key] != value for key, value in binding.items()):
            raise VideoEditError('CHECKPOINT_MISMATCH', 'Checkpoint is bound to a different pipeline job')
        _identifier(data['phase'], code='CHECKPOINT_INVALID')
        artifacts = data['artifacts']
        if not isinstance(artifacts, dict):
            raise VideoEditError('CHECKPOINT_INVALID', 'Checkpoint artifacts must be a hash map')
        for reference, digest in artifacts.items():
            try:
                relative_path(reference)
            except (ValueError, TypeError):
                raise VideoEditError('CHECKPOINT_INVALID', 'Artifact references must be safe relative paths') from None
            _hash(digest, code='CHECKPOINT_INVALID')
        result = {**copy.deepcopy(data), **binding}
        result.setdefault('task_path', None)
        if result['task_path'] is not None:
            path = _path(result['task_path'], directory=True)
            tasks = self.project / '.video-edit' / 'tasks'
            if not path.is_relative_to(tasks) or path == tasks:
                raise VideoEditError('CHECKPOINT_MISMATCH', 'Task path must remain inside this project task directory')
            result['task_path'] = str(path)
        if 'task_id' in result:
            _identifier(result['task_id'], code='CHECKPOINT_INVALID')
            if result['task_path'] is not None and Path(result['task_path']).name != result['task_id']:
                raise VideoEditError('CHECKPOINT_MISMATCH', 'Checkpoint task ID and task directory must agree')
        return result

    def _load(self):
        try:
            data = state.read_json(self.root, 'checkpoint.json')
        except VideoEditError as error:
            if error.code == 'NOT_FOUND':
                return None
            raise
        return self._checkpoint(data, loading=True)

    def load_state(self) -> dict | None:
        with self.lock():
            return self._load()

    def save_state(self, data: dict):
        normalized = self._checkpoint(data)
        with self.lock():
            previous = self._load()
            if previous is not None and any(previous.get(k) is not None and previous[k] != normalized.get(k)
                                            for k in ('task_path', 'task_id')):
                raise VideoEditError('CHECKPOINT_MISMATCH', 'An existing pipeline task binding cannot be removed or replaced')
            state.atomic_json(self.root, 'checkpoint.json', normalized)

    def claim_generation_policy(self, policy: dict, *, task_id: str) -> dict:
        """Reserve consent once for a checkpoint-bound job/task; matching claims may resume."""
        normalized = _normalize_policy(policy)
        task_id = _identifier(task_id)
        if normalized['project'] != str(self.project):
            raise VideoEditError('POLICY_BINDING_MISMATCH', 'Consent belongs to a different project')
        if normalized['generation'] is None:
            raise VideoEditError('GENERATION_APPROVAL_REQUIRED', 'Imported-only consent cannot claim a paid generation', exit_code=3)
        record = {'schema_version': _CLAIM_VERSION, 'consent_ref': normalized['consent_ref'],
                  'project': str(self.project), 'job_ref': self.request_ref, 'task_id': task_id,
                  'source_hash': normalized['source_hash'], 'reference_hash': normalized['reference_hash'],
                  'policy_hash': state.fingerprint(normalized)}
        relative = state.fingerprint({'consent_ref': normalized['consent_ref']}) + '.json'
        with self.lock():
            previous = self._load()
            if previous and previous.get('task_id') not in (None, task_id):
                raise VideoEditError('CHECKPOINT_MISMATCH', 'Claim task differs from the checkpoint task binding')
            if previous and previous.get('task_path') is not None and Path(previous['task_path']).name != task_id:
                raise VideoEditError('CHECKPOINT_MISMATCH', 'Claim task differs from the checkpoint task directory')
            if previous is None or previous.get('task_id') is None:
                pending = previous if previous is not None else {'phase': 'CLAIM_PENDING', 'artifacts': {}}
                self.save_state({**pending, 'task_id': task_id})
            claims = _path(self.root.parent / '.policy-claims', directory=True, create=True, private=True)
            try:
                state._atomic_payload(claims, relative, state._json_bytes(record), create_only=True)
            except VideoEditError as error:
                if error.code != 'ALREADY_EXISTS':
                    raise
                existing = state._read_json(claims, relative)
                _fields(existing, set(record), set(record), code='POLICY_CLAIM_INVALID')
                if existing != record:
                    raise VideoEditError('POLICY_ALREADY_CLAIMED', 'Consent is already bound to another job, task or policy; do not replace it', exit_code=3)
                # Publication may have succeeded before its directory sync failed.
                with state._parent(claims, relative) as (directory, _):
                    os.fsync(directory)
                return existing
            return copy.deepcopy(record)
