"""Goodreads fallback using the public pages used by the Calibre plugin."""

import json
import re
from datetime import datetime, timezone
from functools import lru_cache
from html.parser import HTMLParser
from threading import Lock
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from isbn_metadata import USER_AGENT, canonical_isbn, publication_date, text_value


BASE = "https://www.goodreads.com"
_request_lock = Lock()
_last_request = 0


class GoodreadsRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or target.netloc != "www.goodreads.com":
            raise ValueError("Unexpected Goodreads redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class BookPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self.canonical = ""
        self.current = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "link" and attrs.get("rel") == "canonical":
            self.canonical = attrs.get("href", "")
        if tag == "script" and (attrs.get("id") == "__NEXT_DATA__" or attrs.get("type") == "application/ld+json"):
            self.current = (attrs.get("id"), [])

    def handle_data(self, data):
        if self.current is not None:
            self.current[1].append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.current is not None:
            kind, parts = self.current
            self.scripts.append((kind, "".join(parts)))
            self.current = None


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        if tag in {"p", "br", "div"} and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = max(0, self.hidden - 1)
        if tag in {"p", "div"} and not self.hidden:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain_text(value):
    parser = PlainText()
    parser.feed(text_value(value))
    return re.sub(r"\n{3,}", "\n\n", "".join(parser.parts)).strip()


def object_value(value):
    return value if isinstance(value, dict) else {}


def timestamp_date(value):
    if type(value) not in (int, float):
        return ""
    try:
        return datetime.fromtimestamp(value / 1000, timezone.utc).date().isoformat()
    except (ValueError, OverflowError, OSError):
        return ""


def safe_cover(value):
    url = text_value(value)
    pattern = (r"https://(?:(?:i\.gr-assets\.com|m\.media-amazon\.com)/images/S/compressed\.photo\.goodreads\.com"
               r"|images\.gr-assets\.com)/books/[0-9]+[a-z]/[-\w.]+\.jpe?g")
    return url if re.fullmatch(pattern, url, re.IGNORECASE) else ""


def parse_goodreads(html, isbn):
    page = BookPage()
    page.feed(html)
    state, schema = {}, []
    for kind, raw in page.scripts:
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if kind == "__NEXT_DATA__":
            state = object_value(object_value(object_value(data).get("props")).get("pageProps")).get("apolloState")
            state = object_value(state)
        else:
            entries = data if isinstance(data, list) else object_value(data).get("@graph", [data])
            if isinstance(entries, list):
                schema.extend(entry for entry in entries if object_value(entry).get("@type") == "Book")

    def resolve(value):
        value = object_value(value)
        if "__ref" not in value:
            return value
        reference = value["__ref"]
        return object_value(state.get(reference)) if isinstance(reference, str) else {}

    def matches(book):
        details = object_value(book.get("details"))
        return any(canonical_isbn(text_value(details.get(key))) == isbn for key in ("isbn13", "isbn", "isbn10"))

    book = None
    root = object_value(state.get("ROOT_QUERY"))
    for key, value in root.items():
        if key.startswith("getBookByLegacyId("):
            book = resolve(value)
            break
    books = [value for key, value in state.items() if key.startswith("Book:") and isinstance(value, dict)]
    if not book:
        page_id = re.search(r"goodreads\.com/book/show/([0-9]+)", page.canonical)
        if page_id:
            book = next((value for value in books if str(value.get("legacyId")) == page_id[1]), None)
    # A recommendation elsewhere in the page must never override the main edition.
    if book and not matches(book):
        return None
    if not book:
        candidates = [value for value in books if matches(value)]
        book = candidates[0] if len(candidates) == 1 else {}
    structured = next((entry for entry in schema if canonical_isbn(text_value(entry.get("isbn"))) == isbn), {})
    if not book and not structured:
        return None

    details = object_value(book.get("details"))
    secondary = book.get("secondaryContributorEdges")
    edges = [book.get("primaryContributorEdge")] + (secondary if isinstance(secondary, list) else [])
    authors = [text_value(resolve(edge.get("node")).get("name")) for edge in edges
               if isinstance(edge, dict) and edge.get("role") in {"Author", "Pseudonym"}]
    if not any(authors):
        authors = structured.get("author", [])
        authors = authors if isinstance(authors, list) else [authors]
        authors = [text_value(value.get("name")) if isinstance(value, dict) else text_value(value) for value in authors]
    if not any(authors):
        authors = [text_value(resolve(object_value(book.get("primaryContributorEdge")).get("node")).get("name"))]
    work = resolve(book.get("work"))
    pages = details.get("numPages", structured.get("numberOfPages"))
    if isinstance(pages, str) and pages.isdecimal():
        pages = int(pages)
    metadata = {
        "title": text_value(book.get("title")) or text_value(structured.get("name")),
        "author": ", ".join(dict.fromkeys(filter(None, authors))),
        "year": publication_date(structured.get("datePublished")) or timestamp_date(details.get("publicationTime")),
        "firstPublished": timestamp_date(object_value(work.get("details")).get("publicationTime")),
        "pages": pages if type(pages) is int and pages > 0 else None,
        "summary": plain_text(book.get("description") or structured.get("description")),
        "cover": safe_cover(book.get("imageUrl")) or safe_cover(object_value(structured.get("image")).get("url") or structured.get("image")),
    }
    return {key: value for key, value in metadata.items() if value} or None


@lru_cache(maxsize=64)
def goodreads_page(path, cache_window):
    global _last_request
    with _request_lock:
        sleep(max(0, _last_request + 1.1 - monotonic()))
        _last_request = monotonic()
    request = Request(BASE + path, headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/json"})
    try:
        with build_opener(GoodreadsRedirects()).open(request, timeout=6) as response:
            if response.status != 200 or response.headers.get("x-amzn-waf-action"):
                raise ValueError("Goodreads returned a challenge or unavailable response")
            payload = response.read(5 * 1024 * 1024 + 1)
            if not payload or len(payload) > 5 * 1024 * 1024:
                raise ValueError("Invalid Goodreads response size")
            return payload.decode("utf-8")
    except HTTPError as error:
        if error.code == 404:
            return None
        raise


class GoodreadsProvider:
    name = "Goodreads"

    def lookup(self, isbn):
        window = int(monotonic() // 900)
        raw = goodreads_page("/book/auto_complete?" + urlencode({"format": "json", "q": isbn}), window)
        if raw is None:
            return None
        candidates = json.loads(raw)
        if not isinstance(candidates, list):
            raise ValueError("Unexpected Goodreads discovery response")
        if not candidates:
            return None
        book_id = str(object_value(candidates[0]).get("bookId", ""))
        if not re.fullmatch(r"[0-9]{1,15}", book_id):
            raise ValueError("Invalid Goodreads book ID")
        html = goodreads_page(f"/book/show/{book_id}.xml", window)
        if html is None:
            return None
        if "__NEXT_DATA__" not in html and "application/ld+json" not in html:
            raise ValueError("Goodreads returned no structured book data")
        return parse_goodreads(html, isbn)
