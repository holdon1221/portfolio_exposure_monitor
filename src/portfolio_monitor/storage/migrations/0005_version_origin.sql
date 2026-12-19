ALTER TABLE etf_versions ADD COLUMN origin TEXT NOT NULL DEFAULT 'manual';
ALTER TABLE etf_versions ADD COLUMN index_id TEXT;
DROP TRIGGER no_update_etf_versions;
UPDATE etf_versions SET origin = 'sec' WHERE source_url LIKE 'https://www.sec.gov/Archives/%';
UPDATE etf_versions SET index_id = (SELECT index_id FROM etf_metadata m WHERE m.instrument_id = etf_versions.etf_id);
CREATE TRIGGER no_update_etf_versions BEFORE UPDATE ON etf_versions BEGIN SELECT RAISE(ABORT, 'append-only table etf_versions'); END;
