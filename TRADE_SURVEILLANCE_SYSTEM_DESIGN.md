# Trade Surveillance POC Design

## 1. Goal and delivery scope

Build a local proof of concept that checks a SQLite trade table every 10 minutes and shows the **Login ID** and **Rule broken** on the dashboard. Use synthetic input for short-hold scalping, cross-market gold offsets and EUR/GBP/USD cycles. Each window has rule coverage, supporting fills, and an automatic Ollama review.

The earlier MT5 CSV replay remains available as a separate way to exercise the same detectors. The supplied files inform the demo rules. The example thresholds are provisional and flags are screening leads for analyst review.

## 2. What the supplied inputs establish

| Input | What it establishes |
| --- | --- |
| [MT5 field photo](PHOTO-2026-10-27-20-53-42.jpg) | Deal tickets, order and position references, account login, action and entry enums, price, volume scales, and monetary fields. |
| [MT5 CSV](mt5_demo.csv) | 300 rows with 47 columns, 300 distinct deal tickets, 15 distinct logins and four populated symbols. Source-local timestamps span 27 October 2026 from 13:25:29.282 to 15:16:21.888. All 300 `Time` values agree with `TimeMsc` at second precision. One row has no symbol and carries `Action=2`. |
| [RMS trade surveillance report](RMS_Trade_Surveillance_Report_2026-08-13.docx) | Five pattern families in embedded screenshots. The examples illustrate instruments, directions and sequences to review. Matching windows, tolerances, account relationships and decision criteria need analyst confirmation. |

The report examples and CSV are from different periods. The CSV covers about 111 minutes and contains `GC_12`, `XAUUSD!`, `XAUUSDm` and `XAUUSD.u`. It provides a limited slice for scalping and a symbol pair for exploring COMEX candidates. Exact report cases require their underlying deal exports. Historical baselines require additional data.

## 3. POC architecture

```mermaid
flowchart LR
    DBeaver --> Trades["SQLite trades"]
    Trades --> Worker["10-minute worker"]
    Worker --> Rules["Reconstruct positions and evaluate rules"]
    Rules --> Store["SQLite reports, issues and login IDs"]
    Rules --> Ollama["Local Ollama reviews measured facts"]
    Ollama --> Validate["Validate verdicts and candidate IDs"]
    Validate --> Store
    Store --> UI["Streamlit offenders and window reports"]
```

The worker runs independently of Streamlit. On startup it checks the latest closed window or resumes after the last saved window. A window's counts, outcomes and evidence commit together in SQLite. Streamlit refreshes the offenders view every 15 seconds and supports exact login and window filters. Shared issues appear under every participating login.

## 4. Source and normalization contract

The SQLite `trades` table stores unique deal IDs, exact login IDs, positions, symbols, action and entry codes, UTC execution timestamps at millisecond precision, executed and closed lots, and optional price and contract size. The worker queries fixed, half-open 10-minute windows. A scalping close can use an entry from before the window. Gold and FX legs must fall within the same window. The worker treats committed rows at check time as the window snapshot.

The legacy CSV adapter reads one complete source snapshot per run. Keep its logical source ID stable across exports from the same MT5 server and retain the file fingerprint for each snapshot. Treat identifiers as exact integers or strings and preserve leading zeros if the source uses them.

