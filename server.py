#!/usr/bin/env python3
"""Serve Stillnote on loopback and expose its local migration/backup endpoints."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import webbrowser
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from storage import DataConflict, PayloadError, SQLiteRepository


PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_PORT = 4173
MAX_REQUEST_BYTES = 512 * 1024 * 1024


def get_data_directory() -> Path:
    configured = os.environ.get("STILLNOTE_DATA_DIR")
    if configured:
        return Path(configured).expanduser().resolve()

    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "Stillnote"
    return Path.home() / "AppData" / "Local" / "Stillnote"


def get_port() -> int:
    try:
        port = int(os.environ.get("STILLNOTE_PORT", DEFAULT_PORT))
    except ValueError as error:
        raise ValueError("STILLNOTE_PORT must be an integer from 1 to 65535.") from error
    if not 1 <= port <= 65535:
        raise ValueError("STILLNOTE_PORT must be an integer from 1 to 65535.")
    return port


def get_url_host() -> str:
    host = os.environ.get("STILLNOTE_URL_HOST", "127.0.0.1")
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("STILLNOTE_URL_HOST must be 127.0.0.1 or localhost.")
    return host


class StillnoteRequestHandler(SimpleHTTPRequestHandler):
    repository: SQLiteRepository

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, directory=str(PROJECT_ROOT), **kwargs)

    def _send_json(self, status: int, payload: dict, headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise PayloadError("Send local import and restore data as application/json.")
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise PayloadError("The request did not include a content length.")
        try:
            length = int(raw_length)
        except ValueError as error:
            raise PayloadError("The request size is invalid.") from error
        if length < 0:
            raise PayloadError("The request size is invalid.")
        if length > MAX_REQUEST_BYTES:
            raise OverflowError("This file is larger than the 512 MiB local import limit.")
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise PayloadError("The request is not valid UTF-8 JSON.") from error
        if not isinstance(payload, dict):
            raise PayloadError("The request body must be a JSON object.")
        return payload

    def do_GET(self) -> None:
        route = urlsplit(self.path).path
        if route == "/api/status":
            try:
                with self.repository.connection() as connection:
                    body = self.repository._summary(connection)
                self._send_json(200, {"ok": True, "database": body})
            except (sqlite3.Error, OSError) as error:
                self.log_error("Could not read local database status: %s", error)
                self._send_json(500, {"error": "Could not read the local SQLite database."})
            return
        if route == "/api/app-data":
            try:
                data = self.repository.read_app_data()
                with self.repository.connection() as connection:
                    summary = self.repository._summary(connection)
                body = json.dumps(
                    {"ok": True, "database": summary, "data": data},
                    ensure_ascii=False,
                    allow_nan=False
                ).encode("utf-8")
            except (sqlite3.Error, OSError, ValueError) as error:
                self.log_error("Could not read local app data: %s", error)
                self._send_json(500, {"error": "Could not read Notes and Money from the local SQLite database."})
                return
            if len(body) > MAX_REQUEST_BYTES:
                self._send_json(413, {"error": "Local app data is larger than the 512 MiB transfer limit."})
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if route == "/api/backup":
            try:
                backup = self.repository.export_backup()
                body = json.dumps(backup, ensure_ascii=False, allow_nan=False).encode("utf-8")
            except PayloadError as error:
                self._send_json(413, {"error": str(error)})
                return
            except (sqlite3.Error, OSError) as error:
                self.log_error("Could not export local backup: %s", error)
                self._send_json(500, {"error": "Could not create the local backup."})
                return
            if len(body) > MAX_REQUEST_BYTES:
                self._send_json(413, {"error": "This backup is larger than the 512 MiB transfer limit."})
                return
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="stillnote-backup-{timestamp}.json"'
            )
            self.end_headers()
            self.wfile.write(body)
            return
        if route.startswith("/api/"):
            self._send_json(404, {"error": "That local data endpoint was not found."})
            return
        super().do_GET()

    def do_POST(self) -> None:
        route = urlsplit(self.path).path
        try:
            payload = self._read_json()
            if route == "/api/migration/preview":
                result = self.repository.preview_migration(payload)
            elif route == "/api/migration/import":
                result = self.repository.import_browser_data(payload)
            elif route == "/api/backup/preview":
                result = self.repository.preview_restore(payload)
            elif route == "/api/backup/restore":
                result = self.repository.restore_backup(payload)
            else:
                self._send_json(404, {"error": "That local data endpoint was not found."})
                return
        except OverflowError as error:
            self._send_json(413, {"error": str(error)})
            return
        except DataConflict as error:
            self._send_json(409, {"error": str(error)})
            return
        except PayloadError as error:
            self._send_json(400, {"error": str(error)})
            return
        except (sqlite3.Error, OSError) as error:
            self.log_error("Local data operation failed: %s", error)
            self._send_json(
                500,
                {"error": "The local data operation failed. Existing data was not intentionally cleared."}
            )
            return
        except Exception as error:
            self.log_error("Unexpected local data operation failure: %s", error)
            self._send_json(
                500,
                {"error": "An unexpected local error occurred. Check the console and retry after making a backup."}
            )
            return
        self._send_json(200, result)

    def do_PUT(self) -> None:
        route = urlsplit(self.path).path
        if route not in ("/api/notes", "/api/money", "/api/covers"):
            self._send_json(404, {"error": "That local data endpoint was not found."})
            return
        try:
            payload = self._read_json()
            if route == "/api/notes":
                result = self.repository.save_notes(payload.get("notes"))
            elif route == "/api/money":
                result = self.repository.save_money(payload.get("money"))
            else:
                result = self.repository.save_note_cover(payload)
        except OverflowError as error:
            self._send_json(413, {"error": str(error)})
            return
        except DataConflict as error:
            self._send_json(409, {"error": str(error)})
            return
        except PayloadError as error:
            self._send_json(400, {"error": str(error)})
            return
        except (sqlite3.Error, OSError) as error:
            self.log_error("Local app data update failed: %s", error)
            self._send_json(500, {"error": "The local data update failed. Existing data was not intentionally cleared."})
            return
        except Exception as error:
            self.log_error("Unexpected local app data update failure: %s", error)
            self._send_json(500, {"error": "An unexpected local error occurred. Check the console and retry."})
            return
        self._send_json(200, result)

    def do_DELETE(self) -> None:
        parsed = urlsplit(self.path)
        if parsed.path != "/api/covers":
            self._send_json(404, {"error": "That local data endpoint was not found."})
            return
        try:
            values = parse_qs(parsed.query, keep_blank_values=True).get("noteId", [])
            if len(values) != 1:
                raise PayloadError("Provide exactly one noteId to remove its cover.")
            deleted = self.repository.delete_note_cover(values[0])
        except DataConflict as error:
            self._send_json(409, {"error": str(error)})
            return
        except PayloadError as error:
            self._send_json(400, {"error": str(error)})
            return
        except (sqlite3.Error, OSError) as error:
            self.log_error("Local cover deletion failed: %s", error)
            self._send_json(500, {"error": "The cover could not be removed from SQLite."})
            return
        self._send_json(200, {"deleted": deleted})


def main() -> int:
    try:
        port = get_port()
        url_host = get_url_host()
        repository = SQLiteRepository(get_data_directory() / "stillnote.sqlite3")
        repository.initialize()
        handler = type(
            "ConfiguredStillnoteRequestHandler",
            (StillnoteRequestHandler,),
            {"repository": repository}
        )
        server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        print(f"Stillnote could not start: {error}", file=sys.stderr)
        if isinstance(error, OSError) and error.errno == 10048:
            print(
                "The local app port is already in use. Stop the other server or set STILLNOTE_PORT.",
                file=sys.stderr
            )
        return 1

    server.daemon_threads = True
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    url = f"http://{url_host}:{port}/"

    print(f"Stillnote is running at {url}")
    print(f"SQLite database: {repository.database_path}")
    print("Press Ctrl+C to stop the local server.")
    try:
        if os.environ.get("STILLNOTE_NO_BROWSER") != "1":
            try:
                if not webbrowser.open(url):
                    print(f"Could not open a browser automatically. Navigate to {url}")
            except webbrowser.Error as error:
                print(f"Could not open a browser automatically: {error}")
                print(f"Navigate to {url}")
        server_thread.join()
    except KeyboardInterrupt:
        print("\nStopping Stillnote...")
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
