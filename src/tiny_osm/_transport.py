"""HTTP to the Overpass mirrors: failover, backoff, and the per-mirror 429 cooldown.

The only module that imports ``httpx2``; it also reads Overture Maps' release catalog and
file index.
"""

from __future__ import annotations

import atexit
import contextlib
import ipaddress
import os
import re
import time
from collections.abc import Sequence
from typing import Any

import httpx2

try:  # msgspec decodes about twice as fast; its DecodeError subclasses ValueError
    from msgspec.json import decode as _json_loads  # pyright: ignore[reportMissingImports]
except ImportError:
    from json import loads as _json_loads

from tiny_osm._logging import logger
from tiny_osm._query import OVERPASS_SERVER_TIMEOUT
from tiny_osm.exceptions import ValidationError

_SERVERS_ENV = "TINY_OSM_SERVERS"  # comma-separated interpreter URLs
_OVERPASS_MIRRORS = [
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",  # VK Maps; a date= query timed out there
]
_OVERPASS_TRANSFER_BUFFER = 30  # seconds to receive the response body
_CLIENT_TIMEOUT = OVERPASS_SERVER_TIMEOUT + _OVERPASS_TRANSFER_BUFFER
_REQUEST_ROUNDS = 3  # max rounds - each round tries every mirror once
_TRANSPORT_BACKOFF = 1.0  # base seconds for transport-error backoff within a round
_BUSY_BACKOFF = 55.0  # seconds to wait between rounds
_RATE_LIMIT_COOLDOWN = 30.0  # Overpass operators ban IPs that query again sooner after a 429
_USER_AGENT = "tiny-osm (https://github.com/cheginit/tiny-osm)"
_HTTP_HEADERS = {
    "User-Agent": _USER_AGENT,
    "referer": _USER_AGENT,
    "Accept-Language": "en",
}
_GET_TIMEOUT = 30  # seconds for a plain GET, such as Overture's 150 KB file index
_STATUS_POLL_PAUSE = 5  # seconds between /status re-polls when no slot is free
_STATUS_POLL_MAX = 12  # maximum number of /status polls before giving up
_SLOT_WAIT_MAX = _STATUS_POLL_PAUSE * _STATUS_POLL_MAX  # longest sleep for an announced slot

# Module-level HTTP clients, one per mirror so TCP/TLS connections are
# reused across ``fetch`` calls for the lifetime of the process.
_TIMEOUT = httpx2.Timeout(_CLIENT_TIMEOUT)
_CLIENTS: dict[str, httpx2.Client] = {}
_COOLDOWN_UNTIL: dict[str, float] = {}  # server -> time.monotonic() when it may be queried


def _client(mirror: str) -> httpx2.Client:
    """Return the pooled client for *mirror*, creating it on first use."""
    if mirror not in _CLIENTS:
        _CLIENTS[mirror] = httpx2.Client(timeout=_TIMEOUT, headers=_HTTP_HEADERS)
    return _CLIENTS[mirror]


def _server(mirror: str) -> str:
    """The server *mirror* runs on, which a 429 is about: its scheme, host, and port."""
    url = httpx2.URL(mirror)
    host = url.raw_host.decode("ascii")
    with contextlib.suppress(ValueError):  # one key for every spelling of an IP address
        host = ipaddress.ip_address(host).compressed
    return f"{url.scheme}://{host}:{url.port or ''}"


def _normalize_server(server: str) -> str:
    """Return *server* as httpx2 normalizes it, or raise ValidationError if it is not a usable URL."""
    try:
        url = httpx2.URL(server)
    except httpx2.InvalidURL as exc:
        msg = f"server {server!r} is not a valid URL: {exc}"
        raise ValidationError(msg) from exc
    if (
        url.scheme not in ("http", "https")
        or not url.host
        or not 0 < (1 if url.port is None else url.port) < 65536
    ):
        msg = f"server {server!r} is not an http or https URL"
        raise ValidationError(msg)
    url = url.copy_with(fragment=None)  # a fragment never reaches the server
    if url.raw_path == b"/":  # an empty path is sent as "/"
        url = url.copy_with(path="/")
    try:
        _server(str(url))
    except (httpx2.InvalidURL, UnicodeError) as exc:
        msg = f"server {server!r} is not a usable URL: {exc}"
        raise ValidationError(msg) from exc
    return str(url)


_ESCAPE = re.compile(r"%([0-9A-Fa-f]{2})")
_STRAY_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")
# "." stays escaped: a decoded %2E can form a dot segment, which names another path.
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_~")


def _one_escape(match: re.Match[str]) -> str:
    char = chr(int(match[1], 16))
    return char if char in _UNRESERVED else match[0].upper()


