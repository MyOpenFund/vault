#!/usr/bin/env python3
"""
Ingest the cadence report (data/cadence.jsonl) into the `cadence` table.

The producer (central-bank-corpus's cadence watchdog) atomically regenerates
the file as a FULL snapshot: one line per (bank_code, doc_type) series with a
frozen field set. This ingester mirrors that semantic — each run replaces the
table's rows for its corpus in one transaction.

Lines carrying a `corpus` field that contradicts the service's CORPUS are
skipped with a WARNING, as manifest lines are: a foreign corpus's snapshot
mounted by mistake is never relabeled as this one's.

Guards: a missing file is a no-op (normal on deployments without a cadence
producer); an existing file yielding zero valid rows does NOT replace the
table (an implausible mass disappearance is treated as a torn input, not
truth — same philosophy as ingest.py's sweep guard). A line Postgres could
not store (a byte that is not UTF-8, not an object, NUL, lone surrogate,
NaN/Infinity, a non-numeric or out-of-range INTEGER field, a date that is not
a real YYYY-MM-DD, a non-text code or status, a key too long to index) is
skipped with a warning and counted, and so is a line that a later line for
the same series replaces, so none of them can fail the run.

The watchdog's private state file (cadence_state.jsonl) never enters the
vault; ingest.py excludes both basenames from the documents manifest scan.
"""

import json
import logging
import os
import re
from datetime import date

from psycopg2.extras import execute_values

from common import (
    INT4_MAX, INT4_MIN, oversized_key_reason, resolve_corpus, unstorable_reason,
)

log = logging.getLogger("ingest_cadence")

# Producer-contract fields -> everything else goes into `extra` (JSONB).
# bank_code stays listed: the producer emits it (mapped to source_code),
# and it must not fall into extra. corpus is checked against the service's
# CORPUS (resolve_corpus) and stored in the corpus column, never in extra.
KNOWN_FIELDS = {
    "corpus", "bank_code", "source_code", "doc_type", "last", "interval_days",
    "next_expected", "days_until", "status", "expected_per_year", "n_3y",
}

CREATE_CADENCE_SQL = """
CREATE TABLE IF NOT EXISTS cadence (
    corpus            TEXT NOT NULL,
    source_code       TEXT NOT NULL,
    doc_type          TEXT NOT NULL,
    last              DATE,
    interval_days     INTEGER,
    next_expected     DATE,
    days_until        INTEGER,
    status            TEXT,
    expected_per_year INTEGER,
    n_3y              INTEGER,
    updated_at        TIMESTAMPTZ NOT NULL,
    extra             JSONB,
    PRIMARY KEY (corpus, source_code, doc_type)
);
"""

# Fields stored in INTEGER columns. A value Postgres cannot cast ("soon", a
# list, a bool, NaN, a number outside the INTEGER range) fails the whole batch.
INTEGER_FIELDS = ("interval_days", "days_until", "expected_per_year", "n_3y")


def _integer_field_error(obj):
    for field in INTEGER_FIELDS:
        value = obj.get(field)
        if value is None:
            continue
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not INT4_MIN <= value <= INT4_MAX):
            return f"{field} must be null or a number in the INTEGER range"
    return None


# Fields stored in TEXT columns, type-checked as the discovery-error trail's
# are (ingest_discovery_errors.STRING_FIELDS): an object there cannot be adapted.
TEXT_FIELDS = ("bank_code", "source_code", "doc_type", "status")

# Fields stored in DATE columns, YYYY-MM-DD in the producer contract. Postgres
# fails the batch on an impossible date, and stores one for "yesterday".
DATE_FIELDS = ("last", "next_expected")
ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)


def _text_field_error(obj):
    for field in TEXT_FIELDS:
        value = obj.get(field)
        if value is not None and not isinstance(value, str):
            return f"{field} must be a string or null, got {type(value).__name__}"
    return None


def _is_date(value):
    if not isinstance(value, str) or not ISO_DATE_RE.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _date_field_error(obj):
    for field in DATE_FIELDS:
        value = obj.get(field)
        if value is not None and value != "" and not _is_date(value):
            return f"{field} must be null or a YYYY-MM-DD date"
    return None


def _count(counters, key):
    if counters is not None:
        counters[key] = counters.get(key, 0) + 1


INSERT_CADENCE_SQL = """
INSERT INTO cadence (
    corpus, source_code, doc_type, last, interval_days, next_expected,
    days_until, status, expected_per_year, n_3y, updated_at, extra
) VALUES %s
"""


