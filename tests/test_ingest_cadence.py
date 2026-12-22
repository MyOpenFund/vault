import json
from datetime import datetime, timezone

from ingest_cadence import parse_cadence_line

RUN_TS = datetime(2026, 8, 27, 12, 0, 0, tzinfo=timezone.utc)
CORPUS = "central-bank"


def make_line(**overrides):
    obj = {
        "bank_code": "us",
        "doc_type": "C1",
        "last": "2026-08-01",
        "interval_days": 14,
        "next_expected": "2026-08-15",
        "days_until": -12,
        "status": "overdue",
        "expected_per_year": 26,
        "n_3y": 78,
    }
    obj.update(overrides)
    return json.dumps(obj)


def test_valid_line_parses_and_maps_bank_code_to_source_code():
    row = parse_cadence_line(make_line(), "cadence.jsonl", 1, RUN_TS, CORPUS)
    assert row == (
        "central-bank", "us", "C1", "2026-08-01", 14, "2026-08-15",
        -12, "overdue", 26, 78, RUN_TS, None,
    )


def test_source_code_field_takes_precedence_over_bank_code():
    row = parse_cadence_line(
        make_line(source_code="ecb"), "cadence.jsonl", 1, RUN_TS, CORPUS
    )
    assert row[1] == "ecb"


def test_singleton_series_parses_with_null_optional_fields():
    # A series with a single distinct date has no interval to compute: the
    # producer omits interval_days/next_expected/days_until/status entirely
    # rather than emitting them as explicit JSON nulls. A line missing these
    # optional fields must still parse, with None in those tuple positions.
    obj = {
        "bank_code": "us",
        "doc_type": "C1",
        "last": "2026-08-01",
        "expected_per_year": 26,
        "n_3y": 1,
    }
    row = parse_cadence_line(
        json.dumps(obj), "cadence.jsonl", 1, RUN_TS, CORPUS
    )
    assert row == (
        "central-bank", "us", "C1", "2026-08-01",
        None, None, None, None,  # interval_days, next_expected, days_until, status
        26, 1, RUN_TS, None,
    )


def test_unknown_fields_go_to_extra():
    row = parse_cadence_line(
        make_line(muted=True), "cadence.jsonl", 1, RUN_TS, CORPUS
    )
    assert json.loads(row[11]) == {"muted": True}


def test_missing_key_field_skips_line():
    line = make_line()
    obj = json.loads(line)
    del obj["doc_type"]
    assert parse_cadence_line(
        json.dumps(obj), "cadence.jsonl", 1, RUN_TS, CORPUS
    ) is None


def test_corrupt_json_line_skips():
    assert parse_cadence_line(
        "{not json", "cadence.jsonl", 3, RUN_TS, CORPUS
    ) is None


def test_blank_line_skips():
    assert parse_cadence_line("   ", "cadence.jsonl", 4, RUN_TS, CORPUS) is None


# --- file loading --------------------------------------------------------

def test_load_cadence_rows_reads_all_valid_lines(tmp_path):
    from ingest_cadence import load_cadence_rows

    path = tmp_path / "cadence.jsonl"
    path.write_text(make_line() + "\n" + make_line(bank_code="fr") + "\n")
    rows = load_cadence_rows(str(path), RUN_TS, CORPUS)
    assert [r[1] for r in rows] == ["us", "fr"]


def test_load_cadence_rows_skips_bad_lines_keeps_good(tmp_path):
    from ingest_cadence import load_cadence_rows

    path = tmp_path / "cadence.jsonl"
    path.write_text("{corrupt\n" + make_line() + "\n\n")
    rows = load_cadence_rows(str(path), RUN_TS, CORPUS)
    assert len(rows) == 1


# --- corpus contradiction (vault #6 bundled item, Spec W18) ----------------

import logging  # noqa: E402

from ingest_cadence import load_cadence_rows  # noqa: E402


def test_matching_corpus_field_is_accepted_and_not_copied_to_extra():
    row = parse_cadence_line(make_line(corpus=CORPUS), "cadence.jsonl", 1, RUN_TS, CORPUS)
    assert row[0] == CORPUS
    assert row[-1] is None


