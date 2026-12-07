"""Gartner Conference Navigator MCP server (FastMCP).

Runs over streamable HTTP (default, http://127.0.0.1:8080/mcp) or stdio (--stdio).
Configuration is by environment variable; see .env.example.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from typing import Annotated

from fastmcp import FastMCP
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from agenda import Agenda
from gartner import CookieStore, GartnerAuthError, GartnerClient

# Logs go to stderr so they never mix with the stdio transport.
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), stream=sys.stderr,
                    format="%(asctime)s %(name)s %(levelname)s %(message)s")

CONF_CODE = os.environ.get("GARTNER_CONF_CODE", "").strip()
if not CONF_CODE:
    sys.exit("Set GARTNER_CONF_CODE to the conference code in the cn.gartner.com URL, e.g. IAM21 for "
             "https://cn.gartner.com/IAM21/... (see .env.example).")
_opt_int = lambda name: int(v) if (v := os.environ.get(name, "").strip()) else None  # noqa: E731
REFRESH_SECONDS = int(os.environ.get("AGENDA_REFRESH_SECONDS", "1800"))
BEARER_TOKEN = os.environ.get("MCP_BEARER_TOKEN")

# Appointment types that are invitations; adding them means accepting the invite
# (mirrors the cn.gartner.com web app).
INVITE_TYPES = {14, 15, 16, 17, 18, 19, 20, 36, 38}

cookies = CookieStore()
# Event and user-profile ids are discovered from the API unless overridden.
client = GartnerClient(cookies, CONF_CODE, _opt_int("GARTNER_EVENT_ID"), _opt_int("GARTNER_USER_PROFILE_ID"))
_state: dict = {"agenda": Agenda.from_snapshot(), "last_refresh_attempt": 0.0, "refresh_error": None}
_refresh_lock = asyncio.Lock()


async def agenda(force: bool = False) -> Agenda:
    """Return the agenda, refreshing from the live API when stale and a cookie exists.

    With no cached data at all, the first call must fetch it, so its errors are raised.
    """
    empty = not _state["agenda"].sessions
    stale = time.time() - _state["agenda"].loaded_at > REFRESH_SECONDS
    recently_tried = time.time() - _state["last_refresh_attempt"] < 300
    if (force or empty or (stale and not recently_tried)) and cookies.get():
        async with _refresh_lock:
            _state["last_refresh_attempt"] = time.time()
            try:
                data = await asyncio.wait_for(client.snapshot(), timeout=60)
                _state["agenda"] = Agenda(data, source="live API")
                _state["refresh_error"] = None
                try:
                    Agenda.save_snapshot(data)
                except OSError as e:
                    logging.warning("could not cache agenda snapshot: %r", e)
            except Exception as e:  # noqa: BLE001 - fall back to what we have
                _state["refresh_error"] = repr(e)
                if force or empty:
                    raise
    if not _state["agenda"].sessions:
        raise GartnerAuthError(
            "No agenda data yet. Set GARTNER_COOKIE (or call set_gartner_cookie) so the agenda can be "
            "fetched, or build a snapshot from a browser HAR with scripts/extract_har.py.",
            needs_cookie=True,
        )
    return _state["agenda"]


auth = None
if BEARER_TOKEN:
    auth = StaticTokenVerifier(tokens={BEARER_TOKEN: {"client_id": "owner", "scopes": []}})

mcp = FastMCP(
    name="gartner-conference",
    instructions=(
        f"Tools for navigating the Gartner conference {CONF_CODE} (full agenda, sessions, speakers, "
        "tracks/topics) and for managing the user's personal agenda on cn.gartner.com. All times are "
        "conference-local (venue time zone). Use search_sessions / sessions_by_timeslot to explore, "
        "get_sessions for full details, and get_my_agenda / add_to_agenda / remove_from_agenda to "
        "build the user's schedule. Session ids are the integer 'id' fields."
    ),
    auth=auth,
)


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> JSONResponse:
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------- conference
@mcp.tool
async def conference_info() -> dict:
    """Conference name, venue, dates, time zone, and agenda data freshness."""
    a = await agenda()
    c = a.conference
    return {
        "title": c.get("Title"),
        "code": c.get("Code"),
        "venue": c.get("Venue"),
        "location": c.get("Location"),
        "time_zone": c.get("TimeZone"),
        "days": [f"{d:%A %Y-%m-%d}" for d in a.days],
        "session_count": sum(1 for s in a.sessions.values() if s.display),
        "data_source": a.source,
        "data_age_minutes": round((time.time() - a.loaded_at) / 60),
    }


@mcp.tool
async def list_filter_values() -> dict:
    """All tracks, topics, session types, speaker types and rooms, with session counts.

    Use these values (or substrings of them) for the filters on search_sessions.
    """
    return (await agenda()).filter_values


@mcp.tool
async def search_sessions(
    query: Annotated[str | None, Field(description="Keywords; all must match title/description/speakers/exhibitors/code")] = None,
    day: Annotated[str | None, Field(description="e.g. '2026-12-08', 'Tuesday', 'Dec 8', 'day 2'")] = None,
    track: Annotated[str | None, Field(description="Substring of a track name, e.g. 'Privileged' or 'Spotlight Track: Artificial'")] = None,
    topic: Annotated[str | None, Field(description="Substring of a topic, e.g. 'Agentic AI'")] = None,
    session_type: Annotated[str | None, Field(description="Substring of a session type, e.g. 'Keynote', 'Workshop', 'Roundtable'")] = None,
    speaker: Annotated[str | None, Field(description="Substring of speaker name or company")] = None,
    location: Annotated[str | None, Field(description="Substring of room name")] = None,
    starts_after: Annotated[str | None, Field(description="Local time, e.g. '13:00' or '1pm'")] = None,
    ends_before: Annotated[str | None, Field(description="Local time, e.g. '17:00'")] = None,
    include_hidden: Annotated[bool, Field(description="Include invite-only/non-public items")] = False,
    has_materials: Annotated[bool, Field(description="Only sessions with downloadable materials (slides) posted")] = False,
    limit: Annotated[int, Field(ge=1, le=300)] = 60,
) -> dict:
    """Search the full conference agenda. Results are sorted by start time and include short descriptions.
    Sessions with downloadable slides are marked has_materials; get links with get_session_materials."""
    a = await agenda()
    hits = a.search(
        query, day, track, topic, session_type, speaker, location, starts_after, ends_before, include_hidden, has_materials
    )
    return {
        "total": len(hits),
        "returned": min(len(hits), limit),
        "sessions": [s.summary() for s in hits[:limit]],
    }


@mcp.tool
async def sessions_by_timeslot(
    day: Annotated[str, Field(description="e.g. 'Tuesday' or '2026-12-08'")],
    track: str | None = None,
    topic: str | None = None,
    session_type: str | None = None,
    query: str | None = None,
) -> dict:
    """A day's sessions grouped by start time — the easiest view for picking one session per slot
    when building an agenda. Titles only; use get_sessions for details."""
    a = await agenda()
    slots: dict[str, list] = {}
    for s in a.search(query=query, day=day, track=track, topic=topic, session_type=session_type):
        slots.setdefault(f"{s.start:%H:%M}", []).append(
            {"id": s.id, "title": s.title, "until": f"{s.end:%H:%M}", "location": s.location,
             **({"tracks": s.tracks} if s.tracks else {}), **({"type": s.session_types} if s.session_types else {})}
        )
    return {"day": f"{a.parse_day(day):%A %Y-%m-%d}", "slots": slots}


@mcp.tool
async def get_sessions(
    session_ids: Annotated[list[int], Field(description="Session ids from search results", max_length=30)],
) -> list[dict]:
    """Full details for sessions: description, speakers with bios, tracks, topics, room, notes,
    materials (slide files; use get_session_materials for download links), plus the user's live
    status (in_my_agenda, conflicts, registration) when Gartner auth works."""
    a = await agenda()
    try:
        status = {s["AppointmentId"]: s for s in await asyncio.wait_for(client.my_agenda(), timeout=15)}
    except Exception:  # noqa: BLE001 - personal status is best-effort
        status = None
    out = []
    for i in session_ids:
        if i not in a.sessions:
            out.append({"id": i, "error": "not found"})
            continue
        d = a.sessions[i].detail()
        st = (status or {}).get(i)
        if st:
            d["in_my_agenda"] = bool(st.get("InAgenda"))
            if st.get("IsConflict"):
                d["conflicts_with"] = [int(x) for x in str(st.get("UserAgendaConflicts") or "").split(",") if x.strip()]
            if st.get("UserSessionRegistrationStatusMessage"):
                d["registration"] = st["UserSessionRegistrationStatusMessage"]
            if st.get("HasAccess") is False:
                d["no_access"] = True
        elif status is None:
            d["my_status"] = "unavailable (Gartner auth not working right now)"
        out.append(d)
    return out


@mcp.tool
async def whats_happening(
    day: Annotated[str, Field(description="e.g. 'today', 'Tuesday', '2026-12-08'")],
    time_local: Annotated[str, Field(description="Local time, e.g. '10:15' or '2pm'")],
    window_minutes: int = 30,
) -> dict:
    """Sessions in progress at a time, plus those starting within window_minutes."""
    a = await agenda()
    if day.strip().lower() in ("today", "now"):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        day = datetime.now(ZoneInfo(a.conference.get("Unixtimezone") or "America/Los_Angeles")).strftime("%Y-%m-%d")
    r = a.at(day, time_local, window_minutes)
    return {k: [s.summary(desc_chars=0) for s in v] for k, v in r.items()}


@mcp.tool
async def search_speakers(
    query: Annotated[str | None, Field(description="Substring of name, company, or job title; omit to list all")] = None,
) -> list[dict]:
    """Speakers (Gartner analysts, guests, exhibitors) and the sessions they present."""
    return (await agenda()).speakers(query)


# ---------------------------------------------------------------- my agenda
def _auth_error(e: GartnerAuthError) -> dict:
    return {"error": str(e), "needs_cookie": e.needs_cookie}


def _expires(url: str) -> str | None:
    """ISO time a CloudFront signed URL stops working (its Expires query param)."""
    from datetime import datetime, timezone
    from urllib.parse import parse_qs, urlsplit

    exp = parse_qs(urlsplit(url).query).get("Expires")
    try:
        return datetime.fromtimestamp(int(exp[0]), timezone.utc).isoformat() if exp else None
    except ValueError:
        return None


@mcp.tool
async def get_session_materials(
    session_ids: Annotated[list[int], Field(description="Session ids", min_length=1, max_length=20)],
) -> dict:
    """Download links for session materials (slide PDFs, handouts) as posted on cn.gartner.com.

    Links are signed and expire, so fetch fresh ones rather than reusing old links. Sessions with
    no known files are re-checked against the live agenda first, since speakers post slides
    during the conference. Needs working Gartner auth.
    """
    a = await agenda()
    unknown = [i for i in session_ids if i not in a.sessions]
    # Re-check days whose sessions show no files yet; one GetFullAgenda per day keeps
    # this fast (a full refresh fetches every day plus filters).
    recheck_days = sorted({a.sessions[i].day for i in session_ids if i in a.sessions and not a.sessions[i].materials})
    try:
        for d, day_sessions in zip(
            recheck_days, await asyncio.gather(*(client.full_agenda(f"{d:%m/%d/%Y}") for d in recheck_days))
        ):
            a.update_materials(day_sessions or [])
    except GartnerAuthError as e:
        return _auth_error(e)

    async def link(sid: int, m: dict) -> dict:
        resp = await client.appointment_media(sid, m["asset_id"])
        url = next((r["AssetLink"] for r in resp or [] if r.get("AssetLink")), None)
        return {**m, "url": url, "expires": _expires(url) if url else None}

    out = [{"id": i, "error": "not found"} for i in unknown]
    try:
        for i in session_ids:
            s = a.sessions.get(i)
            if s is None:
                continue
            entry = {"id": i, "title": s.title, "when": s.when()}
            if s.materials:
                entry["materials"] = list(await asyncio.gather(*(link(i, m) for m in s.materials)))
            else:
                entry["materials"] = []
                entry["note"] = "No materials posted for this session yet."
            out.append(entry)
    except GartnerAuthError as e:
        return _auth_error(e)
    return {"sessions": out}


@mcp.tool
async def get_my_agenda(day: Annotated[str | None, Field(description="Optional day filter")] = None) -> dict:
    """The user's personal agenda on cn.gartner.com (live), with conflicts flagged."""
    try:
        statuses = await client.my_agenda()
    except GartnerAuthError as e:
        return _auth_error(e)
    a = await agenda()
    d = a.parse_day(day) if day else None
    items = []
    for st in statuses:
        if not st.get("InAgenda"):
            continue
        s = a.sessions.get(st["AppointmentId"])
        if s is None:
            items.append({"id": st["AppointmentId"], "title": "(not in agenda data)", "status": st})
            continue
        if d and s.day != d:
            continue
        item = s.summary(desc_chars=0)
        if st.get("IsConflict"):
            item["conflicts_with"] = [int(x) for x in str(st.get("UserAgendaConflicts") or "").split(",") if x.strip()]
        if st.get("UserSessionRegistrationStatusMessage"):
            item["registration"] = st["UserSessionRegistrationStatusMessage"]
        item["_start"] = s.start
        items.append(item)
    items.sort(key=lambda i: i.get("_start") or 0)
    for i in items:
        i.pop("_start", None)
    return {"count": len(items), "sessions": items}


