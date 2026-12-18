import argparse
import logging
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from pydantic import ValidationError

from surveillance.database import WINDOW, connect, database_path, initialize, seed_demo, timestamp, utc_now, window_floor
from surveillance.ollama import selected_model
from surveillance.window_checks import check_window
from surveillance.window_review import review_windows

LOG = logging.getLogger("surveillance")


def run_due(path: Path, now: datetime, model: str) -> None:
    cutoff = window_floor(now)
    with closing(connect(path)) as connection:
        latest = connection.execute("SELECT MAX(window_start) FROM window_reports").fetchone()[0]
        start = datetime.fromisoformat(latest) + WINDOW if latest else cutoff - WINDOW
        while start < cutoff:
            check_window(connection, start)
            LOG.info("Checked window starting %s UTC", timestamp(start))
            start += WINDOW
        review_windows(connection, model)


def main() -> None:
    parser = argparse.ArgumentParser(description="Screen completed 10-minute SQLite trade windows.")
    parser.add_argument("--db", type=Path, default=database_path(), help="SQLite database path")
    parser.add_argument("--seed", action="store_true", help="Insert synthetic trades when the trade table is empty")
    parser.add_argument("--once", action="store_true", help="Check completed windows and exit")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    now = utc_now()
    model = selected_model()
    try:
        initialize(args.db)
        if args.seed:
            seeded = seed_demo(args.db, now)
            LOG.info("Seeded the demo window." if seeded else "The trades table already contains data.")
    except (OSError, sqlite3.Error) as error:
        parser.exit(1, f"Could not open the surveillance database: {error}\n")
    LOG.info("SQLite database %s", args.db.resolve())
    try:
        while True:
            try:
                run_due(args.db, now, model)
            except (sqlite3.Error, ValidationError) as error:
                if args.once:
                    parser.exit(1, f"Window check failed: {error}\n")
                LOG.error("Window check failed. The worker will retry. %s", error)
            if args.once:
                return
            next_check = window_floor(now) + WINDOW
            time.sleep(max(0, (next_check - utc_now()).total_seconds()))
            now = utc_now()
    except KeyboardInterrupt:
        LOG.info("Surveillance worker stopped.")


if __name__ == "__main__":
    main()