def test_contradicting_corpus_skips_the_line_with_a_warning(caplog):
    counters = {}
    with caplog.at_level(logging.WARNING, logger="ingest_cadence"):
        row = parse_cadence_line(make_line(corpus="company"), "cadence.jsonl", 3,
                                 RUN_TS, CORPUS, counters)
    assert row is None
    assert counters == {"corpus_conflict": 1}
    msg = caplog.records[0].getMessage()
    assert "cadence.jsonl:3" in msg and "'company'" in msg and "'central-bank'" in msg


import pytest  # noqa: E402


@pytest.mark.parametrize("value", ["", "Central-Bank", "central-bank ", 0, False, ["central-bank"]])
def test_near_miss_corpus_values_are_contradictions(value):
    # Exact comparison, as for documents: no case folding, no trimming.
    assert parse_cadence_line(make_line(corpus=value), "c", 1, RUN_TS, CORPUS) is None


def test_explicit_null_corpus_means_absent():
    # JSON null is the same as no field (resolve_corpus), as for documents.
    assert parse_cadence_line(make_line(corpus=None), "c", 1, RUN_TS, CORPUS)[0] == CORPUS


def test_load_cadence_rows_summarises_rejections(tmp_path, caplog):
    p = tmp_path / "cadence.jsonl"
    p.write_text(
        make_line(corpus="company") + "\n" + make_line(bank_code="fr") + "\n"
        + make_line(corpus="company", bank_code="de") + "\n"
    )
    with caplog.at_level(logging.WARNING, logger="ingest_cadence"):
        rows = load_cadence_rows(str(p), RUN_TS, CORPUS)
    assert [r[1] for r in rows] == ["fr"]
    assert any("Rejected 2 cadence line(s)" in r.getMessage() for r in caplog.records)


# --- Unstorable lines (review 2026-12-16, finding I5) -----------------------
#
# Each of these lines raised past the JSONDecodeError handler or failed the
# batch insert, so one of them in the file failed the ingest. They are skipped
# and counted instead; the exit code is unchanged.


def _rejected(line):
    counters = {}
    row = parse_cadence_line(line, "c", 1, RUN_TS, CORPUS, counters)
    return row is None and counters.get("invalid_lines") == 1


@pytest.mark.parametrize("line", ["[1, 2]", '"text"', "42", "null"])
def test_non_object_line_skips_and_counts(line):
    assert _rejected(line)


def test_nul_skips_and_counts():
    assert _rejected(make_line(status="over\u0000due"))
    assert _rejected(make_line(note={"deep": ["x\u0000"]}))


def test_lone_surrogate_skips_and_counts():
    assert _rejected(make_line(status="overdue \udc00"))


@pytest.mark.parametrize("field", ["interval_days", "days_until",
                                   "expected_per_year", "n_3y"])
@pytest.mark.parametrize("value", ["soon", True, [14], 2**40, float("nan")])
def test_non_numeric_integer_column_skips_and_counts(field, value):
    assert _rejected(make_line(**{field: value}))


def test_nan_in_extra_skips_and_counts():
    assert _rejected(make_line(score=float("inf")))


def test_huge_integer_skips_and_counts():
    line = make_line().replace('"n_3y": 78', '"n_3y": ' + "9" * 5000)
    assert _rejected(line)


def test_deeply_nested_line_skips_and_counts():
    line = make_line().replace('"n_3y": 78', '"n_3y": 78, "deep": '
                               + "[" * 100000 + "]" * 100000)
    assert _rejected(line)


def test_unstorable_lines_skipped_valid_lines_still_load(tmp_path, caplog):
    p = tmp_path / "cadence.jsonl"
    p.write_text("\n".join([
        make_line(),
        "[1, 2]",
        make_line(bank_code="b1", status="x\u0000"),
        make_line(bank_code="b2", interval_days="soon"),
        make_line(bank_code="b3").replace('"n_3y": 78', '"n_3y": ' + "9" * 5000),
        make_line(bank_code="fr"),
    ]) + "\n")
    with caplog.at_level(logging.WARNING, logger="ingest_cadence"):
        rows = load_cadence_rows(str(p), RUN_TS, CORPUS)
    assert [r[1] for r in rows] == ["us", "fr"]
    assert any("Skipped 4 invalid cadence line(s)" in r.getMessage()
               for r in caplog.records)


