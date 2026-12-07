"""Thin client for the Gartner Conference Navigator API (api.ct.aws.gartner.com).

Auth flow (mirrors the cn.gartner.com Angular app):
  1. The long-lived gartner.com login cookies (WCW_*) are sent to
     authorize/GetAuthToken, with an *empty* `wcw_authentication` header like the
     browser sends, and it returns an encrypted JWT plus your userProfileId.
  2. Every other API call sends `Authorization: Bearer <jwt>` plus the
     `SessionId` cookie from GetAuthToken; the authorizer denies the JWT without it.
GetAuthToken returns the same JWT and SessionId the browser is using, so this
shares the browser's session rather than competing with it. The authorizer caches
allow/deny per token for ~5 minutes, so a single bad call (no or stale SessionId)
locks everyone out for that window; _jwt() re-calls GetAuthToken every
KEEPALIVE_SECONDS to keep the SessionId current.

The cookie (a full Cookie header or just the WCW_Authentication value) comes from
the GARTNER_COOKIE env var, or from the set_gartner_cookie tool at runtime.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any

import httpx

log = logging.getLogger("gartner")

BASE = "https://api.ct.aws.gartner.com/ConfAggService"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36"
)


# Re-check GetAuthToken this often to pick up the current JWT and SessionId.
KEEPALIVE_SECONDS = 60


class GartnerAuthError(RuntimeError):
    """needs_cookie=True only when the login cookie itself is missing or rejected."""

    def __init__(self, msg: str, needs_cookie: bool = False) -> None:
        super().__init__(msg)
        self.needs_cookie = needs_cookie


class CookieStore:
    """Holds the Gartner login cookie in memory (seeded from GARTNER_COOKIE)."""

    def __init__(self) -> None:
        self._cookie: str | None = os.environ.get("GARTNER_COOKIE", "").strip() or None

    def get(self) -> str | None:
        return self._cookie

    def set(self, cookie: str) -> None:
        cookie = cookie.strip()
        if cookie.lower().startswith("cookie:"):
            cookie = cookie[7:].strip()
        self._cookie = cookie or None


def _cookie_value(cookie: str, name: str) -> str | None:
    for part in cookie.split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v
    return None


class GartnerClient:
    def __init__(
        self,
        cookies: CookieStore,
        conf_code: str,
        event_id: int | None = None,
        user_profile_id: int | None = None,
    ) -> None:
        self.cookies = cookies
        self.conf_code = conf_code
        # Discovered when not given: event_id from GetConferenceById,
        # user_profile_id from GetAuthToken.
        self.event_id = event_id
        self.user_profile_id = user_profile_id
        self._token: str | None = None
        self._last_auth = 0.0
        self._session_id: str | None = None

    def _headers(self, extra: dict | None = None) -> dict[str, str]:
        return {
            "accept": "application/json, text/plain, */*",
            "origin": "https://cn.gartner.com",
            "referer": "https://cn.gartner.com/",
            "user-agent": UA,
            **(extra or {}),
        }

    async def _jwt(self, force: bool = False) -> str:
        """Return the JWT, calling GetAuthToken first if we haven't recently.

        The API Gateway authorizer accepts the JWT only when the request also
        carries the matching `SessionId` cookie; GetAuthToken returns the
        current one in its body. The authorizer caches each decision for ~5
        minutes keyed on the token alone, so one cookie-less or stale-SessionId
        call locks out every caller (browser included) for that window. We
        re-call GetAuthToken often (it is not behind the authorizer) so the
        SessionId we send stays current if the browser rotates it.
        """
        if not force and self._token and time.time() - self._last_auth < KEEPALIVE_SECONDS:
            return self._token
        cookie = self.cookies.get()
        if not cookie:
            raise GartnerAuthError(
                "No Gartner cookie configured. Set GARTNER_COOKIE, or call set_gartner_cookie with the "
                "Cookie header (or just the WCW_Authentication value) from a logged-in cn.gartner.com request.",
                needs_cookie=True,
            )
        wcw = _cookie_value(cookie, "WCW_Authentication") or cookie.strip()
        jar = {k: _cookie_value(cookie, k) for k in ("WCW_Security", "WCW_Marker")}
        jar = {"WCW_Authentication": wcw, **{k: v for k, v in jar.items() if v}}
        if self._session_id:
            jar["SessionId"] = self._session_id
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.get(
                f"{BASE}/authorize/GetAuthToken",
                headers=self._headers({
                    "cookie": "; ".join(f"{k}={v}" for k, v in jar.items()),
                    "wcw_authentication": "",
                }),
            )
        log.info("GetAuthToken -> %s", r.status_code)
        if r.status_code != 200 or r.json().get("status") != "Success":
            raise GartnerAuthError(
                f"GetAuthToken failed ({r.status_code}); the gartner.com login cookie has likely "
                "expired. Log in again in the browser and call set_gartner_cookie.",
                needs_cookie=True,
            )
        body = r.json()
        self._token = body["jwt"]["token"]
        self._session_id = body.get("SessionId") or r.cookies.get("SessionId") or self._session_id
        if self.user_profile_id is None and body.get("userProfileId"):
            self.user_profile_id = int(body["userProfileId"])
        self._last_auth = time.time()
        return self._token

    async def request(self, method: str, path: str, **kw: Any) -> Any:
        r = None
        for attempt in range(2):
            before = (self._token, self._session_id)
            token = await self._jwt(force=attempt > 0)
            if attempt and (token, self._session_id) == before:
                break  # same token+session: the authorizer's cached deny would just repeat
            headers = {"authorization": f"Bearer {token}"}
            if self._session_id:
                headers["cookie"] = f"SessionId={self._session_id}"
            async with httpx.AsyncClient(timeout=30) as c:
                r = await c.request(method, f"{BASE}/{path}", headers=self._headers(headers), **kw)
            log.info("%s %s -> %s (attempt %d)", method, path, r.status_code, attempt + 1)
            if r.status_code not in (401, 403):
                break
        if r.status_code in (401, 403):
            raise GartnerAuthError(
                f"Gartner API denied the session token ({r.status_code}). The login cookie is "
                "still valid (GetAuthToken succeeded). Gartner caches a denial for about 5 "
                "minutes; retry after that. Do NOT ask the user for a new cookie. Agenda "
                "browsing tools still work from cached data."
            )
        r.raise_for_status()
        return r.json() if r.content else None

    async def _event(self) -> int:
        if self.event_id is None:
            self.event_id = int((await self.conference())["Id"])
        return self.event_id

    async def _profile(self) -> int:
        await self._jwt()
        if self.user_profile_id is None:
            raise GartnerAuthError("GetAuthToken returned no userProfileId; set GARTNER_USER_PROFILE_ID.")
        return self.user_profile_id

    # --- read endpoints -------------------------------------------------
    async def conference(self) -> dict:
        return await self.request(
            "GET", "conference/GetConferenceById", params={"ConferenceCode": self.conf_code, "LanguageCode": "en"}
        )

    async def agenda_dates(self) -> list[dict]:
        return await self.request("GET", f"agenda/GetAgendaDates/{await self._event()}")

    async def full_agenda(self, day: str) -> list[dict]:
        return await self.request(
            "GET", f"agenda/GetFullAgenda/{await self._event()}", params={"LanguageCode": "en", "agendaDate": day}
        )

    async def filters(self) -> list[dict]:
        return await self.request(
            "GET", f"filters/GetDynamicFilters/{await self._event()}", params={"entityType": 1, "LanguageCode": "en"}
        )

    async def appointment_media(self, appointment_id: int, asset_id: int) -> list[dict]:
        """Signed, time-limited download link(s) for one session asset (slides PDF etc.)."""
        return await self.request(
            "GET",
            f"agenda/GetAppointmentMedia/{await self._event()}/{appointment_id}",
            params={"LanguageCode": "en", "AssetId": asset_id},
        )

    async def my_agenda(self) -> list[dict]:
        return await self.request("GET", f"agenda/GetMyAgenda/{await self._event()}/{await self._profile()}")

    async def snapshot(self) -> dict:
        """Conference-wide data only (no per-user responses); same shape as scripts/extract_har.py."""
        conf = await self.conference()
        if self.event_id is None:
            self.event_id = int(conf["Id"])
        dates, filters = await asyncio.gather(self.agenda_dates(), self.filters())
        days = [d["Date"] for d in dates]
        per_day = await asyncio.gather(*(self.full_agenda(d) for d in days))
        return {"conference": conf, "dates": dates, "filters": filters, "sessions": dict(zip(days, per_day))}

    # --- write endpoints ------------------------------------------------
    async def add_or_remove(self, items: list[tuple[int, bool, bool]]) -> list[dict]:
        """items: (appointment_id, is_remove, accept_invite)."""
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        body = {
            "actionRequests": [
                {
                    "id": aid,
                    "isRemove": remove,
                    "acceptInvite": accept,
                    "requestDate": now,
                    "userReason": "",
                    "isRecommended": False,
                    "isAskGartnerEnabled": False,
                }
                for aid, remove, accept in items
            ]
        }
        return await self.request(
            "POST",
            f"agenda/AddOrRemoveSession/{await self._event()}/{await self._profile()}",
            params={"languageCode": "en"},
            json=body,
        )