def _escapes_in_one_form(text: str) -> str:
    # A stray "%" could join a decoded character into a new escape, so such text stays as is.
    return text if _STRAY_PERCENT.search(text) else _ESCAPE.sub(_one_escape, text)


def server_identity(server: str) -> str:
    """*server* as one spelling: an empty password dropped and percent escapes in one form.

    Takes a URL from :func:`resolve_servers` and returns it unchanged when it has
    neither, so cache keys of plain URLs stay as they were.
    """
    scheme, _, rest = server.partition("://")
    cut = min((i for i in (rest.find("/"), rest.find("?")) if i >= 0), default=len(rest))
    authority, tail = rest[:cut], rest[cut:]
    userinfo, at, host = authority.rpartition("@")
    if at:
        user, _colon, password = userinfo.partition(":")
        userinfo = _escapes_in_one_form(user) + (
            f":{_escapes_in_one_form(password)}" if password else ""
        )
        authority = f"{userinfo}@{host}"
    return f"{scheme}://{authority}{_escapes_in_one_form(tail)}"


_URL = re.compile(r"https?://[^\s'\"<>]+")


def redact(text: str) -> str:
    """*text* with the userinfo and query of each URL in it masked, as either can hold a secret."""

    def mask(match: re.Match[str]) -> str:
        try:
            url = httpx2.URL(match[0])
        except httpx2.InvalidURL:
            return "<url>"
        if url.userinfo:
            url = url.copy_with(username="***", password=None)
        return str(url.copy_with(query=b"***") if url.query else url)

    return _URL.sub(mask, text)


def resolve_servers(servers: Sequence[str] | None) -> list[str]:
    """Return *servers*, else ``TINY_OSM_SERVERS``, else the default mirrors."""
    if servers is None:
        env = os.environ.get(_SERVERS_ENV, "")
        servers = env.split(",") if env.strip() else _OVERPASS_MIRRORS
    try:  # a list, so an iterator is read once
        entries: list[object] = [servers] if isinstance(servers, str) else list(servers)
    except TypeError:  # untyped callers can pass anything
        entries = [servers]
    if not all(isinstance(s, str) for s in entries):
        msg = f"servers must be a URL or a sequence of URLs, got {servers!r}"
        raise ValidationError(msg)
    stripped = [s.strip() for s in entries if isinstance(s, str)]
    # Normalized URLs key the clients and cooldowns, so two spellings of one server
    # share a single 429 cooldown.
    resolved = list(dict.fromkeys(_normalize_server(s) for s in stripped if s))
    if not resolved:
        msg = "servers must contain at least one Overpass interpreter URL"
        raise ValidationError(msg)
    return resolved


def _close_clients() -> None:
    """Close all module-level HTTP clients on process exit."""
    for c in _CLIENTS.values():
        c.close()


atexit.register(_close_clients)


def _parse_status(text: str) -> tuple[str, float]:
    """Parse a /status response body into a (action, seconds) decision.

    Returns one of:

    - ``("done", 0)`` - a slot is free, the mirror has no slot management, or
      the format is unrecognized; proceed with the query immediately.
    - ``("poll", 0)`` - all slots are currently occupied; sleep briefly and
      re-poll ``/status``.
    - ``("wait", N)`` - a slot becomes free in ``N`` seconds; sleep then proceed.
    """
    lines = text.strip().splitlines()

    # Rate limit: 0 means the mirror has no slot management (e.g. private.coffee).
    rate_idx = next((i for i, line in enumerate(lines) if line.startswith("Rate limit:")), None)
    rate_limit = 0
    if rate_idx is not None:
        with contextlib.suppress(IndexError, ValueError):
            rate_limit = int(lines[rate_idx].split(":")[1].strip())
    if rate_idx is None or rate_limit == 0:
        return ("done", 0.0)

    # The slot-availability status follows the rate-limit line.
    try:
        slot_line = lines[rate_idx + 1]
        first = slot_line.split()[0]
    except IndexError:
        return ("done", 0.0)

    # Format A: "N slots available now."
    try:
        available = int(first)
    except ValueError:
        available = None
    if available is not None:
        return ("done", 0.0) if available > 0 else ("poll", 0.0)

    # Format B: Slot available after an ISO timestamp, in N seconds.
    if first == "Slot":
        try:
            tokens = slot_line.split()
            wait = max(float(tokens[tokens.index("in") + 1]), 1.0)
        except (ValueError, IndexError):
            return ("poll", 0.0)
        else:
            return ("wait", wait)

    # Format C: "Currently running queries:", all slots occupied.
    # Anything else is an unrecognized status, proceed with the query.
    return ("poll", 0.0) if first == "Currently" else ("done", 0.0)


