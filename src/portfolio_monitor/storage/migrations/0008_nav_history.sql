CREATE TABLE nav_history (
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
    PRIMARY KEY (bucket, span_minutes)
);

INSERT INTO nav_history (bucket, span_minutes, open, high, low, close, first_at, last_at, samples, quality, usd_krw)
SELECT p.minute, 1, p.nav_krw, p.nav_krw, p.nav_krw, p.nav_krw, p.minute, p.minute, 1, p.nav_quality, p.usd_krw
FROM portfolio_snapshots p
JOIN (SELECT minute, MAX(revision) AS revision FROM portfolio_snapshots GROUP BY minute) latest USING (minute, revision)
WHERE p.nav_krw IS NOT NULL AND CAST(p.nav_krw AS REAL) != 0 AND p.nav_quality IN ('exact', 'proxy', 'stale');
