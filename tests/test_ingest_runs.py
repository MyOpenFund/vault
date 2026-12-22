import json
from datetime import datetime, timezone

import pytest

from ingest_runs import parse_run_line, load_run_rows


def make_line(**overrides):
    obj = {
        "run_id": "11111111-1111-1111-1111-111111111111",
        "tool": "central-bank-corpus",
        "command": "discover",
        "started_at": "2026-08-31T02:00:00+00:00",
        "finished_at": "2026-08-31T02:10:00+00:00",
        "outcome": "ok",
        "exit_code": 0,
        "totals": {"docs_seen": 100, "docs_new": 3, "docs_failed": 0},
        "sources": [{"source_code": "us", "docs_seen": 100, "docs_new": 3,
                     "docs_failed": 0, "fetch_errors": 0, "truncated": False,
                     "error_samples": []}],
    }
    obj.update(overrides)
    return json.dumps(obj)


def test_valid_line_parses():
    row = parse_run_line(make_line(), "runs.jsonl", 1, "central-bank")
    assert row[0] == "11111111-1111-1111-1111-111111111111"
    assert row[1] == "central-bank-corpus"
    assert row[5] == "ok" and row[6] == 0
    assert json.loads(row[7]) == {"docs_seen": 100, "docs_new": 3, "docs_failed": 0}
    assert json.loads(row[8])[0]["source_code"] == "us"
    assert row[10] is None  # no extra


def test_unknown_fields_go_to_extra():
    row = parse_run_line(make_line(host="nas"), "runs.jsonl", 1, "central-bank")
    assert json.loads(row[10]) == {"host": "nas"}


def test_missing_run_id_skips():
    line = make_line()
    obj = json.loads(line); del obj["run_id"]
    assert parse_run_line(json.dumps(obj), "runs.jsonl", 1, "central-bank") is None


def test_corrupt_and_blank_lines_skip():
    assert parse_run_line("{nope", "runs.jsonl", 2, "central-bank") is None
    assert parse_run_line("   ", "runs.jsonl", 3, "central-bank") is None


def test_load_run_rows_skips_bad_keeps_good(tmp_path):
    p = tmp_path / "runs.jsonl"
    p.write_text("{corrupt\n" + make_line() + "\n\n" + make_line(run_id="2" * 36) + "\n")
    rows = load_run_rows(str(p), "central-bank")
    assert [r[0] for r in rows] == ["1" * 8 + "-1111-1111-1111-" + "1" * 12, "2" * 36]


def test_runs_jsonl_excluded_from_documents_scan(tmp_path):
    from ingest import find_manifest_files

    (tmp_path / "us.jsonl").write_text("{}\n")
    (tmp_path / "runs.jsonl").write_text("{}\n")
    found = find_manifest_files(str(tmp_path), {})
    assert [f.split("/")[-1] for f in found] == ["us.jsonl"]


# --- Type-corrupt (JSON-valid, shape-invalid) lines -------------------------
#
# A JSON-decodable but type-corrupt line (e.g. exit_code as a string) must
# never reach execute_values: the batch insert would raise, roll back the
# *whole* batch (good rows included), and since runs.jsonl is append-only,
# the same bad line would re-poison every future ingestion cycle forever.


def test_type_corrupt_exit_code_skips():
    assert (
        parse_run_line(make_line(exit_code="three"), "runs.jsonl", 1, "central-bank")
        is None
    )


def test_bool_exit_code_skips():
    # bool is a subclass of int in Python; must not sneak past the int check.
    assert (
        parse_run_line(make_line(exit_code=True), "runs.jsonl", 1, "central-bank")
        is None
    )


def test_garbage_timestamp_skips():
    assert (
        parse_run_line(
            make_line(started_at="never o'clock"), "runs.jsonl", 1, "central-bank"
        )
        is None
    )


def test_sources_as_string_skips():
    assert (
        parse_run_line(make_line(sources="oops"), "runs.jsonl", 1, "central-bank")
        is None
    )


def test_type_corrupt_exit_code_line_skipped_good_line_kept(tmp_path):
    p = tmp_path / "runs.jsonl"
    p.write_text(
        make_line(exit_code="three") + "\n" + make_line(run_id="2" * 36) + "\n"
    )
    rows = load_run_rows(str(p), "central-bank")
    assert [r[0] for r in rows] == ["2" * 36]


