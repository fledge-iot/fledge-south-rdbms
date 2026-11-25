# fledge-south-rdbms - Design

Status: living document. Section 0 lists the invariants; the rest of this file
holds the reasoning and the feature design. Features marked *planned* are
designed but not implemented yet.

## 0. Architecture invariants

1. **The plugin never composes SQL.** The user's query text is executed verbatim
   after placeholder substitution via *parameter binding*. Never string-interpolate
   watermark or config values into SQL. Placeholders in user SQL (`{start}`,
   `{end}`) are replaced with the adapter's DB-API paramstyle marker and the
   values are passed as bound parameters.
2. **Adapter boundary.** All database-specific behavior lives behind
   `adapters/base.DBAdapter`: connection, paramstyle, type mapping
   (`decimal.Decimal` -> float, driver datetime -> aware datetime), error
   classification (transient vs fatal), and safe connection-string handling.
   `engine.py`, `rowmapper.py`, and `coercion.py` must be adapter-agnostic and
   speak only DB-API 2.0 shapes.
3. **Column roles are declared in SQL via reserved aliases**, not in config
   (see §4). The row mapper consumes
   `cursor.description` names case-insensitively.
4. **Watermark advances from result data, not wall clock.** The new watermark is
   the max watermark-column value of the rows actually converted to readings in
   a successful poll. It persists across restarts. Never advance it on error.
5. **Type stability per datapoint.** The first value type emitted for a datapoint
   fixes its type for the service lifetime; later mismatches are coerced if
   lossless (int->float) or dropped with a rate-limited warning. Rationale: many
   north destinations fix a datapoint's type the first time they see it.
6. **NULL means omit.** A NULL value column omits that datapoint from the
   reading. Never emit JSON null as a datapoint value. (Config may later allow
   other policies; omission is the current behavior.)
7. **Timestamps out of the mapper are timezone-aware UTC datetimes.** Naive DB
   timestamps are localized using the configured `source_timezone` then
   converted. DST-ambiguous times resolve to the earlier offset; log a warning.
8. **Read-only by default.** Nothing currently writes to the source database.
   Write-back (post-fetch statements, planned) would sit behind an explicit
   config flag defaulting to off.
9. **Fail closed, log once.** A failing poll produces zero readings and leaves
   the watermark untouched. Use rate-limited/aggregated logging - a down
   database must not flood syslog at a 1-second poll interval.

## 1. Problem statement

Industrial sites hold large amounts of contextual and slow-cadence data in
relational databases: LIMS results, MES/batch events, downtime logs, inventory
snapshots and staging tables. This plugin ingests that data into Fledge with a
user-authored SQL query, running on Linux edge nodes with store-and-forward
buffering, full Unicode support and configuration that can be managed across a
fleet, and delivering to any Fledge north destination.

## 2. Source data scenarios (must all be expressible)

| # | Shape | Example | Handling |
|---|-------|---------|----------|
| 1 | Wide, no asset column | `ts, flow, pressure, temp` | one reading per row; asset name from config |
| 2 | Wide, asset column | `ts, unit, flow, pressure` | group by asset column |
| 3 | Narrow / EAV | `ts, asset, tag, value[, value_str, quality]` | pivot rows sharing (asset, ts) into one reading |
| 4 | LIMS results | `sample_pt, sampled_at, analyte, result, result_text, approved_at` | narrow variant; watermark on `approved_at`, user_ts from `sampled_at`; text-result coercion policy |
| 5 | Events / transactions | `start_ts, end_ts, reason, operator, ...` | string-heavy wide rows |
| 6 | Snapshot / stateless | `tank, level` (no ts) | ingestion-time timestamp; no watermark; full re-read each poll |
| 7 | Multi-value with per-value timestamps ("RxC") | `ts1, name1, val1, ts2, name2, val2, ...` | numbered aliases (§4) |
| 8 | Pre-aggregated | user's own GROUP BY rollup | behaves as wide |

## 3. Placeholders

User SQL may contain these tokens. The adapter substitutes its DB-API
paramstyle marker and binds the value - never string interpolation.

| Token | Meaning |
|-------|---------|
| `{start}` | Exclusive lower bound: persisted watermark minus `overlap_seconds` |
| `{end}`   | Inclusive upper bound: chunk end during backfill; `now - lag_seconds` in steady state |

`{start}`/`{end}` bind as datetimes when `watermark_type: datetime`, or as
integers when `watermark_type: id` (monotonic identity column). Queries without
placeholders run verbatim (snapshot mode) - legal only when
`watermark_column` is unset.

The `{start}`/`{end}` pair lets the same query serve both steady-state polling
and recovery after an outage.

## 4. Alias convention (column roles declared in SQL)

Reserved, case-insensitive column aliases carry the mapping.

| Alias | Role |
|-------|------|
| `FLEDGE_TS` | reading user timestamp |
| `FLEDGE_ASSET` | asset name (from config when absent) |
| `FLEDGE_DP` | datapoint name column (narrow/EAV mode) |
| `FLEDGE_VALUE` | value column (narrow/EAV mode) |
| `FLEDGE_STATUS` | quality/status column (§7) |
| `FLEDGE_WM` | explicit watermark column when it differs from the ts column (LIMS `approved_at` case) |

Numbered variants `FLEDGE_TSn / FLEDGE_ASSETn / FLEDGE_VALUEn / FLEDGE_STATUSn`
express RxC rows.

Wide mode: any result column that is not a reserved alias becomes a datapoint
named after the column. Narrow mode is triggered by the presence of
`FLEDGE_DP` + `FLEDGE_VALUE`.

An optional `column_map` config (JSON) can rename datapoints and assets
post-mapping.

## 5. Watermark & polling engine

