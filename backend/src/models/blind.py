from uuid import uuid4

from psycopg.types.json import Jsonb


BATCH_SUMMARY = "id, name, checksum, row_count, fault_count, sealed_by, sealed_at"
TRIAL_SUMMARY = (
    "id, candidate_run_id, blind_batch_id, blind_checksum, state, attempts, "
    "created_at, finished_at, failure"
)


# ---------- sealed blind batches ----------

def insert_batch(conn, name, checksum, rows, fault_ids, reviewer_id):
    created = conn.execute(
        f"""INSERT INTO blind_batches(id,name,checksum,rows,fault_ids,row_count,fault_count,sealed_by)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT(name) DO NOTHING RETURNING {BATCH_SUMMARY}""",
        (uuid4(), name, checksum, Jsonb(rows), Jsonb(fault_ids), len(rows), len(fault_ids), reviewer_id),
    ).fetchone()
    if created:
        return created, True
    return conn.execute(f"SELECT {BATCH_SUMMARY} FROM blind_batches WHERE name=%s", (name,)).fetchone(), False


def retrieve_batch(conn, batch_id, lock=False):
    statement = "SELECT * FROM blind_batches WHERE id=%s FOR UPDATE" if lock else "SELECT * FROM blind_batches WHERE id=%s"
    return conn.execute(statement, (batch_id,)).fetchone()


def batch_by_checksum(conn, checksum):
    return conn.execute("SELECT id FROM blind_batches WHERE checksum=%s", (checksum,)).fetchone()


def latest_batches(conn, limit, offset):
    return conn.execute(
        f"SELECT {BATCH_SUMMARY} FROM blind_batches ORDER BY sealed_at DESC, id DESC LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()


# ---------- blind trials (candidate occupation of a sealed batch) ----------

def insert_trial(conn, candidate_run_id, batch, actor_id):
    """Atomically occupy the blind batch for this candidate.

    UNIQUE(candidate_run_id) and UNIQUE(blind_checksum) turn the concurrency
    rules ("one envelope per candidate", "first opener wins the sample") into
    database-level arbitration. A failed insert means this candidate never
    occupied anything.
    """
    return conn.execute(
        f"""INSERT INTO blind_trials(id,candidate_run_id,blind_batch_id,blind_checksum,created_by)
        VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING {TRIAL_SUMMARY}""",
        (uuid4(), candidate_run_id, batch["id"], batch["checksum"], actor_id),
    ).fetchone()


def trial_by_candidate(conn, candidate_run_id, lock=False):
    suffix = " FOR UPDATE" if lock else ""
    return conn.execute(
        f"SELECT * FROM blind_trials WHERE candidate_run_id=%s{suffix}", (candidate_run_id,),
    ).fetchone()


def trial_by_checksum(conn, checksum):
    return conn.execute("SELECT * FROM blind_trials WHERE blind_checksum=%s", (checksum,)).fetchone()


def retrieve_trial(conn, trial_id):
    return conn.execute("SELECT * FROM blind_trials WHERE id=%s", (trial_id,)).fetchone()


def latest_trials(conn, limit, offset):
    return conn.execute(
        f"SELECT {TRIAL_SUMMARY} FROM blind_trials ORDER BY created_at DESC,id DESC LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()


def claim_trial(conn):
    job = conn.execute(
        """WITH candidate AS (
            SELECT id FROM blind_trials
            WHERE state='queued' OR (state='running' AND lease_until<now() AND attempts<3)
            ORDER BY created_at,id FOR UPDATE SKIP LOCKED LIMIT 1
        ) UPDATE blind_trials t SET state='running', attempts=t.attempts+1, claim_token=%s,
            lease_until=now()+interval '3 minutes'
        FROM candidate c WHERE t.id=c.id RETURNING t.*""", (uuid4(),),
    ).fetchone()
    if job is None:
        conn.execute(
            """UPDATE blind_trials SET state='failed', failure='Worker lease expired three times.',
            finished_at=now(), claim_token=NULL, lease_until=NULL
            WHERE state='running' AND lease_until<now() AND attempts>=3"""
        )
    return job


def finish_trial(conn, trial_id, claim_token, report, failure):
    state = "failed" if failure else "succeeded"
    payload = Jsonb(report) if report is not None else None
    return conn.execute(
        """UPDATE blind_trials SET state=%s, report=%s, failure=%s, finished_at=now(),
        lease_until=NULL, claim_token=NULL WHERE id=%s AND claim_token=%s AND state='running'
        RETURNING id""",
        (state, payload, failure, trial_id, claim_token),
    ).fetchone()


def reset_trial(conn, trial_id):
    """Restore a failed/interrupted trial for its original candidate.

    The occupation row survives, so retrying never consumes the blind batch a
    second time.
    """
    return conn.execute(
        """UPDATE blind_trials SET state='queued', attempts=0, claim_token=NULL,
        lease_until=NULL, report=NULL, failure=NULL, finished_at=NULL
        WHERE id=%s RETURNING id""", (trial_id,),
    ).fetchone()
