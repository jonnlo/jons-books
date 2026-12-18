"""Run with python3 -B -m unittest discover -s scripts -p test_isbn_metadata.py."""

import json
from io import BytesIO
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import isbn_metadata
import local_server
from goodreads_metadata import GoodreadsProvider, parse_goodreads, safe_cover


ISBN = "9781804272183"
OTHER_ISBN = "9780241269152"
COVER = "https://m.media-amazon.com/images/S/compressed.photo.goodreads.com/books/1752090797i/238176234.jpg"


def book_page(isbn=ISBN):
    state = {
        "ROOT_QUERY": {'getBookByLegacyId({"legacyId":"123"})': {"__ref": "Book:main"}},
        "Book:main": {
            "title": "A Book", "details": {"isbn13": isbn, "numPages": 248, "publicationTime": 1775718000000},
            "description": "<p>First &amp; second.</p><p>Next paragraph.</p>",
            "imageUrl": COVER, "work": {"__ref": "Work:main"},
            "primaryContributorEdge": {"role": "Author", "node": {"__ref": "Contributor:author"}},
            "secondaryContributorEdges": [{"role": "Translator", "node": {"__ref": "Contributor:translator"}}],
        },
        "Book:recommendation": {"title": "A different book", "details": {"isbn13": ISBN}},
        "Contributor:author": {"name": "An Author"},
        "Contributor:translator": {"name": "A Translator"},
        "Work:main": {"details": {"publicationTime": 1775113200000}},
    }
    data = {"props": {"pageProps": {"apolloState": state}}}
    return '<script id="__NEXT_DATA__" type="application/json">' + json.dumps(data) + "</script>"


class GoodreadsTests(unittest.TestCase):
    def test_isbn_checksums_and_date_precision(self):
        self.assertEqual(isbn_metadata.canonical_isbn("0-8044-2957-x"), "9780804429573")
        self.assertIsNone(isbn_metadata.canonical_isbn("9780804429574"))
        self.assertIsNone(isbn_metadata.canonical_isbn("0000000000000"))
        self.assertEqual(isbn_metadata.canonical_isbn("9798892426374"), "9798892426374")
        self.assertEqual(isbn_metadata.publication_date("December 2001"), "2001-12")
        self.assertEqual(isbn_metadata.publication_date("2001"), "2001")
        self.assertEqual(isbn_metadata.publication_date("2001-02-29"), "")

    def test_exact_edition_and_metadata(self):
        result = parse_goodreads(book_page(), ISBN)
        self.assertEqual(result, {
            "title": "A Book", "author": "An Author", "pages": 248, "year": "2026-04-09",
            "firstPublished": "2026-04-02", "summary": "First & second.\n\nNext paragraph.", "cover": COVER,
        })

    def test_recommendation_does_not_override_wrong_main_edition(self):
        self.assertIsNone(parse_goodreads(book_page(OTHER_ISBN), ISBN))

    def test_json_ld_partial_result(self):
        data = {"@graph": [{"@type": "Book", "isbn": ISBN, "name": "Partial title", "datePublished": "2026"}]}
        page = '<script type="application/ld+json">' + json.dumps(data) + "</script>"
        self.assertEqual(parse_goodreads(page, ISBN), {"title": "Partial title", "year": "2026"})
        self.assertIsNone(parse_goodreads(page, OTHER_ISBN))

    def test_invalid_page_and_untrusted_cover(self):
        self.assertIsNone(parse_goodreads('<script id="__NEXT_DATA__">broken JSON</script>', ISBN))
        self.assertEqual(safe_cover("http://localhost/private.jpg"), "")
        self.assertEqual(safe_cover("https://m.media-amazon.com.evil.example/books/a.jpg"), "")
        self.assertEqual(safe_cover(COVER), COVER)

    def test_malformed_references_preserve_json_ld_partial_result(self):
        for reference in ([], {}, None, 42):
            data = {"props": {"pageProps": {"apolloState": {
                "ROOT_QUERY": {"getBookByLegacyId(0)": {"__ref": reference}}
            }}}}
            schema = {"@type": "Book", "isbn": ISBN, "name": "Partial title"}
            page = '<script id="__NEXT_DATA__">' + json.dumps(data) + '</script>'
            page += '<script type="application/ld+json">' + json.dumps(schema) + '</script>'
            with self.subTest(reference=reference):
                self.assertEqual(parse_goodreads(page, ISBN), {"title": "Partial title"})

    def test_provider_discovers_id_and_reads_xml_page(self):
        with patch("goodreads_metadata.goodreads_page", side_effect=[json.dumps([{"bookId": "123"}]), book_page()]) as request:
            self.assertEqual(GoodreadsProvider().lookup(ISBN)["title"], "A Book")
            self.assertEqual(request.call_count, 2)
            self.assertEqual(request.call_args.args[0], "/book/show/123.xml")

    def test_challenge_is_unavailable_without_retries(self):
        with patch("goodreads_metadata.goodreads_page", side_effect=[json.dumps([{"bookId": "123"}]), "<html>Challenge</html>"]) as request:
            with self.assertRaises(ValueError):
                GoodreadsProvider().lookup(ISBN)
            self.assertEqual(request.call_count, 2)

    def test_default_fallback_and_provider_order(self):
        with patch.object(isbn_metadata.PROVIDERS[0], "lookup", return_value=None), patch.object(GoodreadsProvider, "lookup", return_value={"title": "Fallback"}) as goodreads:
            self.assertIsNone(isbn_metadata.lookup_isbn(ISBN, goodreads=False))
            goodreads.assert_not_called()
            self.assertEqual(isbn_metadata.lookup_isbn(ISBN)["provider"], "Goodreads")
        with patch.object(isbn_metadata.PROVIDERS[0], "lookup", return_value={"title": "Open Library"}), patch.object(GoodreadsProvider, "lookup") as goodreads:
            self.assertEqual(isbn_metadata.lookup_isbn(ISBN)["provider"], "Open Library")
            goodreads.assert_not_called()

    def test_both_missing_and_provider_outage(self):
        with patch.object(isbn_metadata.PROVIDERS[0], "lookup", return_value=None), patch.object(GoodreadsProvider, "lookup", return_value=None):
            self.assertIsNone(isbn_metadata.lookup_isbn(ISBN))
        with patch.object(isbn_metadata.PROVIDERS[0], "lookup", return_value=None), patch.object(GoodreadsProvider, "lookup", side_effect=OSError("Blocked")):
            with self.assertRaises(OSError):
                isbn_metadata.lookup_isbn(ISBN)

    def test_open_library_outage_can_recover_through_goodreads(self):
        with patch.object(isbn_metadata.PROVIDERS[0], "lookup", side_effect=OSError("Offline")), patch.object(GoodreadsProvider, "lookup", return_value={"title": "Fallback"}):
            self.assertEqual(isbn_metadata.lookup_isbn(ISBN)["provider"], "Goodreads")