# --- One bad line costs one line (review 2026-12-21, I10) --------------------
#
# Each of these still failed the whole run: a byte that is not UTF-8 raised
# while the file was read, the others failed the batch insert.


@pytest.mark.parametrize("raw", [
    make_line(bank_code="@").encode().replace(b"@", b"f\xffr"),    # stray byte in a string
    make_line(status="retard\u00e9").encode().split(b"\\")[0] + b"\xc3",   # cut inside an accented letter
    make_line(bank_code="@").encode().replace(b"@", b"\xed\xa0\x80"),        # a surrogate, encoded
    make_line().encode("utf-16"),
], ids=["stray-byte", "cut-character", "encoded-surrogate", "utf-16"])
def test_undecodable_line_is_skipped_and_counted(tmp_path, caplog, raw):
    p = tmp_path / "cadence.jsonl"
    p.write_bytes(make_line().encode() + b"\n" + raw + b"\n"
                  + make_line(bank_code="fr", note="d\u00e9cal\u00e9").encode() + b"\n")
    with caplog.at_level(logging.WARNING, logger="ingest_cadence"):
        rows = load_cadence_rows(str(p), RUN_TS, CORPUS)
    assert [r[1] for r in rows] == ["us", "fr"]
    assert any("invalid cadence line(s)" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("field", ["last", "next_expected"])
@pytest.mark.parametrize("value", [
    "2026-13-45", "2026-02-30", "0000-01-01", "soon", " ", "2026-08", "2026-W31-6",
    "\uff12\uff10\uff12\uff16-08-01",         # digits, but not ASCII ones
    "yesterday", "infinity",                      # Postgres would store a date for these
    20260801, 1.5, True, {"at": "2026-08-01"}, ["2026-08-01"],
])
def test_impossible_date_skips_and_counts(field, value):
    assert _rejected(make_line(**{field: value}))


@pytest.mark.parametrize("value", [None, ""])
def test_absent_dates_are_still_null(value):
    row = parse_cadence_line(make_line(last=value, next_expected=value), "c", 1, RUN_TS, CORPUS)
    assert row[3] is None and row[5] is None


@pytest.mark.parametrize("field", ["status", "doc_type", "bank_code", "source_code"])
@pytest.mark.parametrize("value", [{"a": 1}, ["overdue"], [1, "a"], 5, True])
def test_non_text_field_skips_and_counts(field, value):
    assert _rejected(make_line(**{field: value}))


@pytest.mark.parametrize("field", ["doc_type", "bank_code"])
def test_key_too_long_for_the_index_skips_and_counts(field):
    assert _rejected(make_line(**{field: "k" * 3000}))
    assert _rejected(make_line(**{field: "\u00e9" * 1500}))   # 1,500 characters, 3,000 bytes


def test_repeated_series_keeps_the_last_line(tmp_path, caplog):
    p = tmp_path / "cadence.jsonl"
    p.write_text("\n".join([
        make_line(n_3y=78), make_line(doc_type="A1"), make_line(n_3y=79),
        make_line(bank_code=None, source_code="us", n_3y=80),    # the same series, new key name
        make_line(n_3y=81, last="2026-13-45"),                   # not a valid line: replaces nothing
    ]) + "\n")
    with caplog.at_level(logging.WARNING, logger="ingest_cadence"):
        rows = load_cadence_rows(str(p), RUN_TS, CORPUS)
    assert [(r[1], r[2], r[9]) for r in rows] == [("us", "C1", 80), ("us", "A1", 78)]
    messages = [r.getMessage() for r in caplog.records]
    assert any("cadence.jsonl:3" in m and "'us'" in m and "'C1'" in m for m in messages)
    assert any("Dropped 2 cadence line(s)" in m for m in messages)
