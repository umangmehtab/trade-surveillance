import json
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from streamlit.testing.v1 import AppTest

from surveillance import ollama
from surveillance.database import WINDOW, connect, initialize, seed_demo, timestamp
from surveillance.window_checks import FX, GOLD, SCALPING
from surveillance.worker import run_due

PROJECT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 5, 8, 30)


def test_window_worker_persists_reviews_and_catches_up(tmp_path, monkeypatch):
    path = tmp_path / "demo.sqlite3"
    batches = []

    def model(endpoint, *, body=None, timeout=5):
        if endpoint == "/api/tags":
            return {"models": [{"name": ollama.DEFAULT_MODEL, "digest": "demo-digest"}]}
        data = json.loads(body["messages"][1]["content"])
        batches.append(data)
        if data["candidates"]:
            result = {"checks": [
                {"candidate_id": item["candidate_id"], "verdict": "matches", "reason": "Mock review"}
                for item in data["candidates"]
            ]}
        else:
            result = {"summary": "Mock window report"}
        return {"message": {"content": json.dumps(result)}}

    monkeypatch.setattr(ollama, "request_json", model)
    initialize(path)
    assert seed_demo(path, NOW)
    assert not seed_demo(path, NOW)
    run_due(path, NOW, ollama.DEFAULT_MODEL)
    run_due(path, NOW, ollama.DEFAULT_MODEL)

    with closing(connect(path)) as connection:
        rows = connection.execute("SELECT login_id, broken_rule, model_verdict FROM offenders ORDER BY login_id")
        assert [tuple(row) for row in rows] == [
            ("810001", SCALPING, "matches"), ("810002", GOLD, "matches"),
            ("810003", GOLD, "matches"), ("810004", FX, "matches"),
        ]
        # A fill on the boundary is assigned to the next window.
        with connection:
            connection.execute(
                """INSERT INTO trades (deal_id, login_id, position_id, symbol, action, entry, executed_at, lots)
                   VALUES ('new', '810005', 'new', 'USDJPY', 0, 0, ?, '1')""", (timestamp(NOW),),
            )
    assert len(batches) == 1
    assert len(batches[0]["candidates"]) == 3
    assert "81000" not in json.dumps(batches[0])
    gold = next(candidate for candidate in batches[0]["candidates"] if candidate["rule"] == GOLD)
    assert gold["facts"]["time_spread_milliseconds"] == 55

    run_due(path, NOW + 2 * WINDOW, ollama.DEFAULT_MODEL)
    with closing(connect(path)) as connection:
        reports = connection.execute("SELECT trade_count, model_status FROM window_reports ORDER BY window_start")
        assert [tuple(row) for row in reports] == [(12, "complete"), (1, "complete"), (0, "complete")]
    assert len(batches) == 3
    assert all(not batch["candidates"] for batch in batches[1:])


def test_offenders_are_visible_and_filterable_when_ollama_is_offline(tmp_path, monkeypatch):
    def offline(endpoint):
        raise ollama.OllamaError("Offline test")

    path = tmp_path / "demo.sqlite3"
    monkeypatch.setenv("SURVEILLANCE_DB", str(path))
    monkeypatch.setattr(ollama, "request_json", offline)
    initialize(path)
    seed_demo(path, NOW)
    run_due(path, NOW + timedelta(minutes=1), ollama.DEFAULT_MODEL)

    app = AppTest.from_file(str(PROJECT / "app.py")).run()
    assert not app.exception
    assert any("Offline test" in item.value for item in app.warning)
    assert set(app.dataframe[0].value["Login ID"]) == {"810001", "810002", "810003", "810004"}
    app.text_input[0].set_value("810003").run()
    assert not app.exception
    assert list(app.dataframe[0].value["Rule broken"]) == [GOLD]
    assert set(app.dataframe[1].value["Login ID"]) == {"810002", "810003"}
