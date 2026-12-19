CREATE TABLE accounts (
    account_id TEXT PRIMARY KEY,
    provider TEXT NOT NULL CHECK (provider IN ('okx', 'toss', 'kiwoom', 'shinhan', 'mirae')),
    account_type TEXT NOT NULL,
    label TEXT NOT NULL,
    parent_id TEXT REFERENCES accounts (account_id),
    ref_mask TEXT,
    ref_hash TEXT UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_at TEXT NOT NULL
);

CREATE TABLE instruments (
    instrument_id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    venue TEXT NOT NULL,
    symbol TEXT NOT NULL,
    isin TEXT UNIQUE,
    name TEXT,
    currency TEXT,
    underlying_id INTEGER REFERENCES instruments (instrument_id),
    contract_spec TEXT,
    resolution TEXT NOT NULL DEFAULT 'resolved' CHECK (resolution IN ('resolved', 'unresolved')),
    created_at TEXT NOT NULL,
    UNIQUE (kind, venue, symbol)
);

CREATE TABLE collection_runs (
    run_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts (account_id),
    scheduled_minute TEXT NOT NULL,
    attempt INTEGER NOT NULL CHECK (attempt >= 0),
    requested_at TEXT NOT NULL,
    source_at TEXT,
    received_at TEXT,
    observed_at TEXT,
    recorded_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok', 'failed', 'auth_failed', 'rate_limited', 'timeout', 'parse_failed', 'skipped_inflight')),
    error_code TEXT,
    UNIQUE (account_id, scheduled_minute, attempt),
    CHECK (status != 'ok' OR observed_at IS NOT NULL)
);
CREATE INDEX ix_runs_account_status ON collection_runs (account_id, status, observed_at);

CREATE TABLE raw_responses (
    raw_id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES collection_runs (run_id),
    endpoint TEXT NOT NULL,
    redacted_payload BLOB NOT NULL,
    sha256 TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    UNIQUE (run_id, endpoint, sha256)
);
CREATE INDEX ix_raw_recorded ON raw_responses (recorded_at);

CREATE TABLE account_snapshots (
    run_id TEXT PRIMARY KEY REFERENCES collection_runs (run_id),
    account_id TEXT NOT NULL REFERENCES accounts (account_id),
    observed_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    equity_reported TEXT,
    cash TEXT NOT NULL,
    cash_quality TEXT NOT NULL CHECK (cash_quality IN ('exact', 'proxy', 'missing')),
    unsettled TEXT,
    liabilities TEXT NOT NULL,
    nav_quality TEXT NOT NULL CHECK (nav_quality IN ('exact', 'proxy', 'indeterminate')),
    detail TEXT NOT NULL
);
CREATE INDEX ix_account_snapshots ON account_snapshots (account_id, observed_at);

CREATE TABLE position_snapshots (
    run_id TEXT NOT NULL REFERENCES account_snapshots (run_id),
    account_id TEXT NOT NULL REFERENCES accounts (account_id),
    position_key TEXT NOT NULL,
    instrument_id INTEGER NOT NULL REFERENCES instruments (instrument_id),
    quantity TEXT NOT NULL,
    currency TEXT,
    price TEXT,
    market_value TEXT,
    notional TEXT,
    margin TEXT,
    upnl TEXT,
    extra TEXT NOT NULL,
    PRIMARY KEY (run_id, position_key)
);
CREATE INDEX ix_position_instrument ON position_snapshots (instrument_id, run_id);

CREATE TABLE price_batches (
    batch_id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('price', 'fx')),
    source TEXT NOT NULL,
    received_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    payload BLOB NOT NULL,
    sha256 TEXT NOT NULL,
    UNIQUE (kind, source, received_at, sha256)
);
CREATE INDEX ix_price_batches ON price_batches (kind, received_at);

