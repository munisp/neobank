BEGIN;
CREATE TABLE IF NOT EXISTS rail_intents (
 scope text NOT NULL, operation text NOT NULL, key_hash text NOT NULL,
 request_hash text NOT NULL, transfer_base text NOT NULL UNIQUE,
 state text NOT NULL DEFAULT 'claimed' CHECK(state IN ('claimed','dispatching','confirmed','rejected')),
 legs jsonb, result jsonb, updated_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(scope,operation,key_hash),
 CHECK ((state IN ('confirmed','rejected')) = (result IS NOT NULL)),
 CHECK ((state IN ('dispatching','confirmed')) = (legs IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS rail_unresolved ON rail_intents(updated_at)
 WHERE state IN ('claimed','dispatching');
COMMIT;
