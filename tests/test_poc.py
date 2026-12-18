import csv
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from surveillance import ollama
from surveillance.core import FX_PATTERN, GOLD_PATTERN, REQUIRED_COLUMNS, RunResult, ScalpingConfig, run_csv

PROJECT = Path(__file__).resolve().parents[1]
MODEL = ollama.DEFAULT_MODEL


def fill(ticket, position, entry, timestamp, *, login="12345", closed=None):
    closed = entry if closed is None else closed
    return {
        "Deal": str(ticket), "Login": login, "Order": str(ticket), "PositionID": str(position),
        "Symbol": "TEST", "Action": int(entry != 0), "Entry": entry, "Time": timestamp.isoformat(timespec="seconds"),
        "TimeMsc": timestamp.isoformat(timespec="milliseconds"), "VolumeExt": 100_000_000,
        "Volume": 10_000, "VolumeClosedExt": closed * 100_000_000, "VolumeClosed": closed * 10_000,
    }


def round_trip(ticket, close, duration):
    return [
        fill(ticket, ticket, 0, close - timedelta(seconds=duration)),
        fill(ticket + 1, ticket, 1, close),
    ]


def write_csv(path, rows):
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, sorted(REQUIRED_COLUMNS | {key for row in rows for key in row}))
        writer.writeheader()
        writer.writerows(rows)


@pytest.fixture
def demo(tmp_path):
    return run_csv(PROJECT / "mt5_demo.csv", tmp_path, "mt5-demo", ScalpingConfig())


def test_real_sample_and_replay(tmp_path, demo):
    assert demo.row_counts == {"total": 300, "processed": 299, "excluded": 1, "duplicate": 0, "invalid": 0}
    assert demo.position_counts["simple round trips"] == 77
    assert demo.position_counts["short-hold closes"] == 64
    assert len(demo.findings) == 1
    assert demo.findings[0].close_count == 64
    assert len(demo.pattern_findings) == 1
    gold = demo.pattern_findings[0]
    assert gold.pattern == GOLD_PATTERN and len(gold.accounts) == 2 and gold.span_ms == 55
    assert demo.pattern_coverage[FX_PATTERN].startswith("Skipped")
    replay = run_csv(PROJECT / "mt5_demo.csv", tmp_path, "mt5-demo", ScalpingConfig())
    assert replay.run_id != demo.run_id
    assert replay.findings == demo.findings
    assert replay.pattern_findings == demo.pattern_findings
    saved = tmp_path / "runs" / f"{demo.run_id}.json"
    assert RunResult.model_validate_json(saved.read_bytes()) == demo


def test_window_boundary_duration_and_conflicting_rows(tmp_path):
    boundary = datetime(2026, 10, 27, 14, 10)
    rows = [
        *round_trip(10, boundary, 120),
        *round_trip(20, boundary - timedelta(milliseconds=1), 12),
        *round_trip(30, boundary, 120.001),
        *round_trip(40, boundary, 60),
        *round_trip(50, boundary, 60),
        fill(60, 60, 0, boundary),
        fill(70, 70, 0, boundary),
        fill(71, 70, 3, boundary),
        fill(80, 80, 0, boundary),
        fill(81, 80, 1, boundary, closed=0),
    ]
    rows += [rows[0], {**rows[6], "Volume": 0}]
    csv_file = tmp_path / "synthetic.csv"
    write_csv(csv_file, rows)
    output = tmp_path / "out"
    config = ScalpingConfig(min_closes=2)
    run = run_csv(csv_file, output, "synthetic", config)

    assert run.row_counts == {"total": 17, "processed": 14, "excluded": 0, "duplicate": 1, "invalid": 2}
    assert run.rule_outcomes == {"TRIGGERED": 1, "PASSED": 1, "SKIPPED": 4, "ERROR": 0}
    finding = run.findings[0]
    assert finding.window_start == boundary
    assert {trade.position for trade in finding.trades} == {"10", "50"}

    write_csv(csv_file, list(reversed(rows)))
    reordered = run_csv(csv_file, output, "synthetic", config).findings[0]
    assert (reordered.key, reordered.evidence_revision) == (finding.key, finding.evidence_revision)

    rows[9] = {**rows[9], "TimeMsc": (boundary + timedelta(milliseconds=1)).isoformat()}
    write_csv(csv_file, rows)
    revised = run_csv(csv_file, output, "synthetic", config).findings[0]
    assert revised.key == finding.key
    assert revised.evidence_revision != finding.evidence_revision


@pytest.mark.parametrize(("override", "expect_finding"), [
    ({}, True),
    ({"Action": 1}, False),
    ({"Login": "67890"}, False),
    ({"Price": "1.40"}, False),
    ({"Time": "2026-10-27T14:10:11", "TimeMsc": "2026-10-27T14:10:11.000"}, False),
])
def test_fx_cycle_requires_offsetting_balances_in_one_account(tmp_path, override, expect_finding):
    start = datetime(2026, 10, 27, 14, 10)
    legs = [
        {**fill(1, 1, 0, start), "Symbol": "EURGBP", "Price": "0.80", "ContractSize": 100_000},
        {**fill(2, 2, 0, start + timedelta(seconds=1)), "Symbol": "EURUSD", "Price": "1.20",
         "ContractSize": 100_000, "Action": 1},
        {**fill(3, 3, 0, start + timedelta(seconds=2)), "Symbol": "GBPUSD", "Price": "1.50",
         "ContractSize": 100_000, "VolumeExt": 80_000_000, "Volume": 8000, **override},
    ]
    csv_file = tmp_path / "fx.csv"
    write_csv(csv_file, legs)
    run = run_csv(csv_file, tmp_path / "out", "synthetic", ScalpingConfig())
    assert bool(run.pattern_findings) is expect_finding
    if expect_finding:
        hit = run.pattern_findings[0]
        assert hit.pattern == FX_PATTERN and hit.span_ms == 2000
        assert hit.values == {"EUR": 0, "GBP": 0, "USD": 0}


