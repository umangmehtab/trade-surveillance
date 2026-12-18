import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import tempfile
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from itertools import chain
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, ValidationError, field_validator

RESULTS_DIR = Path(".surveillance")
MAPPING_VERSION = "mt5-demo-v1"
RULE_ID = "scalping"
RULE_VERSION = 1
UNAVAILABLE_RULES = {
    "MCX–COMEX arbitrage": "Contract, FX and account mappings need RMS approval.",
    "Ratio trading": "Instrument pairs, ratio basis and tolerances need RMS approval.",
    "HFT / execution bursts": "Deal timing is available. Order latency needs order events and expectancy needs verified net P&L.",
    "Wash trading / self-match": "MT5 close-by can be reviewed as an execution pattern. Self-match verification needs counterparty or matching data.",
    "Stop-out clustering": "Requires broker-confirmed stop-out reason codes and an approved account-count threshold.",
    "Spoofing / layering": "Requires order submissions, changes and cancellations with fill links.",
    "Position concentration": "Requires an approved scope and volume denominator.",
}
GOLD_SYMBOLS = {"XAUUSDm", "XAUUSD!", "XAUUSD.u"}
FX_SYMBOLS = ("EURGBP", "EURUSD", "GBPUSD")
GOLD_PATTERN = "Cross-market gold candidate"
FX_PATTERN = "FX triangular cycle candidate"
PATTERN_WINDOW = timedelta(seconds=10)
GOLD_TOLERANCE = Decimal("0.10")
FX_TOLERANCE = Decimal("0.01")


class ScalpingConfig(BaseModel):
    max_hold_seconds: int = Field(default=120, gt=0)
    min_closes: int = Field(default=3, gt=0)
    window_minutes: int = Field(default=10, gt=0, le=1440)


class Deal(BaseModel):
    row: int
    ticket: str = Field(min_length=1)
    account: str = Field(min_length=1)
    order: str
    position: str
    symbol: str
    action: int
    entry: int
    reason: int | None
    executed_at: datetime
    lots: Decimal = Field(ge=0, allow_inf_nan=False)
    closed_lots: Decimal = Field(ge=0, allow_inf_nan=False)
    price: Decimal | None = Field(allow_inf_nan=False)
    profit: Decimal | None = Field(allow_inf_nan=False)
    profit_raw: Decimal | None = Field(allow_inf_nan=False)
    commission: Decimal | None = Field(allow_inf_nan=False)
    swap: Decimal | None = Field(allow_inf_nan=False)
    fee: Decimal | None = Field(allow_inf_nan=False)
    contract_size: Decimal | None = Field(default=None, allow_inf_nan=False)

    @field_validator("executed_at")
    @classmethod
    def validate_local_time(cls, value: datetime) -> datetime:
        if value.tzinfo is not None:
            raise ValueError("expected source-local time without a UTC offset")
        return value


class RoundTrip(BaseModel):
    evidence_id: str
    position: str
    holding_seconds: Decimal
    opening: Deal
    closing: Deal


class Finding(BaseModel):
    key: str
    evidence_revision: str
    account: str
    symbol: str
    window_start: datetime
    window_end: datetime
    trades: list[RoundTrip]

    @property
    def close_count(self) -> int:
        return len(self.trades)


class Issue(BaseModel):
    row: int
    category: Literal["invalid", "duplicate", "excluded"]
    reason: str


class PatternFinding(BaseModel):
    key: str
    pattern: str
    evidence: list[Deal]
    span_ms: Decimal
    values: dict[str, Decimal]

    @property
    def accounts(self) -> set[str]:
        return {deal.account for deal in self.evidence}


class SourceFieldError(ValueError):
    pass


class RunResult(BaseModel):
    run_id: str
    created_at: datetime
    source_id: str
    file_name: str
    file_sha256: str
    mapping_version: str = MAPPING_VERSION
    rule_version: int = RULE_VERSION
    status: Literal["completed"] = "completed"
    config: ScalpingConfig
    config_hash: str
    row_counts: dict[str, int]
    position_counts: dict[str, int]
    rule_outcomes: dict[str, int]
    unavailable_rules: dict[str, str]
    issues: list[Issue]
    findings: list[Finding]
    pattern_coverage: dict[str, str] = Field(default_factory=dict)
    pattern_findings: list[PatternFinding] = Field(default_factory=list)


