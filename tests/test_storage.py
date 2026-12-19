import base64
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from storage import DataConflict, PayloadError, SQLiteRepository


def browser_fixture():
    return {
        "sourceOrigin": "http://127.0.0.1:4173",
        "notes": [
            {
                "id": "note-one",
                "title": "Fixture note",
                "collection": "Personal",
                "favorite": True,
                "updatedAt": 1797660000000,
                "body": "<p>Saved text</p>",
                "rank": 1,
                "dailyCheckDate": "2026-12-19",
                "customField": "retained"
            }
        ],
        "covers": [
            {
                "noteId": "note-one",
                "mimeType": "image/png",
                "dataBase64": base64.b64encode(b"\x89PNG fixture data").decode("ascii")
            },
            {
                "noteId": "deleted-note",
                "mimeType": "image/jpeg",
                "dataBase64": base64.b64encode(b"orphan fixture").decode("ascii")
            }
        ],
        "money": {
            "transactions": [
                {
                    "id": "tx-one",
                    "type": "income",
                    "description": "Fixture salary",
                    "category": "Work",
                    "amount": 123.45,
                    "date": "2026-12-19",
                    "createdAt": 1797660000000
                }
            ],
            "fixedDeposit": {
                "principal": 10000,
                "annualRate": 3.65,
                "termMonths": 12
            },
            "netPeriod": "monthly",
            "budgets": [{"category": "Legacy category", "amount": 55}]
        }
    }


class SQLiteMigrationBackupTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "stillnote.sqlite3"
        self.repository = SQLiteRepository(self.database_path)
        self.repository.initialize()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_upgrades_existing_foundation_schema_without_dropping_rows(self):
        old_path = Path(self.temp_dir.name) / "old.sqlite3"
        connection = sqlite3.connect(old_path)
        try:
            connection.executescript(
                """
                CREATE TABLE app_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO app_metadata VALUES ('schema_version', '1');
                CREATE TABLE notes (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '',
                    collection_name TEXT NOT NULL, favorite INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL, body_html TEXT NOT NULL DEFAULT '',
                    rank INTEGER, daily_check_date TEXT
                );
                INSERT INTO notes (id, collection_name, updated_at) VALUES ('old-note', 'Personal', 1);
                CREATE TABLE note_covers (
                    note_id TEXT PRIMARY KEY REFERENCES notes(id) ON DELETE CASCADE,
                    mime_type TEXT NOT NULL, image_data BLOB NOT NULL, updated_at INTEGER NOT NULL
                );
                CREATE TABLE money_transactions (
                    id TEXT PRIMARY KEY, transaction_type TEXT NOT NULL,
                    description TEXT NOT NULL, category TEXT NOT NULL,
                    amount_minor_units INTEGER NOT NULL, transaction_date TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE fixed_deposit_settings (
                    singleton INTEGER PRIMARY KEY, principal_minor_units INTEGER NOT NULL DEFAULT 0,
                    annual_rate_percent REAL NOT NULL DEFAULT 0, term_months INTEGER NOT NULL DEFAULT 12,
                    net_period TEXT NOT NULL DEFAULT 'weekly'
                );
                INSERT INTO fixed_deposit_settings (singleton) VALUES (1);
                """
            )
        finally:
            connection.close()

        upgraded = SQLiteRepository(old_path)
        upgraded.initialize()
        with upgraded.connection() as connection:
            self.assertEqual(
                connection.execute("SELECT title FROM notes WHERE id='old-note'").fetchone()[0],
                ""
            )
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(notes)")}
            self.assertIn("extra_json", columns)
            self.assertEqual(
                connection.execute("SELECT value FROM app_metadata WHERE key='schema_version'").fetchone()[0],
                "2"
            )

    def test_import_preserves_notes_covers_money_and_legacy_fields(self):
        source = browser_fixture()
        preview = self.repository.preview_migration(source)
        self.assertTrue(preview["canImport"])
        self.assertEqual(preview["counts"], {"notes": 1, "covers": 2, "transactions": 1})

        result = self.repository.import_browser_data(source)
        self.assertFalse(result["alreadyImported"])
        duplicate = self.repository.import_browser_data(source)
        self.assertTrue(duplicate["alreadyImported"])

        with self.repository.connection() as connection:
            note = connection.execute(
                "SELECT title, collection_name, favorite, rank, daily_check_date, extra_json "
                "FROM notes WHERE id='note-one'"
            ).fetchone()
            self.assertEqual(note["title"], "Fixture note")
            self.assertEqual(note["collection_name"], "Personal")
            self.assertEqual(note["favorite"], 1)
            self.assertEqual(note["rank"], 1)
            self.assertEqual(note["daily_check_date"], "2026-12-19")
            self.assertEqual(json.loads(note["extra_json"]), {"customField": "retained"})

            cover = connection.execute(
                "SELECT mime_type, image_data FROM note_covers WHERE note_id='note-one'"
            ).fetchone()
            orphan = connection.execute(
                "SELECT image_data FROM orphaned_cover_blobs WHERE note_id='deleted-note'"
            ).fetchone()
            self.assertEqual(cover["mime_type"], "image/png")
            self.assertEqual(cover["image_data"], b"\x89PNG fixture data")
            self.assertEqual(orphan["image_data"], b"orphan fixture")
            self.assertEqual(connection.execute(
                "SELECT amount_minor_units FROM money_transactions WHERE id='tx-one'"
            ).fetchone()[0], 12345)
            deposit = connection.execute(
                "SELECT principal_minor_units, annual_rate_percent, term_months, net_period "
                "FROM fixed_deposit_settings"
            ).fetchone()
            self.assertEqual(tuple(deposit), (1000000, 3.65, 12, "monthly"))
            self.assertIn("budgets", json.loads(
                connection.execute("SELECT extra_json FROM money_metadata").fetchone()[0]
            ))

    def test_import_refuses_to_overwrite_existing_database(self):
        source = browser_fixture()
        self.repository.import_browser_data(source)
        with self.assertRaises(DataConflict):
            self.repository.import_browser_data({**source, "sourceOrigin": "http://another-origin"})
        with self.repository.connection() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM money_transactions").fetchone()[0], 1)

    def test_backup_restore_round_trip_and_atomic_failure_safety(self):
        self.repository.import_browser_data(browser_fixture())
        backup = self.repository.export_backup()
        self.assertEqual(self.repository.preview_restore(backup)["incoming"], {
            "notes": 1, "covers": 2, "transactions": 1
        })

        with self.repository.connection() as connection:
            connection.execute(
                "CREATE TRIGGER reject_test_note BEFORE INSERT ON notes "
                "WHEN NEW.id='force-failure' BEGIN SELECT RAISE(ABORT, 'fixture restore failure'); END"
            )
        failing_backup = self.repository.export_backup()
        failing_backup["data"]["notes"].append({
            "id": "force-failure",
            "title": "Force rollback",
            "collection": "Other",
            "favorite": False,
            "updatedAt": 1,
            "body": "",
            "rank": 1
        })
        with self.assertRaises(sqlite3.IntegrityError):
            self.repository.restore_backup(failing_backup)

        with self.repository.connection() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 1)
            self.assertEqual(connection.execute(
                "SELECT title FROM notes WHERE id='note-one'"
            ).fetchone()[0], "Fixture note")
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM money_transactions").fetchone()[0], 1)

    def test_restore_saves_pre_restore_copy_and_replaces_data(self):
        self.repository.import_browser_data(browser_fixture())
        backup = self.repository.export_backup()
        backup["data"]["notes"][0]["title"] = "Restored title"

        result = self.repository.restore_backup(backup)
        safety_backup = Path(result["safetyBackup"])
        self.assertTrue(safety_backup.is_file())
        with self.repository.connection() as connection:
            self.assertEqual(
                connection.execute("SELECT title FROM notes WHERE id='note-one'").fetchone()[0],
                "Restored title"
            )
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 1)

    def test_invalid_backup_is_rejected_without_database_changes(self):
        self.repository.import_browser_data(browser_fixture())
        invalid_backup = self.repository.export_backup()
        invalid_backup["version"] = 999
        with self.assertRaises(PayloadError):
            self.repository.restore_backup(invalid_backup)
        with self.repository.connection() as connection:
            self.assertEqual(
                connection.execute("SELECT title FROM notes WHERE id='note-one'").fetchone()[0],
                "Fixture note"
            )

    def test_runtime_read_and_note_updates_preserve_cover_and_money(self):
        self.repository.import_browser_data(browser_fixture())
        data = self.repository.read_app_data()
        self.assertEqual(data["notes"][0]["customField"], "retained")
        self.assertEqual(data["covers"][0]["noteId"], "note-one")
        self.assertEqual(data["money"]["transactions"][0]["id"], "tx-one")

        updated_notes = data["notes"]
        updated_notes[0]["title"] = "Updated from the app"
        self.repository.save_notes(updated_notes)
        saved = self.repository.read_app_data()
        self.assertEqual(saved["notes"][0]["title"], "Updated from the app")
        self.assertEqual(saved["covers"][0]["dataBase64"], data["covers"][0]["dataBase64"])
        self.assertEqual(saved["money"]["transactions"][0]["id"], "tx-one")

        self.repository.save_notes([])
        saved = self.repository.read_app_data()
        self.assertEqual(saved["notes"], [])
        self.assertFalse(any(cover["noteId"] == "note-one" for cover in saved["covers"]))
        self.assertEqual(saved["money"]["transactions"][0]["id"], "tx-one")

    def test_runtime_money_update_is_validated_and_does_not_change_notes(self):
        self.repository.import_browser_data(browser_fixture())
        data = self.repository.read_app_data()
        money = data["money"]
        money["transactions"][0]["amount"] = 999.01
        money["extra"]["budgets"] = [{"category": "Preserved", "amount": 80}]
        self.repository.save_money(money)

        saved = self.repository.read_app_data()
        self.assertEqual(saved["notes"][0]["title"], "Fixture note")
        self.assertEqual(saved["money"]["transactions"][0]["amount"], 999.01)
        self.assertEqual(saved["money"]["extra"]["budgets"][0]["category"], "Preserved")
        with self.assertRaises(PayloadError):
            self.repository.save_money({**money, "transactions": [{**money["transactions"][0], "amount": -1}]})
        self.assertEqual(self.repository.read_app_data()["money"]["transactions"][0]["amount"], 999.01)

    def test_runtime_cover_save_replace_and_remove(self):
        self.repository.import_browser_data(browser_fixture())
        cover = {
            "noteId": "note-one",
            "mimeType": "image/png",
            "dataBase64": base64.b64encode(b"replacement-cover").decode("ascii")
        }
        self.repository.save_note_cover(cover)
        data = self.repository.read_app_data()
        self.assertEqual(data["covers"][0]["dataBase64"], cover["dataBase64"])

        cover["dataBase64"] = base64.b64encode(b"second-cover").decode("ascii")
        self.repository.save_note_cover(cover)
        self.assertEqual(self.repository.read_app_data()["covers"][0]["dataBase64"], cover["dataBase64"])
        self.assertTrue(self.repository.delete_note_cover("note-one"))
        self.assertFalse(self.repository.delete_note_cover("note-one"))
        self.assertEqual(self.repository.read_app_data()["covers"], [
            item for item in self.repository.export_backup()["data"]["covers"]
            if item["orphaned"]
        ])

    def test_runtime_note_and_money_changes_validate_before_writing(self):
        self.repository.import_browser_data(browser_fixture())
        data = self.repository.read_app_data()
        duplicate_rank_notes = [data["notes"][0], {
            **data["notes"][0],
            "id": "second-note"
        }]
        with self.assertRaises(PayloadError):
            self.repository.save_notes(duplicate_rank_notes)
        with self.repository.connection() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
