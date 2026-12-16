"""Poison lines in the append-only side files (review 2026-12-16, A and I5).

Each bad line below used to reach the batch insert and fail it, so the whole
nightly run exited 1 and the passes after it never ran. Now the run succeeds,
the bad lines are skipped and every valid line is stored.
"""

import json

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
