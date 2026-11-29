"""End-to-end blind verification rules against real PostgreSQL and Redis.

Run with the local services configured through DATABASE_URL / REDIS_URL:
    python -m pytest tests/test_blind_e2e.py -v
"""
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from src.app import app
from src.cache import client as redis_client
from src.database import pool
from src.domain.blind_fixture import sample_blind_rows
from src.domain.fixture import sample_rows
from src.security import password_digest
from src.enums import Role
from src.models import users
from src.services.datasets import prepare
from src.schemas.datasets import DatasetInput


PASSWORD = "Local-door-2026!"


@pytest.fixture(scope="session", autouse=True)
def services():
    pool.open(wait=True)
    yield
    pool.close()


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def reset_rate_windows():
    # Fixed-window write quotas are per-minute; each test starts with clean
    # counters without touching PostgreSQL business data.
    for key in redis_client.scan_iter("quota:*"):
        redis_client.delete(key)
    yield


def _token(client, username, password=PASSWORD):
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


def _unique_blind_payload():
    """Distinct physical blind sample per call.

    Measurements (and therefore fault detectability) are unchanged, but every
    closer ID gets a unique suffix, so the sealed checksum differs and the
    one-sample rule does not collide across tests.
    """
    rows, fault_ids = sample_blind_rows()
    suffix = uuid.uuid4().hex[:10]
    rows = [{**row, "id": f"{row['id']}-{suffix}"} for row in rows]
    fault_ids = [f"{label}-{suffix}" for label in fault_ids]
    return rows, fault_ids