def parse_cadence_line(line, source_file, line_num, run_ts, default_corpus, counters=None):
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
    if not isinstance(obj, dict):
        log.warning(f"Skipping non-object line ({source_file}:{line_num})")
        _count(counters, "invalid_lines")
        return None
    reason = (unstorable_reason(obj) or _text_field_error(obj)
              or _date_field_error(obj) or _integer_field_error(obj)
              or oversized_key_reason(obj.get("source_code") or obj.get("bank_code"),
                                      obj.get("doc_type")))
    if reason:
        log.warning(f"Skipping line ({source_file}:{line_num}): {reason}")
        _count(counters, "invalid_lines")
        return None

    source_code = obj.get("source_code") or obj.get("bank_code")
    doc_type = obj.get("doc_type")
    if not source_code or not doc_type:
        log.warning(
            f"Skipping line without source_code/doc_type "
            f"({source_file}:{line_num})"
        )
        return None

    # Same rule as manifest lines (ingest.parse_line): a corpus field that
    # contradicts the service's means another corpus's snapshot is mounted
    # here by mistake -- skip the line rather than relabel it (vault #6).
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
        corpus,
        source_code,
        doc_type,
        obj.get("last") or None,
        obj.get("interval_days"),
        obj.get("next_expected") or None,
        obj.get("days_until"),
        obj.get("status"),
        obj.get("expected_per_year"),
        obj.get("n_3y"),
        run_ts,
        json.dumps(extra) if extra else None,
    )


def load_cadence_rows(path, run_ts, default_corpus):
    """Parse every line of a cadence snapshot file into insert-ready rows,
    keeping the LAST row of each series, as for manifest rows (ingest.dedupe_rows):
    a repeated series breaks the primary key and fails the whole insert, and in a
    snapshot appended to an older one instead of replacing it, the last is the
    current one."""
    rows = {}
    counters = {"corpus_conflict": 0, "invalid_lines": 0, "duplicate_series": 0}
    # surrogateescape: a byte that is not UTF-8 costs its own line instead of
    # failing the read (see ingest_runs.load_run_rows).
    with open(path, "r", encoding="utf-8", errors="surrogateescape") as f:
        for i, line in enumerate(f, start=1):
            row = parse_cadence_line(line, path, i, run_ts, default_corpus, counters)
            if not row:
                continue
            series = row[:3]
            if series in rows:
                log.warning(
                    f"Duplicate series {series!r} ({path}:{i}); "
                    "dropping the earlier line"
                )
                _count(counters, "duplicate_series")
            rows[series] = row
    if counters["invalid_lines"]:
        log.warning(
            f"Skipped {counters['invalid_lines']} invalid cadence line(s) in {path}"
        )
    if counters["corpus_conflict"]:
        log.warning(
            f"Rejected {counters['corpus_conflict']} cadence line(s) with a "
            f"corpus contradicting this service's {default_corpus!r}"
        )
    if counters["duplicate_series"]:
        log.warning(
            f"Dropped {counters['duplicate_series']} cadence line(s) whose series "
            f"is repeated later in {path} (last occurrence kept)"
        )
    return list(rows.values())


def run(conn, data_dir, default_corpus, run_ts):
    """Replace this corpus's cadence rows with the current snapshot.

    Returns the number of rows written (0 when skipped). The DELETE and the
    INSERTs share one transaction: a failure mid-replace rolls back to the
    previous snapshot.
    """
    path = os.environ.get("CADENCE_PATH") or os.path.join(
        data_dir, "cadence.jsonl"
    )
    if not os.path.exists(path):
        log.info(f"No cadence snapshot at {path} — skipping")
        return 0

    rows = load_cadence_rows(path, run_ts, default_corpus)
    if not rows:
        log.warning(
            f"{path} yielded 0 valid rows — leaving the cadence table "
            "untouched (possible torn/partial regeneration)"
        )
        return 0

    try:
        with conn.cursor() as cur:
            cur.execute(CREATE_CADENCE_SQL)
            cur.execute(
                "DELETE FROM cadence WHERE corpus = %s", (default_corpus,)
            )
            execute_values(cur, INSERT_CADENCE_SQL, rows, page_size=500)
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    log.info(f"cadence: replaced snapshot with {len(rows)} row(s)")
    return len(rows)
