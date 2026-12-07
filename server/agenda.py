"""In-memory index over the conference agenda (sessions, speakers, filters)."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

# Local cache of conference-wide agenda data (gitignored). Written after each live
# refresh so restarts work offline; can also be built from a HAR (scripts/extract_har.py).
SNAPSHOT = Path(os.environ.get("GARTNER_SNAPSHOT") or Path(__file__).parent / "data" / "snapshot.json")

# Dynamic filter groups that map onto sessions (FilterType -> our field name).
FILTER_GROUPS = {
    "Tracks": "tracks",
    "Topic": "topics",
    "SessionType": "session_types",
    "SpeakerType": "speaker_types",
}

_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _strip_html(s: str | None) -> str:
    if not s:
        return ""
    s = re.sub(r"<br\s*/?>|</p>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = s.replace("&nbsp;", " ").replace("&amp;", "&")
    return re.sub(r"[ \t]+", " ", s).strip()


def _parse_local(s: str) -> datetime:
    return datetime.strptime(s, "%m/%d/%Y %H:%M:%S")


@dataclass
class Session:
    id: int
    code: str
    title: str
    start: datetime
    end: datetime
    location: str
    description: str
    speakers: list[dict]
    exhibitors: list[str]
    notes: list[str]
    restricted: bool  # IsSRR: limited seating / registration / invite-only
    display: bool
    # Downloadable session files (slides PDFs). AssetLink in the agenda data is a bare
    # S3 key; get_session_materials exchanges asset_id for a signed URL.
    materials: list[dict] = field(default_factory=list)
    tracks: list[str] = field(default_factory=list)
    topics: list[str] = field(default_factory=list)
    session_types: list[str] = field(default_factory=list)
    speaker_types: list[str] = field(default_factory=list)

    @property
    def day(self) -> date:
        return self.start.date()

    def when(self) -> str:
        return f"{self.start:%a %b %-d} {self.start:%H:%M}-{self.end:%H:%M}"

    def speaker_names(self) -> list[str]:
        return [
            f"{s['name']} ({s['company']})" if s.get("company") else s["name"] for s in self.speakers
        ]

    def summary(self, desc_chars: int = 180) -> dict:
        d = {
            "id": self.id,
            "code": self.code,
            "title": self.title,
            "when": self.when(),
            "location": self.location,
        }
        if self.tracks:
            d["tracks"] = self.tracks
        if self.session_types:
            d["type"] = self.session_types
        if self.speakers:
            d["speakers"] = self.speaker_names()
        if self.exhibitors:
            d["exhibitors"] = self.exhibitors
        if self.restricted:
            d["restricted"] = True
        if self.materials:
            d["has_materials"] = True
        if desc_chars and self.description:
            desc = self.description
            d["description"] = desc if len(desc) <= desc_chars else desc[:desc_chars].rsplit(" ", 1)[0] + "…"
        return d

    def detail(self) -> dict:
        d = self.summary(desc_chars=0)
        d.update(
            {
                "start": self.start.isoformat(),
                "end": self.end.isoformat(),
                "description": self.description,
                "topics": self.topics,
                "speaker_types": self.speaker_types,
                "speakers": self.speakers,
                "notes": self.notes,
                "materials": self.materials,
                "hidden_in_public_agenda": not self.display,
            }
        )
        return {k: v for k, v in d.items() if v not in (None, [], "")}

    def search_blob(self) -> str:
        parts = [self.title, self.code, self.description, self.location, *self.exhibitors]
        parts += [f"{s['name']} {s.get('company', '')} {s.get('title', '')}" for s in self.speakers]
        parts += self.tracks + self.topics + self.session_types
        return " ".join(parts).lower()


class Agenda:
    def __init__(self, data: dict, source: str, loaded_at: float | None = None) -> None:
        self.source = source
        self.loaded_at = time.time() if loaded_at is None else loaded_at
        self.conference = data["conference"]
        self.filters_raw = data["filters"]
        self.sessions: dict[int, Session] = {}
        for day_sessions in data["sessions"].values():
            for raw in day_sessions:
                if raw.get("IsDeleted"):
                    continue
                s = self._build(raw)
                self.sessions[s.id] = s
        self.filter_values: dict[str, dict[str, int]] = {}
        for group in self.filters_raw:
            name = FILTER_GROUPS.get(group["FilterType"])
            if group["FilterType"] == "Location":
                name = "locations"
            if not name:
                continue
            counts: dict[str, int] = {}
            for item in group["Items"]:
                ids = [i for i in item.get("EntityIds") or [] if i in self.sessions]
                counts[item["Title"]] = len(ids)
                if name in FILTER_GROUPS.values():
                    for i in ids:
                        getattr(self.sessions[i], name).append(item["Title"])
            self.filter_values[name] = counts
        self._blobs = {i: s.search_blob() for i, s in self.sessions.items()}

    @staticmethod
    def _build(raw: dict) -> Session:
        locs = raw.get("Locations") or []
        primary = next((l for l in locs if l.get("IsPrimary")), locs[0] if locs else None)
        speakers = [
            {
                "name": f"{sp.get('FirstName', '')} {sp.get('LastName', '')}".strip(),
                "title": sp.get("JobTitle") or "",
                "company": sp.get("Company") or "",
                "bio": _strip_html(sp.get("Biography")),
            }
            for sp in raw.get("Specialists") or []
            if str(sp.get("Display", "true")).lower() != "false"
        ]
        return Session(
            id=raw["AppointmentId"],
            code=raw.get("Code") or "",
            title=(raw.get("Subject") or "").strip(),
            start=_parse_local(raw["StartDateLocal"]),
            end=_parse_local(raw["EndDateLocal"]),
            location=primary["Name"] if primary else "",
            description=_strip_html(raw.get("Description")),
            speakers=speakers,
            exhibitors=[e["Name"] for e in raw.get("Exhibitors") or []],
            notes=[t["Title"] for t in raw.get("Tags") or [] if t.get("Title")],
            restricted=bool(raw.get("IsSRR")),
            display=bool(raw.get("Display", True)),
            materials=[
                {
                    "asset_id": a["AssetId"],
                    "name": a.get("AssetName") or "",
                    "type": a.get("AssetType") or "",
                    "extension": a.get("Extn") or "",
                }
                for a in raw.get("Assets") or []
                if a.get("AssetId") and a.get("Display") is not False
            ],
        )

    def update_materials(self, day_sessions: list[dict]) -> None:
        """Merge fresh Assets from one day's GetFullAgenda into the cached sessions."""
        for raw in day_sessions:
            s = self.sessions.get(raw.get("AppointmentId"))
            if s is not None and not raw.get("IsDeleted"):
                s.materials = self._build(raw).materials

    @classmethod
    def from_snapshot(cls) -> "Agenda":
        """The cached snapshot, or an empty agenda (to be filled from the live API)."""
        if not SNAPSHOT.exists():
            return cls({"conference": {}, "filters": [], "sessions": {}}, source="none", loaded_at=0.0)
        # Age from the file's mtime, so a stale cache is refreshed when a cookie is set.
        return cls(json.loads(SNAPSHOT.read_text()), source="local snapshot", loaded_at=SNAPSHOT.stat().st_mtime)

    @staticmethod
    def save_snapshot(data: dict) -> None:
        SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
        SNAPSHOT.write_text(json.dumps(data, separators=(",", ":")))

    # --- query helpers --------------------------------------------------
    @property
    def days(self) -> list[date]:
        return sorted({s.day for s in self.sessions.values()})

    def parse_day(self, value: str) -> date:
        v = value.strip().lower()
        for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d", "%b %d", "%B %d", "%a %b %d", "%A %B %d"):
            try:
                d = datetime.strptime(v, fmt)
                year = self.days[0].year if "%Y" not in fmt else d.year
                return date(year, d.month, d.day)
            except ValueError:
                pass
        for d in self.days:
            name = _WEEKDAYS[d.weekday()]
            if name.startswith(v[:3]) and name.startswith(v.rstrip(".")):
                return d
        if v.startswith("day"):
            try:
                return self.days[int(v[3:].strip()) - 1]
            except (ValueError, IndexError):
                pass
        valid = ", ".join(f"{d:%a %Y-%m-%d}" for d in self.days)
        raise ValueError(f"Unrecognized day {value!r}. Conference days: {valid}")

    @staticmethod
    def parse_time(value: str) -> tuple[int, int]:
        v = value.strip().lower().replace(".", "")
        for fmt in ("%H:%M", "%I:%M%p", "%I:%M %p", "%I%p", "%I %p", "%H"):
            try:
                t = datetime.strptime(v, fmt)
                return t.hour, t.minute
            except ValueError:
                pass
        raise ValueError(f"Unrecognized time {value!r}; use e.g. '14:30' or '2:30pm'")

    def search(
        self,
        query: str | None = None,
        day: str | None = None,
        track: str | None = None,
        topic: str | None = None,
        session_type: str | None = None,
        speaker: str | None = None,
        location: str | None = None,
        starts_after: str | None = None,
        ends_before: str | None = None,
        include_hidden: bool = False,
        has_materials: bool = False,
    ) -> list[Session]:
        terms = query.lower().split() if query else []
        d = self.parse_day(day) if day else None
        after = self.parse_time(starts_after) if starts_after else None
        before = self.parse_time(ends_before) if ends_before else None

        def has(values: list[str], needle: str | None) -> bool:
            return needle is None or any(needle.lower() in v.lower() for v in values)

        out = []
        for s in self.sessions.values():
            if not include_hidden and not s.display:
                continue
            if has_materials and not s.materials:
                continue
            if d and s.day != d:
                continue
            if after and (s.start.hour, s.start.minute) < after:
                continue
            if before and (s.end.hour, s.end.minute) > before:
                continue
            if not (has(s.tracks, track) and has(s.topics, topic) and has(s.session_types, session_type)):
                continue
            if location and location.lower() not in s.location.lower():
                continue
            if speaker and not any(
                speaker.lower() in f"{sp['name']} {sp['company']}".lower() for sp in s.speakers
            ):
                continue
            blob = self._blobs[s.id]
            if terms and not all(t in blob for t in terms):
                continue
            out.append(s)
        return sorted(out, key=lambda s: (s.start, s.end, s.title))

    def at(self, day: str, at_time: str, window_minutes: int = 30) -> dict:
        d = self.parse_day(day)
        h, m = self.parse_time(at_time)
        t = datetime(d.year, d.month, d.day, h, m)
        running, starting = [], []
        for s in self.sessions.values():
            if not s.display or s.day != d:
                continue
            if s.start <= t < s.end:
                running.append(s)
            elif 0 < (s.start - t).total_seconds() <= window_minutes * 60:
                starting.append(s)
        key = lambda s: (s.start, s.title)  # noqa: E731
        return {"in_progress": sorted(running, key=key), "starting_soon": sorted(starting, key=key)}

    def speakers(self, query: str | None = None) -> list[dict]:
        by_name: dict[str, dict] = {}
        for s in sorted(self.sessions.values(), key=lambda s: s.start):
            if not s.display:
                continue
            for sp in s.speakers:
                hay = f"{sp['name']} {sp['company']} {sp['title']}".lower()
                if query and query.lower() not in hay:
                    continue
                entry = by_name.setdefault(
                    sp["name"], {"name": sp["name"], "title": sp["title"], "company": sp["company"], "sessions": []}
                )
                entry["sessions"].append({"id": s.id, "title": s.title, "when": s.when()})
        return sorted(by_name.values(), key=lambda e: e["name"])
