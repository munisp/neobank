BEGIN;
CREATE TABLE IF NOT EXISTS card_intents (
    scope text NOT NULL,
    auth_id text NOT NULL,
    state text NOT NULL CHECK (state IN ('reserving','pending','capturing','settled','reversing','charged_back')),
    details jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scope,auth_id)
);
CREATE INDEX IF NOT EXISTS card_recovery ON card_intents(scope,state,updated_at);
COMMIT;