CREATE TABLE etf_metadata (
    instrument_id INTEGER PRIMARY KEY REFERENCES instruments (instrument_id),
    issuer TEXT,
    index_id TEXT,
    leverage TEXT,
    source_kind TEXT,
    source_ref TEXT,
    rebalance_rule TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE etf_versions (
    version_id INTEGER PRIMARY KEY,
    etf_id INTEGER NOT NULL REFERENCES instruments (instrument_id),
    as_of_date TEXT NOT NULL,
    effective_at TEXT NOT NULL,
    effective_basis TEXT NOT NULL CHECK (effective_basis IN ('source', 'rule')),
    published_at TEXT,
    retrieved_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    source_kind TEXT NOT NULL CHECK (source_kind IN ('issuer_full', 'pcf', 'index_proxy', 'partial')),
    source_url TEXT,
    sha256 TEXT NOT NULL,
    completeness TEXT NOT NULL CHECK (completeness IN ('complete', 'partial', 'failed')),
    coverage TEXT,
    fund_net_assets TEXT,
    shares_outstanding TEXT,
    supersedes_version_id INTEGER REFERENCES etf_versions (version_id),
    is_correction INTEGER NOT NULL DEFAULT 0 CHECK (is_correction IN (0, 1))
);
CREATE INDEX ix_etf_versions_asof ON etf_versions (etf_id, as_of_date, version_id);
CREATE INDEX ix_etf_versions_effective ON etf_versions (etf_id, effective_at, recorded_at);

CREATE TABLE etf_holdings (
    version_id INTEGER NOT NULL REFERENCES etf_versions (version_id),
    component_key TEXT NOT NULL,
    component_instrument_id INTEGER REFERENCES instruments (instrument_id),
    kind TEXT NOT NULL CHECK (kind IN ('security', 'derivative', 'cash', 'other')),
    quantity TEXT,
    weight TEXT,
    market_value TEXT,
    notional TEXT,
    raw_name TEXT,
    PRIMARY KEY (version_id, component_key)
);

CREATE TABLE etf_retrievals (
    retrieval_id INTEGER PRIMARY KEY,
    etf_id INTEGER NOT NULL REFERENCES instruments (instrument_id),
    retrieved_at TEXT NOT NULL,
    as_of_date TEXT,
    sha256 TEXT,
    version_id INTEGER REFERENCES etf_versions (version_id),
    status TEXT NOT NULL
);

CREATE TABLE rebalance_events (
    event_id INTEGER PRIMARY KEY,
    subject_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('scheduled', 'unscheduled')),
    scheduled_at_estimate TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (subject_id, kind, scheduled_at_estimate)
);

CREATE TABLE rebalance_observations (
    observation_id INTEGER PRIMARY KEY,
    event_id INTEGER NOT NULL REFERENCES rebalance_events (event_id),
    observed_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    announced_at TEXT,
    effective_at TEXT,
    announced_changes TEXT,
    source_url TEXT,
    evidence TEXT NOT NULL
);

