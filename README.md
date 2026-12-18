# Trade Surveillance POC

The dashboard shows **Login ID**, **Rule broken**, the reason it was flagged, and the Ollama verdict. Every 10 minutes a worker checks completed SQLite trade windows and saves findings, supporting trades, rule coverage, and an Ollama report. The demo uses synthetic logins and three rules.

## Run the demo locally

Use Python 3.12. If the virtual environment already exists, start with the worker command below.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

Start local Ollama if it is stopped. The default model is `qwen2.5:7b`. Pull it once with `ollama pull qwen2.5:7b` if it is missing. Set `SURVEILLANCE_OLLAMA_MODEL` to use another installed local tag. [Ollama local settings](https://docs.ollama.com/faq#how-do-i-disable-ollamas-cloud-features)

```bash
OLLAMA_NO_CLOUD=1 OLLAMA_HOST=127.0.0.1:11434 ollama serve
```

In a second terminal, start the worker. It seeds the last closed window on an empty trade table, checks it immediately, and stays running for the next 10-minute boundary.

```bash
.venv/bin/python -m surveillance.worker --seed
```

Use `--once` for a single check. In a third terminal, start Streamlit and open [the dashboard](http://127.0.0.1:8501).

```bash
.venv/bin/python -m streamlit run app.py --server.address 127.0.0.1 --server.headless true --browser.gatherUsageStats false
```

| Login ID | Rule broken in the seeded window |
| --- | --- |
| 810001 | Short-hold scalping |
| 810002 | Cross-market gold offset |
| 810003 | Cross-market gold offset (same issue as 810002) |
| 810004 | FX triangular cycle |

Login `810005` trades without triggering a rule. The **Offender window** filter lets you open any saved 10-minute report. Ollama receives measured facts and rule thresholds keyed by temporary candidate IDs. If inference fails, the dashboard displays the rule matches and the model error. The running worker retries unfinished reviews.

## Open the same database in DBeaver

Create a **SQLite** connection and set **Path** to the absolute database path printed by the worker. The default file is `.surveillance/trade_surveillance.sqlite3` inside the project. If you use a different file, set `SURVEILLANCE_DB` to its absolute path before running both Python commands. [DBeaver SQLite connection settings](https://dbeaver.com/docs/dbeaver/Database-driver-SQLite/)

```sql
SELECT login_id, broken_rule, reason, model_verdict, window_start
FROM offenders
ORDER BY window_start DESC, login_id;

SELECT window_start, trade_count, model_status, model_summary
FROM window_reports
ORDER BY window_start DESC;
```

To demonstrate fresh database input, run and commit this insert in DBeaver. It writes three short holds for login `810006` into the current window. After that window closes, the running worker will flag the login and request its Ollama review.

```sql
WITH positions(n) AS (VALUES (1), (2), (3)),
     phases(entry) AS (VALUES (0), (1)),
     batch(prefix) AS (SELECT 'dbeaver-' || strftime('%Y%m%d%H%M%f', 'now'))
INSERT INTO trades (deal_id, login_id, position_id, symbol, action, entry, executed_at, lots, closed_lots)
SELECT prefix || '-' || n || '-' || entry, '810006', prefix || '-' || n, 'EURUSD', entry, entry,
       strftime('%Y-%m-%d %H:%M:%f', 'now', CASE entry WHEN 0 THEN '-60 seconds' ELSE '+0 seconds' END),
       '1', CAST(entry AS TEXT)
FROM positions CROSS JOIN phases CROSS JOIN batch;
```

SQLite timestamps use UTC and milliseconds. The dashboard displays report windows in IST. The worker takes a snapshot when it checks a window. Edits to a checked window require replay support, which is outside this POC.

## Tests and legacy CSV replay

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

The earlier CSV runner is available via `python -m surveillance mt5_demo.csv`. Its saved JSON results can be viewed with `streamlit run surveillance/legacy_dashboard.py`. [POC design and rule catalog](TRADE_SURVEILLANCE_SYSTEM_DESIGN.md)
