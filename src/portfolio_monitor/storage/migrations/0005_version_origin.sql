ALTER TABLE etf_versions ADD COLUMN origin TEXT NOT NULL DEFAULT 'manual';
ALTER TABLE etf_versions ADD COLUMN index_id TEXT;
