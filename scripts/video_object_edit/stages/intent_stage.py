"""Intent classification stage: original request -> verified intent response.

No materials, Wan configuration or credentials are required here.
"""
from __future__ import annotations

import threading

from video_object_edit.contracts import VideoEditError, non_secret
from video_object_edit.storage import state


class IntentClassifier:
    def __init__(self, vision_client=None, semaphore=None):
        self.vision_client = vision_client
        self.semaphore = semaphore

    def _client(self):
        if self.vision_client is None:
            from video_object_edit.adapters.pipeline_vision import QoderVisionClient
            executable = __import__('shutil').which('qodercli')
            if not executable:
                raise VideoEditError('VISION_UNAVAILABLE', 'Pipeline guard stopped; retain checkpoint and core facts')
            self.vision_client = QoderVisionClient(executable)
        return self.vision_client

    def classify(self, original_request, cached=None):
        if not isinstance(original_request, str) or not original_request.strip():
            raise VideoEditError('INVALID_DATA', '意图识别需要非空的原始请求')
        non_secret(original_request)
        client = self._client()
        from video_object_edit.adapters.pipeline_vision import verify_model_identity
        if cached is None:
            with self.semaphore or threading.BoundedSemaphore(1):
                response = client.classify_intent(original_request)
        else:
            response = cached
        non_secret(response)
        binding = response.get('input_binding', {}) if isinstance(response, dict) else {}
        if (not isinstance(binding, dict) or binding.get('role') != 'edit_intent'
                or binding.get('payload_sha256') != state.fingerprint({'original_request': original_request})
                or binding.get('instruction_sha256') != client.intent_instruction_hash()):
            raise VideoEditError('INTENT_BINDING_MISMATCH', 'Pipeline guard stopped; retain checkpoint and core facts')
        verify_model_identity(binding.get('model_identity'), client.model)
        value = response.get('value')
        if (not isinstance(value, dict) or set(value) != {'intent', 'reason'}
                or value['intent'] not in ('VIDEO_EDIT', 'NOT_VIDEO_EDIT', 'UNCLEAR')
                or not isinstance(value['reason'], str) or not value['reason'].strip()):
            raise VideoEditError('INTENT_PROTOCOL_ERROR', 'Pipeline guard stopped; retain checkpoint and core facts')
        return response