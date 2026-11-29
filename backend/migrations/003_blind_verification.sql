-- Sealed blind batches: the reviewer stores confirmed fault labels before any
-- candidate can read them. The checksum covers rows plus labels, so renaming a
-- batch cannot turn an occupied blind sample into a "new" one.
CREATE TABLE blind_batches (
    id uuid PRIMARY KEY,
    name text NOT NULL UNIQUE,
    checksum char(64) NOT NULL UNIQUE,
    rows jsonb NOT NULL CHECK (jsonb_typeof(rows) = 'array'),
    fault_ids jsonb NOT NULL CHECK (jsonb_typeof(fault_ids) = 'array'),
    row_count integer NOT NULL CHECK (row_count BETWEEN 1 AND 5000),
    fault_count integer NOT NULL CHECK (fault_count BETWEEN 1 AND 5000),
    CHECK (fault_count <= row_count),
    sealed_by uuid NOT NULL REFERENCES users(id),
    sealed_at timestamptz NOT NULL DEFAULT now()
);

-- Each row binds one candidate (a training run) to one sealed blind batch.
-- The two UNIQUE constraints are the arbitration rules:
--   * candidate_run_id: a candidate opens at most one blind envelope;
--   * blind_checksum: the first candidate whose commit succeeds occupies the
--     physical blind sample, even when two candidates open concurrently.
CREATE TABLE blind_trials (
    id uuid PRIMARY KEY,
    candidate_run_id uuid NOT NULL UNIQUE REFERENCES runs(id),
    blind_batch_id uuid NOT NULL REFERENCES blind_batches(id),
    blind_checksum char(64) NOT NULL UNIQUE,
    state text NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued','running','succeeded','failed')),
    attempts integer NOT NULL DEFAULT 0,
    claim_token uuid,
    lease_until timestamptz,
    report jsonb,
    failure text,
    created_by uuid NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    CHECK ((state='running') = (lease_until IS NOT NULL AND claim_token IS NOT NULL)),
    CHECK ((state='succeeded') = (report IS NOT NULL)),
    CHECK ((state='failed') = (failure IS NOT NULL)),
    CHECK ((state IN ('succeeded','failed')) = (finished_at IS NOT NULL))
);

CREATE INDEX blind_batches_recent ON blind_batches (sealed_at DESC, id DESC);
CREATE INDEX blind_trials_dispatch ON blind_trials (state, created_at, id)
    WHERE state IN ('queued','running');
CREATE INDEX blind_trials_candidate ON blind_trials (candidate_run_id);
