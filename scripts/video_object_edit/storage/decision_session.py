"""Decision session: pending questions, recorded answers, replay."""
from __future__ import annotations

import re
from pathlib import Path

from video_object_edit.contracts import VideoEditError
from video_object_edit.observability import prompt_log
from video_object_edit.storage import state

_CHOICE_VERSION = 'video-edit-user-choice/2'
_IDENTIFIER = re.compile(r'[A-Za-z0-9_-]{1,128}\Z')
_INTENT_QUESTION = '无法确定这条要求是否是要修改已有视频。请确认是否按视频编辑处理。'
_INTENT_OPTIONS = (
    {'id': 'edit', 'label': '是，按视频编辑继续', 'description': '继续分析画面并改写成 Wan3 提示词，再按既有保护提交生成'},
    {'id': 'cancel', 'label': '否，取消', 'description': '不处理，结束本任务；不上传、不提交、不扣费'})


def _fail(code):
    raise VideoEditError(code, 'Pipeline guard stopped; retain checkpoint and core facts')


def _read(path, default=None):
    try:
        return state._read_json(str(Path(path).parent), Path(path).name)
    except VideoEditError as error:
        if error.code == 'NOT_FOUND':
            return default
        raise


class _StopForUser(Exception):
    """Stopped before any upload or charge: a user decision is pending or was a cancel."""

    def __init__(self, result):
        super().__init__(result['phase'])
        self.result = result


class _FrozenPlanningError(VideoEditError):
    pass