async def _change(session_ids: list[int], remove: bool) -> dict:
    try:
        statuses = {s["AppointmentId"]: s for s in await client.my_agenda()}
        reqs = [
            (i, remove, (not remove) and statuses.get(i, {}).get("AppointmentTypeId") in INVITE_TYPES)
            for i in session_ids
        ]
        resp = await client.add_or_remove(reqs)
    except GartnerAuthError as e:
        return _auth_error(e)
    a = await agenda()
    results = []
    for i, r in zip(session_ids, resp or []):
        s = a.sessions.get(i)
        cn = (r or {}).get("AppointmentForCN") or {}
        results.append(
            {
                "id": i,
                "title": s.title if s else None,
                "when": s.when() if s else None,
                "success": (r or {}).get("IsSuccess"),
                "in_agenda": cn.get("InAgenda"),
                "message": (r or {}).get("SystemMessage") or cn.get("UserSessionRegistrationStatusMessage") or None,
            }
        )
    return {"results": results}


@mcp.tool
async def add_to_agenda(
    session_ids: Annotated[list[int], Field(description="Session ids to add", min_length=1, max_length=30)],
) -> dict:
    """Add sessions to the user's cn.gartner.com agenda. Confirm with the user before adding."""
    return await _change(session_ids, remove=False)


