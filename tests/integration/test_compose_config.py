"""`docker compose config` over the committed `.env.example` (issue #5).

The unit test next door pins the literal text of `compose.yaml`; this one pins
what Docker actually makes of it. It is the only place that proves the three
things a text assertion cannot: that the file still parses after the healthcheck
and `DATABASE_URL` edits, that the repo as committed publishes no database
port and nothing on every interface, and — by uncommenting them into a scratch
copy — that the two commented `ports:` lines an operator is told to enable are valid YAML in the right place
and resolve to the loopback rather than to every interface.
"""
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parent.parent.parent
COMPOSE = ROOT / "compose.yaml"


def compose_available():
    try:
        subprocess.run(["docker", "compose", "version"],
                       capture_output=True, check=True, timeout=30)
        return True
    except Exception:
        return False


def render(compose_path):
    """`docker compose config` as parsed JSON, or a failing assertion."""
    out = subprocess.run(
        ["docker", "compose", "--project-directory", str(ROOT),
         "--env-file", str(ROOT / ".env.example"),
         "-f", str(compose_path), "config", "--format", "json"],
        cwd=ROOT, capture_output=True, text=True, timeout=180,
    )
    assert out.returncode == 0, f"compose config failed:\n{out.stderr}"
    return json.loads(out.stdout)


@pytest.fixture(scope="module")
def as_committed():
    if not compose_available():
        pytest.skip("docker compose unavailable")
    return render(COMPOSE)


@pytest.fixture(scope="module")
def with_the_port_published(tmp_path_factory):
    """The same file with the commented `ports:` block enabled.

    This is what the NAS runs. Uncommenting it here is what keeps those two
    lines honest: a comment is never parsed, so a typo in them would otherwise
    only surface on the deployment, at the worst possible moment.
    """
    if not compose_available():
        pytest.skip("docker compose unavailable")
    text = COMPOSE.read_text()
    enabled = re.sub(r"^(\s*)#(ports:|  - \"\$\{POSTGRES_BIND_ADDR)",
                     r"\1\2", text, flags=re.M)
    assert "\n    ports:\n" in enabled, "the commented ports: block was not found"
    scratch = tmp_path_factory.mktemp("compose") / "compose.yaml"
    scratch.write_text(enabled)
    return render(scratch)


def published(rendered, service):
    return [(p.get("host_ip"), str(p.get("published")), str(p.get("target")))
            for p in rendered["services"][service].get("ports", [])]


def test_the_committed_compose_publishes_no_database_port(as_committed):
    assert published(as_committed, "postgres") == []


def test_uncommenting_the_block_publishes_on_the_loopback_by_default(
    with_the_port_published
):
    # No POSTGRES_BIND_ADDR in .env.example, so the ${...:-127.0.0.1} default
    # is what an operator who forgets to set it gets: host-local, not the world.
    assert published(with_the_port_published, "postgres") == [
        ("127.0.0.1", "5432", "5432")]


@pytest.mark.parametrize("variant", ["as_committed", "with_the_port_published"])
def test_no_service_is_published_on_every_interface(variant, request):
    # Every service, not only postgres: Docker publishes by DNAT ahead of the
    # host firewall, so a port without a host_ip is reachable from every
    # network the host sits on — the api and Metabase included.
    for name, service in request.getfixturevalue(variant)["services"].items():
        for port in service.get("ports", []):
            assert port.get("host_ip") not in ("0.0.0.0", "", None), \
                f"{name} publishes on every interface: {port}"


def test_the_ui_ports_publish_on_the_loopback_by_default(as_committed):
    # No API_BIND_ADDR / METABASE_BIND_ADDR in .env.example (only commented),
    # so the ${...:-127.0.0.1} defaults are what a fresh deployment gets.
    assert published(as_committed, "api") == [("127.0.0.1", "8000", "8000")]
    assert published(as_committed, "metabase") == [("127.0.0.1", "3000", "3000")]


