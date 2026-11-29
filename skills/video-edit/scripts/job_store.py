"""Narrow storage entry for one pipeline job: immutable records, hash binding, progress."""
from __future__ import annotations

import os
from pathlib import Path

from contracts import VideoEditError, non_secret
import state


def _fail(code):
    raise VideoEditError(code, 'Pipeline guard stopped; retain checkpoint and core facts')


def _read(path, default=None):
    try:
        return state._read_json(str(Path(path).parent), Path(path).name)
    except VideoEditError as error:
        if error.code == 'NOT_FOUND':
            return default
        raise


class JobStore:
    """Concrete per-job storage: spec/job/task/state plus bind/write/manifest helpers."""

    def __init__(self, spec, job, checkpoint, logger):
        self.spec = spec
        self.job = job
        self.state = checkpoint
        self.logger = logger
        self.task = Path(checkpoint['task_path']) if checkpoint.get('task_path') else None

    @property
    def project(self):
        return self.spec.project

    @property
    def request_ref(self):
        return self.spec.request_ref

    def set_phase(self, phase=None):
        if phase:
            self.state['phase'] = phase
        self.logger.emit('checkpoint_before', phase=self.state['phase'],
                         artifact_count=len(self.state['artifacts']))
        self.job.save_state(self.state)
        self.logger.emit('checkpoint_after', phase=self.state['phase'], task_id=self.state.get('task_id'))
        self.logger.flush()

    def bind(self, path):
        path = Path(path)
        relative = str(path.relative_to(self.spec.project))
        digest = state.hash_file(str(path))
        previous = self.state['artifacts'].get(relative)
        if previous is not None and previous != digest:
            _fail('ARTIFACT_MISMATCH')
        self.state['artifacts'][relative] = digest
        self.set_phase()
        self.logger.emit('artifact_bound', task_id=self.state.get('task_id'), path=relative,
                         sha256=digest, bytes=os.stat(path, follow_symlinks=False).st_size)

    def require_bound(self, path):
        path = Path(path)
        if self.state['artifacts'].get(str(path.relative_to(self.spec.project))) != state.hash_file(str(path)):
            _fail('ARTIFACT_MISMATCH')

    def verify_artifacts(self):
        for relative, digest in self.state['artifacts'].items():
            if state.hash_file(str(self.spec.project / relative)) != digest:
                _fail('ARTIFACT_MISMATCH')

    def bind_task(self, path, task_id):
        """Atomically record the prepared task path/id before any planning or submit."""
        self.task = Path(path)
        self.state.update(task_path=str(self.task), task_id=task_id)
        self.set_phase('PREPARED')

    def read(self, relative, default=None, job_root=False):
        root = self.job.root if job_root else self.task
        return _read(Path(root) / relative, default)

    def write(self, name, data, job_root=False):
        root = self.job.root if job_root else self.task
        relative = name if job_root else 'v2/' + name
        non_secret(data)
        existing = _read(root / relative)
        if existing is not None and existing != data:
            _fail('ARTIFACT_MISMATCH')
        if existing is None:
            state.atomic_json(str(root), relative, data, create_only=True)
        self.bind(root / relative)
        return root / relative

    def manifest(self):
        """Planning manifest: never reads config.snapshot.json, never needs a Wan key."""
        manifest = _read(self.task / 'manifest.json')
        if not isinstance(manifest, dict) or manifest.get('task_id') != self.state['task_id']:
            _fail('CHECKPOINT_MISMATCH')
        if manifest.get('generation_origin') != 'generated':
            _fail('IMPORTED_INPUT_UNSUPPORTED')
        for role in ('source', 'reference'):
            asset = manifest['assets'].get(role)
            if asset and state.hash_file(str(self.task / asset['path'])) != asset['sha256']:
                _fail('ARTIFACT_MISMATCH')
        context = _read(self.task / 'plan.context.json')
        relative = str((self.task / 'plan.context.json').relative_to(self.spec.project))
        if not isinstance(context, dict) or relative not in self.state['artifacts']:
            _fail('MODE_MISMATCH')
        if context.get('mode') != self.spec.mode:
            _fail('MODE_MISMATCH')
        return manifest
