ALTER TABLE etf_holdings ADD COLUMN price TEXT;
ALTER TABLE etf_holdings ADD COLUMN currency TEXT;
ALTER TABLE etf_holdings ADD COLUMN fx_rate TEXT;
ALTER TABLE etf_versions ADD COLUMN fund_close TEXT;
ALTER TABLE etf_versions ADD COLUMN currency TEXT;
ALTER TABLE etf_versions ADD COLUMN multiple TEXT;
