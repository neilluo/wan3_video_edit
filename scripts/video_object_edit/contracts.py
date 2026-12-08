"""Strict, non-secret data contracts. No network, execution, or semantic approval.

Context may contain manifest and generation_origin. Context is trusted runtime
evidence, not an escape hatch for user JSON.
"""
from __future__ import annotations

import math
import os
import re
from typing import Annotated, Any, Literal
from urllib.parse import parse_qsl, urlsplit

from pydantic import (
    BaseModel, ConfigDict, Field, StringConstraints, ValidationError,
    ValidationInfo, field_validator, model_validator, AfterValidator,
)


_SECRET_KEY = re.compile(r'(^|_)(api_?key|access_?key|secret|token|password|authorization|credential_value)(_|$)', re.I)
_SIGNED_KEY = re.compile(r'(signature|security.?token|credential|policy|access.?key|authorization)', re.I)
_ENV_NAME = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
_FRAME = re.compile(r'^([0-9a-f]{64}):(-?\d+)$')
_INTERNAL_ID = re.compile(r'(option|candidate|audit)_\d+|[0-9a-f]{64}', re.I)
_PANEL_REFERENCE = re.compile(
    r'第\s*\d+(?:[\s、，,;；至到~～—–-]*\d+)*\s*(?:帧|画面|张)|\bPTS\b|#\d+', re.I)
_PURE_PROMPT_VALIDATION = object()
_FROZEN_PLAN_TOKEN = object()


def _environment_secrets() -> tuple[str, ...]:
    # Per traversal: callers can add, replace or remove credentials between calls.
    # Keep environment order because overlapping values affect redaction.
    return tuple(secret for key, secret in os.environ.items() if len(secret) >= 8
                 and (_SECRET_KEY.search(key) or key.upper().endswith(('_KEY', '_TOKEN', '_SECRET'))))


def redact(value: Any) -> Any:
    """Redact known credential environment values and credential-like text."""
    return _redact(value, _environment_secrets())