@mcp.tool
async def remove_from_agenda(
    session_ids: Annotated[list[int], Field(description="Session ids to remove", min_length=1, max_length=30)],
) -> dict:
    """Remove sessions from the user's cn.gartner.com agenda. Confirm with the user before removing."""
    return await _change(session_ids, remove=True)


# ---------------------------------------------------------------- admin
@mcp.tool
async def gartner_auth_status() -> dict:
    """Check whether the stored Gartner cookie still works, and when agenda data was last refreshed."""
    a = _state["agenda"]
    out = {
        "cookie_configured": bool(cookies.get()),
        "agenda_source": a.source,
        "agenda_age_minutes": round((time.time() - a.loaded_at) / 60),
        "last_refresh_error": _state["refresh_error"],
    }
    if out["cookie_configured"]:
        # Two separate checks: the login cookie (GetAuthToken) and whether the
        # API currently accepts the resulting session token.
        try:
            await client._jwt(force=True)
            out["login_cookie_valid"] = True
        except GartnerAuthError as e:
            out["login_cookie_valid"] = False
            out["error"] = str(e)
            return out
        try:
            await client.agenda_dates()
            out["session_token_accepted"] = True
        except Exception as e:  # noqa: BLE001
            out["session_token_accepted"] = False
            out["error"] = str(e)
    return out


