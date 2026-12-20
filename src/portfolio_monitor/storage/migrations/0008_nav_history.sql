CREATE TABLE nav_history (
    bucket TEXT PRIMARY KEY,
    span_minutes INTEGER NOT NULL CHECK (span_minutes IN (1, 5)),
    open TEXT NOT NULL,
    high TEXT NOT NULL,
    low TEXT NOT NULL,
    close TEXT NOT NULL,
    first_at TEXT NOT NULL,
    last_at TEXT NOT NULL,
    samples INTEGER NOT NULL CHECK (samples > 0),
    quality TEXT NOT NULL CHECK (quality IN ('exact', 'proxy', 'stale'))
);

INSERT INTO nav_history (bucket, span_minutes, open, high, low, close, first_at, last_at, samples, quality)
SELECT p.minute, 1, p.nav_krw, p.nav_krw, p.nav_krw, p.nav_krw, p.minute, p.minute, 1, p.nav_quality
FROM portfolio_snapshots p
JOIN (SELECT minute, MAX(revision) AS revision FROM portfolio_snapshots GROUP BY minute) latest USING (minute, revision)
WHERE p.nav_krw IS NOT NULL AND p.nav_quality IN ('exact', 'proxy', 'stale');
