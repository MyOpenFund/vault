"""Helpers shared by the vault ingesters (documents, runs, discovery errors)."""

import json
import re

# A NUL or a lone UTF-16 surrogate cannot be stored anywhere in a row: Postgres
# TEXT rejects NUL ("A string literal cannot contain NUL"), JSONB rejects the
# \u0000 escape, and a lone surrogate cannot be encoded to UTF-8. The ingested
# files are append-only, so one such line would fail the run every night forever.
UNSTORABLE_CHAR_RE = re.compile("[\x00\ud800-\udfff]")

# Postgres INTEGER range: a larger value fails the whole batch insert.
INT4_MIN, INT4_MAX = -(2**31), 2**31 - 1


def has_unstorable_char(value):
    """True when a string anywhere in `value` (dict keys included) holds a NUL
    or a lone surrogate. A valid surrogate pair in the JSON text decodes to one
    real character, so it never matches."""
    if isinstance(value, str):
        return UNSTORABLE_CHAR_RE.search(value) is not None
    if isinstance(value, dict):
        return any(has_unstorable_char(k) or has_unstorable_char(v)
                   for k, v in value.items())
    if isinstance(value, list):
        return any(has_unstorable_char(v) for v in value)
    return False


def unstorable_reason(obj):
    """Why a decoded line cannot be stored at all, or None.

    A NUL or lone surrogate in any string (dict keys included), and a NaN or
    Infinity in any number: Python's decoder accepts them, but JSONB does not,
    and json.dumps would write them back as bare NaN/Infinity tokens. A line
    nested deeper than these recursive checks can walk is refused too.
    """
    try:
        if has_unstorable_char(obj):
            return "it holds a NUL or a lone surrogate, which Postgres cannot store"
        json.dumps(obj, allow_nan=False)
    except ValueError:
        return "it holds a NaN or an Infinity, which JSONB cannot store"
    except RecursionError:
        return "it is nested too deeply to check"
    return None


def int4_or_none(value):
    """True when `value` is null or an int (not a bool) Postgres INTEGER holds."""
    if value is None:
        return True
    if isinstance(value, bool) or not isinstance(value, int):
        return False
    return INT4_MIN <= value <= INT4_MAX


def resolve_corpus(manifest_value, default_corpus):
    """Resolve a line's corpus against the service's expectation.

    Absent field -> the service default applies. Present and equal ->
    accepted (self-describing input; the env var acts as a consistency
    check). Present and different -> None, meaning the line must be
    rejected: this service is being fed another corpus's data, and
    guessing would corrupt the registry.
    """
    if manifest_value is None:
        return default_corpus
    if manifest_value == default_corpus:
        return manifest_value
    return None