- Persisted per service instance (Fledge plugin data / fallback state file in
  the plugin data dir). Contents: watermark value + type + query fingerprint
  (hash of SQL text) so a changed query can optionally reset it.
- Advance rule: max value of the watermark column among rows successfully
  converted in the poll. Never advanced on failure. Never taken from clock.
- `overlap_seconds` (default 300): `{start}` is watermark − overlap, giving
  cheap idempotent re-reads that absorb late rows and post-hoc corrections
  (north destinations that overwrite at the same timestamp make duplicates
  harmless).
- **Chunked backfill** (planned): when `backfill_start` is configured and no
  watermark exists, walk `[backfill_start, now]` in `chunk_interval` steps
  (default 1d), binding each chunk to `{start}`/`{end}`. Same query text serves
  backfill and steady state. `max_rows` (adapter-injected TOP/LIMIT/FETCH
  FIRST or cursor-side truncation) caps memory per poll regardless of mode.
- Snapshot mode: no watermark; run query each poll; ingestion-time timestamps.
- `first_row_only` (planned): process only the first result row (latest-value
  polling with ORDER BY ... DESC).

## 6. Type coercion

| Source | Rule |
|--------|------|
| DECIMAL/NUMERIC/REAL/FLOAT | -> float (adapters normalize `decimal.Decimal`) |
| TINYINT…BIGINT, BIT | -> int (BIT -> 0/1) |
| CHAR/VARCHAR/NVARCHAR | -> str (full Unicode) |
| DATETIME as a *value* | -> ISO 8601 string |
| GUID | -> str |
| NULL | omit datapoint (invariant 6) |
| Text-in-numeric ("<0.01", "PASS") | per-datapoint policy: `numeric_or_string` (default), `strip_comparators`, `string_datapoint_suffix` |

Timestamp columns accept: native datetime, epoch seconds (float/int), epoch
milliseconds, or string + `strptime` format - controlled by `timestamp_format`
config. Naive datetimes are localized with `source_timezone` then converted to
UTC (invariant 7). `future_clamp_seconds` (planned, default 600) drops or
clamps readings timestamped further ahead than the limit, so a misconfigured
source clock cannot push data into the future.

## 7. Status/quality policy (planned)

When a `FLEDGE_STATUS` column is present:
- `good_range` / `bad_range` config (numeric ranges or case-insensitive string
  lists; NULL, zero or in-good-range => good).
- Good => emit value. Bad => policy: `drop` (default), `status_datapoint`
  (emit `<dp>_status` string, suppress value), or `both`.

## 8. Adapter layer

```python
class DBAdapter(ABC):
    paramstyle: str
    def connect(self, config) -> Connection: ...
    def prepare(self, sql: str, placeholders: list[str]) -> PreparedQuery: ...
    def normalize_value(self, v: Any) -> Any: ...       # Decimal->float, driver types->py types
    def classify_error(self, exc) -> ErrorClass: ...    # TRANSIENT | AUTH | FATAL_SQL
    def inject_row_limit(self, sql: str, n: int) -> str | None:  # None => cursor-side cap
```

| Adapter | Driver | Status | Notes |
|---------|--------|--------|-------|
| mssql | pyodbc + msodbcsql18 | available | requirements.sh installs driver (EULA env var); qmark paramstyle |
| postgres | psycopg 3 | planned | native, no ODBC |
| oracle | python-oracledb thin | planned | zero-client-install; numeric paramstyle |

ODBC is deliberately **not** the cross-database abstraction; DB-API 2.0 is.
Transient errors trigger reconnect with capped exponential backoff; AUTH/FATAL
errors log once and idle until reconfigure.

## 9. Stored procedures & multi-statement (planned)

- `EXEC proc {start}, {end}` (and Oracle/PG equivalents) execute through the
  same prepare/bind path; first result set is mapped.
- `statements:` ordered list config. Exactly one SELECT produces readings;
  additional statements (e.g. `UPDATE staging SET consumed=1 ...`) run **after**
  the batch is accepted by Fledge, inside a transaction with the SELECT where
  the backend allows. Gated by `allow_writeback: false` default (invariant 8).
  Covers "mark rows read" and multi-statement patterns for tables with
  unreliable timestamps.

## 10. Explicit non-goals (documented scope boundaries)

- **No output direction (Fledge -> RDBMS).** South plugins ingest only.
- **No event-triggered queries.** Queries run on the poll interval only.
- **No full-sync/delete propagation.** Rows deleted from the source are not
  propagated downstream. Overlap re-reads handle *corrections*; *deletions*
  are out of scope.
- **No annotations / questionable flag.** Annotation columns become string
  datapoints.
- **No exception reporting / dedupe at the edge.** Fledge buffering and
  idempotent overwrites downstream make it unnecessary.

## 11. Configuration schema (Fledge config item sketch)

adapter (enum: mssql), connection: {host, port, database, user, password
(type=password), encrypt, trust_server_certificate, odbc_extra}, sql (long
string), asset_name, mode (auto|wide|narrow - default auto via alias
detection), watermark: {column_alias?, type: datetime|id, overlap_seconds,
lag_seconds}, timestamp_format, source_timezone, poll_interval (Fledge
schedule), max_rows, backfill: {start, chunk_interval}, status policy (§7),
coercion policy (§6), statements/allow_writeback (§9). Config items are added
as the features that need them are implemented.

## 12. Testing strategy

- Unit: FakeCursor implementing DB-API `description`/`fetchmany`, driving
  rowmapper/coercion/engine/watermark without a database. All scenario shapes
  in §2 get fixture coverage.
- Integration: docker-compose SQL Server 2022; schema fixtures for scenarios
  1–7; tests marked `integration`, excluded from CI.
- Property-ish tests: watermark never regresses; duplicate rows across
  overlapping polls never change reading count post-dedupe at same timestamp.
