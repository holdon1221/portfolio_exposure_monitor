CREATE TABLE product_versions (
    version_id INTEGER PRIMARY KEY,
    instrument_key TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    digest TEXT,
    entry TEXT
);
CREATE INDEX product_versions_key ON product_versions (instrument_key, recorded_at);
CREATE TRIGGER no_update_product_versions BEFORE UPDATE ON product_versions BEGIN SELECT RAISE(ABORT, 'append-only table product_versions'); END;
CREATE TRIGGER no_delete_product_versions BEFORE DELETE ON product_versions BEGIN SELECT RAISE(ABORT, 'append-only table product_versions'); END;
