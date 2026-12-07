#!/usr/bin/env python3
"""Extract a public-data snapshot of the conference agenda from a browser HAR.

Only conference-wide data is kept (conference info, agenda dates, sessions,
filters). Per-user responses (profile, my agenda) and all tokens/cookies are
dropped. The server reads the snapshot from server/data/snapshot.json (gitignored),
so it can browse the agenda without a cookie.

Usage: python scripts/extract_har.py cn.gartner.com.har server/data/snapshot.json
"""

import json
import sys
from urllib.parse import parse_qs, urlparse

API = "/ConfAggService/"


def main(har_path: str, out_path: str) -> None:
    har = json.load(open(har_path))
    snap: dict = {"conference": None, "dates": None, "sessions": {}, "filters": None}
    for e in har["log"]["entries"]:
        req, resp = e["request"], e["response"]
        if req["method"] != "GET" or resp["status"] != 200 or API not in req["url"]:
            continue
        text = resp["content"].get("text")
        if not text:
            continue
        path = urlparse(req["url"]).path.split(API, 1)[1]
        body = json.loads(text)
        if path.startswith("conference/GetConferenceById"):
            snap["conference"] = body
        elif path.startswith("agenda/GetAgendaDates"):
            snap["dates"] = body
        elif path.startswith("agenda/GetFullAgenda"):
            day = parse_qs(urlparse(req["url"]).query)["agendaDate"][0]
            snap["sessions"][day] = body
        elif path.startswith("filters/GetDynamicFilters"):
            snap["filters"] = body
    missing = [k for k, v in snap.items() if not v]
    if missing:
        sys.exit(f"HAR is missing: {missing}")
    json.dump(snap, open(out_path, "w"), separators=(",", ":"))
    n = sum(len(v) for v in snap["sessions"].values())
    print(f"wrote {out_path}: {n} sessions across {len(snap['sessions'])} days")


if __name__ == "__main__":
    main(*sys.argv[1:3])
