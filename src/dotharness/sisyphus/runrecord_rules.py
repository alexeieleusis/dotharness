"""Pure item-encoding and record-validation rules for run records (standard library only, no I/O)."""

# ruff: noqa: TRY003
from __future__ import annotations

import hashlib
from typing import Any

STAGE_IN_PROGRESS = "in_progress"
STAGE_COMPLETE = "complete"
STAGE_STATUSES = (STAGE_IN_PROGRESS, STAGE_COMPLETE)

RECORD_SUFFIX = ".json"
_MAX_ENCODED = 120
_LITERAL = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")
_ASCII_FOLD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def fold_item(item: str) -> str:
    """ASCII-only case fold of an item reference (public helper name: ``fold_item``).

    Maps only ``A-Z`` to ``a-z``; every other code point is unchanged (no ``str.lower()``/``casefold()``,
    so non-ASCII letters such as ``é``/``É`` stay distinct). Pure and deterministic.
    """
    return item.translate(_ASCII_FOLD)


def encode_item(item: str) -> str:
    """Encode an item reference as a filesystem-safe, case-insensitive-safe stem.

    ASCII upper case is folded to lower case first (see :func:`fold_item`), so ``ENG-1`` and ``eng-1``
    share a stem. Injective modulo ASCII case: bytes in ``[a-z0-9-]`` stay literal, every other UTF-8 byte
    (including ``_``, non-ASCII, ``/`` and ``.``) becomes ``_XX`` lower hex.
    References whose encoding would be long get a truncated prefix plus the full
    SHA-256 of the folded reference, which keeps names within filesystem limits.
    """
    if not isinstance(item, str) or not item:
        raise ValueError("item reference must be a non-empty string")
    raw = fold_item(item).encode("utf-8")
    encoded = "".join(chr(b) if chr(b) in _LITERAL and b < 128 else f"_{b:02x}" for b in raw)
    if len(encoded) <= _MAX_ENCODED:
        return encoded
    return f"{encoded[: _MAX_ENCODED - 70]}__{hashlib.sha256(raw).hexdigest()}"


def _valid_resets(resets: Any) -> bool:
    return isinstance(resets, list) and all(
        isinstance(e, dict)
        and isinstance(e.get("at"), str)
        and (e.get("stage") is None or isinstance(e.get("stage"), str))
        and isinstance(e.get("keys"), dict)
        for e in resets
    )


def _valid_phases(phases: Any) -> bool:
    return isinstance(phases, dict) and all(
        isinstance(k, str) and k and isinstance(v, str) and v for k, v in phases.items()
    )


def validate_record_data(data: Any, item: str) -> str | None:
    if not isinstance(data, dict):
        return "top level is not a JSON object"
    for key in ("item", "stage", "stage_status", "checkpoint", "started_at", "updated_at", "retries"):
        if key not in data:
            return f"missing field {key!r}"
    stored = data["item"]
    if not isinstance(stored, str) or fold_item(stored) != fold_item(item):
        return f"item reference {stored!r} does not match {item!r}"
    problem = _validate_scalars(data)
    if problem:
        return problem
    if not _valid_retries(data["retries"]):
        return "field 'retries' must map strings to non-negative integers"
    return _validate_optional(data)


def _valid_retries(retries: Any) -> bool:
    return isinstance(retries, dict) and all(
        isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v >= 0 for k, v in retries.items()
    )


def _validate_optional(data: dict[str, Any]) -> str | None:
    if "resets" in data and not _valid_resets(data["resets"]):
        return "field 'resets' must be a list of reset events"
    if "base_branch" in data and (not isinstance(data["base_branch"], str) or not data["base_branch"]):
        return "field 'base_branch' must be a non-empty string"
    if "phases" in data and not _valid_phases(data["phases"]):
        return "field 'phases' must map non-empty strings to non-empty strings"
    return None


def _validate_scalars(data: dict[str, Any]) -> str | None:
    for key in ("stage", "checkpoint"):
        if data[key] is not None and not isinstance(data[key], str):
            return f"field {key!r} must be a string or null"
    if data["stage_status"] is not None and data["stage_status"] not in STAGE_STATUSES:
        return "field 'stage_status' has an unknown value"
    for key in ("started_at", "updated_at"):
        if not isinstance(data[key], str):
            return f"field {key!r} must be a string"
    return None