| Source fields | Normalized use and validation |
| --- | --- |
| `Deal`, `Login`, `Order`, `PositionID` | Deal key is source ID plus deal ticket. Use an app-local keyed pseudonym for the account. Group position history by source, account, symbol and position ID. Preserve the order reference for evidence. |
| `Action`, `Entry`, `Reason` | Preserve raw codes. Proposed export mapping for validation is action 0 buy, 1 sell, 2 balance, and entry 0 in, 1 out, 2 reversal, 3 close-by. Validate against this server's export contract. Exclude supported non-trade actions from trade rules and report unsupported values with their skip reason. A blank symbol is acceptable on a confirmed balance record. [MetaQuotes deal properties](https://www.mql5.com/en/docs/constants/tradingconstants/dealproperties) |
| `TimeMsc`, `Time`, `Timestamp` | Prefer `TimeMsc` for execution order and timing. The CSV represents both execution fields as offset-free date strings, while the photo describes an integer server-time field. Require the broker server timezone and DST behavior before converting to UTC or comparing feeds. For the CSV demo, show source-local time and use elapsed intervals only within that export. Flag unsupported or ambiguous timestamps. Keep `Timestamp` as source metadata until its meaning is confirmed. |
| `Symbol`, `Price`, `Digits`, `ContractSize` | Preserve the exact symbol and parse prices and contract sizes as decimals. Use explicit, versioned instrument mappings for venue, underlying, expiry, contract multiplier, quote currency and units. Review suffix aliases with the broker. |
| `VolumeExt`, `Volume`, `VolumeClosedExt`, `VolumeClosed` | The photo specifies divisors of 100,000,000 for `VolumeExt` and 10,000 for `Volume`. The extended and standard values agree at those scales across the CSV, including the closed-volume fields. Confirm the closed-volume contract with the MT5 owner. Preserve executed and closed volume separately as decimal lots. Flag unit mismatches. |
| `Profit`, `ProfitRaw`, `Commission`, `Storage`, `Fee`, `DigitsCurrency` | Retain components separately for evidence. `ProfitRaw` is in the symbol's profit currency. `DigitsCurrency` gives precision. Require currency codes, fee signs and close semantics before calculating net P&L or comparing amounts across accounts or symbols. |
| `MarketBid`, `MarketAsk`, `MarketLast`, `TickSize` | Optional execution context. Check availability, provenance and units before use. Price-based arbitrage confirmation requires synchronized, executable quotes with venue, size and trading costs. |

**CSV adapter.** Validate headers and row width, parse each row, and record file fingerprint and row number for traceability. Report malformed rows individually and retain valid rows. Treat identical duplicate deal records as one deal. Surface conflicting rows for the same deal key and exclude them until resolved.

## 5. Rule design

Each detector has an ID and version, lifecycle state, required evidence, scope, validated parameters and a stable candidate key. Keep the POC parameters in versioned typed configuration. Rules return `TRIGGERED`, `PASSED`, `SKIPPED` or `ERROR` with observed metrics, thresholds, reason and evidence IDs. Show disabled or unavailable detectors in run coverage. Use stable one-to-one or one-to-set matching for multi-leg candidates, with deterministic ordering and explicit handling of ambiguous matches. Test each candidate against matching examples, non-matches and incomplete evidence before enabling it.

| Pattern | Report evidence and proposed logic | POC coverage and policy inputs |
| --- | --- | --- |
| **Scalping** | Repeated short holds in the same account and symbol. Use completed positions, measure entry-to-exit elapsed time and count qualifying closes per account and symbol in a fixed event window. | CSV demo for simple round trips. Approve hold limit, minimum count, window, close types and whether P&L should be considered. |
| **COMEX arbitrage** | The report includes gold futures and spot-like symbols across logins. The POC screens `GC_12` against the three explicit XAUUSD aliases in the export. It looks for opposite execution sides, matching trade phases and similar reported size whether the orders share a login or span logins. | One cross-account CSV candidate. Approve contract units, thresholds and additional entry/exit combinations. Broker mapping and synchronized quotes and costs are required to assess a price opportunity. |
| **MCX–COMEX arbitrage** | Examples include `GC_12` with `GOLDOct` and `SI_09` with `SILVERSep` across logins. Some screenshots also show `DINR_08`. Use explicit venue/contract mappings and compare opposite exposure changes in common units. | Synthetic fixtures. Confirm contract multipliers, units, currency conversion, expiry mapping, session overlap, account relationships and whether an FX hedge leg is optional or required. |
| **Ratio trading** | Same-login examples include `SI_09` with `XAUUSD.u`, and `GOLDAug` with `SILVERSep`. Some paired rows are exits. Match an approved instrument pair and phase, then compare an approved lot, exposure or notional ratio against a tolerance. | Synthetic fixtures. Confirm pair catalog, ratio direction and basis, timing, permitted opening and closing patterns, and minimum repeats. Screenshot lot ratios are examples. |
| **Triangular arbitrage** | The report illustrates an EUR/USD/CAD cycle. The POC implements the subsequently supplied EUR/GBP/USD example and its reverse. It checks signed residual exposure in each currency across three opening fills on one login. | Synthetic fixture tested. No EURGBP, EURUSD or GBPUSD in the sample CSV. Additional cycles require instrument mappings. A price opportunity check requires executable bid/ask sides, available size and fees. |

