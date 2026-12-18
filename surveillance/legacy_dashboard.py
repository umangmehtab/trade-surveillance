import os
from pathlib import Path

import streamlit as st
from pydantic import ValidationError

from surveillance.core import GOLD_PATTERN, RESULTS_DIR, Finding, PatternFinding, RunResult, account_pseudonym
from surveillance.ollama import OllamaError, explain, latest_explanation, selected_model

ROOT = Path(os.environ.get("SURVEILLANCE_RESULTS_DIR", str(RESULTS_DIR)))


def evidence_view(finding: Finding) -> None:
    st.subheader("Supporting deals")
    rows = []
    for trip in finding.trades:
        for stage, fill in (("Entry", trip.opening), ("Exit", trip.closing)):
            rows.append({
                "Evidence": trip.evidence_id, "Position": trip.position, "Stage": stage,
                "Deal": fill.ticket, "Order": fill.order, "CSV row": fill.row,
                "Execution time (source local)": fill.executed_at.isoformat(sep=" "),
                "Side": {0: "Buy", 1: "Sell"}[fill.action], "Lots": str(fill.lots),
                "Price": str(fill.price) if fill.price is not None else "—",
                "Hold (seconds)": float(trip.holding_seconds),
            })
    st.dataframe(rows, hide_index=True, width="stretch")


def explanation_view(finding: Finding) -> None:
    st.subheader("Local Ollama explanation")
    model = selected_model()
    cache_key = f"ollama:{finding.key}:{finding.evidence_revision}:{model}"
    saved = latest_explanation(ROOT, finding, model)
    st.caption(f"Model {model} · Evidence summary for analyst review")
    if st.button("Refresh explanation" if saved else "Generate explanation", key="explain"):
        try:
            with st.spinner("Generating a local explanation…"):
                saved = explain(ROOT, finding, model)
            st.session_state.pop(cache_key, None)
        except (OllamaError, OSError) as error:
            st.session_state[cache_key] = str(error)

    if cache_key in st.session_state:
        st.error(st.session_state[cache_key])
    if not saved:
        st.caption("Failed · retry available" if cache_key in st.session_state else "Not requested")
        return

    st.caption(f"Ready · model digest {saved.model_digest[:12]} · {saved.prompt_version}")
    st.text(saved.explanation.summary)
    for observation in saved.explanation.observations:
        st.text(observation.text)
        st.caption("Evidence " + ", ".join(observation.evidence_ids))
    for heading, items in (("Missing information", saved.explanation.missing_information),
                           ("Suggested checks", saved.explanation.suggested_checks)):
        if items:
            st.write(heading)
            for item in items:
                st.text(item)


def pattern_view(patterns: list[PatternFinding]) -> None:
    st.subheader("Market and FX findings")
    if not patterns:
        st.info("No market or FX findings match this account filter.")
        return

    def label(hit: PatternFinding) -> str:
        scope = " · ".join(sorted(hit.accounts))
        return f"{hit.pattern} · {scope} · {hit.evidence[0].executed_at:%d %b %H:%M:%S.%f}"

    hit = st.selectbox("Pattern finding", patterns, format_func=label)
    st.caption("Needs analyst review")
    if hit.pattern == GOLD_PATTERN:
        scope = "across separate MT5 logins" if len(hit.accounts) > 1 else "within one MT5 login"
        st.write(f"**Why flagged** · Opposite gold fills in the same trade phase {scope}, "
                 f"{hit.span_ms} ms apart and within 10% by reported contract size.")
        st.caption("Review broker contract units, account linkage, synchronized quotes and trading costs.")
    else:
        st.write(f"**Why flagged** · Three opening fills formed a nearly offsetting EUR/GBP/USD cycle "
                 f"within {hit.span_ms} ms. Estimated currency residuals met the 1% demo tolerance.")
        st.caption("Review contract units, executable quotes and trading costs.")
    st.dataframe([{"Measure": name, "Value": str(value)} for name, value in hit.values.items()],
                 hide_index=True, width="stretch")
    st.dataframe([{
        "Account": deal.account, "Symbol": deal.symbol, "Deal": deal.ticket, "CSV row": deal.row,
        "Time (source local)": deal.executed_at.isoformat(sep=" "),
        "Side": "Buy" if deal.action == 0 else "Sell", "Phase": "Entry" if deal.entry == 0 else "Exit",
        "Lots": str(deal.lots), "Contract size": str(deal.contract_size),
        "Price": str(deal.price) if deal.price is not None else "—",
    } for deal in hit.evidence], hide_index=True, width="stretch")


