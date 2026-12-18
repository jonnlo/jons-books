"""ISBN providers for the local editor. Uses only the Python standard library."""

import json
import re
from datetime import date
from functools import lru_cache
from threading import Lock
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


def canonical_isbn(value):
    """Validate the checksum and return the equivalent ISBN-13, if any."""
    isbn = re.sub(r"[\s-]+", "", value).upper()
    if re.fullmatch(r"[0-9]{9}[0-9X]", isbn):
        digits = [10 if digit == "X" else int(digit) for digit in isbn]
        if sum((10 - i) * digit for i, digit in enumerate(digits)) % 11:
            return None
        prefix = "978" + isbn[:9]
        return prefix + str(-isbn13_sum(prefix) % 10)
    if re.fullmatch(r"97[89][0-9]{10}", isbn) and isbn13_sum(isbn) % 10 == 0:
        return isbn
    return None


def isbn13_sum(isbn):
    return sum((1, 3)[i % 2] * int(digit) for i, digit in enumerate(isbn))


def isbn10_equivalent(isbn):
    prefix = isbn[3:12]
    check = -sum((10 - i) * int(digit) for i, digit in enumerate(prefix)) % 11
    return prefix + ("X" if check == 10 else str(check))


def text_value(value):
    if isinstance(value, dict):
        value = value.get("value")
    return value.strip() if isinstance(value, str) else ""


def publication_date(value):
    """Preserve the precision stated by the provider."""
    value = text_value(value)
    match = re.fullmatch(r"([0-9]{4})(?:-([0-9]{2})(?:-([0-9]{2}))?)?", value)
    if match:
        year, month, day = match.groups()
    else:
        value = value.replace(",", "").lower()
        match = re.fullmatch(r"([a-z]+) (?:([0-9]{1,2}) )?([0-9]{4})", value)
        if match:
            name, day, year = match.groups()
        else:
            match = re.fullmatch(r"([0-9]{1,2}) ([a-z]+) ([0-9]{4})", value)
            if not match:
                return value.upper() if re.fullmatch(r"[0-9]+ b?ce", value) else ""
            day, name, year = match.groups()
        months = ("january", "february", "march", "april", "may", "june", "july",
                  "august", "september", "october", "november", "december")
        month = next((str(i) for i, full in enumerate(months, 1) if name in (full, full[:3])), None)
        if not month:
            return ""
    try:
        date(int(year), int(month or 1), int(day or 1))
    except ValueError:
        return ""
    return "-".join(part.zfill(2) for part in (year, month, day) if part is not None)


OPEN_LIBRARY = "https://openlibrary.org"
COVERS = "https://covers.openlibrary.org"
COVER_KEY = re.compile(r"(?:id/[1-9][0-9]{0,11}|olid/OL[0-9]+M)\Z")
USER_AGENT = "JonsBooks/1.0 (+https://github.com/jonnlo/jons-books)"
_rate_lock = Lock()
_last_request = 0


def open_library_request(url, accept):
    return urlopen(Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept}), timeout=5)


@lru_cache(maxsize=256)
def open_library_json(path, cache_window):
    global _last_request
    with _rate_lock:
        sleep(max(0, _last_request + 1.1 - monotonic()))
        _last_request = monotonic()
    try:
        with open_library_request(OPEN_LIBRARY + path, "application/json") as response:
            payload = json.loads(response.read(2 * 1024 * 1024 + 1))
            if not isinstance(payload, dict):
                raise ValueError("Expected an Open Library JSON object")
            return payload
    except HTTPError as error:
        if error.code != 404:
            raise
        return None


def records(record, field):
    values = record.get(field)
    return values if isinstance(values, list) else []


def record_keys(record, field, pattern, nested=None):
    keys = []
    for entry in records(record, field):
        if not isinstance(entry, dict):
            continue
        if nested:
            entry = entry.get(nested) or entry
        key = entry.get("key") if isinstance(entry, dict) else None
        if isinstance(key, str) and re.fullmatch(pattern, key):
            keys.append(key)
    return list(dict.fromkeys(keys))


