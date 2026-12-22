#!/usr/bin/env python3
"""
Ingest run-reports (data/runs.jsonl) into the `runs` table.

Producers append one JSON line per run (central-bank-corpus writes the file;
data-orchestrator writes the table directly). This ingester is APPEND-ONLY FOR
CONTENT: `INSERT ... ON CONFLICT (run_id) DO UPDATE SET corpus = EXCLUDED.corpus
WHERE runs.corpus IS NULL` never rewrites a stored column, so re-ingesting the
same file leaves content untouched and file rotation on the producer side is
always safe. The one exception is `corpus`, which is rewritten only when the
stored row's `corpus` is NULL — a one-time repair of the rows ingested before
the column existed (the producer has never emitted `corpus`, so under DO
NOTHING those rows would stay NULL forever and stay invisible to
`source_health`, which joins on `(corpus, source_code)`). The WHERE clause
means every other re-offered row is a no-op update (no dead tuple written),
not just a no-op on content.

A missing file is a no-op (deployments without a producer). Corrupt lines are
skipped with a warning and counted, including lines Postgres could not store
(a byte that is not UTF-8, NUL, lone surrogate, NaN/Infinity, impossible
timestamp, exit_code outside INTEGER, a run_id or tool too long to index): the
file is append-only, so one such line would otherwise fail the ingest every
night. Unknown fields land in `extra` (JSONB).
"""

import json
import logging
import os
import re
from datetime import datetime

from psycopg2.extras import execute_values

from common import (
    int4_or_none, offset_storable, oversized_key_reason, resolve_corpus,
    unstorable_reason,
)

log = logging.getLogger("ingest_runs")

KNOWN_FIELDS = {
    "run_id", "tool", "command", "started_at", "finished_at",
    "outcome", "exit_code", "totals", "sources", "corpus",
}

# The ISO-8601 forms Postgres's timestamptz accepts, matched in full: date,
# "T" or " ", HH:MM:SS, an optional fraction, then "Z" or an offset of hours
# with optional MM or MM:SS (no fraction). datetime.fromisoformat alone lets
# through strings Postgres rejects -- an impossible "2026-13-45T99:99:99",
# offset minutes of 60 or more, a comma fraction, Python 3.13's lenient forms
# such as "02:00:00TZ" -- each of which would fail the batch insert. So would
# a non-ASCII digit (re.ASCII), or a fraction that takes the string past about
# 120 characters (64 digits stay well under).
ISO8601_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(\.\d{1,64})?"
    r"(Z|[+-]\d{2}(:?[0-5]\d|:[0-5]\d:[0-5]\d)?)?",
    re.ASCII,
)


def _is_timestamp(value):
    if not isinstance(value, str) or not ISO8601_RE.fullmatch(value):
        return False
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return offset_storable(ts)


def _shape_error(obj):
    """Return a reason string if `obj` doesn't match the expected run-report
    shape, else None.

    This is deliberately independent of what Postgres itself would accept:
    Postgres's timestamptz parser is permissive (it will happily take
    "yesterday"), so relying on it to catch type-corrupt fields means a
    JSON-valid-but-corrupt line only fails once it reaches execute_values —
    at which point the whole batch (good rows included) rolls back. And
    since runs.jsonl is append-only, that same bad line would poison every
    future ingestion cycle. Catching the corruption here, before any row is
    built, keeps a single bad line from ever reaching the batch insert.
    """
    if not isinstance(obj, dict):
        return "line is not a JSON object"

    run_id = obj.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        return "run_id must be a non-empty string"

    tool = obj.get("tool")
    if not isinstance(tool, str) or not tool:
        return "tool must be a non-empty string"

    if not int4_or_none(obj.get("exit_code")):
        return "exit_code must be null or an int in the INTEGER range"

    for field in ("started_at", "finished_at"):
        value = obj.get(field)
        if value is not None and not _is_timestamp(value):
            return f"{field} must be null or an ISO-8601 timestamp string"

    command = obj.get("command")
    if command is not None and not isinstance(command, str):
        return "command must be a string or null"

    outcome = obj.get("outcome")
    if outcome is not None and not isinstance(outcome, str):
        return "outcome must be a string or null"

    totals = obj.get("totals")
    if totals is not None and not isinstance(totals, dict):
        return "totals must be null or an object"

    sources = obj.get("sources")
    if sources is not None and not isinstance(sources, list):
        return "sources must be null or an array"

    corpus = obj.get("corpus")
    if corpus is not None and not isinstance(corpus, str):
        return "corpus must be a string or null"

    return None