REQUIRED_COLUMNS = {
    "Deal", "Login", "Order", "PositionID", "Symbol", "Action", "Entry", "Time",
    "TimeMsc", "VolumeExt", "Volume", "VolumeClosedExt", "VolumeClosed",
}
LOCAL_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?")


def digest(value: object) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(data.encode()).hexdigest()


def write_json(path: Path, value: BaseModel) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temp:
        temporary_path = Path(temp.name)
        try:
            temp.write(value.model_dump_json(indent=2))
            temp.flush()
            os.replace(temporary_path, path)
        finally:
            temporary_path.unlink(missing_ok=True)


def get_account_key(root: Path) -> bytes:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / "account.key"
    try:
        return path.read_bytes()
    except FileNotFoundError:
        with tempfile.NamedTemporaryFile(dir=root) as temp:
            temp.write(secrets.token_bytes(32))
            temp.flush()
            try:
                os.link(temp.name, path)
            except FileExistsError:
                pass
        return path.read_bytes()


def account_pseudonym(source_id: str, login: str, account_key: bytes) -> str:
    message = json.dumps([source_id, login], ensure_ascii=False).encode()
    return "Account " + hmac.new(account_key, message, "sha256").hexdigest()[:12]


def scaled_lots(row: dict[str, str], extended: str, standard: str) -> Decimal:
    extended_lots = Decimal(int(row[extended])) / 100_000_000
    standard_lots = Decimal(int(row[standard])) / 10_000
    if standard_lots != extended_lots:
        raise SourceFieldError(f"{extended} and {standard} disagree at the documented scales")
    return extended_lots


def normalize(row: dict[str, str], row_number: int, pseudonym: str) -> Deal:
    if not all(LOCAL_TIMESTAMP.fullmatch(row[field]) for field in ("Time", "TimeMsc")):
        raise SourceFieldError("Time and TimeMsc must contain a source-local date and time")
    timestamp = datetime.fromisoformat(row["TimeMsc"])
    if timestamp.replace(microsecond=0) != datetime.fromisoformat(row["Time"]):
        raise SourceFieldError("Time and TimeMsc disagree")
    deal = Deal(
        row=row_number, ticket=row["Deal"], account=pseudonym, order=row["Order"],
        position=row["PositionID"], symbol=row["Symbol"], action=row["Action"],
        entry=row["Entry"], reason=row.get("Reason") or None, executed_at=timestamp,
        lots=scaled_lots(row, "VolumeExt", "Volume"),
        closed_lots=scaled_lots(row, "VolumeClosedExt", "VolumeClosed"),
        price=row.get("Price") or None, profit=row.get("Profit") or None,
        profit_raw=row.get("ProfitRaw") or None, commission=row.get("Commission") or None,
        swap=row.get("Storage") or None, fee=row.get("Fee") or None,
        contract_size=row.get("ContractSize") or None,
    )
    if deal.action in (0, 1) and (not deal.symbol or not deal.position or deal.position == "0"):
        raise SourceFieldError("trade row needs a symbol and position ID")
    return deal


