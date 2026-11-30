"""Prompt journaling for the video-edit pipeline."""
from __future__ import annotations

import re

from video_object_edit.contracts import VideoEditError
from video_object_edit.observability import prompt_log
from video_object_edit.storage import state

_CHOICE_TOKEN = re.compile(r'[A-Za-z0-9_-]{1,64}\Z')


def log_prompt(project, event, status, original, *, job_root=None, key=None, strict=False, **fields):
    entry = {name: value for name, value in fields.items() if value is not None}
    entry.update(event=event, status=status, original_prompt=original, event_id=state.fingerprint({
        'event': event, 'status': status, 'request_ref': fields.get('request_ref'),
        'task_id': fields.get('task_id'), 'key': key, 'original_prompt': original})[:32])
    try:
        prompt_log.append_entry(project, entry, job_root=job_root)
    except Exception as error:
        if strict:
            raise
        return error.code if isinstance(error, VideoEditError) else 'LOG_IO_ERROR'
    return None


def _read(path, default=None):
    try:
        return state._read_json(str(path.parent), path.name)
    except VideoEditError as error:
        if error.code == 'NOT_FOUND':
            return default
        raise


class PromptJournal:
    """Concrete prompt-log object bound to a single job store."""

    def __init__(self, store):
        self.store = store
        self.prompt_log_error = None

    def emit(self, event, status, key=None, strict=False, **fields):
        store = self.store
        error = log_prompt(store.spec.project, event, status, store.spec.target,
                           job_root=store.job.root, key=key, strict=strict,
                           request_ref=store.spec.request_ref,
                           task_id=store.state.get('task_id'), **fields)
        if error:
            self.prompt_log_error = error
            store.logger.emit('prompt_log_error', event=event, error_code=error)

    def _frozen_request(self):
        task = self.store.task
        if task is None:
            return None
        request = _read(task / 'request.json')
        binding = _read(task / 'request-binding.json')
        if request is None and binding is None:
            return None
        if (not isinstance(request, dict) or not isinstance(binding, dict)
                or binding.get('request_hash') != state.fingerprint(request)
                or not isinstance(request.get('input'), dict)
                or not isinstance(request['input'].get('prompt'), str)):
            raise VideoEditError('REQUEST_CHANGED', 'Pipeline guard stopped; retain checkpoint and core facts')
        return request, binding['request_hash']

    def request_fields(self, frozen):
        request, request_hash = frozen
        plan = _read(self.store.task / 'plan.json', {})
        parameters = request.get('parameters') if isinstance(request.get('parameters'), dict) else {}
        text = lambda value: value if isinstance(value, str) else None
        return {'wan_prompt': request['input']['prompt'], 'request_sha256': request_hash,
                'wan_model': text(request.get('model')), 'wan_resolution': text(parameters.get('resolution')),
                'planning_mode': plan.get('planning_mode') or 'GROUNDED',
                'grounding': plan.get('grounding') or 'SEMANTIC',
                'user_choice': [answer['label'] for answer in self._user_answers()] or None}

    def _user_answers(self):
        if self.store.task is None or _read(self.store.task / 'plan.json') is None:
            return []
        binding = _read(self.store.task / 'v2/edit-plan-binding-r1.json', {})
        return binding.get('user_answers') or []

    def _job_logged(self, event):
        path = self.store.job.root / prompt_log.LOG_NAME
        try:
            return path.exists() and any(
                entry.get('event') == event and entry.get('task_id') == self.store.state.get('task_id')
                for entry in prompt_log.read_entries(path, skip_invalid=True))
        except VideoEditError:
            return False

    def after_submit(self, event, status, **fields):
        try:
            frozen = self._frozen_request()
            if frozen is None or not self._job_logged('SUBMITTING'):
                return
            self.emit(event, status, key=frozen[1], **fields, **self.request_fields(frozen))
        except VideoEditError as error:
            self.prompt_log_error = error.code

    def final(self, status):
        task = self.store.task
        submission = _read(task / 'submission.json') if task else None
        if (isinstance(submission, dict) and submission.get('provider_task_id')
                and isinstance(status, str) and _CHOICE_TOKEN.fullmatch(status)):
            self.after_submit('FINAL', status, provider_task_id=submission['provider_task_id'])

    def fields(self):
        store = self.store
        fields = {'original_prompt': store.spec.target, 'wan_prompt': None,
                  'prompt_log': str(prompt_log.project_log_path(store.spec.project))}
        if store.task is not None:
            try:
                frozen = self._frozen_request()
            except VideoEditError:
                frozen = None
            if frozen is not None:
                fields['wan_prompt'] = frozen[0]['input']['prompt']
        if self.prompt_log_error:
            fields['prompt_log_error'] = self.prompt_log_error
        return fields
