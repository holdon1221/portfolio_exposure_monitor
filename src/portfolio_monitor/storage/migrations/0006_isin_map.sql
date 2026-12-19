CREATE TABLE isin_map (
    isin TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    venue TEXT NOT NULL,
    symbol TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
