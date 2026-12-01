"""Portable token-only usage bundle validation and local export."""

import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


BUNDLE_FORMAT = "agent-budget-guard-usage"
BUNDLE_VERSION = 1
MAX_BUNDLE_BYTES = 5 * 1024 * 1024
MAX_BUNDLE_RECORDS = 10000
MAX_MODEL_LENGTH = 200
MAX_EVENT_ID_LENGTH = 128
MAX_TOKEN_COUNT = 10 ** 12
IMPORT_SOURCE = "portable-json-v1"
_EVENT_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_RECORD_FIELDS = {
    "event_id", "timestamp", "model", "input_tokens",
    "cached_input_tokens", "output_tokens",
}


class BundleValidationError(ValueError):
    def __init__(self, rejected_count: int = 1, status_code: int = 400):
        super().__init__("Usage bundle was rejected.")
        self.rejected_count = max(1, rejected_count)
        self.status_code = status_code


def normalize_timestamp(value: object) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > 64:
        raise BundleValidationError()
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, OverflowError) as error:
        raise BundleValidationError() from error
    try:
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise BundleValidationError()
        return parsed.astimezone(timezone.utc).isoformat(timespec="auto").replace("+00:00", "Z")
    except (ValueError, OverflowError) as error:
        raise BundleValidationError() from error


def _valid_count(value: object) -> bool:
    return (isinstance(value, int) and not isinstance(value, bool)
            and 0 <= value <= MAX_TOKEN_COUNT)


def validate_record(record: object) -> dict:
    if not isinstance(record, dict) or set(record) != _RECORD_FIELDS:
        raise BundleValidationError()
    event_id = record.get("event_id")
    model = record.get("model")
    if (not isinstance(event_id, str) or len(event_id) > MAX_EVENT_ID_LENGTH
            or not _EVENT_ID.fullmatch(event_id)):
        raise BundleValidationError()
    if (not isinstance(model, str) or not model.strip() or len(model) > MAX_MODEL_LENGTH
            or any(ord(char) < 32 or ord(char) == 127 for char in model)):
        raise BundleValidationError()
    inputs = record.get("input_tokens")
    cached = record.get("cached_input_tokens")
    outputs = record.get("output_tokens")
    if not all(_valid_count(value) for value in (inputs, cached, outputs)) or cached > inputs:
        raise BundleValidationError()
    return {
        "event_id": event_id,
        "timestamp": normalize_timestamp(record.get("timestamp")),
        "model": model.strip(),
        "input_tokens": inputs,
        "cached_input_tokens": cached,
        "output_tokens": outputs,
    }


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_nonstandard_number(_value):
    raise ValueError("invalid number")


def parse_usage_bundle(raw: bytes) -> list:
    if len(raw) > MAX_BUNDLE_BYTES:
        raise BundleValidationError(status_code=413)
    try:
        bundle = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_nonstandard_number,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as error:
        raise BundleValidationError() from error
    if not isinstance(bundle, dict) or set(bundle) != {"format", "version", "records"}:
        raise BundleValidationError()
    records = bundle.get("records")
    rejected = len(records) if isinstance(records, list) else 1
    version = bundle.get("version")
    if (bundle.get("format") != BUNDLE_FORMAT
            or not isinstance(version, int) or isinstance(version, bool)
            or version != BUNDLE_VERSION
            or not isinstance(records, list)
            or len(records) > MAX_BUNDLE_RECORDS):
        raise BundleValidationError(rejected, 413 if isinstance(records, list) and len(records) > MAX_BUNDLE_RECORDS else 400)
    try:
        return [validate_record(record) for record in records]
    except BundleValidationError as error:
        raise BundleValidationError(len(records)) from error


def export_local_usage_bundle(database: Path, output: Path) -> int:
    """Export normalized token metadata only, omitting all local source paths."""
    records = []
    if database.exists():
        with sqlite3.connect(str(database)) as conn:
            available = {row[1] for row in conn.execute("PRAGMA table_info(usage)")}
            required = {"source", "event_id", "model", "input_tokens", "output_tokens"}
            if not required.issubset(available):
                raise ValueError("Codex usage ledger has an unexpected schema")
            row_count = conn.execute("SELECT COUNT(*) FROM usage").fetchone()[0]
            if row_count > MAX_BUNDLE_RECORDS:
                raise ValueError("Usage ledger exceeds the portable bundle record limit")
            timestamp_col = "event_timestamp" if "event_timestamp" in available else "NULL"
            cached_col = "cached_input_tokens" if "cached_input_tokens" in available else "0"
            rows = conn.execute(
                "SELECT source, event_id, model, input_tokens, "
                f"{cached_col}, output_tokens, {timestamp_col} FROM usage ORDER BY source, event_id"
            ).fetchall()
        for source, event_id, model, inputs, cached, outputs, timestamp in rows:
            if not isinstance(source, str) or not isinstance(event_id, str) or not event_id:
                raise ValueError("Codex usage ledger contains an invalid record")
            opaque_id = hashlib.sha256((source + "\0" + event_id).encode("utf-8")).hexdigest()
            try:
                record = validate_record({
                    "event_id": opaque_id,
                    "timestamp": timestamp,
                    "model": model,
                    "input_tokens": inputs,
                    "cached_input_tokens": cached,
                    "output_tokens": outputs,
                })
            except BundleValidationError as error:
                raise ValueError("Codex usage ledger contains an invalid record") from error
            records.append(record)

    bundle = {"format": BUNDLE_FORMAT, "version": BUNDLE_VERSION, "records": records}
    encoded = (json.dumps(bundle, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    if len(encoded) > MAX_BUNDLE_BYTES:
        raise ValueError("Usage ledger exceeds the portable bundle size limit")
    output.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(str(output), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
    except Exception:
        os.close(descriptor)
        raise
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(encoded)
    return len(records)
