"""Public single-call protocol; no configuration, cache or business decisions."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from video_object_edit.storage import state


@dataclass(frozen=True)
class ModelRequest:
    role: str
    instructions: str
    payload: dict
    output_schema: dict
    parameters: dict
    images: tuple[bytes, ...] = ()
    evidence_sha256: str | None = None

    def binding(self):
        return {'role': self.role, 'payload_sha256': state.fingerprint(self.payload),
                'instruction_sha256': state.fingerprint(self.instructions),
                'schema_sha256': state.fingerprint(self.output_schema),
                'parameters_sha256': state.fingerprint(self.parameters),
                'evidence_sha256': self.evidence_sha256}


@dataclass(frozen=True)
class ModelResult:
    value: dict
    metrics: dict
    input_binding: dict

    def to_dict(self):
        return {'value': self.value, 'metrics': self.metrics, 'input_binding': self.input_binding}


class ModelClient(Protocol):
    def precheck(self) -> dict: ...

    def call(self, request: ModelRequest) -> ModelResult: ...