def _seal_blind(client, token):
    rows, fault_ids = _unique_blind_payload()
    resp = client.post(
        "/api/blind-batches", headers=_auth_headers(token),
        json={"name": f"e2e-blind-{uuid.uuid4().hex[:8]}", "rows": rows,
              "fault_ids": fault_ids},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"], fault_ids


@pytest.fixture(scope="session")
def auth(client):
    suffix = uuid.uuid4().hex[:8]
    names = {}
    with pool.connection() as conn:
        for role in Role:
            name = f"e2e-{role.value}-{suffix}"
            users.insert(conn, name, role.value, password_digest(PASSWORD))
            names[role.value] = name
    return {role: _token(client, name) for role, name in names.items()}


def _auth_headers(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(scope="session")
def training_dataset_id(auth, client):
    rows, _ = prepare(DatasetInput(name=f"e2e-train-{uuid.uuid4().hex[:8]}", rows=sample_rows()))
    resp = client.post(
        "/api/closer-bench",
        headers=_auth_headers(auth["analyst"]),
        json={"name": f"e2e-train-{uuid.uuid4().hex[:8]}", "rows": rows},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


@pytest.fixture(scope="session")
def succeeded_candidate(client, auth, training_dataset_id):
    resp = client.post(
        "/api/runs", headers=_auth_headers(auth["analyst"]),
        json={"dataset_id": training_dataset_id, "parameters": {"nu": 0.1}},
    )
    assert resp.status_code == 202, resp.text
    run_id = resp.json()["id"]
    deadline = time.time() + 30
    while time.time() < deadline:
        detail = client.get(f"/api/runs/{run_id}", headers=_auth_headers(auth["analyst"])).json()
        if detail["state"] in ("succeeded", "failed"):
            break
        time.sleep(0.3)
    assert detail["state"] == "succeeded", detail
    return run_id


@pytest.fixture(scope="session")
def sealed_blind_batch(client, auth):
    batch_id, fault_ids = _seal_blind(client, auth["reviewer"])
    # Labels stay sealed: detail preview must not expose per-row fault flags.
    detail = client.get(f"/api/blind-batches/{batch_id}",
                        headers=_auth_headers(auth["reader"])).json()
    assert all("confirmed_fault" not in row for row in detail["preview"])
    return batch_id, fault_ids


def test_seal_requires_reviewer(client, auth):
    blind_rows, fault_ids = _unique_blind_payload()
    resp = client.post(
        "/api/blind-batches", headers=_auth_headers(auth["analyst"]),
        json={"name": f"e2e-deny-{uuid.uuid4().hex[:8]}", "rows": blind_rows,
              "fault_ids": fault_ids},
    )
    assert resp.status_code == 403


def test_seal_rejects_unknown_fault_label(client, auth):
    blind_rows, _ = _unique_blind_payload()
    resp = client.post(
        "/api/blind-batches", headers=_auth_headers(auth["reviewer"]),
        json={"name": f"e2e-badlabel-{uuid.uuid4().hex[:8]}", "rows": blind_rows,
              "fault_ids": ["does-not-exist-001"]},
    )
    assert resp.status_code == 422
    assert resp.json()["code"] == "fault_label_unknown"


def test_open_occupies_batch_and_trial_runs(client, auth, succeeded_candidate, sealed_blind_batch):
    batch_id, fault_ids = sealed_blind_batch
    resp = client.post(
        f"/api/blind-trials/runs/{succeeded_candidate}/open/{batch_id}",
        headers=_auth_headers(auth["analyst"]),
    )
    assert resp.status_code == 201, resp.text
    trial_id = resp.json()["id"]

    # Re-opening the same pair is idempotent and does not create a second trial.
    again = client.post(
        f"/api/blind-trials/runs/{succeeded_candidate}/open/{batch_id}",
        headers=_auth_headers(auth["analyst"]),
    )
    assert again.status_code == 201
    assert again.json()["id"] == trial_id

    deadline = time.time() + 30
    while time.time() < deadline:
        trial = client.get(f"/api/blind-trials/{trial_id}",
                           headers=_auth_headers(auth["analyst"])).json()
        if trial["state"] in ("succeeded", "failed"):
            break
        time.sleep(0.3)
    assert trial["state"] == "succeeded", trial
    report = trial["report"]
    assert report["gate"]["passed"] is True
    assert report["gate"]["release_eligible"] is True
    assert report["confirmed_fault_count"] == len(fault_ids)
    assert report["metrics"]["fault_recall"] == 1.0
    assert report["gate"]["missed_fault_ids"] == []


def test_candidate_cannot_switch_to_another_batch(client, auth, succeeded_candidate):
    second_batch, _ = _seal_blind(client, auth["reviewer"])
    resp = client.post(
        f"/api/blind-trials/runs/{succeeded_candidate}/open/{second_batch}",
        headers=_auth_headers(auth["analyst"]),
    )
    # The candidate already holds an envelope: it always resolves to its own
    # existing trial rather than occupying a new batch.
    assert resp.status_code == 201
    existing = client.get(
        f"/api/blind-trials/runs/{succeeded_candidate}",
        headers=_auth_headers(auth["analyst"]),
    ).json()
    assert resp.json()["id"] == existing["id"]
    assert existing["blind_batch_id"] != second_batch


def test_renaming_an_occupied_sample_does_not_free_it(client, auth, sealed_blind_batch):
    batch_id, _ = sealed_blind_batch
    # Re-sealing the exact same physical sample under another name is refused:
    # renaming cannot mint a fresh blind sample.
    rows, fault_ids = _unique_blind_payload()
    # First seal this unique sample, then repeat the identical payload renamed.
    first = client.post(
        "/api/blind-batches", headers=_auth_headers(auth["reviewer"]),
        json={"name": f"e2e-rename-a-{uuid.uuid4().hex[:8]}", "rows": rows,
              "fault_ids": fault_ids},
    )
    assert first.status_code == 201
    resp = client.post(
        "/api/blind-batches", headers=_auth_headers(auth["reviewer"]),
        json={"name": f"e2e-rename-b-{uuid.uuid4().hex[:8]}", "rows": rows,
              "fault_ids": fault_ids},
    )
    assert resp.status_code == 409
    assert resp.json()["code"] == "blind_sample_sealed"

    # A second candidate opening the original (occupied) batch is refused too.
    other_run = _make_second_candidate(client, auth)
    resp = client.post(
        f"/api/blind-trials/runs/{other_run}/open/{batch_id}",
        headers=_auth_headers(auth["analyst"]),
    )
    assert resp.status_code == 409
    assert resp.json()["code"] == "blind_sample_occupied"


def _make_second_candidate(client, auth):
    rows, _ = prepare(DatasetInput(name=f"e2e-train2-{uuid.uuid4().hex[:8]}", rows=sample_rows()))
    created = client.post(
        "/api/closer-bench", headers=_auth_headers(auth["analyst"]),
        json={"name": f"e2e-train2-{uuid.uuid4().hex[:8]}", "rows": rows},
    ).json()
    run = client.post(
        "/api/runs", headers=_auth_headers(auth["analyst"]),
        json={"dataset_id": created["id"], "parameters": {"nu": 0.12}},
    ).json()
    deadline = time.time() + 30
    while time.time() < deadline:
        detail = client.get(f"/api/runs/{run['id']}",
                            headers=_auth_headers(auth["analyst"])).json()
        if detail["state"] in ("succeeded", "failed"):
            break
        time.sleep(0.3)
    assert detail["state"] == "succeeded", detail
    return run["id"]


def test_concurrent_open_only_one_wins(client, auth):
    """Two candidates open the same fresh batch concurrently: exactly one wins."""
    run_a = _make_second_candidate(client, auth)
    run_b = _make_second_candidate(client, auth)
    blind_rows, fault_ids = _unique_blind_payload()
    batch = client.post(
        "/api/blind-batches", headers=_auth_headers(auth["reviewer"]),
        json={"name": f"e2e-race-{uuid.uuid4().hex[:8]}", "rows": blind_rows,
              "fault_ids": fault_ids},
    ).json()
    barrier = threading.Barrier(2)

    def open_run(run_id):
        barrier.wait()
        return client.post(
            f"/api/blind-trials/runs/{run_id}/open/{batch['id']}",
            headers=_auth_headers(auth["analyst"]),
        )

    with ThreadPoolExecutor(max_workers=2) as pool_exec:
        responses = list(pool_exec.map(open_run, [run_a, run_b]))
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [201, 409], [(r.status_code, r.text) for r in responses]
    winner = next(r for r in responses if r.status_code == 201).json()
    loser = next(r for r in responses if r.status_code == 409).json()
    assert loser["code"] in ("blind_sample_occupied", "blind_open_conflict")
    # The loser occupies nothing: it has no trial of its own.
    mine = client.get(f"/api/blind-trials/runs/{run_b if winner['candidate_run_id'] == run_a else run_a}",
                      headers=_auth_headers(auth["analyst"]))
    assert mine.status_code == 404


def test_training_blind_overlap_rejected(client, auth):
    """The same physical closer cannot appear in both training and blind data."""
    rows = sample_rows()
    blind_rows, fault_ids = _unique_blind_payload()
    # Reuse a training closer ID inside a blind batch.
    blind_rows[0] = {**blind_rows[0], "id": rows[0]["id"]}
    fault_ids = [blind_rows[0]["id"]]
    batch = client.post(
        "/api/blind-batches", headers=_auth_headers(auth["reviewer"]),
        json={"name": f"e2e-overlap-{uuid.uuid4().hex[:8]}", "rows": blind_rows,
              "fault_ids": fault_ids},
    ).json()
    run = _make_second_candidate(client, auth)
    resp = client.post(
        f"/api/blind-trials/runs/{run}/open/{batch['id']}",
        headers=_auth_headers(auth["analyst"]),
    )
    assert resp.status_code == 422
    assert resp.json()["code"] == "training_blind_overlap"
    # Nothing was occupied.
    mine = client.get(f"/api/blind-trials/runs/{run}",
                      headers=_auth_headers(auth["analyst"]))
    assert mine.status_code == 404


def test_retry_does_not_reoccupy(client, auth):
    """A failed trial can be restored for its original candidate; the
    occupation row survives and the blind checksum stays bound once."""
    run = _make_second_candidate(client, auth)
    blind_rows, fault_ids = _unique_blind_payload()
    batch = client.post(
        "/api/blind-batches", headers=_auth_headers(auth["reviewer"]),
        json={"name": f"e2e-retry-{uuid.uuid4().hex[:8]}", "rows": blind_rows,
              "fault_ids": fault_ids},
    ).json()
    opened = client.post(
        f"/api/blind-trials/runs/{run}/open/{batch['id']}",
        headers=_auth_headers(auth["analyst"]),
    ).json()
    # Force the trial into failed state, then recover it through the API.
    with pool.connection() as conn:
        conn.execute(
            "UPDATE blind_trials SET state='failed', failure=%s, finished_at=now(), "
            "claim_token=NULL, lease_until=NULL WHERE id=%s",
            ("injected interruption", opened["id"]),
        )
    retried = client.post(f"/api/blind-trials/{opened['id']}/retry",
                          headers=_auth_headers(auth["analyst"]))
    assert retried.status_code == 200
    assert retried.json()["state"] == "queued"
    assert retried.json()["blind_checksum"] == opened["blind_checksum"]

    deadline = time.time() + 30
    while time.time() < deadline:
        trial = client.get(f"/api/blind-trials/{opened['id']}",
                           headers=_auth_headers(auth["analyst"])).json()
        if trial["state"] in ("succeeded", "failed"):
            break
        time.sleep(0.3)
    assert trial["state"] == "succeeded", trial
    with pool.connection() as conn:
        count = conn.execute(
            "SELECT count(*) AS n FROM blind_trials WHERE blind_checksum=%s",
            (opened["blind_checksum"],),
        ).fetchone()["n"]
    assert count == 1


def test_worker_reclaims_expired_lease_without_new_occupation(client, auth):
    """A trial whose worker lease expires is re-claimed by the queue and still
    completes on the same single occupation row."""
    from src.models import blind as blind_model

    run = _make_second_candidate(client, auth)
    batch_id, _ = _seal_blind(client, auth["reviewer"])
    opened = client.post(
        f"/api/blind-trials/runs/{run}/open/{batch_id}",
        headers=_auth_headers(auth["analyst"]),
    ).json()
    # Simulate a worker that claimed the job then died holding an expired lease.
    with pool.connection() as conn:
        conn.execute(
            "UPDATE blind_trials SET state='running', claim_token=gen_random_uuid(), "
            "attempts=1, lease_until=now()-interval '1 minute' WHERE id=%s",
            (opened["id"],),
        )
        job = blind_model.claim_trial(conn)
        assert job is not None and str(job["id"]) == opened["id"]
        assert job["attempts"] == 2
        # Return it to the queue so the real worker finishes it.
        conn.execute(
            "UPDATE blind_trials SET state='queued', attempts=0, claim_token=NULL, "
            "lease_until=NULL WHERE id=%s", (opened["id"],),
        )
    deadline = time.time() + 30
    while time.time() < deadline:
        trial = client.get(f"/api/blind-trials/{opened['id']}",
                           headers=_auth_headers(auth["analyst"])).json()
        if trial["state"] in ("succeeded", "failed"):
            break
        time.sleep(0.3)
    assert trial["state"] == "succeeded", trial
    with pool.connection() as conn:
        count = conn.execute(
            "SELECT count(*) AS n FROM blind_trials WHERE blind_checksum=%s",
            (opened["blind_checksum"],),
        ).fetchone()["n"]
    assert count == 1


def test_readback_carries_candidate_lock_and_result(client, auth, succeeded_candidate, sealed_blind_batch):
    trial = client.get(f"/api/blind-trials/runs/{succeeded_candidate}",
                       headers=_auth_headers(auth["reader"])).json()
    readback = client.get(f"/api/blind-trials/{trial['id']}/readback",
                          headers=_auth_headers(auth["reader"]))
    assert readback.status_code == 200, readback.text
    body = readback.json()
    assert body["candidate"]["candidate_run_id"] == succeeded_candidate
    assert len(body["candidate"]["training_dataset_sha256"]) == 64
    assert body["candidate"]["parameters"] == {"nu": 0.1}
    assert body["blind_batch"]["checksum"] == trial["blind_checksum"]
    assert body["trial"]["report"]["gate"]["passed"] is True


def test_release_blocked_until_blind_gate_passes(client, auth, succeeded_candidate):
    # Without review the release is still blocked; after the blind-passing
    # candidate is reviewed with the original gate, release works.
    blocked = client.get(f"/api/runs/{succeeded_candidate}/release",
                         headers=_auth_headers(auth["reader"]))
    assert blocked.status_code == 409

    # Approving while the handoff rule holds AND blind gate passes succeeds.
    review = client.put(
        f"/api/runs/{succeeded_candidate}/review",
        headers=_auth_headers(auth["reviewer"]),
        json={"verdict": "approve", "note": "Blind gate passed; all confirmed faults sent to retest."},
    )
    assert review.status_code == 200, review.text

    release = client.get(f"/api/runs/{succeeded_candidate}/release",
                         headers=_auth_headers(auth["reader"]))
    assert release.status_code == 200, release.text
    payload = release.json()
    assert payload["blind_verification"]["gate"]["passed"] is True
    assert payload["blind_verification"]["blind_checksum"]


def test_approve_rejected_when_blind_misses_fault(client, auth):
    """A candidate whose blind trial misses a confirmed fault cannot publish."""
    run = _make_second_candidate(client, auth)
    blind_rows, _ = _unique_blind_payload()
    # Corrupt the sealed labels: mark only one mild (non-faulty) closer as the
    # sole fault, so the envelope misses it -> blind gate fails.
    mild_fault = blind_rows[1]["id"]
    batch = client.post(
        "/api/blind-batches", headers=_auth_headers(auth["reviewer"]),
        json={"name": f"e2e-miss-{uuid.uuid4().hex[:8]}", "rows": blind_rows,
              "fault_ids": [mild_fault]},
    ).json()
    opened = client.post(
        f"/api/blind-trials/runs/{run}/open/{batch['id']}",
        headers=_auth_headers(auth["analyst"]),
    ).json()
    deadline = time.time() + 30
    while time.time() < deadline:
        trial = client.get(f"/api/blind-trials/{opened['id']}",
                           headers=_auth_headers(auth["analyst"])).json()
        if trial["state"] in ("succeeded", "failed"):
            break
        time.sleep(0.3)
    assert trial["state"] == "succeeded"
    assert trial["report"]["gate"]["passed"] is False
    assert mild_fault in trial["report"]["gate"]["missed_fault_ids"]

    review = client.put(
        f"/api/runs/{run}/review", headers=_auth_headers(auth["reviewer"]),
        json={"verdict": "approve", "note": "Attempting release despite blind miss."},
    )
    assert review.status_code == 409
    assert review.json()["code"] == "blind_gate_failed"
    release = client.get(f"/api/runs/{run}/release",
                         headers=_auth_headers(auth["reader"]))
    assert release.status_code == 409