class DecisionSession:
    """Concrete decision/answer store bound to a JobStore and PromptJournal."""

    def __init__(self, store, journal, choice=None):
        self.store = store
        self.journal = journal
        self.decisions = ()
        self._choice = list(choice) if choice is not None else None

    @property
    def pending_choice(self):
        """Read-only view of the not-yet-consumed user choice for this invocation."""
        return self._choice

    @staticmethod
    def _resolve_choice(pending, tokens):
        ids = [option['id'] for option in pending['options']]
        if (not isinstance(tokens, (list, tuple)) or len(tokens) != 1
                or not isinstance(tokens[0], str) or tokens[0] not in ids):
            _fail('CHOICE_INVALID')
        return [tokens[0]]

    def _checked_answer(self, pending, pending_path, answer_path):
        answer = _read(answer_path)
        if answer is None:
            return None
        self.store.require_bound(answer_path)
        expected = {'schema_version': _CHOICE_VERSION, 'sequence': pending['sequence'],
                    'pending_sha256': state.hash_file(str(pending_path))}
        try:
            valid = (set(answer) == {*expected, 'choice'} and {k: answer[k] for k in expected} == expected
                     and self._resolve_choice(pending, answer['choice']) == answer['choice'])
        except Exception:
            valid = False
        if not valid:
            _fail('ARTIFACT_MISMATCH')
        return answer

    def load(self):
        """Read and bind-verify the full decision sequence; return [(pending, answer), ...]."""
        store = self.store
        decisions = []
        while True:
            sequence = len(decisions) + 1
            pending_path = store.task / 'v2' / f'pending-choice-{sequence}.json'
            answer_path = store.task / 'v2' / f'user-choice-{sequence}.json'
            pending = _read(pending_path)
            if pending is None:
                if _read(answer_path) is not None:
                    _fail('ARTIFACT_MISMATCH')
                self.decisions = tuple(decisions)
                return self.decisions
            if (str(pending_path.relative_to(store.spec.project)) not in store.state['artifacts']
                    and _read(answer_path) is None
                    and _read(store.task / 'v2' / f'pending-choice-{sequence + 1}.json') is None):
                self.decisions = tuple(decisions)
                return self.decisions
            store.require_bound(pending_path)
            if ((decisions and decisions[-1][1] is None) or not isinstance(pending, dict)
                    or pending.get('schema_version') != _CHOICE_VERSION or pending.get('sequence') != sequence
                    or pending.get('request_ref') != store.spec.request_ref
                    or pending.get('task_id') != store.state.get('task_id')):
                _fail('ARTIFACT_MISMATCH')
            decisions.append((pending, self._checked_answer(pending, pending_path, answer_path)))

    def consume(self):
        """Record the invocation's supplied answer for the question last shown; never pre-answers a future one."""
        self.load()
        choice, self._choice = self._choice, None
        if choice is None:
            return
        if not self.decisions:
            _fail('CHOICE_NOT_PENDING')
        pending, answer = self.decisions[-1]
        resolved = self._resolve_choice(pending, choice)
        if answer is not None:
            if answer['choice'] != resolved:
                _fail('CHOICE_CONFLICT')
            return
        sequence = pending['sequence']
        answer = {'schema_version': _CHOICE_VERSION, 'sequence': sequence, 'choice': resolved,
                  'pending_sha256': state.hash_file(str(self.store.task / 'v2' / f'pending-choice-{sequence}.json'))}
        self.store.write(f'user-choice-{sequence}.json', answer)
        self.decisions = [*self.decisions[:-1], (pending, answer)]
        self.store.logger.emit('user_choice', sequence=sequence, kind=pending['kind'], choice=resolved)

    def answers(self, *, through_sequence=None):
        result = []
        for pending, answer in self.decisions:
            if through_sequence is not None and pending['sequence'] > through_sequence:
                break
            if pending['kind'] != 'EDIT_CHOICE' or answer is None:
                continue
            option = next(item for item in pending['options'] if item['id'] == answer['choice'][0])
            result.append({'question': pending['question'], 'option_id': option['id'],
                           'label': option['label'], 'description': option['description']})
        return result

    def pending_result(self, pending, planning_calls=None):
        store = self.store
        intent = 'UNCLEAR' if pending['kind'] == 'INTENT_UNCLEAR' else None
        self.journal.emit('NEEDS_USER_CHOICE', 'PENDING', key=pending['sequence'], choice_kind=pending['kind'],
                          intent=intent, reason=pending['reason_code'], question=pending['question'],
                          options=[option['id'] for option in pending['options']])
        return {'completed': False, 'phase': 'NEEDS_USER_CHOICE', 'choice_kind': pending['kind'],
                'reason_code': pending['reason_code'], 'question': pending['question'],
                'options': [dict(option) for option in pending['options']], 'image_path': pending['image_path'],
                'choice_sequence': pending['sequence'], 'original_prompt': store.spec.target,
                'prompt_log': str(prompt_log.project_log_path(store.spec.project)),
                'message': '需要用户选择后才能继续；未上传、未提交、未扣费。',
                'planning_calls': planning_calls if planning_calls is not None else [],
                'video': None, 'acceptance': 'PENDING', **({'intent': intent} if intent else {})}

    def cancelled(self, pending):
        store = self.store
        store.set_phase('CANCELLED')
        self.journal.emit('CANCELLED', 'CANCELLED', key=pending['sequence'], choice_kind=pending['kind'],
                          user_choice=['cancel'])
        return {'completed': False, 'phase': 'CANCELLED', 'choice_kind': pending['kind'],
                'message': '已按用户选择取消；未上传、未提交、未扣费。', 'original_prompt': store.spec.target,
                'prompt_log': str(prompt_log.project_log_path(store.spec.project)),
                'video': None, 'acceptance': 'PENDING'}

    def decision_stop(self, planning_calls=None):
        """Re-display a pending question or stay cancelled; neither spends, so consent is not required."""
        if not self.decisions:
            return None
        pending, answer = self.decisions[-1]
        if answer is None:
            return self.pending_result(pending, planning_calls=planning_calls)
        if answer['choice'] == ['cancel']:
            return self.cancelled(pending)
        return None

    def ask(self, kind, reason, question, options, evidence, *, planning_attempt, sequence, planning_calls=None):
        """Return the recorded answer at this decision point, or persist the question and stop.

        The caller supplies the absolute sequence number (round_base + round_questions + 1)
        and the current planning_attempt; the session never owns those counters.
        """
        store = self.store
        pending = {'schema_version': _CHOICE_VERSION, 'sequence': sequence, 'kind': kind,
                   'reason_code': reason, 'question': question, 'options': options,
                   'image_path': str(evidence['image_path']) if evidence else None,
                   'image_sha256': evidence['image_sha256'] if evidence else None,
                   'planning_attempt': planning_attempt, 'request_ref': store.spec.request_ref,
                   'task_id': store.state.get('task_id')}
        if sequence <= len(self.decisions):
            existing, answer = self.decisions[sequence - 1]
            if answer is None or existing != pending:
                _fail('CHECKPOINT_MISMATCH')
            return answer['choice']
        try:
            store.write(f'pending-choice-{sequence}.json', pending)
            self.decisions = [*self.decisions, (pending, None)]
            store.set_phase('NEEDS_USER_CHOICE')
            result = self.pending_result(pending, planning_calls=planning_calls)
        except Exception as error:
            code = (error.code if isinstance(error, VideoEditError)
                    else 'LOG_IO_ERROR' if isinstance(error, OSError) else 'PIPELINE_ERROR')
            raise _FrozenPlanningError(code, 'The user question was not persisted; never replace it with another question') from None
        raise _StopForUser(result)

    def intent_question(self, response):
        """UNCLEAR intent: return a pending or cancelled result, or None once the user chose to edit."""
        store = self.store
        question = {'schema_version': _CHOICE_VERSION, 'sequence': 0, 'kind': 'INTENT_UNCLEAR',
                    'reason_code': 'INTENT_UNCLEAR', 'question': _INTENT_QUESTION,
                    'options': [dict(option) for option in _INTENT_OPTIONS], 'image_path': None,
                    'image_sha256': None, 'planning_attempt': 0, 'request_ref': store.spec.request_ref,
                    'task_id': None, 'intent_sha256': state.fingerprint(response)}
        question_path = store.job.root / 'intent-question.json'
        if (self._choice is not None
                and str(question_path.relative_to(store.spec.project)) not in store.state['artifacts']):
            _fail('CHOICE_NOT_PENDING')
        path = store.write_job('intent-question.json', question)
        answer_path = store.job.root / 'intent-answer.json'
        answer = self._checked_answer(question, path, answer_path)
        if answer is None and self._choice is not None:
            answer = {'schema_version': _CHOICE_VERSION, 'sequence': 0,
                      'pending_sha256': state.hash_file(str(path)),
                      'choice': self._resolve_choice(question, self._choice)}
            store.write_job('intent-answer.json', answer)
            self._choice = None
        elif answer is not None and self._choice is not None:
            if list(self._choice) == answer['choice']:
                self._choice = None
            elif answer['choice'] == ['cancel']:
                _fail('CHOICE_CONFLICT')
        if answer is None:
            store.set_phase('NEEDS_USER_CHOICE')
            return {**self.pending_result(question), 'reason': response['value']['reason'], 'resumable': True}
        if answer['choice'] == ['cancel']:
            return self.cancelled(question)
        if store.task is None and store.state['phase'] == 'NEEDS_USER_CHOICE':
            store.set_phase('CREATED')
        return None
