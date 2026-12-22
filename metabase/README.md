# Metabase over the vault, as code

`cards.json` and `dashboards.json` are the truth for the vault's Metabase layer:
20 native-SQL cards on three dashboards. They are **edited by hand** here and
**applied** to a Metabase instance by `apply.py` — never the other way round. A
change made in the Metabase UI is overwritten on the next apply.

| File | What it holds |
|---|---|
| `cards.json` | One object per card: `code`, `name` (`"<code> · <title>"`), `description`, `display`, `visualization_settings`, `sql`, `tags` |
| `dashboards.json` | One object per dashboard: `name`, `description`, `filters`, and `cards` (grid placement + filter→tag mappings) |

## Dashboards

- **Vault — Corpus** (C0–C6) — what is in the corpus: volume, shape, coverage, document explorer.
- **Vault — Coverage & QC** (Q1–Q7) — what is missing, late or wrong. Q6 lists the banks
  whose crawler runs met bad content (wrong bytes served for a document); empty is healthy.
  Q7 lists the manifest rows the last ingestion of each corpus refused, per reason,
  from `ingestion_refusals`; empty is healthy. It shows every corpus at once, so the
  dashboard's corpus filter does not drive it.
- **Vault — RAG & Runs** (R1–R6) — is the machine healthy.

Dashboard 1's `doc_type` filter drives **C1, C3 and C4 only**: C2, C5 and C6
group *by* `doc_type` rather than filtering on it, so the catalogue gives them no
`doc_type` tag and the widget leaves them alone.

Dashboard 2's `as_of` filter maps onto Q1's and Q3's **`ref_date`** tag on
purpose — the two names mean the same thing ("evaluate as of this date"), and no
card on that dashboard has an `{{as_of}}` tag — so this is not a mis-wiring to
"fix".

The `collection` filter drives **Q4** on dashboard 2 and **R2** on dashboard 3. Each corpus has
its own collection: when you change the corpus, change the collection too. C4 reads the same tag,
but dashboard 1 has no such filter: change the collection there by opening the card itself.

## Conventions

- **SQL** is Metabase native SQL: `{{tag}}` is a simple variable (Text / Number /
  Date, never a Field Filter — simple variables work inside CTEs, which several
  cards depend on), `[[AND … {{tag}}]]` is an optional clause that disappears when
  the variable has no value.
- A tag substituted **outside** a `[[ ]]` block is `required` with a `default`, so
  the card always runs; a tag that only ever appears **inside** one is optional with
  `default: null`. `{{corpus}}` defaults to `central-bank`, `{{collection}}` to
  `central-bank-e5b-v1`, the collection `data-orchestrator` writes for that corpus.
- Every card reading `documents` carries `d.deleted_at IS NULL` (C0 carries it per
  `FILTER` clause, because reporting the soft-deleted count is its job).
- A document is `(corpus, doc_id)`: a card joining `rag_ingestions` to `documents`
  joins on both (`r.corpus = d.corpus AND r.doc_id = d.doc_id`), and a card with a
  `{{doc_type}}` filter also restricts `corpus` — a doc_type code belongs to its
  corpus's vocabulary (pinned by `test_rag_ingestions_joins_documents_on_corpus_and_doc_id`
  and `test_a_doc_type_filter_is_scoped_by_corpus`).
- A date variable that means "evaluate as of now" is written
  `coalesce(NULL::date [[, {{ref_date}}]], current_date)`: the optional block
  disappears when the widget is empty, so the card falls back to *today* instead
  of to a frozen literal. `{{ref_date}}` (Q1, Q3) uses it.
- Cards **read only**: no card creates or alters a schema object. The views they
  and tables they use (`rag_backlog`, read by Q4, `runs_sources`, read by Q6 and
  R6, and `ingestion_refusals`, read by Q7) belong to `ingestion/ingest.py`'s DDL train.
- **No bare cast on `runs` JSON.** One malformed row must not break a card, even
  an old one (R3's casts run before its `DISTINCT ON`). Per-source fields: read
  `runs_sources`, whose casts are guarded. `totals` counters: `CASE WHEN
  r.totals ->> 'k' ~ '^[0-9]{1,9}$' THEN (r.totals ->> 'k')::int END` (a negative,
  a float, a string or more than 9 digits → NULL); `sources`: `CASE WHEN
  jsonb_typeof(r.sources) = 'array' THEN r.sources ELSE '[]'::jsonb END`; a JSON
  boolean: a `CASE` on `jsonb_typeof(…) = 'boolean'` (not an `AND`, whose operand
  order Postgres does not promise).
- Dashboards are a 24-column grid; dashcards must not overlap.
- **No `?` anywhere in a card's SQL.** Metabase reaches Postgres through pgjdbc,
  which reads a bare `?` in a native query as a positional placeholder, so the
  JSONB operators `?`, `?|` and `?&` break the card at execution time (Metabase
  issues #1964, #14680, #41151). Write `jsonb_exists(col, 'key')`,
  `jsonb_exists_any(col, array[…])` and `jsonb_exists_all(col, array[…])`
  instead (pinned by `test_no_card_sql_contains_a_question_mark`).

## Deviations from the source catalogue

Four, all deliberate; everything else is the catalogue's SQL verbatim.

1. **Q5 · `error_type` → `error_class`.** The shipped `discovery_errors` table
   has `error_class`; the catalogue's *proposed* DDL called it `error_type`. The
   card fails with `UndefinedColumn` otherwise.
2. **No `CREATE VIEW` anywhere.** The catalogue ships `rag_backlog` as a
   `CREATE OR REPLACE VIEW` to run alongside Q4. The view now exists in the DDL
   train, so Q4 simply reads it and no card emits DDL (pinned by
   `test_no_card_creates_schema_objects`).
3. **`{{ref_date}}` (Q1, Q3) falls back to `current_date`, not to a literal.**
   The catalogue makes it required with "today" as the default, which in a
   checked-in file means a date that freezes forever. Both cards instead compute
   `as_of` in a `params` CTE as
   `coalesce(NULL::date [[, {{ref_date}}]], current_date)`, and the tag is
   optional with `default: null`. Empty widget → today; a date in the widget →
   that date. The same reasoning makes C4's `{{rag_state}}` optional: its whole
   predicate sits in one `[[AND ( … )]]` block, so an unset widget means "no
   restriction" rather than a card that refuses to run.
4. **R5 · `totals ? 'docs_path_metadata'` → `jsonb_exists(totals, …)`.** The
   catalogue uses the JSONB existence operator; Metabase sends native SQL through
   pgjdbc, which binds every bare `?` as a positional placeholder and so refuses
   the statement (Metabase issues #1964, #14680, #41151). `jsonb_exists` is the
   same function under a name that contains no `?` — identical semantics.

## Applying

```bash
METABASE_URL=https://… METABASE_API_KEY=… python metabase/apply.py --dry-run
```

`apply.py` is idempotent by card/dashboard name inside the `Vault` collection.
Authentication comes from `METABASE_API_KEY` or `METABASE_SESSION` in the
environment — never commit a key or an instance host name.

## Guards

- `tests/test_metabase_definitions.py` — schema, tag declarations, soft-delete
  filter, grid placement, filter/tag type agreement. No network, no database.
- `tests/integration/test_metabase_cards_sql.py` — renders every card the way
  Metabase does and executes it against a Postgres built by the real ingester,
  both with card defaults only and with every filter supplied.
