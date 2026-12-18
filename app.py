import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import streamlit as st

from surveillance.database import WINDOW, connect, database_path
from surveillance.window_checks import RULES

IST = ZoneInfo("Asia/Kolkata")
VERDICTS = {
    "matches": "Matches",
    "does_not_match": "Disagrees",
    "uncertain": "Uncertain",
}
STATUSES = {"pending": "Pending", "unavailable": "Unavailable", "complete": "Complete"}


def local_time(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc).astimezone(IST)


def label_window(value: str) -> str:
    start = local_time(value)
    return f"{start:%d %b %Y, %H:%M}–{start + WINDOW:%H:%M} IST"


def detail_view(connection: sqlite3.Connection, rows: list[sqlite3.Row]) -> None:
    issues = {}
    for row in rows:
        issues.setdefault(row["issue_id"], []).append(row)
    labels = {
        issue_id: f"{', '.join(row['login_id'] for row in group)} · {group[0]['broken_rule']} · "
                  f"{label_window(group[0]['window_start'])}"
        for issue_id, group in issues.items()
    }
    with st.expander("Trade evidence"):
        issue_id = st.selectbox("Issue", list(issues), format_func=labels.__getitem__)
        issue = connection.execute("SELECT * FROM issues WHERE issue_id = ?", (issue_id,)).fetchone()
        st.write(issue["reason"])
        st.caption(RULES[issue["rule"]])
        if issue["model_reason"]:
            st.text(f"Ollama · {VERDICTS[issue['model_verdict']]} · {issue['model_reason']}")
        st.dataframe(json.loads(issue["evidence_json"]), hide_index=True, width="stretch")


def report_view(report: sqlite3.Row) -> None:
    st.subheader("10-minute report")
    st.caption(f"{label_window(report['window_start'])} · {report['trade_count']} trade fills checked")
    if report["model_status"] == "complete":
        st.caption(f"Ollama review complete · {report['model_tag']}")
        st.text(report["model_summary"])
    elif report["model_error"]:
        st.warning(f"Ollama review unavailable. {report['model_error']}")
    else:
        st.info("Ollama review is pending.")

    with st.expander("Rule coverage"):
        st.dataframe(
            [{"Rule": rule, "Window result": outcome, "Demo criteria": RULES[rule]}
             for rule, outcome in json.loads(report["coverage_json"]).items()],
            hide_index=True, width="stretch",
        )


@st.fragment(run_every="15s")
def dashboard() -> None:
    path = database_path()
    if not path.exists():
        st.info("Create the SQLite demo and start the worker to populate the dashboard.")
        st.code("python -m surveillance.worker --seed", language="bash")
        return

    try:
        with closing(connect(path, readonly=True)) as connection:
            connection.execute("BEGIN")
            reports = {
                row["window_start"]: row for row in connection.execute(
                    "SELECT * FROM window_reports ORDER BY window_start DESC"
                )
            }
            if not reports:
                st.info("Waiting for the worker to check the first completed window.")
                return

            latest = next(iter(reports))
            st.caption(f"Latest check · {label_window(latest)}")
            st.subheader("Offenders")
            window_column, login_column = st.columns(2)
            window = window_column.selectbox(
                "Offender window", [None, *reports],
                format_func=lambda value: label_window(value) if value else "All checked windows",
            )
            login = login_column.text_input("Login ID", placeholder="Search exact login ID").strip()
            rows = connection.execute(
                """SELECT * FROM offenders
                   WHERE (? IS NULL OR window_start = ?) AND (? = '' OR login_id = ?)
                   ORDER BY window_start DESC, login_id, broken_rule, issue_id""",
                (window, window, login, login),
            ).fetchall()
            if rows:
                accounts, issues = st.columns(2)
                accounts.metric("Flagged logins", len({row["login_id"] for row in rows}))
                issues.metric("Rule matches", len({row["issue_id"] for row in rows}))
                st.dataframe([{
                    "Login ID": row["login_id"], "Rule broken": row["broken_rule"],
                    "Symbols": row["symbols"], "Why flagged": row["reason"],
                    "Window": label_window(row["window_start"]),
                    "Ollama review": VERDICTS[row["model_verdict"]] if row["model_verdict"]
                    else STATUSES[row["model_status"]],
                } for row in rows], hide_index=True, width="stretch")
                detail_view(connection, rows)
            else:
                st.info("No offenders matched these filters.")

            report_start = window or (rows[0]["window_start"] if rows else latest)
            report_view(reports[report_start])
    except sqlite3.Error as error:
        st.error(f"Could not read the SQLite database. {error}")


st.set_page_config(page_title="Trade Surveillance", layout="wide")
st.title("Trade Surveillance")
st.caption("SQLite proof of concept · 10-minute rule checks · Synthetic demo accounts")
dashboard()
