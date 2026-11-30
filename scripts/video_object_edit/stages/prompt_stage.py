"""Prompt compilation stage: validated EditContract -> edit brief, Wan prompt, Plan.

Pure deterministic compilation over contracts.py rules; no IO, models or Wan here.
"""
from __future__ import annotations

from video_object_edit.contracts import compile_generation_prompt, render_edit_brief, validate


class PromptCompilationStage:
    def build_plan(self, manifest, contract, revision=1):
        contract = validate('EditContract', contract, context={'manifest': manifest})
        meta = manifest['assets']['source']['metadata']
        reference = manifest['assets']['reference']
        frame_ids = set(contract['evidence_frame_ids'])
        for effect in contract['source_effects']:
            frame_ids.update(effect['evidence_frame_ids'])
        plan_input = {'revision': revision, 'source_hash': manifest['assets']['source']['sha256'],
                      'timeline': {'source_asset_id': 'source', 'time_base': meta.get('time_base'),
                                   'origin_pts': meta.get('origin_pts')},
                      'reference': {'asset_id': 'reference', 'sha256': reference['sha256']},
                      'edit_contract': contract, 'evidence_frame_ids': sorted(frame_ids),
                      'edit_brief': render_edit_brief(contract),
                      'prompt': compile_generation_prompt(contract)}
        return validate('Plan', plan_input, context={'manifest': manifest})