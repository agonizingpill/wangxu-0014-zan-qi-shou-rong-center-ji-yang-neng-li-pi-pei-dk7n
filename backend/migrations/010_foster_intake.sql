CREATE TABLE animals (
    code text PRIMARY KEY,
    species text NOT NULL CHECK (species IN ('cat', 'dog')),
    weight_kg double precision NOT NULL CHECK (weight_kg > 0),
    quiet_days integer NOT NULL CHECK (quiet_days >= 0),
    needs_isolation boolean NOT NULL,
    arrived_on date NOT NULL,
    status text NOT NULL DEFAULT 'available' CHECK (status IN ('available','reserved','fostered'))
);

CREATE TABLE foster_homes (
    code text PRIMARY KEY,
    species text NOT NULL CHECK (species IN ('cat', 'dog')),
    max_weight_kg double precision NOT NULL CHECK (max_weight_kg > 0),
    quiet_days integer NOT NULL CHECK (quiet_days >= 0),
    isolation_room boolean NOT NULL,
    capacity integer NOT NULL CHECK (capacity BETWEEN 1 AND 8),
    active boolean NOT NULL DEFAULT true
);

CREATE TABLE placement_examples (
    code text PRIMARY KEY,
    species text NOT NULL CHECK (species IN ('cat','dog')),
    weight_kg double precision NOT NULL CHECK (weight_kg > 0),
    weight_limit double precision NOT NULL CHECK (weight_limit > 0),
    quiet_needed integer NOT NULL CHECK (quiet_needed >= 0),
    quiet_offered integer NOT NULL CHECK (quiet_offered >= 0),
    isolation_required boolean NOT NULL,
    isolation_offered boolean NOT NULL,
    completed boolean NOT NULL
);