def test_garbage_timestamp_line_skipped_good_line_kept(tmp_path):
    p = tmp_path / "runs.jsonl"
    p.write_text(
        make_line(started_at="never o'clock") + "\n"
        + make_line(run_id="3" * 36) + "\n"
    )
    rows = load_run_rows(str(p), "central-bank")
    assert [r[0] for r in rows] == ["3" * 36]


def test_sources_as_string_line_skipped_good_line_kept(tmp_path):
    p = tmp_path / "runs.jsonl"
    p.write_text(
        make_line(sources="oops") + "\n" + make_line(run_id="4" * 36) + "\n"
    )
    rows = load_run_rows(str(p), "central-bank")
    assert [r[0] for r in rows] == ["4" * 36]


def test_corpus_absent_uses_service_default():
    row = parse_run_line(make_line(), "runs.jsonl", 1, "central-bank")
    assert row[9] == "central-bank"


def test_corpus_matching_is_accepted_and_not_in_extra():
    row = parse_run_line(
        make_line(corpus="central-bank"), "runs.jsonl", 1, "central-bank"
    )
    assert row[9] == "central-bank"
    assert row[10] is None  # U5: corpus is a column now, never extra


def test_corpus_contradiction_rejects_line_and_counts():
    counters = {"corpus_conflict": 0}
    row = parse_run_line(
        make_line(corpus="company"), "runs.jsonl", 1, "central-bank", counters
    )
    assert row is None
    assert counters["corpus_conflict"] == 1


def test_corpus_contradiction_without_counters_does_not_raise():
    # counters is optional (the standalone/no-telemetry call path); the
    # rejection branch must not assume a dict is there.
    assert parse_run_line(
        make_line(corpus="company"), "runs.jsonl", 1, "central-bank"
    ) is None


def test_non_string_corpus_is_rejected_on_shape():
    # `corpus` reaches a TEXT column: a number would either be coerced into a
    # nonsense corpus label or blow up the batch. Rejected before any row.
    assert parse_run_line(make_line(corpus=42), "runs.jsonl", 1, "central-bank") is None
    assert parse_run_line(
        make_line(corpus={"name": "central-bank"}), "runs.jsonl", 1, "central-bank"
    ) is None


# --- Conflict semantics: append-only for content, corpus repaired if NULL ---


def test_insert_sql_fills_corpus_on_conflict_and_nothing_else():
    # Rows ingested before `runs.corpus` existed keep corpus NULL forever
    # under DO NOTHING (the file is re-offered nightly but never touched),
    # which leaves source_health's observed half empty. DO UPDATE ... WHERE
    # runs.corpus IS NULL repairs them once, keeps every other column
    # append-only, and — unlike an unconditional coalesce() — never fires
    # (so never writes a dead tuple) for a row whose corpus is already set.
    from ingest_runs import INSERT_RUNS_SQL

    normalized = " ".join(INSERT_RUNS_SQL.split())
    assert (
        "ON CONFLICT (run_id) DO UPDATE SET corpus = EXCLUDED.corpus "
        "WHERE runs.corpus IS NULL" in normalized
    )
    set_list = normalized.split("DO UPDATE SET ", 1)[1]
    # Exactly one assignment, guarded by the WHERE: no other column may be
    # overwritten, and the update is a no-op unless corpus needs repairing.
    assert set_list.count("=") == 1
    assert set_list == "corpus = EXCLUDED.corpus WHERE runs.corpus IS NULL"


def test_duplicate_run_id_in_one_file_keeps_first_and_counts(tmp_path):
    # execute_values + DO UPDATE raises "ON CONFLICT DO UPDATE command cannot
    # affect row a second time" when a run_id repeats inside one batch (DO
    # NOTHING tolerated it), so the dedupe has to happen while loading.
    p = tmp_path / "runs.jsonl"
    p.write_text(
        make_line(outcome="ok") + "\n"
        + make_line(outcome="failed") + "\n"
        + make_line(run_id="2" * 36) + "\n"
    )
    counters = {"corpus_conflict": 0, "duplicate_run_id": 0}
    rows = load_run_rows(str(p), "central-bank", counters)
    assert [r[0] for r in rows] == ["1" * 8 + "-1111-1111-1111-" + "1" * 12, "2" * 36]
    assert rows[0][5] == "ok"  # the FIRST occurrence wins
    assert counters["duplicate_run_id"] == 1


def test_duplicate_run_id_without_counters_does_not_raise(tmp_path):
    p = tmp_path / "runs.jsonl"
    p.write_text(make_line() + "\n" + make_line() + "\n")
    rows = load_run_rows(str(p), "central-bank")
    assert len(rows) == 1