def test_the_api_connects_as_the_readonly_role(as_committed):
    url = as_committed["services"]["api"]["environment"]["DATABASE_URL"]
    assert url.startswith("postgresql://vault_readonly:"), url
    assert "docuser" not in url


def test_the_ingestion_service_carries_both_role_passwords(as_committed):
    env = as_committed["services"]["ingestion"]["environment"]
    assert env["VAULT_ORCHESTRATOR_PASSWORD"]
    assert env["VAULT_READONLY_PASSWORD"]


def test_the_api_image_builds_from_the_repo_root(as_committed):
    """The api image installs query/ (vault-query) too, so its build context is
    the repo root and its Dockerfile is named relative to it; `build: ./api`
    would lose query/ from the context and fail at `COPY query`."""
    build = as_committed["services"]["api"]["build"]
    assert Path(build["context"]) == ROOT
    assert build["dockerfile"] == "api/Dockerfile"


def test_the_ingestion_image_builds_from_the_repo_root(as_committed):
    """The ingestion image copies contract/ (vault-contract) next to ingest.py,
    so, as for the api, its build context is the repo root."""
    build = as_committed["services"]["ingestion"]["build"]
    assert Path(build["context"]) == ROOT
    assert build["dockerfile"] == "ingestion/Dockerfile"


def test_the_api_reads_files_under_corpus_roots(as_committed):
    api = as_committed["services"]["api"]
    assert api["environment"]["CORPUS_ROOTS"] == "central-bank=/cbdata"
    assert "RAW_DATA_DIR" not in api["environment"]
    mounts = {(v["target"], v.get("read_only", False)) for v in api["volumes"]}
    assert ("/cbdata", True) in mounts


def test_the_company_ingestion_is_off_by_default_and_runs_in_its_profile():
    """`docker compose up` leaves it out; the `company` profile (or `docker
    compose run ingestion-company`, which enables it) brings it in, built
    from the same image as `ingestion`."""
    if not compose_available():
        pytest.skip("docker compose unavailable")
    assert "ingestion-company" not in render(COMPOSE)["services"]
    out = subprocess.run(
        ["docker", "compose", "--project-directory", str(ROOT),
         "--env-file", str(ROOT / ".env.example"), "--profile", "company",
         "-f", str(COMPOSE), "config", "--format", "json"],
        cwd=ROOT, capture_output=True, text=True, timeout=180,
    )
    assert out.returncode == 0, out.stderr
    services = json.loads(out.stdout)["services"]
    company, ingestion = services["ingestion-company"], services["ingestion"]
    assert company["build"] == ingestion["build"]
    env = company["environment"]
    assert (env["CORPUS"], env["DATA_DIR"], env["MANIFEST_GLOBS"], env["VOCABULARY_PATH"]) == (
        "company", "/data", "manifest/*.jsonl", "/data/vocabulary.json")
    assert env["VAULT_READONLY_PASSWORD"] and env["VAULT_ORCHESTRATOR_PASSWORD"]
    assert company["restart"] == "no"
    [volume] = company["volumes"]
    assert (volume["target"], volume["read_only"]) == ("/data", True)
    # .env.example leaves COMPANY_MANIFEST_DIR commented out: the fallback
    # mount is an empty directory, and REQUIRE_MANIFESTS makes that run fail.
    assert volume["source"] == "/var/empty"
    assert env["REQUIRE_MANIFESTS"] == "1"
    honoured = subprocess.run(
        ["docker", "compose", "--project-directory", str(ROOT),
         "--env-file", str(ROOT / ".env.example"), "--profile", "company",
         "-f", str(COMPOSE), "config", "--format", "json"],
        cwd=ROOT, capture_output=True, text=True, timeout=180,
        env={**os.environ, "COMPANY_MANIFEST_DIR": "/srv/company-corpus/data"},
    )
    assert honoured.returncode == 0, honoured.stderr
    [volume] = json.loads(honoured.stdout)["services"]["ingestion-company"]["volumes"]
    assert volume["source"] == "/srv/company-corpus/data"
