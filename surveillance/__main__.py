import argparse
from pathlib import Path

from surveillance.core import RESULTS_DIR, ScalpingConfig, run_csv


def main() -> None:
    parser = argparse.ArgumentParser(description="Run MT5 CSV surveillance and save evidence locally.")
    parser.add_argument("csv", type=Path, nargs="?", default=Path("mt5_demo.csv"))
    parser.add_argument("--results", type=Path, default=RESULTS_DIR)
    parser.add_argument("--source-id", default="mt5-demo")
    parser.add_argument("--max-hold-seconds", type=int, default=120)
    parser.add_argument("--min-closes", type=int, default=3)
    parser.add_argument("--window-minutes", type=int, default=10)
    args = parser.parse_args()
    try:
        config = ScalpingConfig(
            max_hold_seconds=args.max_hold_seconds, min_closes=args.min_closes, window_minutes=args.window_minutes,
        )
        run = run_csv(args.csv, args.results, args.source_id, config)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Run failed: {error}\n")
    print(f"{run.row_counts['total']} CSV rows, {len(run.findings)} scalping findings, "
          f"{len(run.pattern_findings)} market and FX candidates")
    print(args.results / "runs" / f"{run.run_id}.json")


if __name__ == "__main__":
    main()