def test_non_string_command_is_rejected_on_shape():
    # `command` reaches a TEXT column: a list would be stored silently as the
    # Postgres array literal {cb,run}. Rejected like the other bad field types.
    assert parse_run_line(make_line(command=["cb", "run"]), "runs.jsonl", 1, "central-bank") is None
    assert parse_run_line(make_line(command={"name": "run"}), "runs.jsonl", 1, "central-bank") is None
    assert parse_run_line(make_line(command=3), "runs.jsonl", 1, "central-bank") is None


def test_null_or_absent_command_is_still_accepted():
    assert parse_run_line(make_line(command=None), "runs.jsonl", 1, "central-bank") is not None
    obj = json.loads(make_line())
    del obj["command"]
    assert parse_run_line(json.dumps(obj), "runs.jsonl", 1, "central-bank") is not None


# --- Unstorable lines (review 2026-12-16, finding A) ------------------------
#
# Each of these lines is JSON-valid and passed the shape check, then failed the
# batch insert (or the decoder raised past the JSONDecodeError handler): one
# such line in the append-only file failed the ingest every night and skipped
# the discovery-errors pass after it. They are skipped and counted instead.


def _rejected(line):
    counters = {}
    row = parse_run_line(line, "runs.jsonl", 1, "central-bank", counters)
    return row is None and counters.get("invalid_lines") == 1


def test_nul_in_nested_error_sample_skips_and_counts():
    sources = [{"source_code": "us", "error_samples": ["bad\u0000byte"]}]
    assert _rejected(make_line(sources=sources))


def test_nul_in_command_skips_and_counts():
    assert _rejected(make_line(command="dis\u0000cover"))


def test_lone_surrogate_in_outcome_skips_and_counts():
    assert _rejected(make_line(outcome="ok \ud800"))


def test_valid_surrogate_pair_is_still_accepted():
    assert parse_run_line(make_line(outcome="ok \U0001F600"), "runs.jsonl", 1,
                          "central-bank") is not None


def test_impossible_timestamp_skips_and_counts():
    # Well-formed, but no such date or time exists.
    assert _rejected(make_line(finished_at="2026-13-45T99:99:99"))


def test_exit_code_outside_int4_skips_and_counts():
    assert _rejected(make_line(exit_code=2**40))
    assert _rejected(make_line(exit_code=-(2**31) - 1))


def test_exit_code_int4_bounds_are_accepted():
    for code in (2**31 - 1, -(2**31)):
        assert parse_run_line(make_line(exit_code=code), "runs.jsonl", 1,
                              "central-bank") is not None


def test_nan_or_infinity_anywhere_skips_and_counts():
    assert _rejected(make_line(totals={"docs_seen": float("nan")}))
    assert _rejected(make_line(host=float("inf")))
    sources = [{"source_code": "us", "docs_seen": float("-inf")}]
    assert _rejected(make_line(sources=sources))


def test_huge_integer_skips_and_counts():
    # Python refuses to decode an integer literal over 4,300 digits with a
    # ValueError, which is not a JSONDecodeError.
    line = make_line().replace('"exit_code": 0', '"exit_code": ' + "9" * 5000)
    assert _rejected(line)


def test_deeply_nested_line_skips_and_counts():
    line = make_line().replace('"totals": {', '"deep": ' + "[" * 100000
                               + "]" * 100000 + ', "totals": {')
    assert _rejected(line)


def test_unstorable_lines_skipped_valid_lines_still_load(tmp_path):
    p = tmp_path / "runs.jsonl"
    bad = [
        make_line(run_id="b1", sources=[{"error_samples": ["x\u0000"]}]),
        make_line(run_id="b2", finished_at="2026-13-45T99:99:99"),
        make_line(run_id="b3", exit_code=2**40),
        make_line(run_id="b4", totals={"n": float("nan")}),
        make_line(run_id="b5").replace('"exit_code": 0', '"exit_code": ' + "9" * 5000),
    ]
    p.write_text("\n".join([make_line()] + bad + [make_line(run_id="2" * 36)]) + "\n")
    counters = {}
    rows = load_run_rows(str(p), "central-bank", counters)
    assert [r[0] for r in rows] == ["11111111-1111-1111-1111-111111111111", "2" * 36]
    assert counters["invalid_lines"] == 5


