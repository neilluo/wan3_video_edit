"""Pure validation of historical and Bailian identity evidence; no online imports."""
from __future__ import annotations

import re

from video_object_edit.contracts import VideoEditError
from video_object_edit.storage import state

LEGACY_VERSION = 'assistant-model-exact/2'
MODEL_VERIFICATION_VERSION = 'bailian-response-exact/1'


def _fail():
    raise VideoEditError('VISION_MODEL_MISMATCH', '冻结模型身份或调用绑定不一致；保留记录，不得重算覆盖。')


def verify_model_identity(identity, configured_model, *, binding=None, config_fingerprint=None):
    if not isinstance(identity, dict) or not isinstance(configured_model, str) or not configured_model.strip():
        _fail()
    if identity.get('verification') == LEGACY_VERSION:
        if (configured_model.casefold() == 'auto'
                or identity.get('configured_model') != configured_model
                or identity.get('declared_model') != configured_model
                or identity.get('assistant_models_complete') is not True
                or not isinstance(identity.get('actual_models'), list) or not identity['actual_models']
                or any(not isinstance(model, str) or model != configured_model for model in identity['actual_models'])):
            _fail()
        return
    required = {'verification', 'config_fingerprint', 'requested_model', 'declared_model',
                'response_id', 'request_binding', 'request_fingerprint'}
    if (set(identity) != required or identity['verification'] != MODEL_VERIFICATION_VERSION
            or identity['requested_model'] != configured_model or identity['declared_model'] != configured_model
            or not isinstance(identity['response_id'], str)
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', identity['response_id'])
            or not isinstance(identity['config_fingerprint'], str)
            or not re.fullmatch(r'[0-9a-f]{64}', identity['config_fingerprint'])):
        _fail()
    request = identity['request_binding']
    fields = {'role', 'payload_sha256', 'instruction_sha256', 'schema_sha256',
              'parameters_sha256', 'evidence_sha256'}
    if (not isinstance(request, dict) or set(request) != fields
            or not isinstance(request['role'], str)
            or request['role'] not in {'edit_intent', 'edit_understanding', 'TEST_RESPONDER'}
            or any(not isinstance(request[k], str) or not re.fullmatch(r'[0-9a-f]{64}', request[k])
                   for k in fields - {'role', 'evidence_sha256'})
            or request['evidence_sha256'] is not None and
               (not isinstance(request['evidence_sha256'], str) or
                not re.fullmatch(r'[0-9a-f]{64}', request['evidence_sha256']))
            or identity['request_fingerprint'] != state.fingerprint(request)
            or binding is not None and request != {k: v for k, v in binding.items() if k != 'model_identity'}
            or config_fingerprint is not None and identity['config_fingerprint'] != config_fingerprint):
        _fail()


def require_bailian(identity):
    if not isinstance(identity, dict) or identity.get('verification') != MODEL_VERIFICATION_VERSION:
        raise VideoEditError('LEGACY_INFERENCE_UNSUPPORTED', '旧作业仍需 Qoder 推理；请新建百炼分析，不能修改或兜底旧冻结事实。')
