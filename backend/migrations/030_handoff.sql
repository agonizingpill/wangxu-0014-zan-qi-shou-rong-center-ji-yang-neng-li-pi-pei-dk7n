CREATE TABLE handoff_receipts (
    placement bigint PRIMARY KEY REFERENCES placements(id),
    crate_seal text UNIQUE NOT NULL,
    center_witness text NOT NULL,
    home_witness text NOT NULL,
    handed_over_at timestamptz NOT NULL DEFAULT now(),
    CHECK (center_witness <> home_witness)
);

CREATE TABLE foster_returns (
    placement bigint PRIMARY KEY REFERENCES placements(id),
    condition_note text NOT NULL,
    received_by text NOT NULL,
    returned_at timestamptz NOT NULL DEFAULT now()
);
