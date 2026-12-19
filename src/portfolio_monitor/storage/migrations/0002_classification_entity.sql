ALTER TABLE classifications ADD COLUMN entity TEXT;
ALTER TABLE classifications ADD COLUMN fund INTEGER NOT NULL DEFAULT 0 CHECK (fund IN (0, 1));
CREATE INDEX ix_reclassification_attempt ON reclassification_queue (last_attempt_at);
