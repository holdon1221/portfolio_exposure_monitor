CREATE TABLE calendar_versions (
    version_id INTEGER PRIMARY KEY,
    market TEXT NOT NULL CHECK (market IN ('KR', 'US')),
    sessions TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE INDEX ix_calendar_versions ON calendar_versions (market, recorded_at);
CREATE TRIGGER no_update_calendar_versions BEFORE UPDATE ON calendar_versions BEGIN SELECT RAISE(ABORT, 'append-only table calendar_versions'); END;
CREATE TRIGGER no_delete_calendar_versions BEFORE DELETE ON calendar_versions BEGIN SELECT RAISE(ABORT, 'append-only table calendar_versions'); END;
