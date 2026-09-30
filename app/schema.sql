-- Reference data (reloaded from data/*.csv when the files change)
CREATE TABLE IF NOT EXISTS meta (key text PRIMARY KEY, value jsonb NOT NULL);

CREATE TABLE IF NOT EXISTS riders (
    rider_id text PRIMARY KEY,
    name     text NOT NULL,
    city     text NOT NULL
);

CREATE TABLE IF NOT EXISTS trips (
    trip_id     text PRIMARY KEY,
    rider_id    text NOT NULL,
    started_at  timestamptz NOT NULL,
    ist_date    date NOT NULL,
    status      text NOT NULL,
    distance_km numeric(10, 3) NOT NULL,
    surge       numeric(4, 2) NOT NULL,
    anomalies   text[] NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS trips_rider_day ON trips (rider_id, ist_date);

CREATE TABLE IF NOT EXISTS payout_lines (
    line_id     text PRIMARY KEY,
    payout_date date NOT NULL,
    rider_id    text NOT NULL,
    line_type   text NOT NULL,
    trip_id     text,
    amount      integer NOT NULL
);
CREATE INDEX IF NOT EXISTS payout_lines_rider_day ON payout_lines (rider_id, payout_date);

-- One row per vendor message id: the idempotency record for POST /messages.
CREATE TABLE IF NOT EXISTS messages (
    message_id  text PRIMARY KEY,
    rider_id    text NOT NULL,
    text        text NOT NULL,
    received_at timestamptz NOT NULL,
    status      text NOT NULL CHECK (status IN ('processing', 'done', 'error')),
    response    jsonb,
    attempts    integer NOT NULL DEFAULT 1,
    deliveries  integer NOT NULL DEFAULT 1,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS disputes (
    id                bigserial PRIMARY KEY,
    message_id        text NOT NULL UNIQUE REFERENCES messages (message_id),
    rider_id          text NOT NULL,
    received_at       timestamptz NOT NULL,
    received_ist_date date NOT NULL,
    text              text NOT NULL,
    intent            text,
    extraction        jsonb NOT NULL,
    llm_meta          jsonb,
    analysis          jsonb,
    facts             jsonb,
    reasons           text[] NOT NULL DEFAULT '{}',
    ops_flags         text[] NOT NULL DEFAULT '{}',
    outcome           text NOT NULL CHECK (outcome IN ('pay', 'needs_approval', 'explain', 'ask', 'escalate')),
    amount            integer NOT NULL DEFAULT 0 CHECK (amount >= 0),
    autopay           boolean NOT NULL DEFAULT false,
    reply             text NOT NULL,
    -- closed | pending_approval | rejected | paying | paid | payout_failed
    status            text NOT NULL,
    decided_by        text,
    decided_at        timestamptz,
    ops_note          text,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS disputes_rider_day ON disputes (rider_id, received_ist_date);
CREATE INDEX IF NOT EXISTS disputes_status ON disputes (status);

-- What each dispute compensates. At most one active claim per item: the DB-level guarantee
-- that a trip / incentive / penalty is never paid twice, whatever the application does.
CREATE TABLE IF NOT EXISTS claims (
    id         bigserial PRIMARY KEY,
    dispute_id bigint NOT NULL REFERENCES disputes (id),
    rider_id   text NOT NULL,
    item_key   text NOT NULL,
    amount     integer NOT NULL CHECK (amount > 0),
    status     text NOT NULL CHECK (status IN ('settled', 'pending', 'released')),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS claims_one_active_per_item ON claims (item_key) WHERE status <> 'released';
CREATE INDEX IF NOT EXISTS claims_rider ON claims (rider_id);

CREATE TABLE IF NOT EXISTS payouts (
    id                 bigserial PRIMARY KEY,
    dispute_id         bigint NOT NULL UNIQUE REFERENCES disputes (id),
    rider_id           text NOT NULL,
    amount             integer NOT NULL CHECK (amount BETWEEN 1 AND 10000),
    idempotency_key    text NOT NULL UNIQUE,
    reference          text NOT NULL UNIQUE,
    status             text NOT NULL CHECK (status IN ('pending', 'in_flight', 'paid', 'manual_review')),
    attempts           integer NOT NULL DEFAULT 0,
    next_attempt_at    timestamptz NOT NULL DEFAULT now(),
    payswift_payout_id text,
    last_error         text,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS payouts_due ON payouts (status, next_attempt_at);

-- Append-only trail of everything that happened, for the ops team.
CREATE TABLE IF NOT EXISTS audit_events (
    id         bigserial PRIMARY KEY,
    dispute_id bigint,
    message_id text,
    kind       text NOT NULL,
    data       jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS audit_dispute ON audit_events (dispute_id);
