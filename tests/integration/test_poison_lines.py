"""Poison lines in the append-only side files (reviews 2026-12-16, A and I5, and
2026-12-21, I10).

Each bad line below used to reach the batch insert and fail it, so the whole
nightly run exited 1 and the passes after it never ran. Now the run succeeds,
the bad lines are skipped and every valid line is stored.
"""

import json
import random
import string

import pytest

from .conftest import fetch_all, make_doc, make_entry, run_ingest, write_manifest

pytestmark = pytest.mark.integration

HUGE_INT = "9" * 5000


def _run_report(run_id, **over):
    obj = {
        "run_id": run_id, "tool": "central-bank-corpus", "command": "discover",
        "started_at": "2026-08-31T02:00:00+00:00",
        "finished_at": "2026-08-31T02:10:00+00:00",
        "outcome": "ok", "exit_code": 0,
        "totals": {"docs_seen": 1}, "sources": [],
    }
    obj.update(over)
    return json.dumps(obj)


def _trail(url, **over):
    return json.dumps({"bank": "ecb", "context": "listing", "url": url,
                       "error": "ReadTimeout: x", **over})


def test_poison_lines_are_skipped_and_every_pass_still_runs(
        clean_db, tmp_path, monkeypatch):
    write_manifest(tmp_path, "us.jsonl", [make_doc("d1")])
    (tmp_path / "runs.jsonl").write_text("\n".join([
        _run_report("good-1"),
        _run_report("nul", sources=[{"source_code": "us",
                                     "error_samples": ["bad\u0000byte"]}]),
        _run_report("bad-date", finished_at="2026-13-45T99:99:99"),
        _run_report("big-exit", exit_code=2**40),
        _run_report("nan", totals={"docs_seen": float("nan")}),
        _run_report("huge").replace('"exit_code": 0', '"exit_code": ' + HUGE_INT),
        _run_report("good-2"),
    ]) + "\n", encoding="utf-8")
    (tmp_path / "cadence.jsonl").write_text("\n".join([
        json.dumps(make_entry()),
        "[1, 2]",
        json.dumps(make_entry(bank_code="nul", status="x\u0000")),
        json.dumps(make_entry(bank_code="soon", interval_days="soon")),
        json.dumps(make_entry(bank_code="fr")),
    ]) + "\n", encoding="utf-8")
    (tmp_path / "discovery_errors.jsonl").write_text("\n".join([
        _trail("https://x/a"),
        _trail("https://x/big", http_status=2**40),
        _trail("https://x/nan", note=float("nan")),
        _trail("https://x/b"),
    ]) + "\n", encoding="utf-8")

    run_ingest(monkeypatch, clean_db, tmp_path)

    assert sorted(fetch_all(clean_db, "SELECT run_id FROM runs")) == [
        ("good-1",), ("good-2",)]
    assert sorted(fetch_all(clean_db, "SELECT source_code FROM cadence")) == [
        ("fr",), ("us",)]
    assert sorted(fetch_all(clean_db, "SELECT url FROM discovery_errors")) == [
        ("https://x/a",), ("https://x/b",)]


def _random_text(length):
    """Text Postgres cannot compress: an index entry holds what it stores."""
    rng = random.Random(length)
    return "".join(rng.choice(string.ascii_letters + string.digits) for _ in range(length))


