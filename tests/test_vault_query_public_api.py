"""The public surface of vault-query (query/docs/PUBLIC_API.md) stays importable and keeps
accepting the calls its two consumers make, so a refactor that would break the vault API or
myopenfund-mcp fails here.

``PUBLIC`` holds ``(module, name, calls)``: each call is the number of positional arguments and
the keyword names a consumer passes at its call sites (the vault API: ``api/main.py``,
``api/db.py`` and its tests; myopenfund-mcp ``d38ff3f``: ``src/myopenfund_mcp/vault/reader.py``
and, for ``RUN_COLUMNS``, its tests),
the caller's connection counted as the first positional argument. None marks a name the
consumers only import (a constant, an exception). Where a name is called in several ways, each
call is listed."""
import importlib
import inspect
import re
from pathlib import Path

import pytest

import vault_query

DOC = Path(__file__).resolve().parent.parent / "query" / "docs" / "PUBLIC_API.md"


def call(positional=0, *keywords):
    return positional, keywords


PUBLIC = [
    ("vault_query", "search_documents", [
        call(2, "sort_by", "sort_dir", "limit", "offset", "include_deleted"),             # API
        call(2, "sort_by", "sort_dir", "limit", "offset", "include_deleted", "columns"),  # MCP
    ]),
    ("vault_query", "get_document", [call(3), call(2, "corpus")]),
    ("vault_query", "corpus_stats", [call(2, "limit"), call(2, "corpus", "limit")]),
    ("vault_query", "runs_status", [
        call(1, "corpus", "source_code", "since", "until", "limit", "max_error_samples",
             "max_text_chars")]),
    ("vault_query", "recent_runs", [call(1, "corpus", "since", "until", "limit")]),
    ("vault_query", "source_health", [call(1, "corpus", "source_code")]),
    ("vault_query", "open_discovery_errors", [
        call(1, "corpus", "source_code", "limit", "max_text_chars")]),
    ("vault_query", "freshness", [call(1)]),
    ("vault_query", "list_vocabulary", [call(2, "kind", "limit")]),
    ("vault_query", "build_where_clause", [call(1), call(1, "include_deleted")]),
    ("vault_query", "InvalidQuery", None),
    ("vault_query", "DocTypeNeedsCorpus", None),
    ("vault_query", "SEARCH_COLUMNS", None),
    ("vault_query", "ALL_COLUMNS", None),
    ("vault_query", "VOCABULARY_KINDS", None),
    ("vault_query", "FILTERABLE_FIELDS", None),
    ("vault_query", "SORTABLE_FIELDS", None),
    ("vault_query", "GROUPABLE_FIELDS", None),
    ("vault_query.health", "RUN_COLUMNS", None),                 # MCP tests
    ("vault_query.filters", "check_text", [call(2)]),
    ("vault_query.filters", "FILTERABLE_FIELDS", None),
    ("vault_query.filters", "SORTABLE_FIELDS", None),
    ("vault_query.filters", "build_where_clause", [call(1), call(1, "include_deleted")]),
]

_IDS = [f"{m}.{n}" for m, n, _ in PUBLIC]
_CALLED = [p for p in PUBLIC if p[2] is not None]


def _resolve(module, name):
    return getattr(importlib.import_module(module), name)


@pytest.mark.parametrize(("module", "name", "calls"), PUBLIC, ids=_IDS)
def test_every_public_name_imports(module, name, calls):
    assert _resolve(module, name) is not None


@pytest.mark.parametrize(("module", "name", "calls"), _CALLED,
                         ids=[f"{m}.{n}" for m, n, _ in _CALLED])
def test_signatures_accept_the_consumers_calls(module, name, calls):
    # bind, not bind_partial: a new required parameter would break the callers too
    sig = inspect.signature(_resolve(module, name))
    for positional, keywords in calls:
        sig.bind(*[object()] * positional, **{k: object() for k in keywords})


def test_the_two_exceptions_keep_their_hierarchy():
    # Both consumers catch InvalidQuery; the MCP relies on DocTypeNeedsCorpus being one.
    assert issubclass(vault_query.InvalidQuery, ValueError)
    assert issubclass(vault_query.DocTypeNeedsCorpus, vault_query.InvalidQuery)


def test_the_column_constants_keep_their_types():
    # The MCP unpacks SEARCH_COLUMNS into a tuple, compares it as one, and tests subsets of
    # ALL_COLUMNS; its tests read RUN_COLUMNS the same way.
    from vault_query import health
    assert isinstance(vault_query.SEARCH_COLUMNS, tuple)
    assert isinstance(vault_query.ALL_COLUMNS, frozenset)
    assert isinstance(health.RUN_COLUMNS, tuple) and "bad_content" in health.RUN_COLUMNS
    assert set(vault_query.SEARCH_COLUMNS) <= vault_query.ALL_COLUMNS


def test_the_filters_names_are_the_top_level_objects():
    # api/db.py imports them from vault_query.filters, the MCP from vault_query: one object.
    from vault_query import filters
    for name in ("FILTERABLE_FIELDS", "SORTABLE_FIELDS", "build_where_clause"):
        assert getattr(filters, name) is getattr(vault_query, name), name


def _documented():
    rows = re.findall(r"^\| `([\w.]+)` \| `(\w+)` \|", DOC.read_text(encoding="utf-8"), re.M)
    assert rows, "no table rows parsed from PUBLIC_API.md"
    return rows


def test_list_matches_public_api_md():
    documented = _documented()
    assert len(documented) == len(set(documented)), "a name is listed twice in PUBLIC_API.md"
    assert sorted(documented) == sorted((m, n) for m, n, _ in PUBLIC)


def test_top_level_all_is_the_documented_top_level_surface():
    assert sorted(vault_query.__all__) == sorted(n for m, n in _documented() if m == "vault_query")
