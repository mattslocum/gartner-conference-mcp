# gartner-conference-mcp

An [MCP](https://modelcontextprotocol.io) server for Gartner conferences. It lets Claude, or any
other MCP client, browse a conference agenda, find sessions and speakers, build your personal
agenda on cn.gartner.com, and fetch session slides. It talks to the same Conference Navigator API
that the cn.gartner.com web app uses, with your own login.

> Unofficial. Not affiliated with or endorsed by Gartner. It uses an undocumented API that can
> change at any time, and it acts as you, with your session. Use it only for conferences you're
> registered for and within Gartner's terms of use.

## Tools

| Tool | What it does |
|---|---|
| `conference_info`, `list_filter_values` | Conference name, venue, days, time zone; all tracks, topics, session types and rooms |
| `search_sessions` | Search by keywords, day, track, topic, type, speaker, room, time range, or `has_materials` |
| `sessions_by_timeslot` | One day grouped by start time, for picking one session per slot |
| `get_sessions`, `whats_happening`, `search_speakers` | Full session details and speaker bios; what's on now; speakers and their sessions |
| `get_session_materials` | Signed, short-lived download links for session slides (PDFs) |
| `get_my_agenda`, `add_to_agenda`, `remove_from_agenda` | Your personal agenda on cn.gartner.com, with conflicts flagged |
| `gartner_auth_status`, `set_gartner_cookie`, `refresh_agenda` | Check or replace the login cookie; reload the agenda |

All times are conference-local.

## Quick start

Requires Python 3.11+. These steps use [uv](https://docs.astral.sh/uv/); plain `venv` and `pip` work too.

```bash
git clone https://github.com/mattslocum/gartner-conference-mcp.git
cd gartner-conference-mcp
uv venv && uv pip install -r server/requirements.txt
cp .env.example .env    # then set GARTNER_CONF_CODE and GARTNER_COOKIE (see below)
```

### Get your conference code and cookie

1. **Conference code:** the first part of the path on cn.gartner.com. For example,
   `https://cn.gartner.com/IAM21/agenda` has the code `IAM21`.
2. **Cookie:**
   1. Log in to cn.gartner.com and open DevTools (Network tab).
   2. Reload, then click any request to `api.ct.aws.gartner.com`.
   3. Copy the value of its `Cookie` request header into `GARTNER_COOKIE`. Just the
      `WCW_Authentication=...` part is enough.

   The cookie is your gartner.com login, so keep it out of git (`.env` is gitignored), out of
   screenshots and out of shared HAR files.

### Run it

**Option A: stdio (simplest).** The MCP client starts the server itself. For Claude Code:

```bash
claude mcp add gartner -- uv run --env-file "$PWD/.env" --directory "$PWD/server" python app.py --stdio
```

**Option B: local HTTP server.**

```bash
uv run --env-file .env python server/app.py         # serves http://127.0.0.1:8080/mcp
claude mcp add --transport http gartner http://127.0.0.1:8080/mcp
```

The server listens on loopback only. If you expose it beyond your machine (`HOST=0.0.0.0`),
also set `MCP_BEARER_TOKEN`. Clients then send `Authorization: Bearer <token>`, for example
`claude mcp add ... --header "Authorization: Bearer $TOKEN"`. Anyone who can reach the server
can act with your Gartner session.

Then ask your assistant, for example: *"What sessions on Tuesday cover AI agents?"*, *"Add the
opening keynote to my agenda"* or *"Get me the slides for that session."*

## How it works

**Auth.** The API Gateway in front of the Gartner API accepts only `Authorization: Bearer <jwt>`;
cookies alone get a 401. The server does what the web app does:

1. It exchanges your long-lived login cookie (`WCW_Authentication`, plus `WCW_Security` and
   `WCW_Marker` if present) at `authorize/GetAuthToken`. That returns a JWT, a `SessionId` and
   your `userProfileId`.
2. It sends the JWT and the matching `SessionId` cookie on every other call. It re-checks
   `GetAuthToken` every minute so the `SessionId` stays current. `GetAuthToken` returns the same
   session your browser is using, so the server and the browser share it.

Gartner sometimes rejects a valid session token for a few minutes and caches that denial for
about 5 minutes. When that happens the tools say so; retry later. A new cookie is needed only when
`gartner_auth_status` reports `login_cookie_valid: false`.

**Agenda data.** On first use the server fetches the full agenda and caches it in
`server/data/snapshot.json`, which is gitignored. Browsing tools then work from the cache and
refresh it at most every 30 minutes. Agenda changes and slides need a working cookie.

To browse without a cookie, build the cache from a browser HAR capture instead:

1. Save a HAR from DevTools after loading the agenda.
2. Run `python scripts/extract_har.py capture.har server/data/snapshot.json`. The script keeps
   only conference-wide data and drops every cookie and token.
3. Delete the HAR afterwards, since it contains your session.

**Slides.** Session records list their files as `Assets`. `get_session_materials` exchanges each
asset id for a signed CloudFront URL through `agenda/GetAppointmentMedia`. The links expire, so
the tool fetches fresh ones each time it's called. If the cached data shows no files for a
session, the tool first re-checks that day's agenda live, since speakers post slides during the
conference.

## Configuration

All settings are environment variables; see [`.env.example`](.env.example).

| Variable | Default | |
|---|---|---|
| `GARTNER_CONF_CODE` | (required) | Conference code, e.g. `IAM21` |
| `GARTNER_COOKIE` | | gartner.com login cookie (or set it at runtime with `set_gartner_cookie`) |
| `MCP_BEARER_TOKEN` | (none) | Require this bearer token on the HTTP endpoint |
| `HOST` / `PORT` | `127.0.0.1` / `8080` | HTTP listen address |
| `GARTNER_EVENT_ID`, `GARTNER_USER_PROFILE_ID` | discovered | Overrides for the event and profile ids |
| `AGENDA_REFRESH_SECONDS` | `1800` | How often cached agenda data is refreshed |
| `GARTNER_SNAPSHOT` | `server/data/snapshot.json` | Agenda cache location |

## License

[MIT](LICENSE)
