from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from src.domain.contract import Observation
from src.enums import RunState, TrialState


class BlindBatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=3, max_length=120, pattern=r"^[^/\\]+$")
    rows: list[Observation] = Field(min_length=1, max_length=5000)
    fault_ids: list[str] = Field(min_length=1, max_length=5000)


class BlindBatchItem(BaseModel):
    id: UUID
    name: str
    checksum: str
    row_count: int
    fault_count: int
    sealed_by: UUID | None
    sealed_at: datetime


class BlindBatchDetail(BlindBatchItem):
    # Labels stay sealed: only IDs and measurements, no fault label per row.
    preview: list[dict[str, Any]]


class BlindOpenInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    blind_batch_id: UUID


class BlindTrialItem(BaseModel):
    id: UUID
    candidate_run_id: UUID
    blind_batch_id: UUID
    blind_checksum: str
    state: TrialState
    attempts: int
    created_at: datetime
    finished_at: datetime | None
    failure: str | None


class BlindTrialDetail(BlindTrialItem):
    report: dict[str, Any] | None


class BlindCandidateLock(BaseModel):
    """Read-back of exactly which training data and parameters a candidate pinned."""
    candidate_run_id: UUID
    training_dataset_id: UUID
    training_dataset_sha256: str
    parameters: dict[str, Any]
    run_state: RunState


class BlindReadback(BaseModel):
    trial: BlindTrialDetail
    candidate: BlindCandidateLock
    blind_batch: BlindBatchItem