class HttpTests(unittest.TestCase):
    def request(self, path, method="GET", host="localhost:8123", site="same-origin", address="127.0.0.1"):
        raw = f"{method} {path} HTTP/1.0\r\nHost: {host}\r\nSec-Fetch-Site: {site}\r\n\r\n"
        output = BytesIO()
        connection = SimpleNamespace(makefile=lambda *args: BytesIO(raw.encode()), sendall=output.write)
        with patch.object(local_server.PreviewHandler, "log_message"):
            local_server.PreviewHandler(connection, (address, 12345), SimpleNamespace(server_port=8123))
        headers, _, payload = output.getvalue().partition(b"\r\n\r\n")
        status = int(headers.split(b" ")[1])
        return status, headers, payload

    def test_normal_endpoint_uses_default_fallback_without_flags(self):
        result = {"provider": "Goodreads", "metadata": {"title": "An ISBN match"}}
        with patch.object(local_server, "lookup_isbn", return_value=result) as lookup:
            status, _, payload = self.request("/api/isbn?isbn=0-8044-2957-X")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(payload), result)
            lookup.assert_called_once_with("9780804429573")

    def test_invalid_or_ambiguous_isbn_does_not_contact_providers(self):
        with patch.object(local_server, "lookup_isbn") as lookup:
            for query in ("isbn=123", "isbn=" + ISBN + "&isbn=" + OTHER_ISBN, "", "a=1&b=2&c=3&d=4&e=5"):
                with self.subTest(query=query):
                    self.assertEqual(self.request("/api/isbn?" + query)[0], 400)
            lookup.assert_not_called()

    def test_unavailable_and_missing_have_distinct_responses(self):
        with patch.object(local_server, "lookup_isbn", return_value=None):
            self.assertEqual(self.request("/api/isbn?isbn=" + ISBN)[0], 404)
        with patch.object(local_server, "lookup_isbn", side_effect=ValueError("Challenge")):
            with patch.object(local_server.PreviewHandler, "log_error"):
                status, _, payload = self.request("/api/isbn?isbn=" + ISBN)
            self.assertEqual(status, 502)
            self.assertEqual(json.loads(payload)["error"], "provider_unavailable")

    def test_lookup_is_local_and_capability_check_has_no_side_effect(self):
        with patch.object(local_server, "lookup_isbn") as lookup:
            status, headers, body = self.request("/api/isbn", method="HEAD")
            self.assertEqual(status, 204)
            self.assertIn(b"X-Library-ISBN-Lookup: 1", headers)
            self.assertEqual(body, b"")
            for options in ({"host": "books.example:8123"}, {"site": "cross-site"}, {"address": "192.168.1.20"}):
                with self.subTest(options=options):
                    self.assertEqual(self.request("/api/isbn?isbn=" + ISBN, **options)[0], 404)
            lookup.assert_not_called()

    def test_server_files_and_directories_are_private(self):
        for path in ("/scripts/local_server.py", "/.git/config", "/covers/", "/.hardcover-token"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 404)


if __name__ == "__main__":
    unittest.main()