def _send(mirror: str, method: str, url: str | httpx2.URL, **kwargs: Any) -> httpx2.Response:
    """Send a request to *mirror* and read its answer, raising for an error status.

    The status is checked before the body is decoded, so a 429 whose body cannot be
    decoded still counts as a 429.
    """
    try:
        with _client(mirror).stream(method, url, **kwargs) as resp:
            if not resp.is_success:
                # Read the body so the connection can serve the next query; a body that
                # cannot be decoded leaves the status as it is.
                with contextlib.suppress(httpx2.HTTPError, OSError):
                    resp.read()
                resp.raise_for_status()
            resp.read()
    except Exception as exc:
        # An error closing the stream must not hide the status that came before it.
        status = exc.__context__
        if isinstance(status, httpx2.HTTPStatusError) and not isinstance(
            exc, httpx2.HTTPStatusError
        ):
            raise status from None
        raise
    return resp


def get(url: str) -> bytes:
    """Return the body of one GET to *url*; an error status raises ``httpx2.HTTPStatusError``."""
    # Callers fall back on failure, so a hung server should not hold them for 210 s.
    return _send(_server(url), "GET", url, timeout=_GET_TIMEOUT).content


def _note_failure(mirror: str, exc: httpx2.HTTPError, refused: set[str]) -> None:
    """Hold *mirror* back for ``_RATE_LIMIT_COOLDOWN`` s after a 429; add it to *refused* after a 403 or 406."""
    if isinstance(exc, httpx2.HTTPStatusError):
        if exc.response.status_code == 429:
            _COOLDOWN_UNTIL[_server(mirror)] = time.monotonic() + _RATE_LIMIT_COOLDOWN
        elif exc.response.status_code in (403, 406):
            refused.add(mirror)


def _overpass_pause(mirror: str, refused: set[str]) -> httpx2.HTTPError | None:
    """Block until an Overpass slot is available on *mirror*.

    Fetches ``{mirror_base}/status`` and parses the slot-availability line.
    Servers with ``Rate limit: 0`` (e.g. overpass.private.coffee) are treated
    as always-available and return immediately.  If the status endpoint is
    unreachable the function returns immediately so the query is attempted
    regardless; a 403 or 406 there adds *mirror* to *refused*. Returns the error that refused it.
    """
    url = httpx2.URL(mirror)
    path, mark, query = url.raw_path.partition(b"?")
    if not path.endswith(b"/interpreter"):
        return None  # no known /status page for this URL
    status_url = url.copy_with(
        raw_path=path.removesuffix(b"interpreter") + b"status" + mark + query
    )

    for _ in range(_STATUS_POLL_MAX):
        try:
            resp = _send(mirror, "GET", status_url, timeout=10)
        except httpx2.HTTPError as exc:
            _note_failure(mirror, exc, refused)
            return exc if mirror in refused else None  # unreachable - proceed anyway

        action, seconds = _parse_status(resp.text)
        if action == "done":
            return None
        if action == "wait":
            # Same budget as polling; a longer wait proceeds like an exhausted poll.
            seconds = min(seconds, _SLOT_WAIT_MAX)
            logger.info(f"No Overpass slot on {redact(mirror)!r}; waiting {seconds:.0f}s…")
            time.sleep(seconds)
            return None
        # action == "poll": all slots occupied, re-check after a short pause.
        time.sleep(_STATUS_POLL_PAUSE)
    return None


def _is_retryable(exc: Exception) -> bool:
    """Return True for transient errors worth retrying."""
    if isinstance(exc, httpx2.HTTPStatusError):
        status = exc.response.status_code
        # 429: rate-limited - our slot is occupied by a still-running timed-out query;
        # _overpass_pause on the next attempt will poll /status and wait for a free slot.
        # A redirect, 403, or 406 (a ban) is about this mirror; the next one may answer.
        return 300 <= status < 400 or status in (403, 406, 429) or status >= 500
    return isinstance(exc, httpx2.RequestError)


def _overpass_error_line(text: str) -> str:
    """Return the ``Error: ...`` line of an Overpass HTML error page, tags stripped."""
    for line in text.splitlines():
        if "Error" in line:
            return re.sub(r"<[^>]+>", "", line).strip()
    return text[:200].strip()


def json_error(data: Any) -> str | None:
    """Return the error an Overpass JSON answer reports, or ``None`` for a complete answer.

    A timed-out or out-of-memory query comes back as HTTP 200 with the elements found so
    far and a ``runtime error`` remark; a banned client gets ``{"error": ...}``. Any
    answer that is not an object with an ``elements`` list is an error too.
    """
    if not isinstance(data, dict):
        return f"answer is a JSON {type(data).__name__}, not an object"
    if "error" in data:
        return str(data["error"]).strip() or "answer reports an error with no message"
    remark = str(data.get("remark", ""))
    if remark.startswith("runtime error"):
        return remark
    return None if isinstance(data.get("elements"), list) else "answer has no elements list"


