"""Test the pinned packages with the command that automation.yml runs.

A local server stands in for both Zotero and Readwise, so no real tokens or
network access are needed. Run with: python -m unittest discover -s tests -v
"""

import contextlib
import io
import json
import os
import ssl
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import entry_points
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import certifi
from pyzotero.zotero import Zotero
from zotero2readwise.exception import Zotero2ReadwiseError
from zotero2readwise.readwise import ReadwiseAPI

READWISE_TOKEN = "fake-readwise-token"
ZOTERO_KEY = "fake-zotero-key"
ZOTERO_ID = "12345"
ITEMS_PATH = f"/users/{ZOTERO_ID}/items"


def annotation(key, kind, text, page):
    return {
        "key": key,
        "version": 1,
        "links": {"alternate": {"href": f"https://www.zotero.org/test/items/{key}"}},
        "data": {
            "key": key,
            "version": 1,
            "itemType": "annotation",
            "parentItem": "PDF1",
            "annotationType": kind,
            "annotationText": text,
            "annotationComment": "A comment",
            "annotationColor": "#ffd400",
            "annotationPageLabel": page,
            "annotationSortIndex": f"0000{page}",
            "dateModified": "2026-01-02T03:04:05Z",
            "tags": [{"tag": "Machine Learning"}],
            "relations": {},
        },
    }


# One annotation per page, so that the sync has to follow the "next" link.
# Image annotations are not supported and must not stop the sync.
PAGES = [
    [annotation("ANN1", "highlight", "First highlight", "1")],
    [
        annotation("ANN2", "highlight", "Second highlight", "2"),
        annotation("ANN3", "image", "", "3"),
    ],
]
PARENTS = {
    "PDF1": {"data": {"key": "PDF1", "parentItem": "DOC1"}},
    "DOC1": {
        "data": {
            "key": "DOC1",
            "title": "A test article",
            "itemType": "journalArticle",
            "tags": [],
            "creators": [
                {"firstName": "Ada", "lastName": "Lovelace"},
                {"name": "Test Institute"},
            ],
        },
        "links": {
            "alternate": {"href": "https://www.zotero.org/test/items/DOC1"},
            "attachment": {
                "href": "https://api.zotero.org/users/12345/items/PDF1",
                "attachmentType": "application/pdf",
            },
        },
    },
}


class FakeApi(BaseHTTPRequestHandler):
    """Answer as api.zotero.org for GET and as readwise.io for POST."""

    def log_message(self, *args):
        pass

    def reply(self, status, body, headers=None):
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        self.server.gets.append((url.path, query, dict(self.headers)))
        if url.path == ITEMS_PATH:
            page = int(query.get("start", ["0"])[0])
            headers = {}
            if page + 1 < len(PAGES):
                link = f"https://api.zotero.org{ITEMS_PATH}?itemType=annotation"
                headers["Link"] = f'<{link}&start={page + 1}>; rel="next"'
            self.reply(200, PAGES[page], headers)
        elif (key := url.path.removeprefix(f"{ITEMS_PATH}/")) in PARENTS:
            self.reply(200, PARENTS[key])
        else:
            self.reply(404, {"error": "not found"})

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.posts.append((self.path, dict(self.headers), json.loads(body)))
        self.reply(self.server.readwise_status, {})


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeApi)
        self.server.gets = []
        self.server.posts = []
        self.server.readwise_status = 200
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}"

        # Failure reports are written to disk; keep them out of the repo.
        workdir = tempfile.TemporaryDirectory()
        self.addCleanup(workdir.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(workdir.name)

    def run_sync(self):
        (command,) = entry_points(group="console_scripts", name="zotero2readwise")
        real_init = Zotero.__init__

        def init(client, *args, **kwargs):
            real_init(client, *args, **kwargs)
            client.endpoint = self.base

        argv = [
            "zotero2readwise",
            READWISE_TOKEN,
            ZOTERO_KEY,
            ZOTERO_ID,
            "--suppress_failures",
        ]
        with (
            mock.patch.object(Zotero, "__init__", init),
            mock.patch.object(ReadwiseAPI, "highlights", f"{self.base}/highlights/"),
            mock.patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}),
            mock.patch("sys.argv", argv),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            command.load()()

    def test_highlights_from_all_pages_reach_readwise(self):
        self.run_sync()

        ((path, headers, body),) = self.server.posts
        self.assertEqual(path, "/highlights/")
        self.assertEqual(headers["Authorization"], f"Token {READWISE_TOKEN}")
        highlights = body["highlights"]
        self.assertEqual(
            [h["text"] for h in highlights], ["First highlight", "Second highlight"]
        )
        first = highlights[0]
        self.assertEqual(first["title"], "A test article")
        self.assertEqual(first["author"], "Ada Lovelace, Test Institute")
        self.assertEqual(first["category"], "articles")
        self.assertEqual(first["note"], ".machine_learning\nA comment")
        self.assertEqual(first["location"], 1)

    def test_zotero_is_asked_for_annotations_with_the_key(self):
        self.run_sync()

        path, query, headers = self.server.gets[0]
        self.assertEqual(path, ITEMS_PATH)
        self.assertEqual(query["itemType"], ["annotation"])
        self.assertIn(ZOTERO_KEY, headers.get("Authorization", ""))

    def test_readwise_error_fails_the_run(self):
        self.server.readwise_status = 401
        with self.assertRaises(Zotero2ReadwiseError):
            self.run_sync()


class CertificatesTest(unittest.TestCase):
    def test_certifi_bundle_loads(self):
        context = ssl.create_default_context(cafile=certifi.where())
        self.assertGreater(len(context.get_ca_certs()), 50)


if __name__ == "__main__":
    unittest.main()
