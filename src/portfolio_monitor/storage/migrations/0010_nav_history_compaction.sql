CREATE TABLE nav_history_compacted (
    bucket TEXT NOT NULL,
    span_minutes INTEGER NOT NULL CHECK (span_minutes IN (1, 5)),
    open TEXT NOT NULL,
    high TEXT NOT NULL,
    low TEXT NOT NULL,
    close TEXT NOT NULL,
    first_at TEXT NOT NULL,
    last_at TEXT NOT NULL,
    samples INTEGER NOT NULL CHECK (samples > 0),
    quality TEXT NOT NULL CHECK (quality IN ('exact', 'proxy', 'stale')),
    usd_krw TEXT,
    usd_open TEXT,
    usd_high TEXT,
    usd_low TEXT,
    usd_close TEXT,
    usd_samples INTEGER NOT NULL DEFAULT 0 CHECK (usd_samples >= 0),
    usd_first_at TEXT,
    usd_last_at TEXT,
    usd_quality TEXT CHECK (usd_quality IS NULL OR usd_quality IN ('exact', 'proxy', 'stale')),
    minutes INTEGER CHECK (minutes IS NULL OR minutes BETWEEN 1 AND 31),
    PRIMARY KEY (bucket, span_minutes)
);

INSERT INTO nav_history_compacted (bucket, span_minutes, open, high, low, close, first_at, last_at, samples, quality,
    usd_krw, usd_open, usd_high, usd_low, usd_close, usd_samples, usd_first_at, usd_last_at, usd_quality)
SELECT bucket, span_minutes, open, high, low, close, first_at, last_at, samples, quality,
    usd_krw, usd_open, usd_high, usd_low, usd_close, usd_samples,
    CASE WHEN usd_samples > 0 THEN first_at END, CASE WHEN usd_samples > 0 THEN last_at END,
    CASE WHEN usd_samples > 0 THEN quality END
FROM nav_history;

DROP TABLE nav_history;

ALTER TABLE nav_history_compacted RENAME TO nav_history;

CREATE TABLE compacted_buckets (bucket TEXT PRIMARY KEY);

INSERT INTO compacted_buckets (bucket) SELECT bucket FROM nav_history WHERE span_minutes = 5;
