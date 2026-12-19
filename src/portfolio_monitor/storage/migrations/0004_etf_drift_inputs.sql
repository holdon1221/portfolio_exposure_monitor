ALTER TABLE etf_holdings ADD COLUMN price TEXT;
ALTER TABLE etf_holdings ADD COLUMN currency TEXT;
ALTER TABLE etf_versions ADD COLUMN nav_per_share TEXT;
ALTER TABLE etf_versions ADD COLUMN currency TEXT;
