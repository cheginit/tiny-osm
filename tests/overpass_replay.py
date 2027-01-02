"""A local Overpass stand-in that replays recorded answers, keyed by the query text.

Serve a store of answers, recorded or not, and point ``fetch()`` at it::

    pixi r -e test315 overpass-replay  # serves .overpass-store on port 8765
    TINY_OSM_SERVERS=http://127.0.0.1:8765/api/interpreter python my_script.py

``pixi r -e test315 overpass-record`` does the same, but sends a query it has no answer for to
overpass-api.de, then VK Maps, one at a time with the tiny-osm User-Agent, and stores
the answer. An upstream 429 stops recording for the rest of the run.

``pixi r -e test315 record-fixtures`` re-records the answers the offline end-to-end test replays
(``tests/data/overpass``), for after a change to the query text.
"""

from __future__ import annotations

import argparse
import hashlib
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

UPSTREAMS = (
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
)
USER_AGENT = "tiny-osm (https://github.com/cheginit/tiny-osm)"
FIXTURES = Path(__file__).resolve().parent / "data" / "overpass"
# The fetch() calls the end-to-end test makes, in downtown Austin, TX: streets in a
# 400 m box, and water bodies in a 1 km box that holds the Lady Bird Lake relation.
FIXTURE_CASES = (
    ("HIGHWAY", (-97.745, 30.265, -97.741, 30.269)),
    ("WATER_BODY", (-97.748, 30.262, -97.738, 30.271)),
)


def key(query: str) -> str:
    """The file name stem of the answer to *query*."""
    return hashlib.sha256(query.encode()).hexdigest()


class _Upstream:
    """Sends a missing query to the real servers, one request at a time."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.blocked = False

    def fetch(self, query: str) -> tuple[int, bytes]:
        import httpx2  # only recording needs a client

        with self.lock:
            if self.blocked:
                return 429, b"recording stopped after an upstream 429"
            for url in UPSTREAMS:
                try:
                    resp = httpx2.post(
                        url, data={"data": query}, headers={"User-Agent": USER_AGENT}, timeout=200
                    )
                except httpx2.HTTPError:
                    continue
                if resp.status_code == 429:
                    self.blocked = True
                    return 429, resp.content
                if resp.status_code == 200 and resp.content.lstrip().startswith(b"{"):
                    return 200, resp.content
            return 504, b"no upstream server answered"


def make_server(
    store: Path, port: int = 0, *, record: bool = False, latency: float = 0.0
) -> ThreadingHTTPServer:
    """A server on 127.0.0.1 that answers from *store*; port 0 picks a free port.

    A query with no stored answer gets a 400, which ``fetch()`` raises at once, unless
    *record* is set. *latency* seconds are added to every answer.
    """
    upstream = _Upstream() if record else None

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: bytes, content_type: str) -> None:
            time.sleep(latency)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path.endswith("/status"):  # no rate limit, so fetch() never waits
                self._send(200, b"Connected as: 1\nRate limit: 0\n", "text/plain")
            else:
                self._send(404, b"", "text/plain")

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", 0))
            form = urllib.parse.parse_qs(self.rfile.read(length).decode())
            query = form.get("data", [""])[0]
            path = store / f"{key(query)}.json"
            if path.exists():
                self._send(200, path.read_bytes(), "application/json")
                return
            if upstream is None:
                msg = f"no recorded answer for this query in {store}; record it first: {query}"
                self._send(400, msg.encode(), "text/plain")
                return
            status, body = upstream.fetch(query)
            if status == 200:
                path.write_bytes(body)
                (store / f"{key(query)}.query").write_text(query)
            self._send(status, body, "application/json" if status == 200 else "text/plain")

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - base signature
            del format, args

    store.mkdir(parents=True, exist_ok=True)
    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def url(server: ThreadingHTTPServer) -> str:
    """The interpreter URL of *server*."""
    return f"http://127.0.0.1:{server.server_address[1]}/api/interpreter"


def _record_fixtures() -> None:
    import tiny_osm

    server = make_server(FIXTURES, record=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        for name, bbox in FIXTURE_CASES:
            tiny_osm.fetch(*bbox, getattr(tiny_osm.OSMFilters, name), servers=[url(server)])
    finally:
        server.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("store", type=Path, nargs="?", default=Path(".overpass-store"))
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--record", action="store_true", help="fetch and store missing answers")
    parser.add_argument("--latency", type=float, default=0.0, help="seconds added to each answer")
    parser.add_argument("--fixtures", action="store_true", help="re-record the test fixtures")
    args = parser.parse_args()
    if args.fixtures:
        _record_fixtures()
        return
    server = make_server(args.store, args.port, record=args.record, latency=args.latency)
    server.serve_forever()


if __name__ == "__main__":
    main()