# Run telemetry table, owned and populated by this module. Included here too
# (same table, column and indexes) so ingest_runs.run() stays usable
# standalone, mirroring ingest.py's DDL train — the duplication between the two
# is deliberate, not drift (see ingest_cadence.py for the same pattern). Unlike
# the train, every ALTER and index here sits behind a catalog check (below).
# Executed only when the runs file offers rows.
CREATE_RUNS_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id      TEXT PRIMARY KEY,
    tool        TEXT NOT NULL,
    command     TEXT,
    started_at  TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    outcome     TEXT,
    exit_code   INTEGER,
    totals      JSONB,
    sources     JSONB,
    extra       JSONB,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Runs on EVERY pass, outside the gated DDL train (vault #4), next to readers
-- AND writers of this table. CREATE TABLE IF NOT EXISTS on an existing table
-- locks nothing, but CREATE INDEX IF NOT EXISTS takes SHARE on the table
-- before it notices the index exists -- which waits behind any uncommitted
-- INSERT (the orchestrator's) and then queues every later writer behind it. So each
-- index is created only when to_regclass says it is missing; IF NOT EXISTS
-- stays inside the guard as a race-proof no-op.
DO $$
BEGIN
    IF to_regclass('idx_runs_tool_finished') IS NULL THEN
        CREATE INDEX IF NOT EXISTS idx_runs_tool_finished ON runs(tool, finished_at);
    END IF;
END $$;

-- Corpus attribution (2026-09-04). Producers writing runs.jsonl into a
-- corpus's data/ get the ingesting service's CORPUS; data-orchestrator writes
-- the corpus each run worked on (NULL on its older rows). Rows ingested before
-- the column existed carried `corpus` inside extra (unknown-field rule):
-- backfilled.
-- This SQL runs on EVERY pass, outside the gated DDL train, next to readers
-- of `runs` (the MCP's vault_runs_status): a bare ADD COLUMN IF NOT EXISTS
-- takes ACCESS EXCLUSIVE even when it is a no-op (measured, vault #4), so the
-- ALTER only runs when the catalog says the column is really missing.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'runs' AND column_name = 'corpus'
    ) THEN
        ALTER TABLE runs ADD COLUMN IF NOT EXISTS corpus TEXT;
    END IF;
END $$;
-- The type guard matters: `extra ->> 'corpus'` renders a JSON number or
-- object as text, so an unguarded backfill would promote `{"corpus": 42}`
-- into a corpus named '42'. The value is otherwise taken as-is -- this is a
-- one-shot legacy path, not the ingestion path, so it deliberately does not
-- run resolve_corpus's contradiction check against the service's CORPUS.
UPDATE runs SET corpus = extra ->> 'corpus'
 WHERE corpus IS NULL AND jsonb_typeof(extra -> 'corpus') = 'string';
DO $$
BEGIN
    IF to_regclass('idx_runs_corpus_finished') IS NULL THEN
        CREATE INDEX IF NOT EXISTS idx_runs_corpus_finished ON runs(corpus, finished_at);
    END IF;
END $$;

-- Producer rename (2026-09-02), same as in the DDL train: rows written under
-- the old 'rag-orchestrator' identity are relabeled 'data-orchestrator'.
-- Repeated here because the train no longer runs on every pass. It runs when
-- the train runs and on every pass whose runs file offers rows (this SQL is
-- skipped when there is no runs file or it yields no valid row); row locks
-- only, and a no-op once applied.
UPDATE runs SET tool = 'data-orchestrator' WHERE tool = 'rag-orchestrator';
"""

INSERT_RUNS_SQL = """
INSERT INTO runs (
    run_id, tool, command, started_at, finished_at,
    outcome, exit_code, totals, sources, corpus, extra
) VALUES %s
ON CONFLICT (run_id) DO UPDATE SET corpus = EXCLUDED.corpus
    WHERE runs.corpus IS NULL
"""


def _count(counters, key):
    if counters is not None:
        counters[key] = counters.get(key, 0) + 1


def parse_run_line(line, source_file, line_num, default_corpus, counters=None):
    line = line.strip()
    if not line:
        return None
    try:
        obj = json.loads(line)
    except (json.JSONDecodeError, ValueError, RecursionError) as e:
        # ValueError: an integer literal over 4,300 digits; RecursionError: a
        # line nested deeper than the decoder can follow.
        log.warning(f"Skipping invalid line ({source_file}:{line_num}): {e!s:.200}")
        _count(counters, "invalid_lines")
        return None
    run_id = obj.get("run_id") if isinstance(obj, dict) else None
    tool = obj.get("tool") if isinstance(obj, dict) else None
    if not run_id or not tool:
        log.warning(f"Skipping line without run_id/tool ({source_file}:{line_num})")
        _count(counters, "invalid_lines")
        return None
    shape_error = (_shape_error(obj) or unstorable_reason(obj)
                   or oversized_key_reason(run_id) or oversized_key_reason(tool))
    if shape_error:
        log.warning(
            f"Skipping invalid line ({source_file}:{line_num}): {shape_error}"
        )
        _count(counters, "invalid_lines")
        return None
    corpus = resolve_corpus(obj.get("corpus"), default_corpus)
    if corpus is None:
        log.warning(
            f"Skipping line ({source_file}:{line_num}): corpus "
            f"{obj.get('corpus')!r} contradicts this service's {default_corpus!r}"
        )
        if counters is not None:
            counters["corpus_conflict"] = counters.get("corpus_conflict", 0) + 1
        return None
    extra = {k: v for k, v in obj.items() if k not in KNOWN_FIELDS}
    return (
        run_id,
        tool,
        obj.get("command"),
        obj.get("started_at") or None,
        obj.get("finished_at") or None,
        obj.get("outcome"),
        obj.get("exit_code"),
        json.dumps(obj.get("totals")) if obj.get("totals") is not None else None,
        json.dumps(obj.get("sources")) if obj.get("sources") is not None else None,
        corpus,
        json.dumps(extra) if extra else None,
    )


def load_run_rows(path, default_corpus, counters=None):
    """Load the run rows of `path`, keeping the FIRST row for each run_id.

    The in-batch dedupe is required by the DO UPDATE conflict clause:
    execute_values raises "ON CONFLICT DO UPDATE command cannot affect row a
    second time" when the same run_id appears twice in one VALUES list (the
    old DO NOTHING clause tolerated it). That check fires before the DO
    UPDATE's WHERE clause is ever evaluated, so guarding the update with
    `WHERE runs.corpus IS NULL` does not relax the dedupe requirement.
    Keeping the first occurrence matches the append-only semantics of the
    table: the earliest report of a run wins, exactly as it would across two
    separate ingestion cycles.
    """
    rows = []
    seen = set()
    duplicates = 0
    # surrogateescape: a byte that is not UTF-8 (a write cut inside an accented
    # letter) reaches the parser as a lone surrogate, so it costs its own line
    # (unstorable_reason, or the JSON decoder) instead of failing the read.
    with open(path, "r", encoding="utf-8", errors="surrogateescape") as f:
        for i, line in enumerate(f, start=1):
            row = parse_run_line(line, path, i, default_corpus, counters)
            if not row:
                continue
            run_id = row[0]
            if run_id in seen:
                duplicates += 1
                log.warning(
                    f"Dropping duplicate run_id {run_id!r} ({path}:{i}); "
                    f"keeping the first occurrence"
                )
                continue
            seen.add(run_id)
            rows.append(row)
    if duplicates and counters is not None:
        counters["duplicate_run_id"] = (
            counters.get("duplicate_run_id", 0) + duplicates
        )
    return rows


def run(conn, data_dir, default_corpus):
    """Ingest the runs file. Returns rows offered.

    Append-only for content (a re-offered run_id never rewrites a stored
    column); a stored row's `corpus` is rewritten only when it is NULL,
    repairing rows ingested before the column existed.
    """
    path = os.environ.get("RUNS_PATH") or os.path.join(data_dir, "runs.jsonl")
    if not os.path.exists(path):
        log.info(f"No runs file at {path} — skipping")
        return 0
    counters = {"corpus_conflict": 0, "duplicate_run_id": 0, "invalid_lines": 0}
    rows = load_run_rows(path, default_corpus, counters)
    if counters["invalid_lines"]:
        log.warning(
            f"runs: skipped {counters['invalid_lines']} invalid line(s) in {path}"
        )
    if counters["corpus_conflict"]:
        log.warning(
            f"runs: rejected {counters['corpus_conflict']} line(s) with a "
            f"corpus contradicting this service's '{default_corpus}'"
        )
    if counters["duplicate_run_id"]:
        log.warning(
            f"runs: dropped {counters['duplicate_run_id']} line(s) repeating a "
            f"run_id already seen in this file (first occurrence kept)"
        )
    if not rows:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute(CREATE_RUNS_SQL)
            execute_values(cur, INSERT_RUNS_SQL, rows, page_size=500)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    log.info(
        f"runs: offered {len(rows)} row(s) "
        f"(content append-only; corpus filled in where NULL)"
    )
    return len(rows)