def test_undecodable_and_unindexable_lines_cost_one_line_each(
        clean_db, tmp_path, monkeypatch):
    write_manifest(tmp_path, "us.jsonl", [make_doc("d1")])
    # The producer writes raw UTF-8 with os.write: stopped inside "é" (disk
    # full, power loss), it leaves a line that is not UTF-8. The file is
    # append-only, so that line used to fail every later night.
    accented = json.dumps(json.loads(_run_report(
        "good-2", sources=[{"source_code": "fr", "error_samples": ["délai dépassé"]}])),
        ensure_ascii=False).encode()
    cut = accented.replace(b"good-2", b"cut")
    cut = cut[:cut.index("é".encode()) + 1]
    (tmp_path / "runs.jsonl").write_bytes(b"\n".join([
        _run_report("good-1").encode(),
        cut,
        _run_report("@").encode().replace(b"@", b"byte-\xff"),
        _run_report("long-fraction", finished_at="2026-08-31T02:00:00." + "1" * 200).encode(),
        _run_report("unicode-fraction",
                    finished_at="2026-08-31T02:00:00.123456\u0663+00:00").encode(),
        _run_report(_random_text(3000)).encode(),
        _run_report("long-tool", tool=_random_text(3000)).encode(),
        accented,
    ]) + b"\n")
    (tmp_path / "cadence.jsonl").write_bytes(b"\n".join([
        json.dumps(make_entry(n_3y=1)).encode(),               # repeated below
        json.dumps(make_entry(bank_code="@")).encode().replace(b"@", b"\xff"),
        json.dumps(make_entry(bank_code="b1", last="2026-13-45")).encode(),
        json.dumps(make_entry(bank_code="b2", next_expected=20260815)).encode(),
        json.dumps(make_entry(bank_code="b3", status={"code": "overdue"})).encode(),
        json.dumps(make_entry(bank_code="b4", doc_type=[1, "a"])).encode(),
        json.dumps(make_entry(bank_code=_random_text(3000))).encode(),
        json.dumps(make_entry()).encode(),
        json.dumps(make_entry(bank_code="fr")).encode(),
    ]) + b"\n")
    (tmp_path / "discovery_errors.jsonl").write_bytes(b"\n".join([
        _trail("https://x/a", ts="2026-12-01T00:00:00+01:00").encode(),
        _trail("https://x/offset", ts="2026-12-01T00:00:00+20:00").encode(),
        _trail("https://x/sub-second", ts="2026-12-01T00:00:00+05:30:15.5").encode(),
        _trail("https://x/long-bank", bank=_random_text(3000)).encode(),
        _trail("https://x/long-run", run_id=_random_text(3000)).encode(),
        _trail("https://x/b").encode(),
    ]) + b"\n")

    run_ingest(monkeypatch, clean_db, tmp_path)

    assert sorted(fetch_all(clean_db, "SELECT run_id FROM runs")) == [
        ("good-1",), ("good-2",)]
    assert fetch_all(clean_db, "SELECT error_samples FROM runs_sources") == [(["délai dépassé"],)]
    assert sorted(fetch_all(clean_db, "SELECT source_code, n_3y FROM cadence")) == [
        ("fr", 78), ("us", 78)]
    # An impossible ts costs the time only: the failure is kept, at ingestion
    # time, as for any other ts that cannot be read.
    assert sorted(fetch_all(clean_db, "SELECT url, seen_at_is_ingestion_time FROM discovery_errors")) == [
        ("https://x/a", False), ("https://x/b", True), ("https://x/offset", True),
        ("https://x/sub-second", True)]


@pytest.mark.parametrize("size, stored", [(2500, True), (2501, False)])
def test_the_longest_key_let_through_fits_every_index(clean_db, tmp_path, monkeypatch, size, stored):
    # MAX_KEY_BYTES must stay under what Postgres takes, with the longest
    # corpus code (32 characters) in front of it.
    corpus = "c" * 32
    write_manifest(tmp_path, "us.jsonl", [make_doc("d1", corpus=corpus)])
    key = _random_text(size)
    (tmp_path / "runs.jsonl").write_text(
        _run_report(key) + "\n" + _run_report("tool", tool=key) + "\n", encoding="utf-8")
    (tmp_path / "cadence.jsonl").write_text(
        json.dumps(make_entry(bank_code=key[:-2])) + "\n", encoding="utf-8")   # + doc_type "C1"
    (tmp_path / "discovery_errors.jsonl").write_text(
        _trail("https://x/bank", bank=key) + "\n" + _trail("https://x/run", run_id=key) + "\n",
        encoding="utf-8")

    run_ingest(monkeypatch, clean_db, tmp_path, corpus=corpus)

    counts = [fetch_all(clean_db, f"SELECT count(*) FROM {table}")[0][0]
              for table in ("runs", "cadence", "discovery_errors")]
    assert counts == ([2, 1, 2] if stored else [0, 0, 0])
