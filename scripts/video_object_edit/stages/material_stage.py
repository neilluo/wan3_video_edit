"""Material preparation: offline doctor, prepare, bind task and plan context. No model or Wan calls."""
from __future__ import annotations

from pathlib import Path

from video_object_edit.contracts import VideoEditError


def _fail(code):
    raise VideoEditError(code, 'Pipeline guard stopped; retain checkpoint and core facts')


class MaterialPreparation:
    """Register source material and generate the evidence needed for planning."""

    def __init__(self, store, task_engine):
        self.store = store
        self.task_engine = task_engine

    def run(self):
        store = self.store
        if store.task is not None:
            return store.manifest()
        if store.state['phase'] != 'CREATED':
            _fail('PREPARE_RECONCILIATION_REQUIRED')
        common = ['--project', str(store.spec.project)]
        if store.spec.config:
            common += ['--config', str(store.spec.config)]
        self.task_engine.call('doctor', *common, '--mode', 'offline')
        store.set_phase('PREPARING')
        args = ['--project', str(store.spec.project), '--source', str(store.spec.source),
                '--mode', store.spec.mode]
        for name in ('product', 'target'):
            if getattr(store.spec, name):
                args += ['--' + name, str(getattr(store.spec, name))]
        prepared = self.task_engine.call('prepare', *args, timeout_seconds=600)
        store.bind_task(Path(prepared['artifacts']['task']), prepared['task_id'])
        store.bind(store.task / 'plan.context.json')
        return store.manifest()
