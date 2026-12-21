CREATE TABLE nav_history_checked (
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
        OR (samples = 0 AND span_minutes = 5 AND usd_samples = 0 AND minutes IS NULL
            AND open IS NULL AND high IS NULL AND low IS NULL AND close IS NULL
            AND first_at IS NULL AND last_at IS NULL AND quality IS NULL AND usd_krw IS NULL
            AND usd_open IS NULL AND usd_high IS NULL AND usd_low IS NULL AND usd_close IS NULL
            AND usd_first_at IS NULL AND usd_last_at IS NULL AND usd_quality IS NULL))
);

INSERT INTO nav_history_checked SELECT * FROM nav_history WHERE samples > 0;

INSERT INTO nav_history_checked (bucket, span_minutes, samples)
SELECT bucket, span_minutes, samples FROM nav_history WHERE samples = 0;

DROP TABLE nav_history;

ALTER TABLE nav_history_checked RENAME TO nav_history;
