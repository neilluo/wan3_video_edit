"""Grounded edit understanding, evidence top-up and user clarification."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import threading
import time

from video_object_edit.contracts import VideoEditError, non_secret, schema, validate
from video_object_edit.storage.decision_session import _FrozenPlanningError, _StopForUser
from video_object_edit.media.pipeline_evidence import build_evidence
from video_object_edit.storage import state

_IDENTIFIER = re.compile(r'[A-Za-z0-9_-]{1,128}\Z')
_PLANNING_VERSION = 'grounded-edit-contract/37'
_MAX_PLANNING_ATTEMPTS = 3
_MAX_EDIT_CHOICES = 2
_SAMPLING = {'version': 'visual-change-mad/1', 'thumbnail_size': 64, 'threshold': 0.12,
             'merge_seconds': 0.15, 'simple_source_frames': 7, 'complex_source_frames': 16,
             'supplement_source_frames': 17, 'mosaic_long_edge': 2000,
             'allocation': 'segment_centres_then_change_peaks_then_farthest/1'}
_CANCEL_OPTION = {'id': 'cancel', 'label': '取消', 'description': '不生成，结束本任务；不上传、不提交、不扣费'}
_RETRY_OPTION = {'id': 'retry', 'label': '重新分析',
                 'description': '重新做一次画面分析（会再次调用视觉模型，不调用 Wan、不产生生成费用）'}
_PLANNING_FAILED_QUESTION = '画面分析没有得到可靠的编辑方案（原因代码：{reason}），尚未上传或提交。请选择下一步。'
_ENTITY_QUESTION = '原话可能指画面中的多个物体，系统不能替你决定。请选择要修改的对象。'
_HARD_PLANNING_ERRORS = {
    'CHOICE_INVALID', 'CHOICE_CONFLICT', 'CHOICE_NOT_PENDING', 'PROMPT_LOG_INVALID',
    'ARTIFACT_MISMATCH', 'CHECKPOINT_MISMATCH', 'CHECKPOINT_INVALID',
    'PLANNING_CACHE_MISMATCH', 'INVALID_JSON', 'UNSAFE_PATH',
    'POLICY_INVALID', 'POLICY_EXPIRED', 'POLICY_BINDING_MISMATCH',
    'POLICY_ALREADY_CLAIMED', 'VISION_APPROVAL_REQUIRED',
    'GENERATION_APPROVAL_REQUIRED', 'TASK_SCRIPT_APPROVAL_REQUIRED',
    'MISSING_API_KEY', 'SUBMISSION_UNKNOWN',
    'ALREADY_SUBMITTED', 'REQUEST_CHANGED', 'GENERATION_FROZEN',
    'PLAN_REVISION_EXISTS', 'PIPELINE_BUSY', 'TASK_BUSY',
    'LOG_IO_ERROR', 'LOG_FAILURE', 'PTS_UNSUPPORTED',
    'EVIDENCE_BINDING_MISMATCH', 'EVIDENCE_INSUFFICIENT', 'TARGET_UNRESOLVED', 'MODE_MISMATCH',
}


def _fail(code):
    raise VideoEditError(code, 'Pipeline guard stopped; retain checkpoint and core facts')


def _read(path, default=None):
    try:
        return state._read_json(str(Path(path).parent), Path(path).name)
    except VideoEditError as error:
        if error.code == 'NOT_FOUND':
            return default
        raise


def _planning_identity(vision):
    from video_object_edit.adapters.pipeline_vision import MODEL_VERIFICATION_VERSION
    return {'version': _PLANNING_VERSION, 'role': 'edit_understanding', 'model': vision.model,
            'model_verification': MODEL_VERIFICATION_VERSION,
            'max_output_tokens': vision.max_output_tokens,
            'instruction_hash': vision.instruction_hash('edit_understanding'), 'evidence_sampling': dict(_SAMPLING)}


def _has_incremental_requests(requests, evidence):
    def identity(asset_id, pts, region):
        if region is None or list(region) == [0, 0, 1, 1]:
            region = None
        if asset_id == 'reference' and pts == 0:
            pts = None
        return asset_id, pts, tuple(region) if region is not None else None
    present = {identity(f.get('asset_id'), f.get('pts'), f.get('region'))
               for f in evidence.get('frames', [])}
    return any(identity(r.get('asset_id'), r.get('pts'), r.get('region')) not in present
               for r in requests)


def _rgb_catalog(task, asset_id):
    from video_object_edit.media import media
    import numpy as np

    manifest = _read(Path(task) / 'manifest.json')
    asset = manifest['assets'][asset_id]
    digest = state.hash_file(str(Path(task) / asset['path']))
    if digest != asset['sha256']:
        _fail('ARTIFACT_MISMATCH')
    groups = {}
    conversion = set()
    changes = []
    previous = None
    cv2 = media._dependency('cv2')
    for frame in media.iter_frames(str(task), asset_id):
        image = np.ascontiguousarray(frame['image'])
        rgb_hash = hashlib.sha256(str(image.shape).encode() + image.tobytes()).hexdigest()
        groups.setdefault(rgb_hash, []).append(frame['pts'])
        conversion.add(str(frame.get('rgb_conversion', 'decoder_default')))
        size = _SAMPLING['thumbnail_size']
        thumbnail = cv2.resize(image, (size, size), interpolation=cv2.INTER_AREA).astype(np.int16)
        if previous is not None:
            score = float(np.abs(thumbnail - previous).mean()) / 255.0
            if score >= _SAMPLING['threshold']:
                changes.append({'pts': frame['pts'], 'score': round(score, 6)})
        previous = thumbnail
    if state.hash_file(str(Path(task) / asset['path'])) != digest:
        _fail('ARTIFACT_MISMATCH')
    expected = [p['pts'] if isinstance(p, dict) else p for p in asset['metadata']['pts_index']]
    actual = [pts for values in groups.values() for pts in values]
    if len(actual) != len(expected) or set(actual) != set(expected):
        _fail('FRAME_CATALOG_MISMATCH')
    return {'asset_hash': digest, 'frame_count': len(actual), 'rgb_conversion': sorted(conversion),
            'groups': [{'rgb_sha256': key, 'pts': values} for key, values in groups.items()],
            'visual_change_candidates': changes, 'sampling_parameters': dict(_SAMPLING),
            'scope': 'exact RGB equality and numerical change candidates; not semantic shots or audio equivalence'}


def _catalog_sampling(catalog, metadata):
    from bisect import bisect_left

    points = [frame['pts'] if isinstance(frame, dict) else frame for frame in metadata['pts_index']]
    tick = metadata['time_base'][0] / metadata['time_base'][1]
    candidates = []
    for change in catalog.get('visual_change_candidates', []):
        if candidates and (change['pts'] - candidates[-1]['pts']) * tick <= _SAMPLING['merge_seconds']:
            if change['score'] > candidates[-1]['score']:
                candidates[-1] = change
        else:
            candidates.append(change)
    boundaries = [0, *sorted({bisect_left(points, change['pts']) for change in candidates}), len(points)]
    boundaries = sorted(set(boundaries))
    scores = {change['pts']: change['score'] for change in candidates}
    segments = []
    for first, after in zip(boundaries, boundaries[1:]):
        if first == after:
            continue
        segments.append({'first_pts': points[first], 'last_pts': points[after - 1],
                         'representative_pts': points[(first + after - 1) // 2],
                         'change_score': scores.get(points[first], 0.0)})
    selected = {points[0], points[-1]}
    desired = selected | {segment['representative_pts'] for segment in segments}
    budget = (_SAMPLING['simple_source_frames'] if len(desired) <= _SAMPLING['simple_source_frames']
              else _SAMPLING['complex_source_frames'])
    for segment in sorted(segments, key=lambda value: (-value['change_score'],
                          -(value['last_pts'] - value['first_pts']), value['first_pts'])):
        if len(selected) == budget:
            break
        selected.add(segment['representative_pts'])
    for change in sorted(candidates, key=lambda value: (-value['score'], value['pts'])):
        if len(selected) == budget:
            break
        selected.add(change['pts'])
    while len(selected) < min(budget, len(points)):
        selected.add(max((point for point in points if point not in selected),
                         key=lambda point: (min(abs(point - existing) for existing in selected), -point)))
    sampling = {'parameters': dict(_SAMPLING), 'segments': segments,
                'scope': 'numerical visual-change segments, not confirmed shots or exhaustive action states'}
    return [{'asset_id': 'source', 'pts': point} for point in sorted(selected)], sampling


def _frame_claims(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ('frame_id', 'source_frame_id', 'raw_frame_id', 'generated_frame_id') and isinstance(item, str):
                yield item
            elif key in ('evidence_frame_ids', 'frame_ids') and isinstance(item, list):
                yield from item
            else:
                yield from _frame_claims(item)
    elif isinstance(value, list):
        for item in value:
            yield from _frame_claims(item)
    elif isinstance(value, str):
        yield from re.findall(r'[0-9a-f]{64}:-?\d+', value)


@dataclass(frozen=True)
class UnderstandingResult:
    contract: dict
    evidence: dict
    model_identity: dict | None
    user_answers: list
    used_followup: bool
    planning_identity_hash: str


class EditUnderstandingService:
    def __init__(self, store, task_engine, decisions, journal, vision=None, semaphore=None):
        self.store = store
        self.task_engine = task_engine
        self.decisions = decisions
        self.journal = journal
        self.vision = vision
        self.semaphore = semaphore if semaphore is not None else threading.BoundedSemaphore(1)
        self.evidence_lock = threading.Lock()
        self.planning_calls = []
        self.planning_attempt = 0
        self._round_base = 0
        self._round_questions = 0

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

    def _ensure_vision(self):
        if self.vision is None:
            from video_object_edit.adapters.pipeline_vision import QoderVisionClient
            executable = __import__('shutil').which('qodercli')
            if not executable:
                _fail('VISION_UNAVAILABLE')
            self.vision = QoderVisionClient(executable, logger=self.logger,
                                            model='Qwen4-Max', timeout_seconds=120)
        return self.vision

    def _record_call(self, key, metrics, *, cached):
        metrics = metrics if isinstance(metrics, dict) else {}
        self.planning_calls.append({'key': key, 'model': self.vision.model,
                                    'input_tokens': metrics.get('input_tokens'),
                                    'output_tokens': metrics.get('output_tokens'),
                                    'wall_ms': metrics.get('wall_ms'), 'cached': cached})

    def review(self, payload, *, requests=None, cache_key=None, evidence_override=None, max_frames=8,
               sampling=None):
        key = cache_key or 'edit_understanding'
        if not _IDENTIFIER.fullmatch(key):
            _fail('INVALID_ARGUMENT')
        client = self._ensure_vision()

        def bound(path):
            relative = str(Path(path).relative_to(self.spec.project))
            if self.cp['artifacts'].get(relative) != state.hash_file(str(path)):
                _fail('ARTIFACT_MISMATCH')

        def check(response, evidence):
            from video_object_edit.adapters.pipeline_vision import verify_model_identity
            binding = response.get('input_binding', {})
            if (not isinstance(binding, dict)
                    or binding.get('role') != 'edit_understanding'
                    or binding.get('payload_sha256') != state.fingerprint(payload)
                    or binding.get('evidence_sha256') != evidence['image_sha256']
                    or evidence_override is not None and evidence != evidence_override):
                _fail('EVIDENCE_BINDING_MISMATCH')
            verify_model_identity(binding.get('model_identity'), client.model)
            bound(evidence['image_path'])
            if state.hash_file(evidence['image_path']) != evidence['image_sha256']:
                _fail('EVIDENCE_BINDING_MISMATCH')
            if evidence.get('metadata_path'):
                bound(evidence['metadata_path'])

        cached_path = self.task / 'v2' / (key + '.json')
        cached = _read(cached_path)
        if cached is not None:
            try:
                bound(cached_path)
                check(cached, cached['evidence'])
            except Exception as error:
                code = error.code if isinstance(error, VideoEditError) else 'PLANNING_CACHE_INVALID'
                raise _FrozenPlanningError(code, 'Frozen planning response is invalid; do not replace it') from None
            self._record_call(key, cached.get('metrics'), cached=True)
            return cached['value'], cached['evidence']
        if requests is not None:
            if not isinstance(requests, list) or len(requests) > _SAMPLING['supplement_source_frames']:
                _fail('NEEDS_EVIDENCE')
            requests = [{k: v for k, v in request.items() if k != 'region' or v is not None}
                        for request in requests]
        evidence = evidence_override if evidence_override is not None else build_evidence(
            self.task, 'edit_understanding', self.task / 'v2' / f'{key}-evidence',
            engine_run=self._evidence_call, max_frames=max_frames, workers=2, requests=requests,
            logger=self.logger, sampling=sampling)
        self.store.bind(Path(evidence['image_path']))
        if evidence.get('metadata_path'):
            self.store.bind(Path(evidence['metadata_path']))
        payload_hash, evidence_hash = state.fingerprint(payload), state.fingerprint(evidence)
        queued = time.monotonic()
        with self.semaphore:
            wait = time.monotonic() - queued
            with self.logger.span('vision', role='edit_understanding', attempt=1, queue_seconds=wait) as annotate:
                response = client.run('edit_understanding', payload, evidence, task_id=self.cp['task_id'], attempt=1)
                annotate.annotate(metrics=response.get('metrics'), image_sha256=evidence['image_sha256'])
        non_secret(response)
        if (state.fingerprint(payload) != payload_hash
                or state.fingerprint(evidence) != evidence_hash):
            _fail('EVIDENCE_BINDING_MISMATCH')
        check(response, evidence)
        self._record_call(key, response.get('metrics'), cached=False)
        self.store.write(key + '.json', {'value': response['value'], 'evidence': evidence,
                                   'input_binding': response['input_binding'], 'metrics': response.get('metrics')})
        return response['value'], evidence

    def _evidence_call(self, args):
        if args[:3] != ['inspect', '--task', str(self.task)]:
            _fail('INVALID_EVIDENCE_COMMAND')
        with self.evidence_lock:
            return self.task_engine.call('inspect', *args[3:])

    def catalog(self, asset_id):
        path = self.task / 'v2' / f'{asset_id}-rgb-catalog.json'
        catalog = _read(path)
        if catalog is not None and str(path.relative_to(self.spec.project)) not in self.cp['artifacts']:
            _fail('ARTIFACT_MISMATCH')
        if catalog is None:
            with self.logger.span('rgb_catalog', asset_id=asset_id) as span:
                catalog = _rgb_catalog(self.task, asset_id)
                span.annotate(frame_count=catalog['frame_count'], unique_rgb_groups=len(catalog['groups']))
            self.store.write(f'{asset_id}-rgb-catalog.json', catalog)
        return catalog

    def _planning_context(self):
        client = self._ensure_vision()
        current = _planning_identity(client)
        path = self.task / 'v2' / 'planning-context.json'
        previous = _read(path)
        if previous is not None and previous != current:
            _fail('PLANNING_CACHE_MISMATCH')
        if previous is None:
            if _read(self.task / 'plan.json') is not None:
                _fail('PLANNING_CACHE_MISMATCH')
            self.store.write('planning-context.json', current)
        else:
            self.store.bind(path)
        return current

    def _vision_consent(self, manifest):
        if self.spec.policy:
            from video_object_edit.application.pipeline_state import validate_vision_consent
            validate_vision_consent(_read(self.spec.policy), spec=self.spec, manifest=manifest)

    def _source_pts_index(self, manifest):
        index = manifest['assets']['source']['metadata'].get('pts_index') or []
        return sorted({item['pts'] if isinstance(item, dict) else item for item in index})

    def _nearest_pts(self, pts_index, time_seconds, manifest):
        metadata = manifest['assets']['source']['metadata']
        time_base = metadata.get('time_base') or [1, 1000]
        origin = metadata.get('origin_pts') or (pts_index[0] if pts_index else 0)
        from bisect import bisect_left
        target = origin + round(float(time_seconds) * time_base[1] / time_base[0])
        i = bisect_left(pts_index, target)
        return min(pts_index[max(0, i - 1):i + 1], key=lambda p: (abs(p - target), p))

    def _evidence_insufficient(self, value, reason):
        missing = value.get('missing_evidence') if isinstance(value, dict) else None
        message = missing if isinstance(missing, str) and missing.strip() else '画面证据不足以判断要修改的对象。'
        self.journal.emit('STOPPED', 'STOPPED', error_code='EVIDENCE_INSUFFICIENT', reason=message[:4000])
        raise VideoEditError('EVIDENCE_INSUFFICIENT', message, exit_code=2,
                             details={'evidence_reason': reason, 'missing_evidence': missing})

    def _target_unresolved(self, value):
        reason = value.get('reason') if isinstance(value, dict) else None
        message = reason if isinstance(reason, str) and reason.strip() else '两次提问后仍无法确定要修改的对象。'
        self.journal.emit('STOPPED', 'STOPPED', error_code='TARGET_UNRESOLVED', reason=message[:4000])
        raise VideoEditError('TARGET_UNRESOLVED', message, exit_code=2, details={'reason': reason})

    def _followup(self, value, evidence, base_key, payload, manifest):
        followup_key = base_key + '-followup'
        requests = value.get('frame_requests') or []
        if len(requests) != 1 or not isinstance(requests[0], dict):
            self._evidence_insufficient(value, 'NO_PROGRESS')
        request = requests[0]
        time_seconds = request.get('time_seconds')
        if type(time_seconds) not in (int, float):
            self._evidence_insufficient(value, 'NO_PROGRESS')
        if _read(self.task / 'v2' / (followup_key + '.json')) is None:
            pts_index = self._source_pts_index(manifest)
            pts = self._nearest_pts(pts_index, time_seconds, manifest)
            new_request = {'asset_id': 'source', 'pts': pts}
            if request.get('region') is not None:
                new_request['region'] = list(request['region'])
            if not _has_incremental_requests([new_request], evidence):
                self._evidence_insufficient(value, 'NO_PROGRESS')
            record = _read(self.task / 'v2' / 'planning-followup.json')
            if record is not None and (not isinstance(record, dict) or record.get('cache_key') != followup_key):
                self._evidence_insufficient(value, 'FOLLOWUP_USED')
            source_frames = [frame for frame in evidence['frames']
                             if frame.get('asset_id') == 'source' and frame.get('region') is None
                             and isinstance(frame.get('pts'), int)]
            requests_all = [{'asset_id': 'source', 'pts': frame['pts']} for frame in source_frames]
            requests_all.append(new_request)
            self.store.write('planning-followup.json', {'cache_key': followup_key})
            followup_evidence = build_evidence(
                self.task, 'edit_understanding', self.task / 'v2' / (followup_key + '-evidence'),
                engine_run=self._evidence_call, max_frames=len(source_frames) + 2, workers=2,
                requests=requests_all, logger=self.logger,
                sampling=payload['numeric_observations'].get('visual_sampling'))
        else:
            followup_evidence = _read(self.task / 'v2' / (followup_key + '.json'))['evidence']
        value2, evidence2 = self.review(payload, cache_key=followup_key,
                                        evidence_override=followup_evidence)
        if value2.get('status') == 'NEEDS_EVIDENCE':
            self._evidence_insufficient(value2, 'STILL_UNCLEAR')
        return value2, evidence2

    def _planning_failed(self, error):
        code = error.code if isinstance(error, VideoEditError) else 'PLANNING_ERROR'
        reason = code if isinstance(code, str) and _IDENTIFIER.fullmatch(code) else 'PLANNING_ERROR'
        options = ([dict(_RETRY_OPTION)] if self.planning_attempt + 1 < _MAX_PLANNING_ATTEMPTS
                   else []) + [dict(_CANCEL_OPTION)]
        self.logger.emit('planning_failed', reason=reason, planning_attempt=self.planning_attempt)
        sequence = self._round_base + self._round_questions + 1
        self.decisions.ask('PLANNING_FAILED', reason, _PLANNING_FAILED_QUESTION.format(reason=reason),
                           options, None, planning_attempt=self.planning_attempt, sequence=sequence,
                           planning_calls=self.planning_calls)
        self._round_questions += 1

    def _checked_understanding(self, raw, evidence):
        try:
            value = validate('EditUnderstandingOutput', raw)
        except VideoEditError:
            _fail('EDIT_UNDERSTANDING_INVALID')
        attached = {frame['frame_id'] for frame in evidence.get('frames', []) if frame.get('frame_id')}
        if any(fid not in attached for fid in _frame_claims(value)):
            _fail('EDIT_UNDERSTANDING_INVALID')
        return value

    def _edit_choice(self, value, evidence):
        options = [{'id': f'option_{index}', 'label': option['label'], 'description': option['description']}
                   for index, option in enumerate(value['options'], 1)]
        options.append(dict(_CANCEL_OPTION))
        sequence = self._round_base + self._round_questions + 1
        result = self.decisions.ask('EDIT_CHOICE', 'TARGET_AMBIGUOUS', value['question'], options, evidence,
                                    planning_attempt=self.planning_attempt, sequence=sequence,
                                    planning_calls=self.planning_calls)
        self._round_questions += 1
        return result

    def _ambiguous_ready(self, value, *, applied=None):
        return (value['status'] == 'READY' and applied is None
                and len(value.get('matching_items') or []) >= 2
                and not value.get('target_specified_by_request'))

    def _entity_choice(self, value, evidence):
        options = [{'id': f'option_{index}', 'label': item['description'],
                    'description': '只修改这一个，其余保持不变'}
                   for index, item in enumerate(value['matching_items'], 1)]
        if len(options) <= 3:
            options.append({'id': f'option_{len(options) + 1}', 'label': '以上全部一起修改',
                            'description': '同时修改上面列出的全部对象'})
        options.append(dict(_CANCEL_OPTION))
        sequence = self._round_base + self._round_questions + 1
        result = self.decisions.ask('EDIT_CHOICE', 'TARGET_AMBIGUOUS', _ENTITY_QUESTION, options, evidence,
                                    planning_attempt=self.planning_attempt, sequence=sequence,
                                    planning_calls=self.planning_calls)
        self._round_questions += 1
        return result

    def _saved_result(self, manifest):
        path = self.task / 'v2' / 'understanding.json'
        saved = _read(path)
        if saved is None:
            return None
        self.store.require_bound(path)
        required = {'contract', 'evidence', 'model_identity', 'user_answers', 'used_followup',
                    'planning_identity_hash', 'source_hash', 'reference_hash'}
        if not isinstance(saved, dict) or set(saved) != required:
            _fail('ARTIFACT_MISMATCH')
        if (saved['source_hash'] != manifest['assets']['source']['sha256']
                or saved['reference_hash'] != manifest['assets'].get('reference', {}).get('sha256')):
            _fail('ARTIFACT_MISMATCH')
        identity_path = self.task / 'v2' / 'planning-context.json'
        identity = _read(identity_path)
        self.store.require_bound(identity_path)
        if not isinstance(identity, dict) or saved['planning_identity_hash'] != state.fingerprint(identity):
            _fail('ARTIFACT_MISMATCH')
        from video_object_edit.adapters.pipeline_vision import verify_model_identity
        verify_model_identity(saved['model_identity'], identity.get('model'))
        if saved['user_answers'] != self.decisions.answers():
            _fail('ARTIFACT_MISMATCH')
        followup_path = self.task / 'v2' / 'planning-followup.json'
        followup_record = _read(followup_path)
        if followup_record is not None:
            self.store.require_bound(followup_path)
        if saved['used_followup'] is not (followup_record is not None):
            _fail('ARTIFACT_MISMATCH')
        evidence = saved['evidence']
        if not isinstance(evidence, dict):
            _fail('ARTIFACT_MISMATCH')
        for name in ('image_path', 'metadata_path'):
            if evidence.get(name):
                self.store.require_bound(Path(evidence[name]))
        if state.hash_file(evidence['image_path']) != evidence.get('image_sha256'):
            _fail('ARTIFACT_MISMATCH')
        contract = validate('EditContract', saved['contract'], context={'manifest': manifest})
        attached = {frame['frame_id'] for frame in evidence.get('frames', [])
                    if frame.get('asset_id') == 'source' and frame.get('frame_id')}
        frame_ids = set(contract['evidence_frame_ids'])
        for effect in contract['source_effects']:
            frame_ids.update(effect['evidence_frame_ids'])
        if not frame_ids <= attached:
            _fail('ARTIFACT_MISMATCH')
        return UnderstandingResult(contract, evidence, saved['model_identity'], saved['user_answers'],
                                   saved['used_followup'], saved['planning_identity_hash'])

    def run(self, manifest):
        self.store.verify_artifacts()
        self.decisions.consume()
        saved = self._saved_result(manifest)
        if saved is not None:
            return saved
        self.planning_attempt = 0
        stopped = self.decisions.decision_stop(planning_calls=self.planning_calls)
        if stopped is not None:
            raise _StopForUser(stopped)
        if self.decisions.decisions:
            pending, answer = self.decisions.decisions[-1]
            self.planning_attempt = pending['planning_attempt']
            if pending['kind'] == 'PLANNING_FAILED' and answer['choice'] == ['retry']:
                self.planning_attempt += 1
        self._round_base = sum(1 for item, _ in self.decisions.decisions
                               if item['planning_attempt'] < self.planning_attempt)
        self._round_questions = 0
        try:
            return self._understand(manifest)
        except _StopForUser:
            raise
        except Exception as error:
            self.store.verify_artifacts()
            if (isinstance(error, _FrozenPlanningError) or isinstance(error, PermissionError)
                    or isinstance(error, VideoEditError) and error.code in _HARD_PLANNING_ERRORS):
                raise
            self._planning_failed(error)

    def _understand(self, manifest):
        identity = self._planning_context()
        self._vision_consent(manifest)
        catalog = self.catalog('source')
        groups = catalog['groups']
        requests = None
        sampling = None
        max_frames = 8
        if 1 <= len(groups) <= 6:
            last_pts = max(pts for group in groups for pts in group['pts'])
            selected = {group['pts'][-1] if last_pts in group['pts'] else group['pts'][0] for group in groups}
            selected.add(min(pts for group in groups for pts in group['pts']))
            requests = [{'asset_id': 'source', 'pts': pts} for pts in sorted(selected)]
        meta = manifest['assets']['source']['metadata']
        if requests is None:
            requests, sampling = _catalog_sampling(catalog, meta)
            max_frames = len(requests) + 1
        observed = {'frame_count': catalog['frame_count'], 'unique_native_rgb_groups': len(groups),
            'scope': catalog.get('scope'), 'all_distinct_rgb_groups_represented': 1 <= len(groups) <= 6,
            'visual_sampling': sampling,
            'equivalent_frames': groups if 1 <= len(groups) <= 6 else [],
            'rule': 'Exact RGB equality is script-measured; it does not replace reading each distinct image or prove audio alignment.'}
        payload = {
            'schema': schema('EditUnderstandingOutput'),
            'planning_identity': identity,
            'original_user_intent': self.spec.target,
            'source_hash': manifest['assets']['source']['sha256'],
            'reference_hash': manifest['assets'].get('reference', {}).get('sha256'),
            'source_timeline': {'duration_seconds': meta.get('duration'), 'fps': meta.get('fps'),
                                'frame_count': meta.get('frame_count', catalog['frame_count']),
                                'time_base': meta.get('time_base'), 'origin_pts': meta.get('origin_pts')},
            'numeric_observations': observed,
            'output_contract': {
                'status': 'READY、NEEDS_EVIDENCE 或 NEEDS_USER_CHOICE',
                'contract': 'READY 时给出完整编辑合同，其他状态为 null',
                'question': 'NEEDS_USER_CHOICE 时的一个具体业务问题',
                'options': 'NEEDS_USER_CHOICE 时 2-4 个互斥选项，每个含 label 与 description',
                'frame_requests': 'NEEDS_EVIDENCE 时恰好一个 {time_seconds, region}',
                'missing_evidence': 'NEEDS_EVIDENCE 时缺什么画面',
                'reason': '简短中文理由'}}
        previous_answers = self.decisions.answers(through_sequence=self._round_base)
        previous_evidence = None
        if previous_answers:
            payload['user_answers'] = previous_answers
            pending = next(pending for pending, answer in reversed(self.decisions.decisions)
                           if pending['kind'] == 'EDIT_CHOICE' and answer is not None
                           and pending['sequence'] <= self._round_base)
            for cached_path in sorted((self.task / 'v2').glob('edit-understanding-*.json')):
                cached = _read(cached_path)
                evidence_record = cached.get('evidence', {}) if isinstance(cached, dict) else {}
                if (evidence_record.get('image_path') == pending['image_path']
                        and evidence_record.get('image_sha256') == pending['image_sha256']):
                    self.store.require_bound(cached_path)
                    previous_evidence = evidence_record
                    break
            if previous_evidence is None:
                _fail('EVIDENCE_BINDING_MISMATCH')
        base_key = ('edit-understanding-' + state.fingerprint(identity)[:16]
                    + (f'-r{self.planning_attempt}' if self.planning_attempt else '')
                    + ('-a' + state.fingerprint(previous_answers)[:12] if previous_answers else ''))
        evidence = previous_evidence
        if evidence is None:
            evidence = build_evidence(
                self.task, 'edit_understanding', self.task / 'v2' / (base_key + '-evidence'),
                engine_run=self._evidence_call, max_frames=max_frames, workers=2,
                requests=requests, logger=self.logger, sampling=sampling)
        current_payload = payload
        current_key = base_key
        applied = previous_answers[-1]['option_id'] if previous_answers else None
        raw, evidence = self.review(current_payload, cache_key=current_key, evidence_override=evidence)
        manifest = self.store.manifest()
        value = self._checked_understanding(raw, evidence)
        if value['status'] == 'READY' and applied is not None and value.get('applied_option_id') != applied:
            _fail('USER_CHOICE_NOT_APPLIED')
        while value['status'] != 'READY' or self._ambiguous_ready(value, applied=applied):
            if value['status'] == 'NEEDS_EVIDENCE':
                followup_base = base_key + '-e' + state.fingerprint({
                    'request': value['frame_requests'], 'answers': current_payload.get('user_answers', []),
                    'evidence': evidence['image_sha256']})[:10]
                current_key = followup_base + '-followup'
                raw, evidence = self._followup(value, evidence, followup_base, current_payload, manifest)
                manifest = self.store.manifest()
                value = self._checked_understanding(raw, evidence)
                if (value['status'] == 'READY' and applied is not None
                        and value.get('applied_option_id') != applied):
                    _fail('USER_CHOICE_NOT_APPLIED')
                continue
            if self._round_questions >= _MAX_EDIT_CHOICES:
                self._target_unresolved(value)
            choice = (self._entity_choice(value, evidence) if value['status'] == 'READY'
                      else self._edit_choice(value, evidence))
            applied = choice[0]
            answers = self.decisions.answers(through_sequence=self._round_base + self._round_questions)
            current_payload = {**payload, 'user_answers': answers}
            current_key = base_key + '-a' + state.fingerprint(answers)[:12]
            raw, evidence = self.review(current_payload, cache_key=current_key, evidence_override=evidence)
            manifest = self.store.manifest()
            value = self._checked_understanding(raw, evidence)
            if value['status'] == 'READY' and value.get('applied_option_id') != applied:
                _fail('USER_CHOICE_NOT_APPLIED')
        contract = validate('EditContract', value['contract'], context={'manifest': manifest})
        attached = {frame['frame_id'] for frame in evidence['frames']
                    if frame.get('asset_id') == 'source' and frame.get('frame_id')}
        frame_ids = set(contract['evidence_frame_ids'])
        for effect in contract['source_effects']:
            frame_ids.update(effect['evidence_frame_ids'])
        if not frame_ids <= attached:
            _fail('EDIT_UNDERSTANDING_INVALID')
        result = UnderstandingResult(
            contract=contract,
            evidence=evidence,
            model_identity=(_read(self.task / 'v2' / (current_key + '.json'), {}) or {}).get('input_binding', {}).get('model_identity'),
            user_answers=self.decisions.answers(),
            used_followup=_read(self.task / 'v2' / 'planning-followup.json') is not None,
            planning_identity_hash=state.fingerprint(identity))
        self.store.write('understanding.json', {
            'contract': result.contract, 'evidence': result.evidence,
            'model_identity': result.model_identity, 'user_answers': result.user_answers,
            'used_followup': result.used_followup,
            'planning_identity_hash': result.planning_identity_hash,
            'source_hash': manifest['assets']['source']['sha256'],
            'reference_hash': manifest['assets'].get('reference', {}).get('sha256')})
        self.store.set_phase('UNDERSTOOD')
        return result
