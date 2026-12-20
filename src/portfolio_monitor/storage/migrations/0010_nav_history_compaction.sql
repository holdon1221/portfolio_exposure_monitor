CREATE TABLE nav_history_compacted (
    bucket TEXT NOT NULL,
    span_minutes INTEGER NOT NULL CHECK (span_minutes IN (1, 5)),
    open TEXT,
    high TEXT,
    low TEXT,
    close TEXT,
    first_at TEXT,
    last_at TEXT,
    samples INTEGER NOT NULL CHECK (samples >= 0),
    quality TEXT CHECK (quality IS NULL OR quality IN ('exact', 'proxy', 'stale')),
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
    PRIMARY KEY (bucket, span_minutes),
    CHECK ((samples > 0 AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
            AND first_at IS NOT NULL AND last_at IS NOT NULL AND quality IS NOT NULL)
        OR (samples = 0 AND span_minutes = 5 AND open IS NULL AND minutes IS NULL AND usd_samples = 0))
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
