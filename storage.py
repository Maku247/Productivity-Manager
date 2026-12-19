"""SQLite persistence, browser-data validation, and versioned backup operations."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import re
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any


SCHEMA_VERSION = 2
BACKUP_FORMAT = "stillnote-backup"
BACKUP_VERSION = 1
MAX_COVER_BYTES = 20 * 1024 * 1024
DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ID_PATTERN = re.compile(r"^[^\x00-\x1f]{1,200}$")


class PayloadError(ValueError):
    """Raised when an import or backup does not match the supported data format."""


class DataConflict(RuntimeError):
    """Raised when importing would overwrite pre-existing SQLite app data."""


def _object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise PayloadError(f"{label} must be a JSON object.")
    return value


def _array(value: Any, label: str) -> list[Any]:
    if not isinstance(value, list):
        raise PayloadError(f"{label} must be a list.")
    return value


def _text(value: Any, label: str, *, allow_empty: bool = True, max_length: int = 10000) -> str:
    if not isinstance(value, str):
        raise PayloadError(f"{label} must be text.")
    result = value.strip() if label != "note body" else value
    if not allow_empty and not result.strip():
        raise PayloadError(f"{label} cannot be empty.")
    if len(result) > max_length:
        raise PayloadError(f"{label} exceeds the supported length.")
    return result


def _safe_id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not ID_PATTERN.fullmatch(value):
        raise PayloadError(f"{label} must be a non-empty ID of at most 200 characters.")
    return value


def _date(value: Any, label: str, *, optional: bool = False) -> str | None:
    if optional and value is None:
        return None
    if not isinstance(value, str) or not DATE_PATTERN.fullmatch(value):
        raise PayloadError(f"{label} must use YYYY-MM-DD format.")
    try:
        date.fromisoformat(value)
    except ValueError as error:
        raise PayloadError(f"{label} is not a valid calendar date.") from error
    return value


def _integer(value: Any, label: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise PayloadError(f"{label} must be a whole number from {minimum} to {maximum}.")
    return value


def _money_to_minor_units(value: Any, label: str, *, allow_zero: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise PayloadError(f"{label} must be a valid amount.")
    try:
        amount = Decimal(str(value))
        if not amount.is_finite():
            raise InvalidOperation
        amount = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        minor_units = int(amount * 100)
    except (InvalidOperation, ValueError, OverflowError) as error:
        raise PayloadError(f"{label} must be a valid amount.") from error
    if minor_units < 0 or (minor_units == 0 and not allow_zero):
        raise PayloadError(f"{label} must be greater than zero.")
    if minor_units > 9_000_000_000_000_000:
        raise PayloadError(f"{label} is larger than the supported amount.")
    return minor_units


def _amount_from_minor_units(value: int) -> float:
    return value / 100


def _json_object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise PayloadError(f"{label} must be a JSON object.")
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise PayloadError(f"{label} contains unsupported values.") from error
    return value


def normalize_browser_data(payload: Any) -> dict[str, Any]:
    """Validate a browser-origin snapshot without changing the source stores."""
    data = _object(payload, "Browser data")
    raw_notes = _array(data.get("notes", []), "Notes")
    raw_covers = _array(data.get("covers", []), "Cover images")
    raw_money = _object(data.get("money", {}), "Money data")

    notes: list[dict[str, Any]] = []
    note_ids: set[str] = set()
    known_note_fields = {
        "id", "title", "collection", "favorite", "updatedAt", "body",
        "rank", "dailyCheckDate", "cover", "extra"
    }
    for index, value in enumerate(raw_notes, 1):
        note = _object(value, f"Note {index}")
        note_id = _safe_id(note.get("id"), f"Note {index} ID")
        if note_id in note_ids:
            raise PayloadError(f"Note ID {note_id!r} appears more than once.")
        note_ids.add(note_id)
        updated_at = note.get("updatedAt", 0)
        if (isinstance(updated_at, bool) or not isinstance(updated_at, (int, float))
                or not math.isfinite(updated_at) or abs(updated_at) > 9_000_000_000_000_000):
            raise PayloadError(f"Note {note_id!r} has an invalid updated time.")
        rank = note.get("rank")
        if rank is not None:
            rank = _integer(rank, f"Rank for note {note_id!r}", 1, 2_147_483_647)
        favorite = note.get("favorite", False)
        if not isinstance(favorite, bool):
            raise PayloadError(f"Favorite state for note {note_id!r} must be true or false.")
        extra = note.get("extra")
        if extra is None:
            extra = {key: item for key, item in note.items() if key not in known_note_fields}
        extra = _json_object(extra, f"Extra fields for note {note_id!r}")
        notes.append({
            "id": note_id,
            "title": _text(note.get("title", ""), f"Title for note {note_id!r}", max_length=120),
            "collection": _text(note.get("collection", "Personal"), f"Collection for note {note_id!r}", allow_empty=False, max_length=200),
            "favorite": favorite,
            "updatedAt": int(updated_at),
            "body": _text(note.get("body", ""), "note body", max_length=5_000_000),
            "rank": rank,
            "dailyCheckDate": _date(note.get("dailyCheckDate"), f"Daily check for note {note_id!r}", optional=True),
            "extra": extra
        })
    ranked_notes: set[tuple[str, int]] = set()
    for note in notes:
        if note["rank"] is None:
            continue
        rank_key = (note["collection"], note["rank"])
        if rank_key in ranked_notes:
            raise PayloadError(
                f"Notes in collection {note['collection']!r} have duplicate rank {note['rank']}."
            )
        ranked_notes.add(rank_key)

    covers: list[dict[str, Any]] = []
    cover_ids: set[str] = set()
    for index, value in enumerate(raw_covers, 1):
        cover = _object(value, f"Cover {index}")
        note_id = _safe_id(cover.get("noteId"), f"Cover {index} note ID")
        if note_id in cover_ids:
            raise PayloadError(f"More than one cover was supplied for note ID {note_id!r}.")
        cover_ids.add(note_id)
        mime_type = _text(cover.get("mimeType", ""), f"Cover {index} media type", allow_empty=False, max_length=100)
        if not mime_type.startswith("image/"):
            raise PayloadError(f"Cover {index} is not an image.")
        encoded = cover.get("dataBase64")
        if not isinstance(encoded, str):
            raise PayloadError(f"Cover {index} has no encoded image data.")
        if len(encoded) > ((MAX_COVER_BYTES + 2) // 3) * 4:
            raise PayloadError(f"Cover {index} is larger than 20 MiB.")
        orphaned = cover.get("orphaned", note_id not in note_ids)
        if not isinstance(orphaned, bool):
            raise PayloadError(f"Cover {index} has an invalid orphaned-image flag.")
        try:
            image_data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as error:
            raise PayloadError(f"Cover {index} contains invalid encoded data.") from error
        if not image_data or len(image_data) > MAX_COVER_BYTES:
            raise PayloadError(f"Cover {index} must be between 1 byte and 20 MiB.")
        covers.append({
            "noteId": note_id,
            "mimeType": mime_type,
            "dataBase64": encoded,
            "orphaned": orphaned or note_id not in note_ids
        })

    transactions_raw = _array(raw_money.get("transactions", []), "Transactions")
    transactions: list[dict[str, Any]] = []
    transaction_ids: set[str] = set()
    for index, value in enumerate(transactions_raw, 1):
        transaction = _object(value, f"Transaction {index}")
        transaction_id = _safe_id(transaction.get("id"), f"Transaction {index} ID")
        if transaction_id in transaction_ids:
            raise PayloadError(f"Transaction ID {transaction_id!r} appears more than once.")
        transaction_ids.add(transaction_id)
        transaction_type = transaction.get("type")
        if transaction_type not in ("income", "expense"):
            raise PayloadError(f"Transaction {transaction_id!r} must be income or expense.")
        created_at = transaction.get("createdAt", 0)
        if (isinstance(created_at, bool) or not isinstance(created_at, (int, float))
                or not math.isfinite(created_at) or abs(created_at) > 9_000_000_000_000_000):
            raise PayloadError(f"Transaction {transaction_id!r} has an invalid created time.")
        transactions.append({
            "id": transaction_id,
            "type": transaction_type,
            "description": _text(transaction.get("description", ""), f"Description for transaction {transaction_id!r}", allow_empty=False, max_length=1000),
            "category": _text(transaction.get("category", ""), f"Category for transaction {transaction_id!r}", allow_empty=False, max_length=200),
            "amountMinorUnits": _money_to_minor_units(transaction.get("amount"), f"Amount for transaction {transaction_id!r}"),
            "date": _date(transaction.get("date"), f"Date for transaction {transaction_id!r}"),
            "createdAt": int(created_at)
        })

    fixed_deposit_raw = _object(raw_money.get("fixedDeposit", {}), "Fixed-deposit settings")
    principal_minor_units = _money_to_minor_units(
        fixed_deposit_raw.get("principal", 0), "Fixed-deposit principal", allow_zero=True
    )
    annual_rate = fixed_deposit_raw.get("annualRate", 0)
    if isinstance(annual_rate, bool) or not isinstance(annual_rate, (int, float)) or not math.isfinite(annual_rate) or not 0 <= annual_rate <= 100:
        raise PayloadError("Annual fixed-deposit rate must be between 0 and 100 percent.")
    term_months = _integer(fixed_deposit_raw.get("termMonths", 12), "Fixed-deposit term", 1, 360)
    net_period = raw_money.get("netPeriod", "weekly")
    if net_period not in ("weekly", "monthly"):
        raise PayloadError("Net-income period must be weekly or monthly.")
    money_known_fields = {"transactions", "fixedDeposit", "netPeriod", "extra"}
    money_extra = raw_money.get("extra")
    if money_extra is None:
        money_extra = {key: value for key, value in raw_money.items() if key not in money_known_fields}
    money_extra = _json_object(money_extra, "Other saved money settings")

    origin = data.get("sourceOrigin", "")
    if not isinstance(origin, str) or len(origin) > 500:
        raise PayloadError("Browser origin is invalid.")

    return {
        "notes": notes,
        "covers": covers,
        "money": {
            "transactions": transactions,
            "fixedDeposit": {
                "principalMinorUnits": principal_minor_units,
                "annualRate": float(annual_rate),
                "termMonths": term_months
            },
            "netPeriod": net_period,
            "extra": money_extra
        },
        "sourceOrigin": origin
    }


def normalize_backup(payload: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    backup = _object(payload, "Backup file")
    if backup.get("format") != BACKUP_FORMAT:
        raise PayloadError("This file is not a Stillnote backup.")
    if backup.get("version") != BACKUP_VERSION:
        raise PayloadError("This Stillnote backup version is not supported.")
    data = _object(backup.get("data"), "Backup data")
    normalized = normalize_browser_data(data)
    runs = backup.get("migrationRuns", [])
    if not isinstance(runs, list):
        raise PayloadError("Backup migration history must be a list.")
    validated_runs: list[dict[str, Any]] = []
    seen_fingerprints: set[str] = set()
    for index, value in enumerate(runs, 1):
        run = _object(value, f"Migration record {index}")
        fingerprint = run.get("fingerprint")
        if not isinstance(fingerprint, str) or not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
            raise PayloadError(f"Migration record {index} has an invalid fingerprint.")
        if fingerprint in seen_fingerprints:
            raise PayloadError(f"Migration record {index} duplicates an earlier fingerprint.")
        seen_fingerprints.add(fingerprint)
        imported_at = run.get("importedAt")
        if not isinstance(imported_at, str) or len(imported_at) > 100:
            raise PayloadError(f"Migration record {index} has an invalid timestamp.")
        source_origin = run.get("sourceOrigin", "")
        if not isinstance(source_origin, str) or len(source_origin) > 500:
            raise PayloadError(f"Migration record {index} has an invalid origin.")
        raw_counts = _object(run.get("counts"), f"Counts for migration record {index}")
        validated_runs.append({
            "fingerprint": fingerprint,
            "importedAt": imported_at,
            "sourceOrigin": source_origin,
            "counts": {
                "notes": _integer(raw_counts.get("notes"), "Migrated note count", 0, 10_000_000),
                "covers": _integer(raw_counts.get("covers"), "Migrated cover count", 0, 10_000_000),
                "transactions": _integer(raw_counts.get("transactions"), "Migrated transaction count", 0, 10_000_000)
            }
        })
    return normalized, validated_runs


class SQLiteRepository:
    """Owns the local database location, schema setup, and safe data operations."""

    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 10000")
        return connection

    @contextmanager
    def connection(self):
        connection = self.connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as connection:
            metadata_table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='app_metadata'"
            ).fetchone()
            if metadata_table:
                current = connection.execute(
                    "SELECT value FROM app_metadata WHERE key='schema_version'"
                ).fetchone()
                if current and int(current["value"]) > SCHEMA_VERSION:
                    raise RuntimeError("The local database was created by a newer Stillnote version.")

            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS app_metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS notes (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL DEFAULT '',
                    collection_name TEXT NOT NULL,
                    favorite INTEGER NOT NULL DEFAULT 0 CHECK (favorite IN (0, 1)),
                    updated_at INTEGER NOT NULL,
                    body_html TEXT NOT NULL DEFAULT '',
                    rank INTEGER CHECK (rank IS NULL OR rank > 0),
                    daily_check_date TEXT
                );
                CREATE TABLE IF NOT EXISTS note_covers (
                    note_id TEXT PRIMARY KEY REFERENCES notes(id) ON DELETE CASCADE,
                    mime_type TEXT NOT NULL,
                    image_data BLOB NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS orphaned_cover_blobs (
                    note_id TEXT PRIMARY KEY,
                    mime_type TEXT NOT NULL,
                    image_data BLOB NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS money_transactions (
                    id TEXT PRIMARY KEY,
                    transaction_type TEXT NOT NULL CHECK (transaction_type IN ('income', 'expense')),
                    description TEXT NOT NULL,
                    category TEXT NOT NULL,
                    amount_minor_units INTEGER NOT NULL CHECK (amount_minor_units > 0),
                    transaction_date TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS money_transactions_date_idx
                    ON money_transactions(transaction_date);
                CREATE TABLE IF NOT EXISTS fixed_deposit_settings (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    principal_minor_units INTEGER NOT NULL DEFAULT 0 CHECK (principal_minor_units >= 0),
                    annual_rate_percent REAL NOT NULL DEFAULT 0
                        CHECK (annual_rate_percent >= 0 AND annual_rate_percent <= 100),
                    term_months INTEGER NOT NULL DEFAULT 12 CHECK (term_months >= 1 AND term_months <= 360),
                    net_period TEXT NOT NULL DEFAULT 'weekly' CHECK (net_period IN ('weekly', 'monthly'))
                );
                INSERT OR IGNORE INTO fixed_deposit_settings (singleton) VALUES (1);
                CREATE TABLE IF NOT EXISTS money_metadata (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    extra_json TEXT NOT NULL DEFAULT '{}'
                );
                INSERT OR IGNORE INTO money_metadata (singleton) VALUES (1);
                CREATE TABLE IF NOT EXISTS migration_runs (
                    fingerprint TEXT PRIMARY KEY,
                    imported_at TEXT NOT NULL,
                    source_origin TEXT NOT NULL DEFAULT '',
                    note_count INTEGER NOT NULL,
                    cover_count INTEGER NOT NULL,
                    transaction_count INTEGER NOT NULL
                );
                """
            )
            note_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(notes)")
            }
            if "extra_json" not in note_columns:
                connection.execute(
                    "ALTER TABLE notes ADD COLUMN extra_json TEXT NOT NULL DEFAULT '{}'"
                )
            connection.execute(
                """
                INSERT INTO app_metadata (key, value) VALUES ('schema_version', ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                """,
                (str(SCHEMA_VERSION),),
            )
            connection.commit()

    def _summary(self, connection: sqlite3.Connection) -> dict[str, Any]:
        notes = connection.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
        covers = connection.execute(
            "SELECT (SELECT COUNT(*) FROM note_covers) + (SELECT COUNT(*) FROM orphaned_cover_blobs)"
        ).fetchone()[0]
        transactions = connection.execute("SELECT COUNT(*) FROM money_transactions").fetchone()[0]
        deposit = connection.execute(
            "SELECT principal_minor_units, annual_rate_percent, term_months, net_period "
            "FROM fixed_deposit_settings WHERE singleton=1"
        ).fetchone()
        money_extra = connection.execute(
            "SELECT extra_json FROM money_metadata WHERE singleton=1"
        ).fetchone()
        non_default_settings = bool(
            deposit and (
                deposit["principal_minor_units"] != 0
                or deposit["annual_rate_percent"] != 0
                or deposit["term_months"] != 12
                or deposit["net_period"] != "weekly"
            )
        )
        has_data = bool(notes or covers or transactions or non_default_settings)
        if money_extra:
            has_data = has_data or json.loads(money_extra["extra_json"]) != {}
        return {
            "noteCount": notes,
            "coverCount": covers,
            "transactionCount": transactions,
            "hasData": has_data
        }

    @staticmethod
    def _fingerprint(normalized: dict[str, Any]) -> str:
        canonical = json.dumps(normalized, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def preview_migration(self, payload: Any) -> dict[str, Any]:
        normalized = normalize_browser_data(payload)
        fingerprint = self._fingerprint(normalized)
        with self.connection() as connection:
            existing = self._summary(connection)
            imported = connection.execute(
                "SELECT 1 FROM migration_runs WHERE fingerprint=?", (fingerprint,)
            ).fetchone()
        return {
            "counts": {
                "notes": len(normalized["notes"]),
                "covers": len(normalized["covers"]),
                "transactions": len(normalized["money"]["transactions"])
            },
            "existing": existing,
            "alreadyImported": imported is not None,
            "canImport": imported is None and not existing["hasData"],
            "fingerprint": fingerprint
        }

    def import_browser_data(self, payload: Any) -> dict[str, Any]:
        normalized = normalize_browser_data(payload)
        fingerprint = self._fingerprint(normalized)
        imported_at = datetime.now(timezone.utc).isoformat()
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "SELECT 1 FROM migration_runs WHERE fingerprint=?", (fingerprint,)
            ).fetchone():
                connection.rollback()
                return {"alreadyImported": True, "counts": self.preview_migration(payload)["counts"]}
            summary = self._summary(connection)
            if summary["hasData"]:
                raise DataConflict(
                    "SQLite already contains app data. Browser import is limited to an empty database; "
                    "download a backup before choosing another recovery path."
                )

            for note in normalized["notes"]:
                connection.execute(
                    """
                    INSERT INTO notes
                    (id, title, collection_name, favorite, updated_at, body_html,
                     rank, daily_check_date, extra_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        note["id"], note["title"], note["collection"], int(note["favorite"]),
                        note["updatedAt"], note["body"], note["rank"], note["dailyCheckDate"],
                        json.dumps(note["extra"], ensure_ascii=False, allow_nan=False)
                    ),
                )

            now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
            for cover in normalized["covers"]:
                image_data = base64.b64decode(cover["dataBase64"], validate=True)
                if cover["orphaned"]:
                    connection.execute(
                        """
                        INSERT INTO orphaned_cover_blobs (note_id, mime_type, image_data, updated_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (cover["noteId"], cover["mimeType"], image_data, now_ms),
                    )
                else:
                    connection.execute(
                        """
                        INSERT INTO note_covers (note_id, mime_type, image_data, updated_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (cover["noteId"], cover["mimeType"], image_data, now_ms),
                    )

            for transaction in normalized["money"]["transactions"]:
                connection.execute(
                    """
                    INSERT INTO money_transactions
                    (id, transaction_type, description, category, amount_minor_units,
                     transaction_date, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        transaction["id"], transaction["type"], transaction["description"],
                        transaction["category"], transaction["amountMinorUnits"],
                        transaction["date"], transaction["createdAt"]
                    ),
                )
            deposit = normalized["money"]["fixedDeposit"]
            connection.execute(
                """
                UPDATE fixed_deposit_settings
                SET principal_minor_units=?, annual_rate_percent=?, term_months=?, net_period=?
                WHERE singleton=1
                """,
                (
                    deposit["principalMinorUnits"], deposit["annualRate"],
                    deposit["termMonths"], normalized["money"]["netPeriod"]
                ),
            )
            connection.execute(
                "UPDATE money_metadata SET extra_json=? WHERE singleton=1",
                (json.dumps(normalized["money"]["extra"], ensure_ascii=False, allow_nan=False),),
            )
            connection.execute(
                """
                INSERT INTO migration_runs
                (fingerprint, imported_at, source_origin, note_count, cover_count, transaction_count)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    fingerprint, imported_at, normalized["sourceOrigin"],
                    len(normalized["notes"]), len(normalized["covers"]),
                    len(normalized["money"]["transactions"])
                ),
            )
            connection.commit()

        return {
            "alreadyImported": False,
            "counts": {
                "notes": len(normalized["notes"]),
                "covers": len(normalized["covers"]),
                "transactions": len(normalized["money"]["transactions"])
            }
        }

    def export_backup(self) -> dict[str, Any]:
        with self.connection() as connection:
            notes: list[dict[str, Any]] = []
            for row in connection.execute(
                "SELECT id, title, collection_name, favorite, updated_at, body_html, rank, "
                "daily_check_date, extra_json FROM notes ORDER BY collection_name, rank, id"
            ):
                note = json.loads(row["extra_json"])
                note.update({
                    "id": row["id"],
                    "title": row["title"],
                    "collection": row["collection_name"],
                    "favorite": bool(row["favorite"]),
                    "updatedAt": row["updated_at"],
                    "body": row["body_html"],
                    "rank": row["rank"]
                })
                if row["daily_check_date"] is not None:
                    note["dailyCheckDate"] = row["daily_check_date"]
                notes.append(note)

            covers = []
            for table, orphaned in (("note_covers", False), ("orphaned_cover_blobs", True)):
                for row in connection.execute(
                    f"SELECT note_id, mime_type, image_data FROM {table} ORDER BY note_id"
                ):
                    covers.append({
                        "noteId": row["note_id"],
                        "mimeType": row["mime_type"],
                        "dataBase64": base64.b64encode(row["image_data"]).decode("ascii"),
                        "orphaned": orphaned
                    })

            transactions = []
            for row in connection.execute(
                "SELECT id, transaction_type, description, category, amount_minor_units, "
                "transaction_date, created_at FROM money_transactions ORDER BY transaction_date, id"
            ):
                transactions.append({
                    "id": row["id"],
                    "type": row["transaction_type"],
                    "description": row["description"],
                    "category": row["category"],
                    "amount": _amount_from_minor_units(row["amount_minor_units"]),
                    "date": row["transaction_date"],
                    "createdAt": row["created_at"]
                })
            deposit = connection.execute(
                "SELECT principal_minor_units, annual_rate_percent, term_months, net_period "
                "FROM fixed_deposit_settings WHERE singleton=1"
            ).fetchone()
            money_extra_row = connection.execute(
                "SELECT extra_json FROM money_metadata WHERE singleton=1"
            ).fetchone()
            runs = [
                {
                    "fingerprint": row["fingerprint"],
                    "importedAt": row["imported_at"],
                    "sourceOrigin": row["source_origin"],
                    "counts": {
                        "notes": row["note_count"],
                        "covers": row["cover_count"],
                        "transactions": row["transaction_count"]
                    }
                }
                for row in connection.execute(
                    "SELECT fingerprint, imported_at, source_origin, note_count, cover_count, "
                    "transaction_count FROM migration_runs ORDER BY imported_at"
                )
            ]
            money_extra = json.loads(money_extra_row["extra_json"]) if money_extra_row else {}

        return {
            "format": BACKUP_FORMAT,
            "version": BACKUP_VERSION,
            "exportedAt": datetime.now(timezone.utc).isoformat(),
            "data": {
                "notes": notes,
                "covers": covers,
                "money": {
                    "transactions": transactions,
                    "fixedDeposit": {
                        "principal": _amount_from_minor_units(deposit["principal_minor_units"]),
                        "annualRate": deposit["annual_rate_percent"],
                        "termMonths": deposit["term_months"]
                    },
                    "netPeriod": deposit["net_period"],
                    "extra": money_extra
                },
                "sourceOrigin": ""
            },
            "migrationRuns": runs
        }

    def read_app_data(self) -> dict[str, Any]:
        """Return the current Notes and Money state for the running application."""
        return self.export_backup()["data"]

    def save_notes(self, raw_notes: Any) -> dict[str, int]:
        """Validate and atomically replace note metadata without touching Money."""
        normalized = normalize_browser_data({
            "notes": raw_notes,
            "covers": [],
            "money": {}
        })
        notes = normalized["notes"]
        incoming_ids = {note["id"] for note in notes}

        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing_ids = {
                row["id"] for row in connection.execute("SELECT id FROM notes")
            }
            for note in notes:
                connection.execute(
                    """
                    INSERT INTO notes
                    (id, title, collection_name, favorite, updated_at, body_html,
                     rank, daily_check_date, extra_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        title=excluded.title,
                        collection_name=excluded.collection_name,
                        favorite=excluded.favorite,
                        updated_at=excluded.updated_at,
                        body_html=excluded.body_html,
                        rank=excluded.rank,
                        daily_check_date=excluded.daily_check_date,
                        extra_json=excluded.extra_json
                    """,
                    (
                        note["id"], note["title"], note["collection"], int(note["favorite"]),
                        note["updatedAt"], note["body"], note["rank"], note["dailyCheckDate"],
                        json.dumps(note["extra"], ensure_ascii=False, allow_nan=False)
                    ),
                )
            for note_id in existing_ids - incoming_ids:
                connection.execute("DELETE FROM notes WHERE id=?", (note_id,))
        return {"notes": len(notes)}

    def save_money(self, raw_money: Any) -> dict[str, int]:
        """Validate and atomically replace Money state without touching Notes."""
        normalized = normalize_browser_data({
            "notes": [],
            "covers": [],
            "money": raw_money
        })["money"]

        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM money_transactions")
            for transaction in normalized["transactions"]:
                connection.execute(
                    """
                    INSERT INTO money_transactions
                    (id, transaction_type, description, category, amount_minor_units,
                     transaction_date, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        transaction["id"], transaction["type"], transaction["description"],
                        transaction["category"], transaction["amountMinorUnits"],
                        transaction["date"], transaction["createdAt"]
                    ),
                )
            deposit = normalized["fixedDeposit"]
            connection.execute(
                """
                UPDATE fixed_deposit_settings
                SET principal_minor_units=?, annual_rate_percent=?, term_months=?, net_period=?
                WHERE singleton=1
                """,
                (
                    deposit["principalMinorUnits"], deposit["annualRate"],
                    deposit["termMonths"], normalized["netPeriod"]
                ),
            )
            connection.execute(
                "UPDATE money_metadata SET extra_json=? WHERE singleton=1",
                (json.dumps(normalized["extra"], ensure_ascii=False, allow_nan=False),),
            )
        return {"transactions": len(normalized["transactions"])}

    def save_note_cover(self, raw_cover: Any) -> dict[str, int]:
        """Validate and atomically add or replace an image cover for an existing note."""
        cover = _object(raw_cover, "Cover image")
        note_id = _safe_id(cover.get("noteId"), "Cover note ID")
        normalized = normalize_browser_data({
            "notes": [{
                "id": note_id,
                "collection": "Personal",
                "updatedAt": 0,
                "rank": 1
            }],
            "covers": [{
                "noteId": note_id,
                "mimeType": cover.get("mimeType"),
                "dataBase64": cover.get("dataBase64"),
                "orphaned": False
            }],
            "money": {}
        })["covers"][0]
        image_data = base64.b64decode(normalized["dataBase64"], validate=True)

        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT 1 FROM notes WHERE id=?", (note_id,)).fetchone() is None:
                raise DataConflict("That note no longer exists in SQLite; the cover was not saved.")
            connection.execute(
                """
                INSERT INTO note_covers (note_id, mime_type, image_data, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(note_id) DO UPDATE SET
                    mime_type=excluded.mime_type,
                    image_data=excluded.image_data,
                    updated_at=excluded.updated_at
                """,
                (
                    note_id, normalized["mimeType"], image_data,
                    int(datetime.now(timezone.utc).timestamp() * 1000)
                ),
            )
        return {"sizeBytes": len(image_data)}

    def delete_note_cover(self, raw_note_id: Any) -> bool:
        note_id = _safe_id(raw_note_id, "Cover note ID")
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            result = connection.execute("DELETE FROM note_covers WHERE note_id=?", (note_id,))
            return result.rowcount > 0

    def preview_restore(self, payload: Any) -> dict[str, Any]:
        normalized, _ = normalize_backup(payload)
        with self.connection() as connection:
            existing = self._summary(connection)
        return {
            "incoming": {
                "notes": len(normalized["notes"]),
                "covers": len(normalized["covers"]),
                "transactions": len(normalized["money"]["transactions"])
            },
            "existing": existing
        }

    def create_safety_backup(self) -> Path:
        backup_directory = self.database_path.parent / "backups"
        backup_directory.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = backup_directory / f"pre-restore-{timestamp}.sqlite3"
        suffix = 1
        while path.exists():
            path = backup_directory / f"pre-restore-{timestamp}-{suffix}.sqlite3"
            suffix += 1
        with self.connection() as source:
            destination = sqlite3.connect(path)
            try:
                source.backup(destination)
            finally:
                destination.close()
        return path

    def restore_backup(self, payload: Any) -> dict[str, Any]:
        normalized, runs = normalize_backup(payload)
        safety_backup = self.create_safety_backup()
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM notes")
            connection.execute("DELETE FROM orphaned_cover_blobs")
            connection.execute("DELETE FROM money_transactions")
            connection.execute("DELETE FROM migration_runs")
            connection.execute(
                "UPDATE fixed_deposit_settings SET principal_minor_units=0, annual_rate_percent=0, "
                "term_months=12, net_period='weekly' WHERE singleton=1"
            )
            connection.execute("UPDATE money_metadata SET extra_json='{}' WHERE singleton=1")

            for note in normalized["notes"]:
                connection.execute(
                    """
                    INSERT INTO notes
                    (id, title, collection_name, favorite, updated_at, body_html,
                     rank, daily_check_date, extra_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        note["id"], note["title"], note["collection"], int(note["favorite"]),
                        note["updatedAt"], note["body"], note["rank"], note["dailyCheckDate"],
                        json.dumps(note["extra"], ensure_ascii=False, allow_nan=False)
                    ),
                )

            now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
            for cover in normalized["covers"]:
                image_data = base64.b64decode(cover["dataBase64"], validate=True)
                if cover["orphaned"]:
                    connection.execute(
                        "INSERT INTO orphaned_cover_blobs (note_id, mime_type, image_data, updated_at) VALUES (?, ?, ?, ?)",
                        (cover["noteId"], cover["mimeType"], image_data, now_ms),
                    )
                else:
                    connection.execute(
                        "INSERT INTO note_covers (note_id, mime_type, image_data, updated_at) VALUES (?, ?, ?, ?)",
                        (cover["noteId"], cover["mimeType"], image_data, now_ms),
                    )

            for transaction in normalized["money"]["transactions"]:
                connection.execute(
                    """
                    INSERT INTO money_transactions
                    (id, transaction_type, description, category, amount_minor_units,
                     transaction_date, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        transaction["id"], transaction["type"], transaction["description"],
                        transaction["category"], transaction["amountMinorUnits"],
                        transaction["date"], transaction["createdAt"]
                    ),
                )
            deposit = normalized["money"]["fixedDeposit"]
            connection.execute(
                """
                UPDATE fixed_deposit_settings
                SET principal_minor_units=?, annual_rate_percent=?, term_months=?, net_period=?
                WHERE singleton=1
                """,
                (
                    deposit["principalMinorUnits"], deposit["annualRate"],
                    deposit["termMonths"], normalized["money"]["netPeriod"]
                ),
            )
            connection.execute(
                "UPDATE money_metadata SET extra_json=? WHERE singleton=1",
                (json.dumps(normalized["money"]["extra"], ensure_ascii=False, allow_nan=False),),
            )
            for run in runs:
                connection.execute(
                    """
                    INSERT INTO migration_runs
                    (fingerprint, imported_at, source_origin, note_count, cover_count, transaction_count)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run["fingerprint"], run["importedAt"], run["sourceOrigin"],
                        run["counts"]["notes"], run["counts"]["covers"],
                        run["counts"]["transactions"]
                    ),
                )
            connection.commit()

        return {
            "restored": {
                "notes": len(normalized["notes"]),
                "covers": len(normalized["covers"]),
                "transactions": len(normalized["money"]["transactions"])
            },
            "safetyBackup": str(safety_backup)
        }