The demo gold scan includes all accounts in the selected export. Account linkage remains an investigation step. Shared instruments, nearby timestamps and overlapping sizes can produce coincidental matches. The POC prefers the shortest elapsed match and uses each fill once per detector, with stable tie-breaking for replay.

### Cross-account gold and three-leg FX screening

- **Gold.** Match opposite-side executions within 10 seconds at the same phase, including two exits. Compare `lots × ContractSize` using at most 10% relative difference against the larger reported size. The CSV produced one pair with a 55 ms gap and equal reported units. These volume units are provisional until the broker confirms the instruments and sizes. The example logins `900478` and `900479` are absent from this export. Show the same finding under either participating login.
- **FX.** For signed base units `q`, record `q` in the base currency and `−q × fill price` in the quote currency. For `BUY EURGBP`, `SELL EURUSD`, `BUY GBPUSD`, EUR, GBP and USD net to zero only when sizes and prices offset. For example, 100,000 EUR bought at 0.80 GBP/EUR and sold at 1.20 USD/EUR offsets an 80,000 GBP buy at 1.50 USD/GBP. Evaluate opening fills on one login with at most 10 seconds between the first and last fill, and residual in each currency within 1% of its larger absolute leg. The reverse direction works by flipping all signs.
- **Dashboard.** Display the rule, exact synthetic login IDs, why it fired and deal references for every leg. The SQLite view `offenders` exposes the same login-to-rule rows in DBeaver. Linkage or common beneficial ownership requires separate verified data.

### Feasibility of additional screenshot rules

| Screenshot rule | Finding from the export and next evidence needed |
| --- | --- |
| HFT / scalping | Execution bursts can be calculated. `900809` peaked at 36 GC_12 deal fills in one source-clock second. The current scalping detector uses holding time. Order-to-order latency needs order event times and expectancy needs verified net P&L. |
| Wash trading / self-match | There are 12 `Entry=3` deal rows with close-by comments across six order references. Treat these as close-by review evidence. A self-match determination needs counterparty or venue matching data. |
| Stop-out clustering | The export contains no `Reason=6` under the standard stop-out mapping. Confirm the broker mapping and the minimum number of distinct logins for the symbol rule. |
| Spoofing / layering | Deal fills can show price sequences. Detecting layering or calculating an order-to-fill ratio requires submissions, changes, cancellations and their links to fills. `Entry=0` and `Entry=1` describe position phases. |
| Large position concentration | Two positions exceed five deal rows. Agree on whether the measure is fill count, opening volume or exposure, and use a comparable unit and a stated window for the percentage test. |
| Report routing | Review the gold pair under cross-market/COMEX screening. `900499` only has `XAUUSDm` rows in this file, so the proposed MCX–COMEX example needs the other venue's data. GC_12 activity alone lacks the second instrument needed for the ratio-trading report. |

### First CSV demonstration

Use one eligible entry and one eligible exit per position, with opposite execution sides, positive matching entry/executed/closed lots, and a nonnegative holding period. Inspect all fills for the position in the loaded snapshot. Keep partial closes, multiple fills, reversals, close-by, missing opens and incomplete histories visible as uncovered cases. For supported positions, count each close once in a half-open 10-minute window anchored to the source-local clock by exit time. Initial demo configuration uses a holding period of at most 120 seconds and at least three qualifying closes in the window. Include the entry and exit deal references and each measured holding period in evidence.

