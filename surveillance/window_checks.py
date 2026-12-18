import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from surveillance.core import (
    FX_PATTERN, FX_TOLERANCE, GOLD_PATTERN, GOLD_TOLERANCE, PATTERN_WINDOW, Deal, ScalpingConfig,
    digest, evaluate_patterns, evaluate_scalping, fx_currency_flows,
)
from surveillance.database import WINDOW, timestamp, utc_now

SOURCE = "sqlite-poc"
SCALPING = "Short-hold scalping"
GOLD = "Cross-market gold offset"
FX = "FX triangular cycle"
SCALPING_CONFIG = ScalpingConfig()
MAX_PATTERN_SPAN_MS = PATTERN_WINDOW // timedelta(milliseconds=1)
RULES = {
    SCALPING: (
        f"At least {SCALPING_CONFIG.min_closes} simple round trips for the same account and symbol "
        f"close in the window, each with a hold of {SCALPING_CONFIG.max_hold_seconds} seconds or less."
    ),
    GOLD: (
        f"GC_12 and a configured spot gold symbol have opposite sides and the same trade phase, "
        f"with a time spread of at most {MAX_PATTERN_SPAN_MS} milliseconds and a reported size difference "
        f"of at most {GOLD_TOLERANCE * 100:g}% of the larger size."
    ),
    FX: (
        f"One account opens EURGBP, EURUSD and GBPUSD in offsetting directions within {MAX_PATTERN_SPAN_MS} "
        f"milliseconds, with each currency residual no larger than {FX_TOLERANCE * 100:g}% of that currency's largest leg."
    ),
}


@dataclass
class IssueEvidence:
    issue_id: str
    rule: str
    symbols: str
    reason: str
    facts: dict
    evidence: list[dict]


DEAL_COLUMNS = """
    t.id AS row, t.deal_id AS ticket, t.login_id AS account, t.deal_id AS "order",
    t.position_id AS position, t.symbol, t.action, t.entry, t.executed_at,
    t.lots, t.closed_lots, t.price, t.contract_size, NULL AS reason,
    NULL AS profit, NULL AS profit_raw, NULL AS commission, NULL AS swap, NULL AS fee
"""


def evidence_row(deal: Deal, hold_seconds: str | None = None) -> dict:
    return {
        "Login ID": deal.account, "Deal ID": deal.ticket, "Position": deal.position, "Symbol": deal.symbol,
        "Time (UTC)": timestamp(deal.executed_at), "Side": "Buy" if deal.action == 0 else "Sell",
        "Phase": "Open" if deal.entry == 0 else "Close", "Lots": str(deal.lots),
        "Price": str(deal.price) if deal.price is not None else None,
        "Hold (seconds)": hold_seconds,
    }