@mcp.tool
async def set_gartner_cookie(
    cookie: Annotated[str, Field(description="Cookie header from a logged-in cn.gartner.com/api.ct.aws.gartner.com request, or just the WCW_Authentication cookie value")],
) -> dict:
    """Store a fresh cn.gartner.com session cookie (persisted server-side) and verify it."""
    cookies.set(cookie)
    client._token = None  # force a new JWT from the new cookie
    client._session_id = None
    client.user_profile_id = _opt_int("GARTNER_USER_PROFILE_ID")  # may be a different account
    return await gartner_auth_status()


@mcp.tool
async def refresh_agenda() -> dict:
    """Force a reload of the full agenda from the live Gartner API (requires a valid cookie)."""
    try:
        a = await agenda(force=True)
    except GartnerAuthError as e:
        return _auth_error(e)
    except Exception as e:  # noqa: BLE001
        return {"error": f"refresh failed: {e!r}; still serving {_state['agenda'].source}"}
    return {"source": a.source, "sessions": len(a.sessions)}


_mcp_app = mcp.http_app(path="/mcp", stateless_http=True, json_response=True)


async def app(scope, receive, send):
    """Refuse the optional GET /mcp SSE stream. This server is stateless and has nothing
    to push, and behind serverless proxies (e.g. AWS Lambda) an open stream just hangs
    until the request timeout, which makes clients like Claude Code time out fetching
    tools. 405 is the spec's way to say "no stream offered"."""
    if scope["type"] == "http" and scope["method"] == "GET" and scope["path"].rstrip("/") == "/mcp":
        await send({"type": "http.response.start", "status": 405,
                    "headers": [(b"allow", b"POST"), (b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"SSE stream not supported; use POST"})
        return
    if scope["type"] != "http" or scope["method"] != "POST":
        await _mcp_app(scope, receive, send)
        return
    # Newer protocol revisions open the server->client stream with a POST of
    # `subscriptions/listen` (SSE). Same problem as the GET stream, so
    # decline it with a JSON-RPC error; the server never sends notifications.
    chunks, more = [], True
    while more:
        msg = await receive()
        chunks.append(msg.get("body", b""))
        more = msg.get("more_body", False)
    body = b"".join(chunks)
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    if isinstance(payload, dict) and payload.get("method") == "subscriptions/listen":
        resp = json.dumps({
            "jsonrpc": "2.0", "id": payload.get("id"),
            "error": {"code": -32601, "message": "subscriptions/listen not supported by this stateless server"},
        }).encode()
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(resp)).encode())]})
        await send({"type": "http.response.body", "body": resp})
        return

    replayed = False

    async def replay():
        nonlocal replayed
        if not replayed:
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    await _mcp_app(scope, replay, send)

if __name__ == "__main__":
    if "--stdio" in sys.argv:
        mcp.run(show_banner=False)  # stdio transport, for MCP clients that launch the server themselves
    else:
        import uvicorn

        # Loopback by default: anyone who can reach this server can use your Gartner session.
        # Set HOST=0.0.0.0 only behind MCP_BEARER_TOKEN.
        uvicorn.run(app, host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8080")))