def test_dashboard_shows_cross_account_evidence_under_either_login(tmp_path, monkeypatch, demo):
    monkeypatch.setenv("SURVEILLANCE_RESULTS_DIR", str(tmp_path))
    app = AppTest.from_file(str(PROJECT / "surveillance" / "legacy_dashboard.py")).run()
    for login in ("900348", "900796"):
        app.text_input[0].set_value(login).run()
        assert not app.exception
        assert any(box.label == "Pattern finding" for box in app.selectbox)
        assert any("55 ms apart" in item.value for item in app.markdown)
        assert set(app.dataframe[-1].value["Symbol"]) == {"GC_12", "XAUUSDm"}
    app.text_input[0].set_value("900478").run()
    assert any("No saved findings for this login" in item.value for item in app.info)


def mock_ollama(monkeypatch, *, evidence_id=None, changed=False, malformed=False, suffix="",
                summary="The short holds met the demo rule."):
    chat_calls = []
    tag_calls = []

    def request(endpoint, *, body=None, timeout=5):
        if endpoint == "/api/tags":
            tag_calls.append(endpoint)
            tag = "changed" if changed and len(tag_calls) > 1 else "verified-digest"
            return {"models": [{"name": MODEL, "digest": tag}]}
        chat_calls.append(body)
        evidence = json.loads(body["messages"][1]["content"])["evidence"]
        explanation = {
            "summary": summary,
            "observations": [{
                "text": "The selected holding periods were within the configured limit.",
                "evidence_ids": [evidence_id or evidence[0]["id"]],
            }],
            "missing_information": ["Broader trading history."],
            "suggested_checks": ["Review the underlying fills."],
        }
        return {"message": {"content": "invalid" if malformed else json.dumps(explanation) + suffix}}

    monkeypatch.setattr(ollama, "request_json", request)
    return chat_calls


def test_ollama_cache_is_scoped_to_evidence_revision(tmp_path, monkeypatch, demo):
    calls = mock_ollama(monkeypatch, suffix="\nUnexpected trailing model output")
    finding = demo.findings[0]
    saved = ollama.explain(tmp_path, finding, MODEL)
    assert saved.model_digest == "verified-digest"
    assert calls[0]["stream"] is False
    assert "pattern" not in calls[0]["format"]["properties"]["summary"]
    context = json.loads(calls[0]["messages"][1]["content"])
    assert set(context["evidence"][0]) == {"id", "fact"}
    assert context["evidence"][0]["id"] == "A"
    assert saved.explanation.observations[0].evidence_ids == [finding.trades[0].evidence_id]
    assert ollama.explain(tmp_path, finding, MODEL) == saved
    assert len(calls) == 1
    assert ollama.latest_explanation(tmp_path, finding, MODEL) == saved
    changed = finding.model_copy(update={"evidence_revision": "new"})
    assert ollama.latest_explanation(tmp_path, changed, MODEL) is None


@pytest.mark.parametrize(
    ("options", "error"),
    [
        ({"evidence_id": "unknown", "suffix": "\nExtra text"}, "outside this finding"),
        ({"malformed": True}, "complete, valid explanation"),
        ({"summary": "There were 123 trades."}, "complete, valid explanation"),
        ({"changed": True}, "model changed"),
    ],
)
def test_invalid_explanations_are_not_saved(tmp_path, monkeypatch, demo, options, error):
    mock_ollama(monkeypatch, **options)
    finding = demo.findings[0]
    with pytest.raises(ollama.OllamaError, match=error):
        ollama.explain(tmp_path, finding, MODEL)
    assert ollama.latest_explanation(tmp_path, finding, MODEL) is None
    assert (tmp_path / "runs" / f"{demo.run_id}.json").exists()


def test_dashboard_displays_evidence_on_inference_failure(tmp_path, monkeypatch, demo):
    def offline(endpoint):
        raise ollama.OllamaError("Local Ollama is offline.")

    monkeypatch.setattr(ollama, "request_json", offline)
    monkeypatch.setenv("SURVEILLANCE_RESULTS_DIR", str(tmp_path))
    monkeypatch.setenv("SURVEILLANCE_OLLAMA_MODEL", MODEL)
    app = AppTest.from_file(str(PROJECT / "surveillance" / "legacy_dashboard.py")).run()
    assert not app.exception
    assert [stat.value for stat in app.metric] == ["300", "299", "64", "1"]
    assert len(app.dataframe[-1].value) == 128

    app.button(key="explain").click().run()
    assert not app.exception
    assert app.error[0].value == "Local Ollama is offline."
    assert len(app.dataframe[-1].value) == 128

    mock_ollama(monkeypatch)
    app.button(key="explain").click().run()
    assert not app.exception
    assert not app.error
    assert app.text[0].value == "The short holds met the demo rule."
