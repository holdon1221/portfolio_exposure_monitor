CREATE TABLE risk_series (
  series_id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('stock', 'fx')),
  venue TEXT NOT NULL,
  symbol TEXT NOT NULL,
  provider TEXT,
  convention TEXT,
  start_reached INTEGER NOT NULL DEFAULT 0 CHECK (start_reached IN (0, 1)),
  covered_through TEXT,
  changed_at TEXT,
  attempted_at TEXT NOT NULL,
  failures INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  UNIQUE (kind, venue, symbol)
);

CREATE TABLE risk_prices (
  series_id INTEGER NOT NULL REFERENCES risk_series,
  day TEXT NOT NULL,
  close TEXT NOT NULL,
  PRIMARY KEY (series_id, day)
) WITHOUT ROWID;

CREATE TABLE risk_inputs (
  sha256 TEXT PRIMARY KEY,
  recorded_at TEXT NOT NULL,
  payload BLOB NOT NULL
);

CREATE TABLE risk_estimates (
  estimate_id INTEGER PRIMARY KEY,
  instrument_id INTEGER NOT NULL REFERENCES instruments,
  horizon TEXT NOT NULL CHECK (horizon IN ('monthly', 'weekly')),
  window_end TEXT NOT NULL,
  revision INTEGER NOT NULL,
  recorded_at TEXT NOT NULL,
  version TEXT NOT NULL,
  inputs_sha256 TEXT NOT NULL,
  payload BLOB NOT NULL,
  UNIQUE (instrument_id, horizon, window_end, revision)
);

CREATE TABLE risk_days (
  day TEXT NOT NULL,
  account_key TEXT NOT NULL,
  minute TEXT NOT NULL,
  payload BLOB NOT NULL,
  PRIMARY KEY (day, account_key)
) WITHOUT ROWID;

CREATE TRIGGER no_update_risk_estimates BEFORE UPDATE ON risk_estimates BEGIN SELECT RAISE(ABORT, 'append-only table risk_estimates'); END;
CREATE TRIGGER no_delete_risk_estimates BEFORE DELETE ON risk_estimates BEGIN SELECT RAISE(ABORT, 'append-only table risk_estimates'); END;
CREATE TRIGGER no_update_risk_inputs BEFORE UPDATE ON risk_inputs BEGIN SELECT RAISE(ABORT, 'append-only table risk_inputs'); END;
CREATE TRIGGER no_delete_risk_inputs BEFORE DELETE ON risk_inputs BEGIN SELECT RAISE(ABORT, 'append-only table risk_inputs'); END;
