import json
import os
import subprocess
import time
import uuid

import pytest

import psycopg2

# The Postgres image the fixture starts: the Docker Official Image postgres:16
# served by the AWS public mirror (same digest as Docker Hub), which anonymous
# runners can pull without Docker Hub's limits. CI pre-pulls the same image.
# VAULT_IT_POSTGRES_IMAGE overrides it, e.g. postgres:16 to pull from Docker Hub.
POSTGRES_IMAGE_DEFAULT = "public.ecr.aws/docker/library/postgres:16"
POSTGRES_IMAGE = os.environ.get("VAULT_IT_POSTGRES_IMAGE", "").strip() or POSTGRES_IMAGE_DEFAULT


def docker_available():
    try:
        subprocess.run(
            ["docker", "info"], capture_output=True, check=True, timeout=10
        )
        return True
    except Exception:
        return False


@pytest.fixture(scope="module")
def pg_url():
    if not docker_available():
        pytest.skip("docker unavailable")

    name = f"vault-it-{uuid.uuid4().hex[:8]}"
    try:
        subprocess.run(
            [
                "docker", "run", "-d", "--rm", "--name", name,
                "-e", "POSTGRES_PASSWORD=it",
                "-e", "POSTGRES_USER=docuser",
                "-e", "POSTGRES_DB=documents",
                "-p", "127.0.0.1:0:5432",
                POSTGRES_IMAGE,
            ],
            check=True, capture_output=True, timeout=300,
        )
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        pytest.skip(f"docker run timed out — image pull may be hung; pre-pull {POSTGRES_IMAGE}")
    try:
        url = None
        for _ in range(60):
            out = subprocess.run(
                ["docker", "port", name, "5432/tcp"],
                capture_output=True, text=True,
            )
            if out.returncode == 0 and out.stdout.strip():
                port = out.stdout.strip().splitlines()[0].rsplit(":", 1)[1]
                candidate = f"postgresql://docuser:it@127.0.0.1:{port}/documents"
                try:
                    psycopg2.connect(candidate).close()
                    url = candidate
                    break
                except Exception:
                    pass
            time.sleep(1)
        if url is None:
            raise RuntimeError("postgres container did not become ready")
        yield url
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


@pytest.fixture(autouse=True)
def fast_ddl_retries(monkeypatch):
    """Keep the DDL train's retry delays tiny for the whole integration suite.

    The production default (10,30 seconds) only matters when the train cannot
    get its locks; a test that provokes that on purpose would otherwise spend
    40 s sleeping. The lock_timeout itself keeps its default (5s) so ordinary
    contention on a loaded CI runner never trips it; the tests that want a
    blocked train to fail fast set their own.
    """
    monkeypatch.setenv("VAULT_DDL_RETRY_DELAYS", "0.05,0.05")


# Every table the ingestion run creates (the DDL train, ingest_cadence,
# ingest_runs, ingest_discovery_errors). Dropping them all hands each test an
# empty schema: a row or a table a previous test left behind (cadence used to
# survive, vault #6) can neither leak into an assertion nor mask a missing
# CREATE. vault_schema holds the train's fingerprint, so a test never inherits
# "schema current" either. The views go with their tables (CASCADE).
OWNED_TABLES = (
    "rag_ingestions", "documents", "cadence", "runs", "discovery_errors",
    "vocabulary", "ingestion_refusals", "vault_schema",
)


@pytest.fixture()
def clean_db(pg_url):
    """Drop every table (and, by CASCADE, every view) a run creates."""
    conn = psycopg2.connect(pg_url)
    conn.autocommit = True
    with conn.cursor() as cur:
        for table in OWNED_TABLES:
            cur.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
    conn.close()
    return pg_url


VAULT_ROLES = ("vault_orchestrator", "vault_readonly")


def role_conn(pg_url, role, password):
    """A connection authenticated as one of the provisioned vault roles."""
    return psycopg2.connect(f"postgresql://{role}:{password}@{pg_url.split('@', 1)[1]}")


def drop_vault_roles(pg_url):
    """Hand the cluster back without the roles a DDL train provisioned.

    Roles are cluster-level, not schema-level: `clean_db` cannot undo them, so
    a module that provisions them cleans up after itself. DROP OWNED BY first:
    it is what removes the grants and the ALTER DEFAULT PRIVILEGES entries that
    would otherwise make DROP ROLE fail.
    """
    from psycopg2 import sql

    conn = psycopg2.connect(pg_url)
    conn.autocommit = True
    with conn.cursor() as cur:
        for role in VAULT_ROLES:
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if cur.fetchone():
                ident = sql.Identifier(role)
                cur.execute(sql.SQL("DROP OWNED BY {}").format(ident))
                cur.execute(sql.SQL("DROP ROLE {}").format(ident))
    conn.close()


def write_manifest(directory, name, docs):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(
        "\n".join(json.dumps(d) for d in docs) + "\n", encoding="utf-8"
    )
    return path


def make_doc(doc_id, source="us", **overrides):
    """A central-bank manifest row in the contract form (pass corpus= for another)."""
    doc = {
        "doc_id": doc_id,
        "corpus": "central-bank",
        "source_code": source,
        "doc_type": "C1",
        "title": f"doc {doc_id}",
        "date": "2010-01-13",
        "year": 2010,
        "language": "en",
        "provenance": "bis_index",
        "local_path": f"raw/{source}/C1/2010/{doc_id}.pdf",
    }
    doc.update(overrides)
    return doc


def make_entry(**overrides):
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
    return obj


def write_cadence(directory, entries):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "cadence.jsonl"
    path.write_text(
        "".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8"
    )
    return path


def run_ingest(monkeypatch, pg_url, data_dir, corpus="central-bank", sweep="1.0"):
    import ingest

    monkeypatch.setenv("DATABASE_URL", pg_url)
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("CORPUS", corpus)
    monkeypatch.setenv("SWEEP_MAX_DELETE_FRACTION", sweep)
    ingest.main()


def lock_is_free(pg_url, key):
    """True if no session holds the advisory lock for `key` right now.

    There is no non-racy way to ask Postgres about one specific key, so this
    asks the only question that has a definite answer — try to take it — and
    hands it straight back when it succeeds. Used to pin that a run released
    what it held, on the failure path as well as the success one.
    """
    conn = psycopg2.connect(pg_url)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (key,))
            (got,) = cur.fetchone()
            if got:
                cur.execute("SELECT pg_advisory_unlock(hashtext(%s))", (key,))
        conn.commit()
        return got
    finally:
        conn.close()


def fetch_all(pg_url, query):
    # try/finally, not a bare close(): a query that raises would otherwise leak
    # an open read transaction, and the next test's `clean_db` DROP TABLE ...
    # CASCADE would block on its ACCESS SHARE lock until the suite timed out.
    conn = psycopg2.connect(pg_url)
    try:
        with conn.cursor() as cur:
            cur.execute(query)
            return cur.fetchall()
    finally:
        conn.close()
