CREATE TABLE match_reviews (
    id bigint PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    animal text NOT NULL REFERENCES animals(code),
    recommendations jsonb NOT NULL,
    training_rows integer NOT NULL CHECK (training_rows > 0),
    model_depth integer NOT NULL CHECK (model_depth > 0),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE placements (
    id bigint PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    animal text NOT NULL REFERENCES animals(code),
    home text NOT NULL REFERENCES foster_homes(code),
    review bigint NOT NULL REFERENCES match_reviews(id),
    status text NOT NULL DEFAULT 'offered'
        CHECK (status IN ('offered','accepted','handed_over','declined','returned')),
    home_confirmation text,
    offered_by text NOT NULL,
    accepted_at timestamptz,
    ended_at timestamptz
);

CREATE UNIQUE INDEX one_active_foster_placement
ON placements(animal) WHERE status IN ('offered','accepted','handed_over');

CREATE INDEX occupied_home_capacity ON placements(home) WHERE status IN ('accepted','handed_over');