def _read_answer(resp: httpx2.Response) -> tuple[Any, str | None]:
    """Return a 200 answer's decoded JSON and the error it reports, ``None`` when complete."""
    try:
        data = _json_loads(resp.content)
    except ValueError:  # JSONDecodeError from json, DecodeError from msgspec
        return None, _overpass_error_line(resp.text)
    return data, json_error(data)


def _cooldown_left(mirror: str) -> float:
    """Seconds until *mirror* may be queried after a 429; zero or less when it may now."""
    return _COOLDOWN_UNTIL.get(_server(mirror), 0.0) - time.monotonic()


def _wait_for_cooldown(mirror: str, pending: list[str]) -> bool:
    """Wait out *mirror*'s 429 cooldown, or return ``False`` after deferring it to *pending*."""
    wait = _cooldown_left(mirror)
    if wait <= 0:
        return True
    if any(_cooldown_left(m) <= 0 for m in pending):
        pending.append(mirror)  # its /status just answered 429; a free mirror goes first
        return False
    logger.info(f"{redact(mirror)!r} answered 429; waiting {wait:.0f}s before querying it…")
    time.sleep(wait)
    return True


def fetch_one_query(query: str, servers: Sequence[str]) -> dict[str, Any]:  # noqa: C901
    """Send one query, rotating across mirrors and retrying on transient errors.

    Each "round" tries every mirror in *servers* once.  On a
    transient error (a 3xx, 403, 406, 429, or 5xx, a transport, decoding, or redirect-loop error, a 200 response that is not
    JSON, which a mirror sends when its database is down, or JSON that reports a
    runtime error or a ban) the next mirror is
    tried *immediately* - because the primary mirror's 504 often comes back
    within seconds, falling over to the alternate mirror is much faster than
    sleeping 55 s and retrying the same mirror.  Only if *all* mirrors fail
    in a round do we sleep ``_BUSY_BACKOFF`` before the next round, giving
    the servers time to recover.
    """
    last_exc: Exception | None = None
    try:
        refused: set[str] = set()  # answered 403 or 406: a ban that a later round will not lift
        for round_idx in range(_REQUEST_ROUNDS):
            # Mirrors cooling down after a 429 go last, soonest-available first; the rest keep
            # the caller's order.
            usable = [m for m in servers if m not in refused]
            pending = sorted(usable, key=lambda m: max(_cooldown_left(m), 0.0))
            polled: set[str] = set()
            while pending:
                mirror = pending.pop(0)
                # On retry rounds, check /status first: by now the rate-limit
                # window has likely reset and /status reflects real availability.
                # On the first round we skip the check - /status only tracks
                # rate-limit slots, not general server load, so it can say
                # "proceed" while the server is still too busy to respond (504).
                if round_idx > 0 and mirror not in polled:
                    polled.add(mirror)
                    last_exc = _overpass_pause(mirror, refused) or last_exc
                if mirror in refused:
                    continue  # its /status answered 403 or 406
                if not _wait_for_cooldown(mirror, pending):
                    continue
                try:
                    resp = _send(mirror, "POST", mirror, data={"data": query})
                except httpx2.HTTPStatusError as exc:
                    last_exc = exc
                    if not _is_retryable(exc):
                        raise
                    _note_failure(mirror, exc, refused)
                    logger.info(
                        f"HTTP {exc.response.status_code} on {redact(mirror)!r}; trying next mirror…"
                    )
                except httpx2.RequestError as exc:  # transport, decoding, or redirect-loop error
                    last_exc = exc
                    logger.debug(f"Request error on {redact(mirror)!r}: {exc}; trying next mirror…")
                    time.sleep(_TRANSPORT_BACKOFF)
                else:
                    data, detail = _read_answer(resp)
                    if detail is None:
                        return data
                    last_exc = RuntimeError(detail)
                    logger.warning(
                        f"Error answer from {redact(mirror)!r}: {detail}; trying next mirror…"
                    )
            # All mirrors failed this round - sleep before the next round, unless all refused.
            if round_idx < _REQUEST_ROUNDS - 1 and not refused.issuperset(servers):
                logger.info(
                    f"All mirrors failed round {round_idx + 1}; "
                    f"waiting {_BUSY_BACKOFF:.0f}s before next round…"
                )
                time.sleep(_BUSY_BACKOFF)
        assert last_exc is not None  # noqa: S101 - loop always sets it on failure
        raise last_exc
    finally:
        # A stored error's traceback holds this frame and the caller's above it.
        last_exc = None