def check_window(connection: sqlite3.Connection, start: datetime) -> None:
    end = start + WINDOW
    start_text, end_text = timestamp(start), timestamp(end)
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        if connection.execute("SELECT 1 FROM window_reports WHERE window_start = ?", (start_text,)).fetchone():
            return

        deals = [Deal.model_validate(dict(row)) for row in connection.execute(
            f"SELECT {DEAL_COLUMNS} FROM trades t WHERE t.executed_at >= ? AND t.executed_at < ?",
            (start_text, end_text),
        )]
        # Read prior legs only for positions with a closing-type event in this window.
        fills = defaultdict(list)
        for row in connection.execute(f"""
            WITH closing_positions AS (
                SELECT DISTINCT login_id, symbol, position_id FROM trades
                WHERE executed_at >= ? AND executed_at < ? AND entry <> 0
            )
            SELECT {DEAL_COLUMNS} FROM closing_positions p
            JOIN trades t USING (login_id, symbol, position_id)
            WHERE t.executed_at < ?
        """, (start_text, end_text, end_text)):
            deal = Deal.model_validate(dict(row))
            fills[(deal.account, deal.symbol, deal.position)].append(deal)

        position_counts, _, scalps = evaluate_scalping(
            fills, set(), SOURCE, SCALPING_CONFIG, digest(SCALPING_CONFIG.model_dump()),
        )
        patterns, hits = evaluate_patterns(deals, SOURCE)
        coverage = {
            SCALPING: (
                f"{len(scalps)} match(es), {position_counts.get('simple round trips', 0)} eligible positions, "
                f"{sum(len(group) for group in fills.values()) - 2 * position_counts.get('simple round trips', 0)} "
                "fills in ineligible positions"
            ),
            GOLD: patterns[GOLD_PATTERN],
            FX: patterns[FX_PATTERN],
        }
        connection.execute(
            """INSERT INTO window_reports (window_start, window_end, trade_count, coverage_json, checked_at)
               VALUES (?, ?, ?, ?, ?)""",
            (start_text, end_text, len(deals), json.dumps(coverage), timestamp(utc_now())),
        )
        for scalp in scalps:
            longest_hold = max(trip.holding_seconds for trip in scalp.trades)
            issue = IssueEvidence(
                issue_id=scalp.key, rule=SCALPING, symbols=scalp.symbol,
                reason=f"{scalp.close_count} positions closed in {SCALPING_CONFIG.max_hold_seconds} seconds or less.",
                facts={
                    "same_login_and_symbol": True,
                    "eligible_short_closes_in_window": scalp.close_count,
                    "longest_hold_seconds": float(longest_hold),
                    "rule_checks": {
                        "same_login_and_symbol": True,
                        "minimum_close_count_met": scalp.close_count >= SCALPING_CONFIG.min_closes,
                        "holding_time_within_limit": longest_hold <= SCALPING_CONFIG.max_hold_seconds,
                    },
                },
                evidence=[evidence_row(deal, str(trip.holding_seconds))
                          for trip in scalp.trades for deal in (trip.opening, trip.closing)],
            )
            save_issue(connection, start_text, issue, {scalp.account})
        for hit in hits:
            gold = hit.pattern == GOLD_PATTERN
            rule = GOLD if gold else FX
            if gold:
                size_difference = hit.values["Reported size difference (%)"]
                measurements = {"reported_size_difference_percent": float(size_difference)}
                checks = {
                    "configured_gold_symbols": True,
                    "opposite_sides_and_same_phase": True,
                    "size_difference_within_tolerance": size_difference <= GOLD_TOLERANCE * 100,
                }
            else:
                residuals = fx_residual_percents(hit.evidence)
                measurements = {"currency_residual_percent_of_largest_leg": residuals}
                checks = {
                    "three_offsetting_opens_on_one_login": True,
                    "currency_residuals_within_tolerance": max(residuals.values()) <= float(FX_TOLERANCE * 100),
                }
            issue = IssueEvidence(
                issue_id=hit.key, rule=rule, symbols=", ".join(sorted({deal.symbol for deal in hit.evidence})),
                reason=(
                    f"Opposite gold fills in the same trade phase, {hit.span_ms:g} ms apart, "
                    f"with a {hit.values['Reported size difference (%)']:g}% reported size difference."
                    if gold else f"Three offsetting FX opens in {hit.span_ms / 1000:g} seconds "
                    "with currency residuals within tolerance."
                ),
                facts={
                    "symbols": [deal.symbol for deal in hit.evidence],
                    "sides": ["buy" if deal.action == 0 else "sell" for deal in hit.evidence],
                    "phases": ["open" if deal.entry == 0 else "close" for deal in hit.evidence],
                    "same_login": len(hit.accounts) == 1,
                    "time_spread_milliseconds": int(hit.span_ms),
                    **measurements,
                    "rule_checks": {**checks, "time_spread_within_limit": hit.span_ms <= MAX_PATTERN_SPAN_MS},
                },
                evidence=[evidence_row(deal) for deal in hit.evidence],
            )
            save_issue(connection, start_text, issue, hit.accounts)


def fx_residual_percents(deals: list[Deal]) -> dict[str, float]:
    # The FX detector has already established positive prices and contract sizes.
    flows = fx_currency_flows(deals)
    return {currency: float(abs(sum(legs)) / max(map(abs, legs)) * 100)
            for currency, legs in flows.items()}


def save_issue(connection: sqlite3.Connection, start: str, issue: IssueEvidence, logins: set[str]) -> None:
    connection.execute(
        """INSERT INTO issues (issue_id, window_start, rule, symbols, reason, facts_json, evidence_json)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (issue.issue_id, start, issue.rule, issue.symbols, issue.reason, json.dumps(issue.facts),
         json.dumps(issue.evidence)),
    )
    connection.executemany("INSERT INTO issue_logins (issue_id, login_id) VALUES (?, ?)",
                           [(issue.issue_id, login) for login in sorted(logins)])