def _redact(value: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(value, dict):
        return {str(k): '[REDACTED]' if _SECRET_KEY.search(str(k)) else _redact(v, secrets)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(v, secrets) for v in value]
    if not isinstance(value, str):
        return value
    text = value
    for secret in secrets:
        text = text.replace(secret, '[REDACTED]')
    text = re.sub(r'(?i)\bBearer\s+[^\s,;\"\']+', 'Bearer [REDACTED]', text)
    text = re.sub(r'(?i)((?:api[_-]?key|token|secret|password|authorization|signature)\s*[=:]\s*)[^\s,;\"\']+',
                  r'\1[REDACTED]', text)
    text = re.sub(r'https?://[^\s\"\']+\?[^\s\"\']+', '[REDACTED_URL]', text)
    return text


class VideoEditError(Exception):
    def __init__(self, code: str, message: str, *, exit_code: int = 2, details: Any = None,
                 _environment_redaction: bool = True):
        self.code = code
        self.error_code = code
        self.message = redact(str(message)) if _environment_redaction else _redact(str(message), ())
        self.exit_code = exit_code
        self.details = redact(details) if _environment_redaction else _redact(details, ())
        super().__init__(self.message)


_BEARER = re.compile(r'(?i)\bBearer\s+\S+')
_URL_START = re.compile(r'https?://')
_URL = re.compile(r'https?://[^\s\"<>]+')


def non_secret(value: Any, *, _environment: bool = True) -> None:
    """Reject secrets before validation/serialization, without echoing input."""
    _non_secret(value, _environment_secrets() if _environment else (), _environment=_environment)


def _non_secret(value: Any, secrets: tuple[str, ...], *, _environment: bool = True) -> None:
    def reject(code, message):
        raise VideoEditError(code, message, _environment_redaction=_environment)

    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                reject('INVALID_DATA', 'JSON keys must be strings')
            if _SECRET_KEY.search(key) and key != 'api_key_env':
                reject('SECRET_FIELD', 'Secret-bearing fields are forbidden')
            _non_secret(child, secrets, _environment=_environment)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _non_secret(child, secrets, _environment=_environment)
    elif isinstance(value, float) and not math.isfinite(value):
        reject('INVALID_DATA', 'Non-finite values are forbidden')
    elif isinstance(value, str):
        if _BEARER.search(value):
            reject('SECRET_FIELD', 'Credential-bearing text is forbidden')
        if _URL_START.search(value):
            for candidate in _URL.findall(value):
                parts = urlsplit(candidate)
                if parts.username or parts.password or any(_SIGNED_KEY.search(k) for k, _ in parse_qsl(parts.query)):
                    reject('SECRET_FIELD', 'Signed or credential-bearing URLs are forbidden')
        for secret in secrets:
            if secret in value:
                reject('SECRET_FIELD', 'Credential values must not enter persistent data')


def relative_path(value: str) -> str:
    if (not isinstance(value, str) or not value or value.startswith('/') or '\\' in value or '\x00' in value or ':' in value
            or any(p in ('', '.', '..') for p in value.split('/'))):
        raise ValueError('expected safe relative task path or internal asset ID')
    return value


Hash = Annotated[str, StringConstraints(pattern=r'^[0-9a-f]{64}$')]
FrameID = Annotated[str, StringConstraints(pattern=r'^[0-9a-f]{64}:-?\d+$')]
Identifier = Annotated[str, StringConstraints(min_length=1, max_length=160, pattern=r'^[A-Za-z0-9_.:-]+$')]
PositiveInt = Annotated[int, Field(gt=0)]
Unit = Annotated[float, Field(ge=0, le=1)]
TimeBase = Annotated[list[PositiveInt], Field(min_length=2, max_length=2)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False, validate_default=True)

    @model_validator(mode='before')
    @classmethod
    def reject_secrets(cls, value, info: ValidationInfo):
        pure_prompt = (info.context or {}).get('_generation_prompt_validation') is _PURE_PROMPT_VALIDATION
        non_secret(value, _environment=not pure_prompt)
        return value


class WanConfig(StrictModel):
    region: str = 'cn-beijing'
    workspace_id: str = ''
    account_id: str = Field(default='', description='Public user-declared account ID; empty means undeclared, not verified identity.')
    api_key_env: str = 'DASHSCOPE_API_KEY'
    inference_base_url: str = ''
    upload_base_url: str = ''
    endpoint_profile: Literal['workspace', 'legacy'] = 'workspace'
    model: Literal['wan3.0-video', 'wan3.0-video-prime', 'happywan', 'happywan-prime'] = 'happywan-prime'
    resolution: Literal['480P', '720P', '1080P'] = '720P'
    ratio: Literal['adaptive', '16:9', '9:16', '1:1', '4:3', '3:4'] = 'adaptive'
    duration: int = -1
    audio: bool = True
    prompt_extend: bool = False
    watermark: bool = False
    seed: Annotated[int, Field(ge=0, le=2147483647)] = 20261124

    @field_validator('api_key_env')
    @classmethod
    def env_name(cls, value):
        if not _ENV_NAME.fullmatch(value):
            raise ValueError('api_key_env must be an environment variable name')
        return value

    @model_validator(mode='after')
    def duration_range(self):
        minimum, maximum = (2, 45) if self.model in {'happywan', 'happywan-prime'} else (1, 15)
        if self.duration != -1 and not minimum <= self.duration <= maximum:
            raise ValueError(f'duration must be -1 or {minimum}..{maximum} seconds for {self.model}')
        return self

    @field_validator('inference_base_url', 'upload_base_url')
    @classmethod
    def explicit_https(cls, value):
        if value:
            parts = urlsplit(value)
            if parts.scheme != 'https' or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
                raise ValueError('entrypoint must be explicit HTTPS without credentials/query/fragment')
        return value


class AudioConfig(StrictModel):
    use_wan_audio: bool = True


class Config(StrictModel):
    schema_version: Literal['video-edit-config/1.0'] = 'video-edit-config/1.0'
    wan: WanConfig = Field(default_factory=WanConfig)
    audio: AudioConfig = Field(default_factory=AudioConfig)
    capability_version: str | None = None
    credential_ref: str | None = None

    @field_validator('credential_ref')
    @classmethod
    def credential_name(cls, value):
        if value is not None and (not _ENV_NAME.fullmatch(value) or re.fullmatch(r'[0-9a-fA-F]{64}', value)):
            raise ValueError('credential_ref is an environment name, never a value or hash')
        return value


class AssetReference(StrictModel):
    asset_id: Identifier
    sha256: Hash | None = None


def _contract_text(value: str) -> str:
    if not value.strip():
        raise ValueError('text must not be blank')
    if _INTERNAL_ID.search(value):
        raise ValueError('text must not contain internal identifiers or hashes')
    if _PANEL_REFERENCE.search(value):
        raise ValueError('text must not contain frame, panel, PTS, or timestamp references')
    return value


def _text(limit: int):
    return Annotated[str, StringConstraints(min_length=1, max_length=limit), AfterValidator(_contract_text)]


ContractText = _text(1000)
OptionLabel = _text(80)
OptionDescription = _text(300)
QuestionText = _text(300)
MissingEvidenceText = _text(500)
ContractFrames = Annotated[list[FrameID], Field(min_length=1, max_length=17)]
ContractTexts = Annotated[list[ContractText], Field(max_length=12)]


class SourceEffect(StrictModel):
    description: ContractText
    evidence_frame_ids: ContractFrames


class EditContract(StrictModel):
    target_scope: Literal['object', 'component', 'group']
    target_description: ContractText
    identity_basis: ContractText
    reference_usage: ContractText
    replacement_description: ContractText
    unchanged_objects: ContractTexts
    preserve_requirements: Annotated[list[ContractText], Field(min_length=1, max_length=12)]
    source_state: ContractText
    target_state: ContractText
    allowed_changes: Annotated[list[ContractText], Field(min_length=1, max_length=6)]
    occlusion_behavior: ContractText
    source_effects: Annotated[list[SourceEffect], Field(max_length=12)]
    avoid: ContractTexts
    evidence_frame_ids: ContractFrames

    @field_validator('unchanged_objects', 'source_effects', 'avoid', mode='before')
    @classmethod
    def normalize_empty_lists(cls, value):
        return [] if value is None else value


class EditOption(StrictModel):
    label: OptionLabel
    description: OptionDescription


class EvidenceRequest(StrictModel):
    time_seconds: Annotated[float, Field(ge=0)]
    region: Annotated[list[Unit], Field(min_length=4, max_length=4)] | None = None

    @model_validator(mode='after')
    def bounds(self):
        if self.region is not None:
            x0, y0, x1, y1 = self.region
            if not x0 < x1 or not y0 < y1:
                raise ValueError('region must have positive width and height')
        return self


class MatchingItem(StrictModel):
    description: OptionLabel


class EditUnderstandingOutput(StrictModel):
    status: Literal['READY', 'NEEDS_EVIDENCE', 'NEEDS_USER_CHOICE']
    reason: ContractText
    matching_items: Annotated[list[MatchingItem], Field(max_length=4)] = Field(default_factory=list)
    target_specified_by_request: bool = False
    specification_basis: OptionDescription | None = None
    contract: EditContract | None = None
    question: QuestionText | None = None
    options: Annotated[list[EditOption], Field(max_length=4)] = Field(default_factory=list)
    frame_requests: Annotated[list[EvidenceRequest], Field(max_length=1)] = Field(default_factory=list)
    missing_evidence: MissingEvidenceText | None = None
    applied_option_id: Annotated[str, StringConstraints(pattern=r'^option_[1-4]$')] | None = None

    @field_validator('options', 'frame_requests', 'matching_items', mode='before')
    @classmethod
    def normalize_empty_lists(cls, value):
        return [] if value is None else value

    @model_validator(mode='after')
    def status_requirements(self):
        if self.target_specified_by_request and self.specification_basis is None:
            raise ValueError('A request-specified target requires a specification basis')
        if self.status == 'READY':
            if (self.contract is None or not self.matching_items or self.question is not None
                    or self.missing_evidence is not None or self.options or self.frame_requests):
                raise ValueError('READY requires a contract, at least one matching item, and no question or evidence request')
        elif self.status == 'NEEDS_USER_CHOICE':
            labels = [option.label for option in self.options]
            if (self.question is None or not 2 <= len(self.options) <= 4 or len(labels) != len(set(labels))
                    or self.contract is not None or self.frame_requests
                    or self.missing_evidence is not None or self.applied_option_id is not None):
                raise ValueError('NEEDS_USER_CHOICE requires a question and two to four distinct options only')
        else:
            if (len(self.frame_requests) != 1 or self.missing_evidence is None
                    or self.contract is not None or self.question is not None
                    or self.applied_option_id is not None or self.options):
                raise ValueError('NEEDS_EVIDENCE requires exactly one request and missing evidence only')
        return self


class Timeline(StrictModel):
    source_asset_id: Identifier = 'source'
    time_base: TimeBase | None = None
    origin_pts: int | None = None


def _phrase(value: str) -> str:
    return value.strip().rstrip('。.；;，,')


def _sentence(value: str) -> str:
    return _phrase(value) + '。'


def _validated_contract(contract: dict) -> EditContract:
    context = {'_generation_prompt_validation': _PURE_PROMPT_VALIDATION}
    try:
        if not isinstance(contract, dict):
            raise ValueError('expected an edit contract object')
        return EditContract.model_validate(contract, context=context)
    except VideoEditError:
        raise
    except (ValidationError, ValueError, TypeError):
        raise VideoEditError('SCHEMA_INVALID', 'Rendering requires a valid edit contract',
                             _environment_redaction=False) from None


def compile_generation_prompt(contract: dict) -> str:
    """Render a validated edit contract as one deterministic Chinese paragraph."""
    value = _validated_contract(contract)
    if value.target_scope == 'group':
        parts = [
            _sentence(f'编辑视频1，仅按下述方案编辑{_phrase(value.target_description)}，各对象的具体操作以下述允许改动与目标状态为准'),
            _sentence(f'参考替换对象为图1中的{_phrase(value.replacement_description)}'),
        ]
    else:
        parts = [
            _sentence(f'编辑视频1，仅将{_phrase(value.target_description)}替换为图1中的{_phrase(value.replacement_description)}'),
        ]
    parts.append(_sentence(value.reference_usage))
    parts.append(_sentence('允许的改动仅限于：' + '；'.join(_phrase(change) for change in value.allowed_changes)))
    parts.append(_sentence('替换后的状态与动作：' + _phrase(value.target_state)))
    parts.extend(_sentence(requirement) for requirement in value.preserve_requirements)
    parts.append(_sentence(value.occlusion_behavior))
    if value.unchanged_objects:
        parts.append(_sentence('、'.join(_phrase(item) for item in value.unchanged_objects) + '均保持视频1原样；如涉及这些对象的变化，也只限于上述明确允许的范围'))
    if value.source_effects:
        parts.append(_sentence('仅在视频1原有的出现阶段、位置和样式保留' + '、'.join(_phrase(effect.description) for effect in value.source_effects) + '，不在其他阶段新增'))
    parts.append(_sentence('上述明确允许的改动以外，画面中的人物、动作、其他物体、背景、光线、镜头运动、切镜位置和视频时长都与视频1保持一致'))
    if value.avoid:
        parts.append(_sentence('不出现' + '、'.join(_phrase(item) for item in value.avoid)))
    prompt = ''.join(parts)
    if len(prompt) > 20000:
        raise VideoEditError('PROMPT_TOO_LONG', 'Compiled generation prompt exceeds 20000 characters',
                             _environment_redaction=False)
    return prompt


def render_edit_brief(contract: dict) -> str:
    value = _validated_contract(contract)
    scope = {'object': '单个对象', 'component': '对象的一部分', 'group': '一组对象'}[value.target_scope]
    appearance_label = '参考替换外观' if value.target_scope == 'group' else '替换后外观'
    return '\n'.join([
        f'修改对象（{scope}）：{value.target_description}',
        f'判断依据：{value.identity_basis}',
        f'参考图用法：{value.reference_usage}',
        f'{appearance_label}：{value.replacement_description}',
        f'源状态（仅供核对）：{value.source_state}',
        f'目标状态：{value.target_state}',
        f'允许改动：{"；".join(value.allowed_changes)}',
        f'需要保持：{"；".join(value.preserve_requirements)}',
        f'遮挡关系：{value.occlusion_behavior}',
        f'不改动的对象：{"、".join(_phrase(item) for item in value.unchanged_objects) or "无"}',
        f'原有特效：{"、".join(_phrase(effect.description) for effect in value.source_effects) or "未发现"}',
        f'避免出现：{"、".join(_phrase(item) for item in value.avoid) or "无"}',
    ])


class Plan(StrictModel):
    schema_version: Literal['video-edit/2.2'] = 'video-edit/2.2'
    revision: PositiveInt
    source_hash: Hash
    generation_origin: Literal['generated'] = 'generated'
    timeline: Timeline
    reference: AssetReference
    planning_mode: Literal['GROUNDED'] = 'GROUNDED'
    grounding: Literal['SEMANTIC'] = 'SEMANTIC'
    edit_contract: EditContract
    evidence_frame_ids: list[FrameID]
    edit_brief: str
    prompt: Annotated[str, StringConstraints(max_length=20000)]

    @model_validator(mode='after')
    def business(self, info: ValidationInfo):
        context = info.context or {}
        origin = context.get('generation_origin', context.get('manifest', {}).get('generation_origin', self.generation_origin))
        if origin != 'generated':
            raise ValueError('runtime generation origin is invalid')
        contract = self.edit_contract.model_dump(mode='json')
        frames = set(contract['evidence_frame_ids'])
        for effect in contract['source_effects']:
            frames.update(effect['evidence_frame_ids'])
        if self.evidence_frame_ids != sorted(frames):
            raise ValueError('Plan evidence frames must be the sorted unique contract and effect union')
        frozen = context.get('_frozen_plan_token') is _FROZEN_PLAN_TOKEN
        if not frozen:
            if self.edit_brief != render_edit_brief(contract):
                raise ValueError('Plan edit brief differs from the rendered edit contract')
            if self.prompt != compile_generation_prompt(contract):
                raise ValueError('Plan prompt differs from the compiled edit contract')
        return self


class _FrozenEditContract21(StrictModel):
    target_scope: Literal['object', 'component', 'group']
    target_description: ContractText
    identity_basis: ContractText
    reference_usage: ContractText
    replacement_description: ContractText
    unchanged_objects: ContractTexts
    preserve_requirements: Annotated[list[ContractText], Field(min_length=1, max_length=12)]
    temporal_behavior: ContractText
    occlusion_behavior: ContractText
    source_effects: Annotated[list[SourceEffect], Field(max_length=12)]
    avoid: ContractTexts
    evidence_frame_ids: ContractFrames

    @field_validator('unchanged_objects', 'source_effects', 'avoid', mode='before')
    @classmethod
    def normalize_empty_lists(cls, value):
        return [] if value is None else value


class _FrozenPlan21(Plan):
    schema_version: Literal['video-edit/2.1'] = 'video-edit/2.1'
    edit_contract: _FrozenEditContract21


_MODELS = {'Config': Config, 'Plan': Plan, 'EditContract': EditContract,
           'EditUnderstandingOutput': EditUnderstandingOutput}


def schema(name: str) -> dict:
    model = _MODELS.get(name) if isinstance(name, str) else None
    if model is None:
        raise VideoEditError('UNKNOWN_SCHEMA', 'Unknown schema name')
    return model.model_json_schema()


def _context_frames(data: Any, manifest: dict):
    assets = manifest.get('assets', {})
    frames = manifest.get('frames', {})
    if isinstance(data, dict):
        for key, value in data.items():
            if key == 'frame_id' or key.endswith('_frame_id'):
                _check_frame(value, frames, assets)
            elif key.endswith('frame_ids') and isinstance(value, list):
                for frame in value:
                    _check_frame(frame, frames, assets)
            else:
                _context_frames(value, manifest)
    elif isinstance(data, list):
        for child in data:
            _context_frames(child, manifest)


def _check_frame(frame_id, frames, assets):
    if frame_id is None:
        return
    frame = frames.get(frame_id)
    if not frame:
        raise VideoEditError('FRAME_NOT_REGISTERED', 'Evidence frame is not registered')
    match = _FRAME.fullmatch(frame_id)
    asset = assets.get(frame.get('asset_id'))
    if not match or not asset or frame.get('id', frame_id) != frame_id or asset.get('sha256') != match[1] or frame.get('asset_hash') != match[1] or type(frame.get('pts')) is not int or frame.get('pts') != int(match[2]):
        raise VideoEditError('FRAME_BINDING_MISMATCH', 'Frame hash, PTS, and asset ownership must agree')
    time_base = frame.get('time_base')
    if not isinstance(time_base, list) or len(time_base) != 2 or any(type(n) is not int or n <= 0 for n in time_base):
        raise VideoEditError('FRAME_BINDING_MISMATCH', 'Frame requires a positive rational time_base')
    metadata = asset.get('metadata', {})
    if metadata.get('time_base') and metadata['time_base'] != time_base:
        raise VideoEditError('FRAME_BINDING_MISMATCH', 'Frame time_base differs from registered stream')
    index = metadata.get('pts_index')
    if index and frame['pts'] not in [item.get('pts') if isinstance(item, dict) else item for item in index]:
        raise VideoEditError('FRAME_BINDING_MISMATCH', 'Frame PTS is absent from registered stream')
    if frame.get('path'):
        try:
            relative_path(frame['path'])
        except ValueError:
            raise VideoEditError('UNSAFE_PATH', 'Frame path must stay within task') from None


def _context_assets(data: dict, manifest: dict, name: str):
    assets = manifest.get('assets', {})
    if name != 'Plan':
        return
    source_hash = assets.get('source', {}).get('sha256')
    if source_hash != data['source_hash']:
        raise VideoEditError('ASSET_HASH_MISMATCH', 'Plan source hash differs from registered source')
    meta = assets.get('source', {}).get('metadata', {})
    timeline = data['timeline']
    for key in ('time_base', 'origin_pts'):
        if timeline.get(key) is not None and key in meta and timeline[key] != meta[key]:
            raise VideoEditError('ASSET_BINDING_MISMATCH', 'Plan timeline differs from source stream presentation clock')
    reference = data['reference']
    asset = assets.get(reference['asset_id'])
    if (not asset or asset.get('kind') != 'image'
            or (reference.get('sha256') and asset['sha256'] != reference['sha256'])):
        raise VideoEditError('ASSET_BINDING_MISMATCH', 'Reference must be a registered image asset')


def validate(name: str, data: Any, *, context: dict | None = None) -> dict:
    if context is not None and not isinstance(context, dict):
        raise VideoEditError('INVALID_CONTEXT', 'Runtime context must be an object')
    model = _MODELS.get(name) if isinstance(name, str) else None
    if model is None:
        raise VideoEditError('UNKNOWN_SCHEMA', 'Unknown schema name')
    if (name == 'Plan' and (context or {}).get('_frozen_plan_token') is _FROZEN_PLAN_TOKEN
            and isinstance(data, dict) and data.get('schema_version') == 'video-edit/2.1'):
        model = _FrozenPlan21
    try:
        result = model.model_validate(data, context=context or {}).model_dump(mode='json')
    except VideoEditError:
        raise
    except (ValidationError, ValueError, TypeError) as error:
        # Never serialize Pydantic input/context: they may contain a credential.
        details = [{'path': list(e['loc']), 'type': e['type']} for e in error.errors(include_input=False, include_context=False)] if isinstance(error, ValidationError) else None
        raise VideoEditError('SCHEMA_INVALID', 'Data does not match ' + name, details=details) from None
    manifest = (context or {}).get('manifest')
    if manifest is not None:
        _context_frames(result, manifest)
        _context_assets(result, manifest, name)
    return result


def validate_frozen_plan(plan: Any, manifest: dict | None = None) -> dict:
    if not isinstance(plan, dict):
        raise VideoEditError('SCHEMA_INVALID', 'Frozen plan must be an object')
    context: dict[str, Any] = {'_frozen_plan_token': _FROZEN_PLAN_TOKEN}
    if manifest is not None:
        context['manifest'] = manifest
    return validate('Plan', plan, context=context)
