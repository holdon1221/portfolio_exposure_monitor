CREATE TABLE isin_map (
    isin TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    kind TEXT,
    venue TEXT,
    symbol TEXT,
    PRIMARY KEY (isin, recorded_at)
);
CREATE TRIGGER no_update_isin_map BEFORE UPDATE ON isin_map BEGIN SELECT RAISE(ABORT, 'append-only table isin_map'); END;
CREATE TRIGGER no_delete_isin_map BEFORE DELETE ON isin_map BEGIN SELECT RAISE(ABORT, 'append-only table isin_map'); END;