class OpenLibraryProvider:
    name = "Open Library"

    def lookup(self, isbn):
        cache_window = int(monotonic() // 900)
        edition = open_library_json(f"/isbn/{isbn}.json", cache_window)
        if not edition and isbn.startswith("978"):
            edition = open_library_json(f"/isbn/{isbn10_equivalent(isbn)}.json", cache_window)
        if not edition:
            return None
        identifiers = records(edition, "isbn_13") + records(edition, "isbn_10")
        if identifiers and not any(canonical_isbn(text_value(value)) == isbn for value in identifiers):
            return None

        deadline = monotonic() + 8

        def enrich(path):
            if monotonic() < deadline:
                try:
                    return open_library_json(path, cache_window) or {}
                except (OSError, ValueError):
                    pass  # The edition can still be used when enrichment fails.
            return {}

        work_keys = record_keys(edition, "works", r"/works/OL[0-9]+W")
        work_key = work_keys[0] if len(work_keys) == 1 else None
        work = enrich(work_key + ".json") if work_key else {}
        title, subtitle = text_value(edition.get("title")), text_value(edition.get("subtitle"))
        if title and subtitle and not title.casefold().endswith(subtitle.casefold()):
            title += ": " + subtitle

        authors = record_keys(edition, "authors", r"/authors/OL[0-9]+A")
        if not authors:
            authors = record_keys(work, "authors", r"/authors/OL[0-9]+A", nested="author")
        names = [text_value(enrich(key + ".json").get("name")) for key in authors]

        first_published = publication_date(work.get("first_publish_date"))
        if not first_published and work_key:
            query = urlencode({"q": "key:" + work_key, "fields": "key,first_publish_year", "limit": 1})
            docs = records(enrich("/search.json?" + query), "docs")
            if docs and isinstance(docs[0], dict) and docs[0].get("key") == work_key:
                first_published = publication_date(str(docs[0].get("first_publish_year", "")))

        cover_id = next((value for value in records(edition, "covers") if type(value) is int and value > 0), None)
        edition_key = text_value(edition.get("key"))
        cover = f"id/{cover_id}" if cover_id else "olid/" + edition_key.removeprefix("/books/")
        pages = edition.get("number_of_pages")
        metadata = {
            "title": title or text_value(work.get("title")),
            "author": ", ".join(dict.fromkeys(filter(None, names))),
            "year": publication_date(edition.get("publish_date")),
            "firstPublished": first_published,
            "pages": pages if type(pages) is int and pages > 0 else None,
            "summary": text_value(edition.get("description")) or text_value(work.get("description")),
            "cover": cover if COVER_KEY.fullmatch(cover) else None,
        }
        return {field: value for field, value in metadata.items() if value} or None


PROVIDERS = (OpenLibraryProvider(),)


def lookup_isbn(isbn, goodreads=True):
    providers = PROVIDERS
    if goodreads:
        from goodreads_metadata import GoodreadsProvider
        providers += (GoodreadsProvider(),)
    failure = None
    for provider in providers:
        try:
            metadata = provider.lookup(isbn)
        except (OSError, ValueError) as error:
            failure = error
            continue
        if metadata:
            return {"provider": provider.name, "metadata": metadata}
    if failure:
        raise failure
    return None


def open_library_cover(key):
    if not COVER_KEY.fullmatch(key):
        return None
    try:
        with open_library_request(f"{COVERS}/b/{key}-L.jpg?default=false", "image/jpeg") as response:
            if response.headers.get_content_type() != "image/jpeg":
                return None
            limit = 8 * 1024 * 1024
            image = response.read(limit + 1)
            return image if image.startswith(b"\xff\xd8\xff") and len(image) <= limit else None
    except HTTPError as error:
        if error.code != 404:
            raise
        return None
