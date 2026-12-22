"""Deep review 2026-12-03 I1, I2, I3: `updated_at` is when the row's content
last changed (not the last run), `documents.id` is BIGINT, and `rag_stale`
lists the RAG rows whose document changed or was deleted since it was embedded.
"""
import psycopg2
import pytest

from .conftest import fetch_all, make_doc, run_ingest, write_manifest

pytestmark = pytest.mark.integration


def _q(pg_url, sql, params=()):
    conn = psycopg2.connect(pg_url)
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall() if cur.description else None
        conn.commit()
        return rows
    finally:
        conn.close()


def _ingest(monkeypatch, pg_url, tmp_path, docs):
    write_manifest(tmp_path / "manifest", "us.jsonl", docs)
    run_ingest(monkeypatch, pg_url, tmp_path)


def _stamps(pg_url, doc_id):
    (row,) = _q(pg_url, "SELECT updated_at, last_seen_at FROM documents WHERE doc_id = %s",
                (doc_id,))
    return row


def test_an_unchanged_row_keeps_its_updated_at(clean_db, tmp_path, monkeypatch):
    _ingest(monkeypatch, clean_db, tmp_path, [make_doc("d1"), make_doc("d2")])
    d1_first, d1_seen = _stamps(clean_db, "d1")
    d2_first, _ = _stamps(clean_db, "d2")

    _ingest(monkeypatch, clean_db, tmp_path,
            [make_doc("d1"), make_doc("d2", title="a corrected title")])
    d1_second, d1_seen_again = _stamps(clean_db, "d1")
    d2_second, _ = _stamps(clean_db, "d2")

    assert d1_second == d1_first          # nothing changed: the content date stays
    assert d1_seen_again > d1_seen        # but the run saw it (the sweep relies on it)
    assert d2_second > d2_first           # a changed column moves it


@pytest.mark.parametrize("change", [
    {"sha256": "b" * 64},                 # the file was replaced
    {"extra_key": "x"},                   # extra is content too
    {"date": "2010-02-01"},
])
def test_any_content_column_moves_updated_at(clean_db, tmp_path, monkeypatch, change):
    _ingest(monkeypatch, clean_db, tmp_path, [make_doc("d1", sha256="a" * 64)])
    before, _ = _stamps(clean_db, "d1")
    _ingest(monkeypatch, clean_db, tmp_path, [make_doc("d1", **{"sha256": "a" * 64, **change})])
    after, _ = _stamps(clean_db, "d1")
    assert after > before


def test_a_resurrected_row_moves_updated_at(clean_db, tmp_path, monkeypatch):
    _ingest(monkeypatch, clean_db, tmp_path, [make_doc("d1"), make_doc("d2")])
    _ingest(monkeypatch, clean_db, tmp_path, [make_doc("d1")])          # d2 swept
    (deleted_at, deleted_stamp), = _q(
        clean_db, "SELECT deleted_at, updated_at FROM documents WHERE doc_id = 'd2'")
    assert deleted_at is not None
    _ingest(monkeypatch, clean_db, tmp_path, [make_doc("d1"), make_doc("d2")])  # same content
    (deleted_at, back_stamp), = _q(
        clean_db, "SELECT deleted_at, updated_at FROM documents WHERE doc_id = 'd2'")
    assert deleted_at is None and back_stamp > deleted_stamp


def test_updated_at_is_never_rewound(clean_db, tmp_path, monkeypatch):
    # A row stamped later than this run (a newer concurrent run got there
    # first): a change keeps the newer stamp, as last_seen_at does.
    _ingest(monkeypatch, clean_db, tmp_path, [make_doc("d1")])
    _q(clean_db, "UPDATE documents SET updated_at = now() + interval '1 day' WHERE doc_id = 'd1'")
    (future,), = _q(clean_db, "SELECT updated_at FROM documents WHERE doc_id = 'd1'")
    _ingest(monkeypatch, clean_db, tmp_path, [make_doc("d1", title="changed")])
    assert _stamps(clean_db, "d1")[0] == future


def test_documents_id_is_bigint(clean_db, tmp_path, monkeypatch):
    run_ingest(monkeypatch, clean_db, tmp_path)
    assert fetch_all(clean_db, (
        "SELECT data_type FROM information_schema.columns "
        "WHERE table_name = 'documents' AND column_name = 'id'")) == [("bigint",)]
    assert fetch_all(clean_db, (
        "SELECT data_type FROM information_schema.sequences "
        "WHERE sequence_name = 'documents_id_seq'")) == [("bigint",)]


def test_an_int4_id_is_widened_in_place_and_keeps_its_values(clean_db, tmp_path, monkeypatch):
    # A deployment from before the change: the train widens the column and the
    # sequence, the ids already given stay, and the next id follows them.
    _ingest(monkeypatch, clean_db, tmp_path, [make_doc("d1")])
    _q(clean_db, "ALTER TABLE documents ALTER COLUMN id TYPE integer")
    _q(clean_db, "ALTER SEQUENCE documents_id_seq AS integer")
    (old_id,), = _q(clean_db, "SELECT id FROM documents WHERE doc_id = 'd1'")
    monkeypatch.setenv("VAULT_DDL_FORCE", "1")
    _ingest(monkeypatch, clean_db, tmp_path, [make_doc("d1"), make_doc("d2")])
    assert fetch_all(clean_db, (
        "SELECT data_type FROM information_schema.columns "
        "WHERE table_name = 'documents' AND column_name = 'id'")) == [("bigint",)]
    rows = dict(_q(clean_db, "SELECT doc_id, id FROM documents"))
    assert rows["d1"] == old_id and rows["d2"] > old_id


UPSERT_RAG = """
INSERT INTO rag_ingestions (doc_id, collection, corpus, source_code,
                            embedding_model, embedding_version, chunk_count, source_sha256)
VALUES (%s, 'cb-e5', 'central-bank', 'us', 'e5', 'v1', 3, %s)
"""


def test_rag_stale_lists_changed_and_deleted_documents(clean_db, tmp_path, monkeypatch):
    docs = [make_doc("same", sha256="a" * 64), make_doc("changed", sha256="b" * 64),
            make_doc("gone", sha256="c" * 64), make_doc("unhashed", sha256="d" * 64),
            make_doc("lost_hash", sha256="e" * 64)]
    _ingest(monkeypatch, clean_db, tmp_path, docs)
    for doc_id, embedded in [("same", "a" * 64), ("changed", "b" * 64), ("gone", "c" * 64),
                             ("unhashed", None), ("lost_hash", "e" * 64)]:
        _q(clean_db, UPSERT_RAG, (doc_id, embedded))

    _ingest(monkeypatch, clean_db, tmp_path, [
        make_doc("same", sha256="a" * 64), make_doc("changed", sha256="f" * 64),
        make_doc("unhashed", sha256="9" * 64), make_doc("lost_hash")])   # gone: swept

    rows = fetch_all(clean_db, (
        "SELECT doc_id, reason, embedded_sha256, current_sha256 FROM rag_stale ORDER BY doc_id"))
    assert rows == [
        ("changed", "content_changed", "b" * 64, "f" * 64),
        ("gone", "deleted", "c" * 64, "c" * 64),
    ]
    # Not listed: the same bytes; a row embedded before the column existed
    # (NULL: unknown, not stale); a document that no longer carries a hash.
