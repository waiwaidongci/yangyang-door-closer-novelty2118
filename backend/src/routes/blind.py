from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from src.cache import wake_worker, write_allowed
from src.enums import Role
from src.errors import Problem
from src.principal import current_user, require
from src.schemas.blind import (
    BlindBatchDetail,
    BlindBatchInput,
    BlindBatchItem,
    BlindReadback,
    BlindTrialDetail,
    BlindTrialItem,
)
from src.services import blind


batches_router = APIRouter(prefix="/blind-batches", tags=["Blind verification"])
trials_router = APIRouter(prefix="/blind-trials", tags=["Blind verification"])


# ---------- reviewer seals fault-labelled physical samples ----------

@batches_router.get("", response_model=list[BlindBatchItem])
def list_batches(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return blind.list_batches(limit, offset)


@batches_router.post("", response_model=BlindBatchItem, status_code=201)
def seal_batch(data: BlindBatchInput, user=Depends(require(Role.REVIEWER))):
    if not write_allowed(f"blind-seal:{user['id']}", 12):
        raise Problem(429, "blind_limited", "Blind batch quota reached.")
    return blind.seal(data, user["id"])


@batches_router.get("/{batch_id}", response_model=BlindBatchDetail)
def inspect_batch(batch_id: UUID, _user=Depends(current_user)):
    return blind.batch_detail(batch_id)


# ---------- candidate (analyst owner) opens an envelope and occupies it ----------

@trials_router.get("", response_model=list[BlindTrialItem])
def list_trials(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return blind.list_trials(limit, offset)


@trials_router.post("/runs/{candidate_run_id}/open/{blind_batch_id}",
                    response_model=BlindTrialItem, status_code=201)
def open_envelope(candidate_run_id: UUID, blind_batch_id: UUID, user=Depends(require(Role.ANALYST))):
    trial, created = blind.open_trial(candidate_run_id, blind_batch_id, user["id"])
    if created:
        wake_worker()
    return trial


@trials_router.get("/runs/{candidate_run_id}", response_model=BlindTrialDetail)
def candidate_trial(candidate_run_id: UUID, _user=Depends(current_user)):
    return blind.candidate_trial(candidate_run_id)


@trials_router.get("/{trial_id}", response_model=BlindTrialDetail)
def trial_detail(trial_id: UUID, _user=Depends(current_user)):
    return blind.trial_detail(trial_id)


@trials_router.get("/{trial_id}/readback", response_model=BlindReadback)
def readback(trial_id: UUID, _user=Depends(current_user)):
    return blind.readback(trial_id)


@trials_router.post("/{trial_id}/retry", response_model=BlindTrialItem)
def retry_trial(trial_id: UUID, user=Depends(require(Role.ANALYST))):
    trial = blind.retry_trial(trial_id, user["id"])
    wake_worker()
    return trial
