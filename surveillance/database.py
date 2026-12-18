import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from surveillance.core import RESULTS_DIR

WINDOW = timedelta(minutes=10)

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY,
    deal_id TEXT NOT NULL UNIQUE,
    login_id TEXT NOT NULL CHECK (length(trim(login_id)) > 0),
    position_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    action INTEGER NOT NULL CHECK (action IN (0, 1)),
    entry INTEGER NOT NULL CHECK (entry BETWEEN 0 AND 3),
    executed_at TEXT NOT NULL CHECK (executed_at IS strftime('%Y-%m-%d %H:%M:%f', executed_at)),
    lots TEXT NOT NULL CHECK (CAST(lots AS REAL) > 0),
    closed_lots TEXT NOT NULL DEFAULT '0' CHECK (CAST(closed_lots AS REAL) >= 0),
    price TEXT,
    contract_size TEXT
);
CREATE INDEX IF NOT EXISTS trades_time ON trades(executed_at);
CREATE INDEX IF NOT EXISTS trades_position ON trades(login_id, symbol, position_id, executed_at);

CREATE TABLE IF NOT EXISTS window_reports (
    window_start TEXT PRIMARY KEY,
    window_end TEXT NOT NULL,
    trade_count INTEGER NOT NULL,
    coverage_json TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    model_status TEXT NOT NULL DEFAULT 'pending' CHECK (model_status IN ('pending', 'unavailable', 'complete')),
    model_tag TEXT,
    model_digest TEXT,
    model_summary TEXT,
    model_error TEXT,
    reviewed_at TEXT
);

CREATE TABLE IF NOT EXISTS issues (
    issue_id TEXT PRIMARY KEY,
    window_start TEXT NOT NULL REFERENCES window_reports(window_start),
    rule TEXT NOT NULL,
    symbols TEXT NOT NULL,
    reason TEXT NOT NULL,
    facts_json TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    model_verdict TEXT CHECK (model_verdict IN ('matches', 'does_not_match', 'uncertain')),
    model_reason TEXT
);
CREATE INDEX IF NOT EXISTS issues_window ON issues(window_start);

CREATE TABLE IF NOT EXISTS issue_logins (
    issue_id TEXT NOT NULL REFERENCES issues(issue_id),
    login_id TEXT NOT NULL,
    PRIMARY KEY (issue_id, login_id)
);

CREATE VIEW IF NOT EXISTS offenders AS
SELECT l.login_id, i.rule AS broken_rule, i.symbols, i.reason, i.window_start,
       r.window_end, r.model_status, i.model_verdict, i.model_reason, i.issue_id
FROM issue_logins l
JOIN issues i ON i.issue_id = l.issue_id
JOIN window_reports r ON r.window_start = i.window_start;
"""


def database_path() -> Path:
    return Path(os.environ.get("SURVEILLANCE_DB", RESULTS_DIR / "trade_surveillance.sqlite3")).resolve()


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def timestamp(value: datetime) -> str:
    return value.isoformat(sep=" ", timespec="milliseconds")


def window_floor(value: datetime) -> datetime:
    return value.replace(minute=value.minute // 10 * 10, second=0, microsecond=0)


def connect(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    target = path.resolve().as_uri() + "?mode=ro" if readonly else str(path)
    connection = sqlite3.connect(target, uri=readonly, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def initialize(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(connect(path)) as connection:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.executescript(SCHEMA)


def seed_demo(path: Path, now: datetime) -> bool:
    """Insert one synthetic window into an empty trade table."""
    start = window_floor(now) - WINDOW
    fills = []

    def add(deal_id, login, position, symbol, action, entry, offset, lots="1", price=None, contract=None):
        fills.append((f"demo-{deal_id}", login, position, symbol, action, entry,
                      timestamp(start + timedelta(seconds=offset)), lots, lots if entry else "0", price, contract))

    for number, close in enumerate((30, 180, 340), start=1):
        position = f"short-{number}"
        add(f"{position}-open", "810001", position, "EURUSD", 0, 0, close - 60)
        add(f"{position}-close", "810001", position, "EURUSD", 1, 1, close)

    add("gold-spot", "810002", "spot-1", "XAUUSDm", 0, 0, 390, contract="100")
    add("gold-future", "810003", "future-1", "GC_12", 1, 0, 390.055, contract="100")
    add("fx-eurgbp", "810004", "fx-1", "EURGBP", 0, 0, 460, price="0.80", contract="100000")
    add("fx-eurusd", "810004", "fx-2", "EURUSD", 1, 0, 461, price="1.20", contract="100000")
    add("fx-gbpusd", "810004", "fx-3", "GBPUSD", 0, 0, 462, lots="0.80", price="1.50", contract="100000")
    add("clean-open", "810005", "clean-1", "USDJPY", 0, 0, 100)
    add("clean-close", "810005", "clean-1", "USDJPY", 1, 1, 420)

    with closing(connect(path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if connection.execute("SELECT 1 FROM trades LIMIT 1").fetchone():
            return False
        connection.executemany(
            """INSERT INTO trades
               (deal_id, login_id, position_id, symbol, action, entry, executed_at, lots, closed_lots, price, contract_size)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            fills,
        )
    return True