def read_deals(data: bytes, source_id: str, account_key: bytes):
    reader = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    try:
        header = next(reader, [])
    except csv.Error as error:
        raise ValueError("malformed CSV header") from error
    missing = REQUIRED_COLUMNS.difference(header)
    if missing:
        raise ValueError("missing CSV columns: " + ", ".join(sorted(missing)))
    if len(set(header)) != len(header):
        raise ValueError("duplicate CSV column names")
    by_ticket = defaultdict(list)
    issues = []
    position_gaps = set()
    row_count = 0

    def account(login: str) -> str:
        return account_pseudonym(source_id, login, account_key)

    def mark_gap(values: dict[str, str]) -> None:
        if values.get("Login") and values.get("PositionID") not in (None, "", "0"):
            position_gaps.add((account(values["Login"]), values["Symbol"], values["PositionID"]))

    while True:
        line = reader.line_num + 1
        try:
            cells = next(reader)
        except StopIteration:
            break
        except csv.Error:
            row_count += 1
            issues.append(Issue(row=line, category="invalid", reason="malformed CSV record"))
            continue
        row_count += 1
        if len(cells) != len(header):
            issues.append(Issue(row=line, category="invalid", reason="unexpected column count"))
            continue
        values = dict(zip(header, (cell.strip() for cell in cells)))
        if not values["Deal"] or not values["Login"]:
            issues.append(Issue(row=line, category="invalid", reason="missing deal ticket or account"))
            mark_gap(values)
            continue
        by_ticket[values["Deal"]].append((line, values))

    positions = defaultdict(list)
    processed = 0
    for copies in by_ticket.values():
        line, first = copies[0]
        if any(row != first for _, row in copies[1:]):
            for conflict_line, row in copies:
                issues.append(Issue(row=conflict_line, category="invalid", reason="conflicting deal ticket"))
                mark_gap(row)
            continue
        for duplicate_line, _ in copies[1:]:
            issues.append(Issue(row=duplicate_line, category="duplicate", reason="identical deal record"))
        try:
            deal = normalize(first, line, account(first["Login"]))
        except ValueError as error:
            if isinstance(error, ValidationError):
                fields = ", ".join(str(item["loc"][0]) for item in error.errors())
                reason = f"invalid source field: {fields}"
            elif isinstance(error, SourceFieldError):
                reason = str(error)
            else:
                reason = "invalid time or volume"
            issues.append(Issue(row=line, category="invalid", reason=reason))
            mark_gap(first)
            continue
        if deal.action not in (0, 1):
            reason = "balance record" if deal.action == 2 else "unsupported action code"
            issues.append(Issue(row=line, category="excluded", reason=reason))
            if deal.action != 2:
                mark_gap(first)
            continue
        positions[(deal.account, deal.symbol, deal.position)].append(deal)
        processed += 1

    counts = Counter(issue.category for issue in issues)
    return positions, position_gaps, {
        "total": row_count, "processed": processed, "excluded": counts["excluded"],
        "duplicate": counts["duplicate"], "invalid": counts["invalid"],
    }, sorted(issues, key=lambda issue: issue.row)


def reconstruct(fills: list[Deal]) -> tuple[Deal, Deal] | str:
    if any(fill.entry not in (0, 1) for fill in fills):
        return "reversal, close-by or unsupported entry"
    if len(fills) != 2:
        return "incomplete history" if len(fills) < 2 else "multiple fills or partial closes"
    opening, closing = sorted(fills, key=lambda fill: fill.entry)
    if opening.entry != 0 or closing.entry != 1:
        return "missing entry or exit"
    if opening.action == closing.action or closing.executed_at < opening.executed_at:
        return "inconsistent trade directions or chronology"
    if not opening.lots == closing.lots == closing.closed_lots > 0:
        return "partial close or unmatched lots"
    return opening, closing