def main() -> None:
    st.set_page_config(page_title="Trade Surveillance", layout="wide")
    st.title("Trade Surveillance")
    st.caption("MT5 CSV proof of concept")
    paths = sorted((ROOT / "runs").glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    if not paths:
        st.info("Run the CSV analysis to view findings.")
        st.code("python -m surveillance mt5_demo.csv", language="bash")
        return

    runs = []
    for path in paths:
        try:
            runs.append(RunResult.model_validate_json(path.read_bytes()))
        except (OSError, ValidationError):
            st.warning(f"Could not read run {path.stem}.")
    if not runs:
        return

    run = st.sidebar.selectbox(
        "Run", runs, format_func=lambda item: f"{item.file_name} · {item.created_at:%d %b %H:%M:%S UTC} · {item.run_id[:6]}",
    )
    counts = st.columns(4)
    counts[0].metric("CSV rows", run.row_counts["total"])
    counts[1].metric("Trade rows processed", run.row_counts["processed"])
    counts[2].metric("Short-hold closes", run.position_counts.get("short-hold closes", 0))
    counts[3].metric("Scalping findings", len(run.findings))
    config = run.config
    st.caption(f"Scalping demo v{run.rule_version} · At least {config.min_closes} closes with holds of "
               f"{config.max_hold_seconds} seconds or less within {config.window_minutes} minutes")

    with st.expander("Rule coverage and row issues"):
        st.dataframe([{"Outcome": outcome.title(), "Count": count}
                      for outcome, count in run.rule_outcomes.items()], hide_index=True, width="stretch")
        st.dataframe([{"Position coverage": reason, "Count": count}
                      for reason, count in run.position_counts.items()], hide_index=True, width="stretch")
        if run.pattern_coverage:
            st.dataframe([{"Pattern": rule, "Coverage": status} for rule, status in run.pattern_coverage.items()],
                         hide_index=True, width="stretch")
        st.dataframe([{"Pending detector": rule, "Details": reason}
                      for rule, reason in run.unavailable_rules.items()], hide_index=True, width="stretch")
        if run.issues:
            st.dataframe([item.model_dump() for item in run.issues], hide_index=True, width="stretch")
        st.caption(f"Snapshot SHA-256 {run.file_sha256}")

    accounts = {finding.account for finding in run.findings}
    for hit in run.pattern_findings:
        accounts.update(hit.accounts)
    account = st.sidebar.selectbox("Account", ["All", *sorted(accounts)])
    login = st.sidebar.text_input("Find by exact MT5 login", type="password").strip()
    if login:
        try:
            account = account_pseudonym(run.source_id, login, (ROOT / "account.key").read_bytes())
        except OSError:
            st.sidebar.error("The account lookup key is unavailable for these results.")
            return
        if account not in accounts:
            st.sidebar.info("No saved findings for this login in the selected run.")

    if run.pattern_coverage:
        pattern_view([hit for hit in run.pattern_findings if account == "All" or account in hit.accounts])
    else:
        st.caption("Run the CSV analysis again to evaluate the market and FX patterns.")

    st.subheader("Scalping findings")
    if not run.findings:
        st.info("No demo findings in this run.")
        return

    symbol = st.sidebar.selectbox("Scalping symbol", [None, *sorted({finding.symbol for finding in run.findings})],
                                  format_func=lambda value: value if value is not None else "All")
    findings = [finding for finding in run.findings
                if account in ("All", finding.account) and symbol in (None, finding.symbol)]
    if not findings:
        st.info("No findings match these filters.")
        return

    finding = st.selectbox(
        "Finding", findings,
        format_func=lambda item: f"{item.symbol} · {item.account} · {item.window_start:%d %b %H:%M} · {item.close_count} closes",
    )
    st.caption(f"{finding.window_start:%Y-%m-%d %H:%M} to {finding.window_end:%H:%M} · source-local time")
    evidence_view(finding)
    explanation_view(finding)


main()