CREATE TABLE classifications (
    classification_id INTEGER PRIMARY KEY,
    instrument_id INTEGER NOT NULL REFERENCES instruments (instrument_id),
    taxonomy_version TEXT NOT NULL,
    asset_class TEXT NOT NULL,
    sector TEXT,
    industry_group TEXT,
    industry TEXT,
    sub_industry TEXT,
    themes TEXT NOT NULL,
    source TEXT NOT NULL,
    evidence TEXT NOT NULL,
    confidence TEXT NOT NULL,
    valid_from TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE INDEX ix_classifications ON classifications (instrument_id, valid_from, recorded_at);

CREATE TABLE reclassification_queue (
    instrument_id INTEGER PRIMARY KEY REFERENCES instruments (instrument_id),
    reason TEXT NOT NULL,
    first_at TEXT NOT NULL,
    last_attempt_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE portfolio_snapshots (
    snapshot_id INTEGER PRIMARY KEY,
    minute TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision >= 0),
    kind TEXT NOT NULL CHECK (kind IN ('timely', 'late', 'restatement')),
    valuation_at TEXT NOT NULL,
    knowledge_at TEXT NOT NULL,
    computed_at TEXT NOT NULL,
    inputs_sha256 TEXT NOT NULL,
    nav_krw TEXT,
    usd_krw TEXT,
    nav_quality TEXT NOT NULL,
    cash TEXT,
    stablecoins TEXT,
    long TEXT,
    short TEXT,
    net TEXT,
    gross TEXT,
    completeness TEXT NOT NULL CHECK (completeness IN ('complete', 'partial')),
    missing_accounts TEXT NOT NULL,
    stale_sources TEXT NOT NULL,
    calculation_version TEXT NOT NULL,
    UNIQUE (minute, revision)
);

CREATE TABLE snapshot_inputs (
    snapshot_id INTEGER NOT NULL REFERENCES portfolio_snapshots (snapshot_id),
    input_kind TEXT NOT NULL,
    input_ref TEXT NOT NULL,
    PRIMARY KEY (snapshot_id, input_kind, input_ref)
);

CREATE TABLE exposure_snapshots (
    snapshot_id INTEGER NOT NULL REFERENCES portfolio_snapshots (snapshot_id),
    account_key TEXT NOT NULL,
    payload BLOB NOT NULL,
    PRIMARY KEY (snapshot_id, account_key)
);

CREATE TABLE cash_flows (
    flow_id INTEGER PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts (account_id),
    external_id TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    amount TEXT NOT NULL,
    currency TEXT NOT NULL,
    kind TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    UNIQUE (account_id, external_id)
);

CREATE TABLE transfer_legs (
    flow_id INTEGER PRIMARY KEY REFERENCES cash_flows (flow_id),
    transfer_group TEXT NOT NULL,
    matched_at TEXT NOT NULL
);
CREATE INDEX ix_transfer_group ON transfer_legs (transfer_group);

CREATE TABLE collection_gaps (
    from_minute TEXT NOT NULL PRIMARY KEY,
    to_minute TEXT NOT NULL,
    reason TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    CHECK (to_minute >= from_minute)
);

CREATE TABLE alerts (
    alert_key TEXT PRIMARY KEY,
    severity TEXT NOT NULL,
    message TEXT NOT NULL,
    first_at TEXT NOT NULL,
    last_at TEXT NOT NULL,
    count INTEGER NOT NULL,
    resolved_at TEXT
);

CREATE TABLE heartbeats (
    component TEXT PRIMARY KEY,
    at TEXT NOT NULL,
    detail TEXT
);

CREATE TRIGGER account_snapshot_matches_run BEFORE INSERT ON account_snapshots
WHEN NOT EXISTS (SELECT 1 FROM collection_runs r WHERE r.run_id = NEW.run_id AND r.account_id = NEW.account_id AND r.status = 'ok')
BEGIN SELECT RAISE(ABORT, 'account snapshot requires a successful run of the same account'); END;
CREATE TRIGGER position_matches_snapshot BEFORE INSERT ON position_snapshots
WHEN NOT EXISTS (SELECT 1 FROM account_snapshots s WHERE s.run_id = NEW.run_id AND s.account_id = NEW.account_id)
BEGIN SELECT RAISE(ABORT, 'position requires an account snapshot of the same account'); END;
CREATE TRIGGER no_update_raw_responses BEFORE UPDATE ON raw_responses BEGIN SELECT RAISE(ABORT, 'append-only table raw_responses'); END;
CREATE TRIGGER raw_retention_only BEFORE DELETE ON raw_responses
WHEN substr(OLD.recorded_at, 1, 19) >= strftime('%Y-%m-%dT%H:%M:%S', 'now', '-90 days')
BEGIN SELECT RAISE(ABORT, 'raw responses can only be deleted after 90 days'); END;
CREATE TRIGGER no_update_collection_runs BEFORE UPDATE ON collection_runs BEGIN SELECT RAISE(ABORT, 'append-only table collection_runs'); END;
CREATE TRIGGER no_delete_collection_runs BEFORE DELETE ON collection_runs BEGIN SELECT RAISE(ABORT, 'append-only table collection_runs'); END;
CREATE TRIGGER no_update_account_snapshots BEFORE UPDATE ON account_snapshots BEGIN SELECT RAISE(ABORT, 'append-only table account_snapshots'); END;
CREATE TRIGGER no_delete_account_snapshots BEFORE DELETE ON account_snapshots BEGIN SELECT RAISE(ABORT, 'append-only table account_snapshots'); END;
CREATE TRIGGER no_update_position_snapshots BEFORE UPDATE ON position_snapshots BEGIN SELECT RAISE(ABORT, 'append-only table position_snapshots'); END;
CREATE TRIGGER no_delete_position_snapshots BEFORE DELETE ON position_snapshots BEGIN SELECT RAISE(ABORT, 'append-only table position_snapshots'); END;
CREATE TRIGGER no_update_price_batches BEFORE UPDATE ON price_batches BEGIN SELECT RAISE(ABORT, 'append-only table price_batches'); END;
CREATE TRIGGER no_delete_price_batches BEFORE DELETE ON price_batches BEGIN SELECT RAISE(ABORT, 'append-only table price_batches'); END;
CREATE TRIGGER no_update_etf_versions BEFORE UPDATE ON etf_versions BEGIN SELECT RAISE(ABORT, 'append-only table etf_versions'); END;
CREATE TRIGGER no_delete_etf_versions BEFORE DELETE ON etf_versions BEGIN SELECT RAISE(ABORT, 'append-only table etf_versions'); END;
CREATE TRIGGER no_update_etf_holdings BEFORE UPDATE ON etf_holdings BEGIN SELECT RAISE(ABORT, 'append-only table etf_holdings'); END;
CREATE TRIGGER no_delete_etf_holdings BEFORE DELETE ON etf_holdings BEGIN SELECT RAISE(ABORT, 'append-only table etf_holdings'); END;
CREATE TRIGGER no_update_etf_retrievals BEFORE UPDATE ON etf_retrievals BEGIN SELECT RAISE(ABORT, 'append-only table etf_retrievals'); END;
CREATE TRIGGER no_delete_etf_retrievals BEFORE DELETE ON etf_retrievals BEGIN SELECT RAISE(ABORT, 'append-only table etf_retrievals'); END;
CREATE TRIGGER no_update_rebalance_observations BEFORE UPDATE ON rebalance_observations BEGIN SELECT RAISE(ABORT, 'append-only table rebalance_observations'); END;
CREATE TRIGGER no_delete_rebalance_observations BEFORE DELETE ON rebalance_observations BEGIN SELECT RAISE(ABORT, 'append-only table rebalance_observations'); END;
CREATE TRIGGER no_update_classifications BEFORE UPDATE ON classifications BEGIN SELECT RAISE(ABORT, 'append-only table classifications'); END;
CREATE TRIGGER no_delete_classifications BEFORE DELETE ON classifications BEGIN SELECT RAISE(ABORT, 'append-only table classifications'); END;
CREATE TRIGGER no_update_portfolio_snapshots BEFORE UPDATE ON portfolio_snapshots BEGIN SELECT RAISE(ABORT, 'append-only table portfolio_snapshots'); END;
CREATE TRIGGER no_delete_portfolio_snapshots BEFORE DELETE ON portfolio_snapshots BEGIN SELECT RAISE(ABORT, 'append-only table portfolio_snapshots'); END;
CREATE TRIGGER no_update_snapshot_inputs BEFORE UPDATE ON snapshot_inputs BEGIN SELECT RAISE(ABORT, 'append-only table snapshot_inputs'); END;
CREATE TRIGGER no_delete_snapshot_inputs BEFORE DELETE ON snapshot_inputs BEGIN SELECT RAISE(ABORT, 'append-only table snapshot_inputs'); END;
CREATE TRIGGER no_update_exposure_snapshots BEFORE UPDATE ON exposure_snapshots BEGIN SELECT RAISE(ABORT, 'append-only table exposure_snapshots'); END;
CREATE TRIGGER no_delete_exposure_snapshots BEFORE DELETE ON exposure_snapshots BEGIN SELECT RAISE(ABORT, 'append-only table exposure_snapshots'); END;
CREATE TRIGGER no_update_cash_flows BEFORE UPDATE ON cash_flows BEGIN SELECT RAISE(ABORT, 'append-only table cash_flows'); END;
CREATE TRIGGER no_delete_cash_flows BEFORE DELETE ON cash_flows BEGIN SELECT RAISE(ABORT, 'append-only table cash_flows'); END;
CREATE TRIGGER no_update_transfer_legs BEFORE UPDATE ON transfer_legs BEGIN SELECT RAISE(ABORT, 'append-only table transfer_legs'); END;
CREATE TRIGGER no_delete_transfer_legs BEFORE DELETE ON transfer_legs BEGIN SELECT RAISE(ABORT, 'append-only table transfer_legs'); END;
CREATE TRIGGER no_update_collection_gaps BEFORE UPDATE ON collection_gaps BEGIN SELECT RAISE(ABORT, 'append-only table collection_gaps'); END;
CREATE TRIGGER no_delete_collection_gaps BEFORE DELETE ON collection_gaps BEGIN SELECT RAISE(ABORT, 'append-only table collection_gaps'); END;
