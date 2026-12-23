# Public API

The names below are the public surface of vault-query (`myopenfund-vault-query`): what other
MyOpenFund code may import. Two consumers use it today:

- the vault API (`api/main.py`, `api/db.py` in this repo), and
- myopenfund-mcp (`src/myopenfund_mcp/vault/reader.py` at `d38ff3f`, which pins
  `myopenfund-vault-query>=0.1.0,<0.2`).

The list is the package's top-level `__all__`, the four names the vault API imports from
`vault_query.filters`, and `vault_query.health.RUN_COLUMNS`, which the MCP's tests read.

**Promise.** Each name stays importable at the path below, and keeps accepting the calls listed in
the table, within 0.x. A name is deprecated in one release before it is removed or its call
changes. Everything else is internal: a module-level name that is not in this table (`check_int`,
`escape_like`, `doc_type_needs_corpus`, `MAX_BOUND`, ...) can change in any release.

**Guard.** `tests/test_vault_query_public_api.py` imports every name of the table and checks that
its signature still accepts the calls the two consumers make (the number of positional arguments
and the keyword names, read from their call sites). It also checks that the table equals the
test's own list, and that the top-level `__all__` equals the table's `vault_query` rows. A refactor
that would break the API or the MCP fails the vault's CI. Adding a name to the surface means adding
it to the table, to the test and, for a top-level name, to `__all__`.

Every query function takes an open psycopg2 connection owned by the caller as its first argument
(the module docstring says how to open it: autocommit, or a rollback after each call);
`build_where_clause` and `check_text` take none.

| module | name | kind | who uses it, and how |
|---|---|---|---|
| `vault_query` | `search_documents` | function | API and MCP: a filtered, sorted page of documents and the filtered total (`search_documents(conn, filters, sort_by=, sort_dir=, limit=, offset=, include_deleted=)`; the MCP adds `columns=`) |
| `vault_query` | `get_document` | function | API: `get_document(conn, doc_id, corpus)`; MCP: `get_document(conn, doc_id, corpus=)`. One row per corpus holding the `doc_id` |
| `vault_query` | `corpus_stats` | function | API and MCP: counts grouped by one field (`corpus_stats(conn, group_by, corpus=, limit=)`) |
| `vault_query` | `runs_status` | function | MCP: one row per (run, source), newest first (`corpus=`, `source_code=`, `since=`, `until=`, `limit=`, `max_error_samples=`, `max_text_chars=`) |
| `vault_query` | `recent_runs` | function | MCP: one row per run (`corpus=`, `since=`, `until=`, `limit=`) |
| `vault_query` | `source_health` | function | MCP: the `source_health` view as is (`corpus=`, `source_code=`) |
| `vault_query` | `open_discovery_errors` | function | MCP: unresolved discovery failures (`corpus=`, `source_code=`, `limit=`, `max_text_chars=`) |
| `vault_query` | `freshness` | function | MCP: live count and the last ingest, update and run times (`freshness(conn)`) |
| `vault_query` | `list_vocabulary` | function | MCP: the declared codes of a corpus (`list_vocabulary(conn, corpus, kind=, limit=)`) |
| `vault_query` | `build_where_clause` | function | the WHERE clause of `search_documents` (`build_where_clause(filters, include_deleted=)`); also re-exported by `api/db.py` |
| `vault_query` | `InvalidQuery` | exception | API: answered as HTTP 400; MCP: answered as `INVALID_ARGUMENT`. Raised for any refused argument |
| `vault_query` | `DocTypeNeedsCorpus` | exception | MCP: a subclass of `InvalidQuery`, raised when a `doc_type` filter (or a `corpus_stats` grouping by `doc_type`) comes without `corpus`. Its message starts with "doc_type needs corpus"; raised by `search_documents` or `corpus_stats` it also lists each corpus's codes, raised by `build_where_clause` alone it does not |
| `vault_query` | `SEARCH_COLUMNS` | constant | MCP: the narrow projection meant for result lists (a tuple); the MCP extends it and passes it as `columns=`. Not the default: `columns=None` selects every column, which the vault API relies on |
| `vault_query` | `ALL_COLUMNS` | constant | MCP: every column `columns=` may name (a frozenset) |
| `vault_query` | `VOCABULARY_KINDS` | constant | MCP: the `kind` values of `list_vocabulary` (a test keeps its own list equal) |
| `vault_query` | `FILTERABLE_FIELDS` | constant | the `filters` keys `search_documents` accepts |
| `vault_query` | `SORTABLE_FIELDS` | constant | the `sort_by` values |
| `vault_query` | `GROUPABLE_FIELDS` | constant | the `group_by` values of `corpus_stats` |
| `vault_query.health` | `RUN_COLUMNS` | constant | MCP tests: the columns of a `runs_status` row (a tuple; `bad_content` since 0.4.0) |
| `vault_query.filters` | `check_text` | function | API: refuses a NUL or non-UTF-8 path parameter before it reaches Postgres (`check_text(name, value)`, raises `InvalidQuery`) |
| `vault_query.filters` | `FILTERABLE_FIELDS` | constant | API: imported from this module by `api/db.py` (the same object as the top-level name) |
| `vault_query.filters` | `SORTABLE_FIELDS` | constant | API: checks `sort_by` before the query (same object as the top-level name) |
| `vault_query.filters` | `build_where_clause` | function | API: re-exported by `api/db.py` for its tests (same object as the top-level name) |

Not imported but relied on (no import, so outside the contract test):

- **Result rows** are dicts keyed by column name. The keys of `search_documents` are its
  projection (every column by default, `columns=None`; the named ones with `columns=`), and
  `search_documents` returns `(total, rows)`. The keys of the run and health functions are the
  columns of the vault views they read (`runs_sources`, `runs`, `source_health`,
  `discovery_errors`) and are documented in the vault README.
- **Error texts.** The MCP rewrites `vault_query.list_vocabulary` inside an `InvalidQuery` message
  into its own tool name, and its tests copy the `DocTypeNeedsCorpus` wording. A change to either
  text is a change for the MCP.
- **What the MCP's tests pin beyond this table.** `tests/test_vault_query_contract.py` asserts that
  `get_document`'s parameters are exactly `conn, doc_id, corpus`, and `tests/test_vault_tools.py`
  reads the source of `vault_query.documents.search_documents` for its `ORDER BY` tie-break
  (`NULLS LAST, doc_id, corpus`). Adding an optional parameter to `get_document`, moving
  `search_documents` out of `documents.py` or rewording that `ORDER BY` keeps this contract but
  breaks those MCP tests at the next pin bump: change them together.
- **Bounds.** `limit` and `offset` are refused above `2**31 - 1` (Postgres int4). The MCP's
  cursor bound (`paging.py`) follows it.
- **Transactions.** No function commits the caller's transaction. `search_documents` opens and
  ends its own read-only snapshot, and only on an idle autocommit connection.
- **Vault schema.** Every function reads the vault's tables and views by name: a vault older than
  the package raises `UndefinedColumn` / `UndefinedTable`, which the MCP maps to
  `SCHEMA_OUTDATED`. The vault README says which columns appeared when.