def evaluate_scalping(positions, gaps, source_id, config, config_hash):
    groups = defaultdict(list)
    position_counts = Counter()
    outcomes = Counter(TRIGGERED=0, PASSED=0, SKIPPED=0, ERROR=0)
    outcomes["SKIPPED"] = len(gaps - positions.keys())
    if outcomes["SKIPPED"]:
        position_counts["invalid or excluded position records"] = outcomes["SKIPPED"]
    for (account, symbol, position), fills in sorted(positions.items()):
        result = "invalid or excluded position records" if (account, symbol, position) in gaps else reconstruct(fills)
        if isinstance(result, str):
            position_counts[result] += 1
            outcomes["SKIPPED"] += 1
            continue
        opening, closing = result
        position_counts["simple round trips"] += 1
        elapsed = closing.executed_at - opening.executed_at
        seconds = Decimal(elapsed.days * 86400 + elapsed.seconds) + Decimal(elapsed.microseconds) / 1_000_000
        midnight = closing.executed_at.replace(hour=0, minute=0, second=0, microsecond=0)
        minute = closing.executed_at.hour * 60 + closing.executed_at.minute
        window = midnight + timedelta(minutes=minute // config.window_minutes * config.window_minutes)
        trades = groups[(account, symbol, window)]
        if seconds <= config.max_hold_seconds:
            position_counts["short-hold closes"] += 1
            trades.append(RoundTrip(
                evidence_id="E-" + digest([source_id, opening.ticket, closing.ticket])[:16],
                position=position, holding_seconds=seconds, opening=opening, closing=closing,
            ))

    findings = []
    for (account, symbol, window), trades in sorted(groups.items()):
        if len(trades) < config.min_closes:
            outcomes["PASSED"] += 1
            continue
        outcomes["TRIGGERED"] += 1
        trades.sort(key=lambda trade: (trade.closing.executed_at, trade.closing.ticket))
        revision_data = [trade.model_dump(mode="json", exclude={"opening": {"row", "contract_size"},
                                                               "closing": {"row", "contract_size"}})
                         for trade in trades]
        findings.append(Finding(
            key=digest([source_id, RULE_ID, RULE_VERSION, config_hash, account, symbol, window.isoformat()]),
            evidence_revision=digest(revision_data),
            account=account, symbol=symbol, window_start=window,
            window_end=min(window + timedelta(minutes=config.window_minutes),
                           window.replace(hour=0, minute=0) + timedelta(days=1)),
            trades=trades,
        ))
    return dict(position_counts), dict(outcomes), findings


def nearby_deals(deals: list[Deal], times: list[datetime], at: datetime) -> list[Deal]:
    return deals[bisect_left(times, at - PATTERN_WINDOW):bisect_right(times, at + PATTERN_WINDOW)]


def pattern_hit(source_id: str, pattern: str, deals: tuple[Deal, ...], values: dict[str, Decimal]) -> PatternFinding:
    evidence = sorted(deals, key=lambda deal: (deal.executed_at, deal.ticket))
    elapsed = evidence[-1].executed_at - evidence[0].executed_at
    return PatternFinding(
        key=digest([source_id, pattern, 1, sorted(deal.ticket for deal in evidence)]),
        pattern=pattern, evidence=evidence,
        span_ms=Decimal(elapsed // timedelta(microseconds=1)) / 1000,
        values=values,
    )


def select_matches(candidates: list[PatternFinding]) -> list[PatternFinding]:
    # Take the tightest time match first. A fill contributes once per pattern.
    used = set()
    findings = []
    for candidate in sorted(candidates, key=lambda hit: (hit.span_ms, hit.key)):
        tickets = {deal.ticket for deal in candidate.evidence}
        if used.isdisjoint(tickets):
            findings.append(candidate)
            used.update(tickets)
    return findings


def gold_candidates(by_symbol: dict[str, list[Deal]], source_id: str) -> list[PatternFinding]:
    futures = by_symbol.get("GC_12", [])
    times = [deal.executed_at for deal in futures]
    candidates = []
    for spot in chain.from_iterable(by_symbol.get(symbol, []) for symbol in sorted(GOLD_SYMBOLS)):
        spot_units = spot.lots * spot.contract_size
        for future in nearby_deals(futures, times, spot.executed_at):
            if spot.entry != future.entry or spot.action == future.action:
                continue
            future_units = future.lots * future.contract_size
            size_gap = abs(spot_units - future_units) / max(spot_units, future_units)
            if size_gap <= GOLD_TOLERANCE:
                candidates.append(pattern_hit(source_id, GOLD_PATTERN, (spot, future), {
                    f"{spot.symbol} reported units": spot_units,
                    "GC_12 reported units": future_units,
                    "Reported size difference (%)": size_gap * 100,
                }))
    return select_matches(candidates)


def fx_currency_flows(deals: tuple[Deal, ...] | list[Deal]) -> dict[str, list[Decimal]]:
    flows = defaultdict(list)
    for deal in deals:
        base = deal.lots * deal.contract_size * (1 if deal.action == 0 else -1)
        flows[deal.symbol[:3]].append(base)
        flows[deal.symbol[3:]].append(-base * deal.price)
    return flows


def fx_candidates(by_symbol: dict[str, list[Deal]], source_id: str) -> list[PatternFinding]:
    groups = defaultdict(list)
    for deal in chain.from_iterable(by_symbol[symbol] for symbol in FX_SYMBOLS):
        if deal.entry == 0 and deal.price is not None and deal.price > 0:
            groups[(deal.account, deal.symbol)].append(deal)
    candidates = []
    for (account, symbol), anchors in groups.items():
        if symbol != "EURGBP":
            continue
        eurusd = groups.get((account, "EURUSD"), [])
        gbpusd = groups.get((account, "GBPUSD"), [])
        eurusd_times = [deal.executed_at for deal in eurusd]
        gbpusd_times = [deal.executed_at for deal in gbpusd]
        for anchor in anchors:
            for euro in nearby_deals(eurusd, eurusd_times, anchor.executed_at):
                if euro.action == anchor.action:
                    continue
                for pound in nearby_deals(gbpusd, gbpusd_times, anchor.executed_at):
                    legs = (anchor, euro, pound)
                    times = [leg.executed_at for leg in legs]
                    if pound.action != anchor.action or max(times) - min(times) > PATTERN_WINDOW:
                        continue
                    currency_flows = fx_currency_flows(legs)
                    residuals = {currency: sum(flows) for currency, flows in currency_flows.items()}
                    if all(abs(residuals[currency]) <= FX_TOLERANCE * max(map(abs, flows))
                           for currency, flows in currency_flows.items()):
                        candidates.append(pattern_hit(source_id, FX_PATTERN, legs, residuals))
    return select_matches(candidates)


def evaluate_patterns(deals: list[Deal], source_id: str) -> tuple[dict[str, str], list[PatternFinding]]:
    by_symbol = defaultdict(list)
    for deal in sorted(deals, key=lambda item: (item.executed_at, item.ticket)):
        if deal.entry in (0, 1) and deal.lots > 0 and deal.contract_size is not None and deal.contract_size > 0:
            if deal.entry == 0 or deal.closed_lots == deal.lots:
                by_symbol[deal.symbol].append(deal)

    coverage = {}
    findings = []
    if "GC_12" in by_symbol and GOLD_SYMBOLS.intersection(by_symbol):
        hits = gold_candidates(by_symbol, source_id)
        coverage[GOLD_PATTERN] = f"{len(hits)} candidate(s) · within 10 seconds and 10% reported size difference"
        findings.extend(hits)
    else:
        coverage[GOLD_PATTERN] = "Skipped · eligible fills for GC_12 and a configured XAUUSD symbol are required"

    missing = [symbol for symbol in FX_SYMBOLS if not any(
        deal.entry == 0 and deal.price is not None and deal.price > 0 for deal in by_symbol.get(symbol, [])
    )]
    if missing:
        coverage[FX_PATTERN] = "Skipped · missing eligible opening fills for " + ", ".join(missing)
    else:
        hits = fx_candidates(by_symbol, source_id)
        coverage[FX_PATTERN] = f"{len(hits)} candidate(s) · within 10 seconds and 1% currency residual tolerance"
        findings.extend(hits)
    return coverage, findings


def run_csv(path: Path, root: Path, source_id: str, config: ScalpingConfig) -> RunResult:
    data = path.read_bytes()
    positions, gaps, counts, issues = read_deals(data, source_id, get_account_key(root))
    config_hash = digest(config.model_dump())
    coverage, outcomes, findings = evaluate_scalping(positions, gaps, source_id, config, config_hash)
    pattern_coverage, pattern_findings = evaluate_patterns(list(chain.from_iterable(positions.values())), source_id)
    run = RunResult(
        run_id=uuid4().hex, created_at=datetime.now(timezone.utc), source_id=source_id, file_name=path.name,
        file_sha256=hashlib.sha256(data).hexdigest(), config=config, config_hash=config_hash,
        row_counts=counts, position_counts=coverage, rule_outcomes=outcomes,
        unavailable_rules=UNAVAILABLE_RULES, issues=issues, findings=findings,
        pattern_coverage=pattern_coverage, pattern_findings=pattern_findings,
    )
    write_json(root / "runs" / f"{run.run_id}.json", run)
    return run
