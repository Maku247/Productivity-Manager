import base64
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from server import StillnoteRequestHandler
from storage import SQLiteRepository


class SQLiteRuntimeApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        repository = SQLiteRepository(Path(self.temp_dir.name) / "stillnote.sqlite3")
        repository.initialize()
        handler = type(
            "TestStillnoteRequestHandler",
            (StillnoteRequestHandler,),
            {"repository": repository}
        )
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.origin = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temp_dir.cleanup()

    def request_json(self, path, *, method="GET", body=None):
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(f"{self.origin}{path}", data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            try:
                return error.code, json.loads(error.read().decode("utf-8"))
            finally:
                error.close()

    def test_empty_app_data_starts_without_seed_records(self):
        status, result = self.request_json("/api/app-data")
        self.assertEqual(status, 200)
        self.assertFalse(result["database"]["hasData"])
        self.assertEqual(result["data"]["notes"], [])
        self.assertEqual(result["data"]["money"]["transactions"], [])
        self.assertEqual(result["data"]["money"]["fixedDeposit"]["principal"], 0)

    def test_runtime_api_persists_notes_covers_and_money(self):
        note = {
            "id": "runtime-note",
            "title": "Saved locally",
            "collection": "Personal",
            "favorite": True,
            "updatedAt": 1797660000000,
            "body": "<p>SQLite-backed</p>",
            "rank": 1,
            "dailyCheckDate": "2026-12-19"
        }
        status, result = self.request_json("/api/notes", method="PUT", body={"notes": [note]})
        self.assertEqual(status, 200)
        self.assertEqual(result["notes"], 1)

        cover = {
            "noteId": "runtime-note",
            "mimeType": "image/png",
            "dataBase64": base64.b64encode(b"cover-image").decode("ascii")
        }
        self.assertEqual(
            self.request_json("/api/covers", method="PUT", body=cover)[0],
            200
        )
        money = {
            "transactions": [{
                "id": "runtime-transaction",
                "type": "income",
                "description": "Pay",
                "category": "Work",
                "amount": 123.45,
                "date": "2026-12-19",
                "createdAt": 1797660000000
            }],
            "fixedDeposit": {"principal": 1000, "annualRate": 3.65, "termMonths": 12},
            "netPeriod": "monthly",
            "extra": {"budgets": [{"category": "Food", "amount": 10}]}
        }
        self.assertEqual(
            self.request_json("/api/money", method="PUT", body={"money": money})[0],
            200
        )

        status, result = self.request_json("/api/app-data")
        self.assertEqual(status, 200)
        self.assertTrue(result["database"]["hasData"])
        self.assertEqual(result["data"]["notes"][0]["title"], "Saved locally")
        self.assertEqual(result["data"]["covers"][0]["dataBase64"], cover["dataBase64"])
        self.assertEqual(result["data"]["money"]["transactions"][0]["amount"], 123.45)
        self.assertEqual(result["data"]["money"]["extra"]["budgets"][0]["category"], "Food")

        status, result = self.request_json("/api/money", method="PUT", body={
            "money": {**money, "transactions": [{**money["transactions"][0], "amount": -1}]}
        })
        self.assertEqual(status, 400)
        self.assertIn("greater than zero", result["error"])
        self.assertEqual(self.request_json("/api/app-data")[1]["data"]["money"]["transactions"][0]["amount"], 123.45)

        status, result = self.request_json("/api/covers?noteId=runtime-note", method="DELETE")
        self.assertEqual(status, 200)
        self.assertTrue(result["deleted"])
        self.assertEqual(self.request_json("/api/app-data")[1]["data"]["covers"], [])

        status, result = self.request_json("/api/notes", method="PUT", body={"notes": []})
        self.assertEqual(status, 200)
        data = self.request_json("/api/app-data")[1]["data"]
        self.assertEqual(data["notes"], [])
        self.assertEqual(len(data["money"]["transactions"]), 1)


if __name__ == "__main__":
    unittest.main()