@pytest.mark.parametrize("stamp", [
    "2026-08-31T02:00:00+16:00",    # Postgres caps the offset below 16 hours
    "2026-08-31T02:00:00+23:00",
    "2026-08-31T02:00:00-16:00",
    "2026-08-31T02:00:00,5",        # comma decimal separator
    "2026-08-31T02:00:00+01:00:00.5",  # sub-second offset
])
def test_timestamp_python_accepts_but_postgres_rejects_skips_and_counts(stamp):
    assert _rejected(make_line(started_at=stamp))


@pytest.mark.parametrize("stamp", [
    "2026-08-31T02:00:00+15:59",
    "2026-08-31T02:00:00-15:59",
    "2026-08-31T02:00:00.5Z",
    "2026-08-31 02:00:00",
])
def test_timestamp_postgres_accepts_is_still_accepted(stamp):
    assert parse_run_line(make_line(started_at=stamp), "runs.jsonl", 1,
                          "central-bank") is not None


@pytest.mark.parametrize("stamp", [
    # A fractional offset, even a zero one.
    "2026-08-31T02:00:00+01:00:00.000000",
    # Offset minutes or seconds of 60 or more (Python normalises them).
    "2026-08-31T02:00:00+01:60",
    "2026-08-31T02:00:00+00:90",
    "2026-08-31T02:00:00+01:00:60",
    # Forms only Python 3.13's lenient parser takes.
    "2026-08-31T02:00:400+01:00",
    "2026-08-31T02:00:00:Z",
    "2026-08-31T02:00:00TZ",
    "2026-08-31T02:00:10:123956+00:00",
    "2026-08-31T02:00:00+01.00",
    "2026-08-31T02:00:00+091005",
])
def test_timestamp_outside_the_postgres_grammar_skips_and_counts(stamp):
    assert _rejected(make_line(started_at=stamp))


def test_producer_timestamp_forms_are_still_accepted():
    now = datetime.now(timezone.utc)
    for stamp in (now.isoformat(), now.isoformat(timespec="seconds"),
                  now.replace(tzinfo=None).isoformat(),
                  "2026-08-31T02:00:00+02:00", "2026-08-31T02:00:00+0200",
                  "2026-08-31T02:00:00+02", "2026-08-31T02:00:00+01:00:30"):
        assert parse_run_line(make_line(started_at=stamp), "runs.jsonl", 1,
                              "central-bank") is not None, stamp


# --- One bad line costs one line (review 2026-12-21, I10) --------------------


@pytest.mark.parametrize("raw", [
    # os.write stopped inside "\u00e9" (disk full, power loss), then the next report.
    '{"run_id": "cut", "tool": "t", "sources": [{"error_samples": ["d\u00e9'.encode()[:-1],
    make_line(run_id="@").encode().replace(b"@", b"r\xff"),
    make_line(run_id="cesu", command="@").encode().replace(b"@", b"\xed\xa0\x80"),
    make_line(run_id="utf-16").encode("utf-16"),
], ids=["cut-character", "stray-byte", "encoded-surrogate", "utf-16"])
def test_undecodable_line_is_skipped_and_counted(tmp_path, raw):
    path = tmp_path / "runs.jsonl"
    good = make_line(run_id="good-2", sources=[{"source_code": "fr", "error_samples": ["d\u00e9lai"]}])
    path.write_bytes(make_line(run_id="good-1").encode() + b"\n" + raw + b"\n"
                     + json.dumps(json.loads(good), ensure_ascii=False).encode() + b"\n")
    counters = {}
    rows = load_run_rows(str(path), "central-bank", counters)
    assert [r[0] for r in rows] == ["good-1", "good-2"]
    assert json.loads(rows[1][8])[0]["error_samples"] == ["d\u00e9lai"]
    assert counters["invalid_lines"] >= 1


@pytest.mark.parametrize("stamp", [
    "2026-08-31T02:00:00.123456\u0663\u0663+00:00",   # Python reads past them, Postgres does not
    "2026-08-31T02:00:00." + "1" * 200,              # Postgres stops at about 128 characters
])
def test_timestamp_fraction_postgres_rejects_skips_and_counts(stamp):
    assert _rejected(make_line(finished_at=stamp))


def test_long_timestamp_fraction_is_still_accepted():
    stamp = "2026-08-31T02:00:00.1234567890123+00:00"
    assert parse_run_line(make_line(finished_at=stamp), "runs.jsonl", 1, "central-bank") is not None


@pytest.mark.parametrize("field", ["run_id", "tool"])
def test_key_too_long_for_the_index_skips_and_counts(field):
    assert _rejected(make_line(**{field: "k" * 3000}))
