-- Shift-handoff batch planning: one deterministic batch per input fingerprint,
-- per-animal dispositions (assigned bed or explicit reason) and recovery audits.

CREATE TABLE handoff_batches (
    batch_id text PRIMARY KEY,
    fingerprint text NOT NULL,
    params jsonb NOT NULL DEFAULT '{}'::jsonb,
    status text NOT NULL DEFAULT 'running'
        CHECK (status IN ('running', 'interrupted', 'succeeded', 'failed')),
    source text NOT NULL DEFAULT 'database',
    actor text,
    cursor integer NOT NULL DEFAULT 0,
    checkpoint jsonb,
    summary jsonb,
    manifest jsonb,
    error text,
    animals_total integer NOT NULL DEFAULT 0,
    assigned integer NOT NULL DEFAULT 0,
    unassigned integer NOT NULL DEFAULT 0,
    distinct_homes_used integer NOT NULL DEFAULT 0,
    predicted_successes double precision,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz
);

CREATE INDEX handoff_batches_updated ON handoff_batches(updated_at DESC);

CREATE TABLE handoff_batch_items (
    batch_id text NOT NULL REFERENCES handoff_batches(batch_id) ON DELETE CASCADE,
    seq integer NOT NULL,
    animal_code text NOT NULL,
    species text NOT NULL CHECK (species IN ('cat', 'dog')),
    disposition text NOT NULL CHECK (disposition IN ('assigned', 'unassigned')),
    home_code text,
    bed_code text,
    probability double precision,
    reason_code text,
    reason text,
    allocation_seq integer,
    eligible_home_count integer NOT NULL DEFAULT 0,
    detail jsonb NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (batch_id, animal_code)
);

CREATE INDEX handoff_batch_items_seq ON handoff_batch_items(batch_id, seq);
CREATE INDEX handoff_batch_items_home ON handoff_batch_items(batch_id, home_code)
    WHERE disposition = 'assigned';

CREATE TABLE handoff_reconciliations (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    batch_id text NOT NULL REFERENCES handoff_batches(batch_id) ON DELETE CASCADE,
    report jsonb NOT NULL,
    predicted_successes double precision NOT NULL,
    actual_completed integer NOT NULL,
    ratio double precision,
    within_guard boolean NOT NULL,
    actor text,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX handoff_reconciliations_batch ON handoff_reconciliations(batch_id, id);
