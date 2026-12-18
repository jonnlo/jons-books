"""Serve the local editor and the read-only LAN preview."""

import json
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from isbn_metadata import canonical_isbn, lookup_isbn, open_library_cover


PORT = 8123
ROOT = Path(__file__).resolve().parent.parent
SITE_FILES = {"index.html", "books.json", "site.json", "og-card.jpg",
              "assets/css/app.css", "assets/js/app.js"}
LOOKUP_PATH = "/api/isbn"
COVER_PATH = LOOKUP_PATH + "/cover/"


class PreviewHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def send_head(self):
        path = Path(self.translate_path(self.path))
        if path == ROOT:
            path = ROOT / "index.html"
        resolved = path.resolve()
        is_site_file = resolved.is_relative_to(ROOT) and resolved.relative_to(ROOT).as_posix() in SITE_FILES
        is_cover = ROOT / "covers" in resolved.parents
        if path != resolved or not (is_site_file or is_cover) or not resolved.is_file():
            self.send_error(404)
            return None
        return super().send_head()

    def local_editor_request(self):
        port = self.server.server_port
        allowed_hosts = {f"localhost:{port}", f"127.0.0.1:{port}"}
        if port == 80:
            allowed_hosts.update(("localhost", "127.0.0.1"))
        return (self.client_address[0] == "127.0.0.1"
                and self.headers.get("Host", "").lower() in allowed_hosts
                and self.headers.get("Sec-Fetch-Site", "none") in {"same-origin", "none"})

    def do_HEAD(self):
        if self.path != LOOKUP_PATH:
            return super().do_HEAD()
        if not self.local_editor_request():
            self.send_error(404)
            return
        self.send_response(204)
        self.send_header("X-Library-ISBN-Lookup", "1")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path != LOOKUP_PATH and not path.startswith(COVER_PATH):
            return super().do_GET()
        if not self.local_editor_request():
            self.send_error(404)
            return
        try:
            if path == LOOKUP_PATH:
                self.send_lookup(query)
            else:
                self.send_cover(path[len(COVER_PATH):])
        except (BrokenPipeError, ConnectionResetError):
            pass  # The form was closed or the ISBN changed.

    def send_lookup(self, query):
        try:
            params = parse_qs(query, max_num_fields=4)
            values = params.get("isbn", [])
            isbn = canonical_isbn(values[0]) if len(values) == 1 else None
        except ValueError:
            isbn = None
        if not isbn:
            self.send_json(400, {"error": "invalid_isbn"})
            return
        try:
            result = lookup_isbn(isbn)
        except (OSError, ValueError) as error:
            self.log_error("ISBN provider unavailable: %s", error)
            self.send_json(502, {"error": "provider_unavailable"})
            return
        if result:
            self.send_json(200, result)
        else:
            self.send_json(404, {"error": "not_found"})

    def send_cover(self, key):
        try:
            image = open_library_cover(key)
        except OSError as error:
            self.log_error("ISBN cover unavailable: %s", error)
            self.send_json(502, {"error": "cover_unavailable"})
            return
        if image:
            self.send_bytes(200, "image/jpeg", image)
        else:
            self.send_json(404, {"error": "cover_not_found"})

    def send_json(self, status, payload):
        self.send_bytes(status, "application/json; charset=utf-8", json.dumps(payload).encode("utf-8"))

    def send_bytes(self, status, content_type, payload):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(payload)


def main(addresses):
    try:
        with ThreadingHTTPServer(("0.0.0.0", PORT), PreviewHandler) as server:
            print(f"Local editor: http://localhost:{PORT}/", flush=True)
            for address in addresses:
                print(f"iPhone preview: http://{address}:{PORT}/", flush=True)
            if addresses:
                print("Open the preview in Safari with your iPhone on the same local network.")
            print("Press Control-C to stop.", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        print()
    except OSError as error:
        sys.exit(f"Could not start the preview server on port {PORT}: {error}")


if __name__ == "__main__":
    main(sys.argv[1].split() if len(sys.argv) > 1 else [])