The 120-second and three-close criteria are illustrative. An exploratory CSV check using the provisional action and entry mapping found 77 simple round-trip candidates, including 64 at or below 120 seconds. Grouping those closes yielded one account-symbol window with at least three qualifying closes. Approval of the timezone, enum mapping and business policy remains an implementation gate for operational use.

## 6. Findings, replay and local Ollama

**Storage.** `window_reports` stores the window, trade count, rule coverage and review status. `issues` stores each rule match and its evidence. `issue_logins` links all participating logins to it. The unique window and issue keys prevent duplicate results if the worker restarts. Window snapshots remain available for investigation. Late data reconciliation is a future extension.

**Local inference.** Use a locally downloaded `qwen2.5:7b` as the initial candidate. Run Ollama on loopback with cloud features disabled through `OLLAMA_NO_CLOUD=1` or server configuration. Local inference has no paid API or per-token charges. Record the model tag and digest used and measure speed and memory on the POC machine. [Ollama local configuration](https://docs.ollama.com/faq#how-do-i-disable-ollamas-cloud-features) · [Qwen2.5 model and license](https://ollama.com/library/qwen2.5)

**Request and output.** Call `POST http://127.0.0.1:11434/api/chat` with `stream: false` and a JSON Schema in `format`. Submit window coverage, rule thresholds, measured facts and computed criterion checks. Refer to candidates by temporary IDs and keep account identifiers and raw deals in SQLite. Require a verdict and reason per candidate, then summarize the validated verdicts by rule. Ask Ollama for a coverage summary on windows without candidates. Save the review with the model tag and digest. [Ollama structured outputs](https://docs.ollama.com/capabilities/structured-outputs) · [Ollama chat API](https://docs.ollama.com/api/chat)

**Failure behavior.** Save deterministic rule matches before inference. Display a pending or unavailable review status until a valid model result arrives. Retry unfinished reviews on the next worker check. If Ollama disagrees or is uncertain, display that verdict alongside the rule match and its evidence.

## 7. Implementation order and acceptance

1. Seed a SQLite window and verify four flagged logins across three issues. Confirm the clean control login is absent from offenders.
2. Verify exact-window boundaries, a close with a prior-window entry, repeat execution, and catch-up after a worker restart.
3. Verify Ollama reports both matched and empty windows, and check that SQLite findings are visible if inference fails.
4. Inspect a saved issue and its evidence by login in Streamlit and query the same issue from DBeaver.

## 8. Shared deployment after the POC

Keep the 10-minute target and extend the investigation workflow for shared deployment. Move results to PostgreSQL with Alembic migrations. Put FastAPI between Streamlit and the data store, and use a durable queue for independent Ollama inference. Use SSO, role-based access, audited analyst actions, health monitoring and retention controls before sharing customer data.

When source database integration is in scope, obtain the engine, table or view schema and read-only access. Map a bounded query into the same normalized deal format and compare fixture results with a CSV run. For incremental reads, confirm a reliable source change key and stable high water mark. Keep source-change cursors separate from event-time windows. Use bounded keyset reads with overlap, deduplication and reconciliation for late edits or deletions. Advance the checkpoint only after durable processing. Preserve rule and evidence revisions and flag material changes for analyst review. Add statistical detection after obtaining sufficient historical data and agreeing on comparable windows, sample minimums and calibration. Use investigation priority approved by RMS before introducing weighted scoring.

## 9. Inputs to confirm before operational use

| Owner | Decision or input |
| --- | --- |
| MT5 owner | Timestamps and DST, action/entry/reason mapping, position and close-volume semantics, source server identity and export history coverage. |
| RMS analyst | Definition for each of the five rules, example deals and confirmed non-matches, grouping windows, volume tolerances, approval criteria and how to handle multiple candidate matches. |
| Market data owner | Instrument aliases and venues, contract specs and expiries, available account-currency data, quotes and conversion feeds, and their timestamps and units. |
| POC owner | Machine for local Ollama and permitted data for the demo. |
