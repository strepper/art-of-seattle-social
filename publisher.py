#!/usr/bin/env python3
"""Fail-closed, one-slot Buffer publisher for @artofseattleguide."""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import socket
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

import render_card

ROOT = Path(__file__).resolve().parent
TZ = ZoneInfo("America/Los_Angeles")
ACCOUNT = "artofseattleguide"
FEED_URL = "https://artofseattle.com/instagram-feed.json"
BUFFER_ENDPOINT = "https://api.buffer.com"
MAX_BODY = 512_000
SLOT_HOUR = 11
MAX_DELAY = timedelta(hours=2)
MAX_FEED_AGE = timedelta(hours=48)
RETENTION = timedelta(days=28)
ORG_ID = os.getenv("BUFFER_ORGANIZATION_ID", "").strip()
CHANNEL_ID = os.getenv("BUFFER_CHANNEL_ID", "").strip()


class SafeError(Exception):
    pass


class _SourceHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.visible: list[str] = []
        self.jsonld: list[str] = []
        self.script_kind: str | None = None
        self.current_jsonld: list[str] = []
        self.style_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag == "script":
            values = dict(attrs)
            self.script_kind = "jsonld" if values.get("type", "").casefold() == "application/ld+json" else "skip"
            if self.script_kind == "jsonld":
                self.current_jsonld = []
        elif tag == "style":
            self.style_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            if self.script_kind == "jsonld" and self.current_jsonld:
                self.jsonld.append("".join(self.current_jsonld))
            self.current_jsonld = []
            self.script_kind = None
        elif tag == "style" and self.style_depth:
            self.style_depth -= 1

    def handle_data(self, data: str) -> None:
        if self.script_kind == "jsonld":
            self.current_jsonld.append(data)
        elif self.script_kind is None and self.style_depth == 0:
            self.visible.append(data)

    def searchable_text(self) -> str:
        structured = []
        for block in self.jsonld:
            try:
                structured.append(json.dumps(json.loads(block), ensure_ascii=False))
            except json.JSONDecodeError:
                continue
        return _normalized(" ".join(self.visible + structured))


def _normalized(s: str) -> str:
    return " ".join(re.findall(r"[\w]+", html.unescape(s).casefold()))


def _atomic_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _parse_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise SafeError("source_reviewed_at must include a timezone")
    return dt.astimezone(timezone.utc)


def slot_for(now: datetime) -> tuple[str, date] | None:
    """Return today's slot during its 10:30 preparation window through <13:00."""
    local = now.astimezone(TZ)
    if local.weekday() not in (0, 3):
        return None
    due = datetime.combine(local.date(), dtime(SLOT_HOUR), TZ)
    if local < due - timedelta(minutes=30) or local >= due + MAX_DELAY:
        return None
    label = "monday" if local.weekday() == 0 else "thursday"
    return f"{local.date().isoformat()}-{label}", local.date()


def _event_key(event: dict) -> str:
    return event.get("event_key") or f"{event['event_id']}|{event['event_start_date']}|{event.get('event_end_date', event['event_start_date'])}"


def _safe_id(value: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9_-]+", "-", value).strip("-")
    if not value or len(value) > 80:
        raise SafeError("event_id must be 1–80 safe ASCII characters")
    return value


def validate_feed(feed: dict, now: datetime) -> None:
    if feed.get("schemaVersion") != 1 or feed.get("account") != ACCOUNT or feed.get("sourceRepository") not in (None, "strepper/art-of-seattle-refresh"):
        raise SafeError("public event feed identity/schema is not allowed")
    generated = _parse_dt(feed.get("generatedAt", ""))
    age = now.astimezone(timezone.utc) - generated
    if age < timedelta(0) or age > MAX_FEED_AGE:
        raise SafeError("public event feed is future-dated or older than 48 hours")


def _date_variants(value: str) -> set[str]:
    d = date.fromisoformat(value)
    month_day_year = f"{d.strftime('%B')} {d.day}, {d.year}"
    short_month_day_year = f"{d.strftime('%b')} {d.day}, {d.year}"
    return {_normalized(d.isoformat()), _normalized(month_day_year), _normalized(short_month_day_year)}


def verify_event_source(item: dict) -> None:
    if item.get("kind") not in ("event", "exhibition"):
        raise SafeError("feed item kind is not event or exhibition")
    dates = [item["eventDate"]] if item["kind"] == "event" else [item["startDate"], item["endDate"]]
    text = fetch_source_text(item["sourceUrl"])
    if re.search(r"\b(cancelled|canceled|postponed|eventcancelled|eventpostponed)\b", text):
        raise SafeError("official source indicates cancelled or postponed")
    if _normalized(item["title"]) not in text:
        raise SafeError("official source title does not match the feed exactly")
    if _normalized(item["venue"]) not in text:
        raise SafeError("official source venue does not match the feed")
    for value in dates:
        if not any(variant in text for variant in _date_variants(value)):
            raise SafeError("official source does not confirm the exact year and event date")


def _public_skip_reason(exc: Exception) -> str:
    reason = str(exc).casefold()
    if "cancelled or postponed" in reason:
        return "official source indicates cancelled or postponed"
    if "title" in reason:
        return "official source title mismatch"
    if "venue" in reason:
        return "official source venue mismatch"
    if "date" in reason:
        return "official source date mismatch"
    if "https" in reason or "source" in reason or "http" in reason:
        return "official source unavailable or unsupported"
    return "candidate failed event-card validation"


def _card_event(item: dict, slot_id: str, slot_date: date) -> dict:
    _safe_id(str(item["id"]))
    if item.get("kind") == "event":
        start = end = date.fromisoformat(item["eventDate"])
    else:
        start, end = date.fromisoformat(item["startDate"]), date.fromisoformat(item["endDate"])
        if not start <= slot_date <= end:
            raise SafeError("exhibition is not active on the post date")
    title = item["title"]
    date_label = (start.strftime("%A, %B %-d, %Y") if item["kind"] == "event"
                  else f"On view through {end.strftime('%B %-d, %Y')}")
    kind_label = "UPCOMING ART EVENT" if item["kind"] == "event" else "CURRENT EXHIBITION"
    caption = f"{title}\n{date_label} · {item['venue']}\nDetails from the organizers: {item['sourceUrl']}\nExplore more Seattle art: https://artofseattle.com/this-week\n#SeattleArt #ArtOfSeattle"
    if len(caption) > 2_200:
        raise SafeError("candidate caption exceeds Instagram's text limit")
    return {
        "account": "@" + ACCOUNT, "event_id": item["id"], "post_date": slot_date.isoformat(),
        "event_date": start.isoformat(),
        "event_start_date": start.isoformat(), "event_end_date": end.isoformat(),
        "eyebrow": kind_label, "title": title, "subtitle": date_label,
        "details": [item["venue"], "Official details linked in caption"],
        "footer": "Explore Seattle art", "caption": caption,
        "alt_text": f"Art of Seattle event card: {title}. {date_label}. {item['venue']}.",
        "event_key": f"{item['id']}|{start.isoformat()}|{end.isoformat()}",
        "slot_id": slot_id, "slot_date": slot_date.isoformat(), "source_url": item["sourceUrl"],
    }


def _validate_public_https(url: str) -> urllib.parse.ParseResult:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise SafeError("source and media URLs must be plain HTTPS URLs")
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)}
    except OSError as exc:
        raise SafeError("could not resolve a source host") from exc
    import ipaddress
    if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
        raise SafeError("source host must resolve only to public IP addresses")
    return parsed


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = urllib.parse.urlparse(req.full_url), urllib.parse.urlparse(newurl)
        if new.scheme != "https" or new.hostname != old.hostname:
            raise SafeError("cross-host or non-HTTPS redirect rejected")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_source_text(url: str) -> str:
    _validate_public_https(url)
    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(url, headers={"User-Agent": "ArtOfSeattleEventVerifier/1.0", "Accept": "text/html,application/xhtml+xml"})
    try:
        with opener.open(request, timeout=12) as response:
            if response.status != 200:
                raise SafeError(f"official source returned HTTP {response.status}")
            content_type = response.headers.get_content_type()
            if content_type not in ("text/html", "application/xhtml+xml", "text/plain"):
                raise SafeError("official source did not return readable text")
            raw = response.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                raise SafeError("official source exceeded the 512 KB verification limit")
            charset = response.headers.get_content_charset() or "utf-8"
            decoded = raw.decode(charset, errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SafeError("official source could not be checked safely") from exc
    parser = _SourceHTML()
    parser.feed(decoded)
    return parser.searchable_text()


def fetch_feed() -> dict:
    _validate_public_https(FEED_URL)
    request = urllib.request.Request(FEED_URL, headers={"User-Agent": "ArtOfSeattleEventPublisher/1.0", "Accept": "application/json"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=12) as response:
            if response.status != 200 or response.headers.get_content_type() != "application/json":
                raise SafeError("public event feed response was not a successful JSON response")
            raw = response.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                raise SafeError("public event feed exceeded the 512 KB limit")
            return json.loads(raw)
    except SafeError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise SafeError("public event feed could not be fetched") from exc


def _req(query: str, token: str | None, timeout: int = 20) -> dict:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(BUFFER_ENDPOINT, data=json.dumps({"query": query}).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(MAX_BODY + 1)
            if len(body) > MAX_BODY:
                raise SafeError("Buffer response exceeded the response limit")
            result = json.loads(body)
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            delay = exc.headers.get("Retry-After", "unknown")
            raise SafeError(f"Buffer rate limit reached; Retry-After={delay}; no post retry attempted") from exc
        raise SafeError(f"Buffer returned HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise SafeError("Buffer request failed; mutation outcome may be uncertain") from exc
    if result.get("errors"):
        errors = result["errors"]
        if any(e.get("extensions", {}).get("code") == "RATE_LIMIT_EXCEEDED" for e in errors):
            raise SafeError("Buffer GraphQL rate limit reached; honor Retry-After before reads")
        raise SafeError("Buffer GraphQL request returned an error")
    return result.get("data", {})


def channel_query(org_id: str) -> str:
    return f'''query VerifyChannels {{ channels(input:{{organizationId:{json.dumps(org_id)}}}) {{ id name externalLink service organizationId isDisconnected isLocked isQueuePaused }} }}'''


def verify_channel(token: str, org_id: str, channel_id: str) -> dict:
    if not org_id or not channel_id:
        raise SafeError("BUFFER_ORGANIZATION_ID and BUFFER_CHANNEL_ID are required")
    data = _req(channel_query(org_id), token)
    channels = data.get("channels") or []
    matches = [ch for ch in channels if ch.get("id") == channel_id]
    if len(matches) != 1:
        raise SafeError("configured channel ID is absent or ambiguous in the configured organization")
    channel = matches[0]
    name = _normalized(channel.get("name") or "").lstrip("@")
    link = urllib.parse.urlparse(channel.get("externalLink") or "")
    path_user = link.path.strip("/").split("/")[0].lstrip("@").casefold()
    if channel.get("organizationId") != org_id:
        raise SafeError("Buffer channel belongs to a different organization")
    if str(channel.get("service", "")).casefold() != "instagram":
        raise SafeError("Buffer channel service is not Instagram")
    if name != ACCOUNT or path_user != ACCOUNT or link.scheme != "https" or link.hostname not in ("instagram.com", "www.instagram.com"):
        raise SafeError("Buffer username/profile URL does not match @artofseattleguide")
    if channel.get("isDisconnected") or channel.get("isLocked") or channel.get("isQueuePaused"):
        raise SafeError("Buffer channel is disconnected, locked or queue-paused")
    return channel


def check_access(token: str, org_id: str, channel_id: str) -> dict:
    """Verify configured IDs, or discover the unique brand target when both are blank."""
    if bool(org_id) != bool(channel_id):
        raise SafeError("both BUFFER_ORGANIZATION_ID and BUFFER_CHANNEL_ID must be set, or both must be empty for one-time discovery")
    if org_id and channel_id:
        channel = verify_channel(token, org_id, channel_id)
        return {"organization_id": org_id, "channel_id": channel_id, "name": channel["name"], "service": channel["service"], "externalLink": channel["externalLink"], "connected": True}
    if not token:
        raise SafeError("BUFFER_API_KEY is required for read-only target discovery")
    data = _req("query DiscoverOrganizations { account { organizations { id name } } }", token)
    organizations = (data.get("account") or {}).get("organizations") or []
    if not organizations or len(organizations) > 5:
        raise SafeError("organization discovery requires between one and five organizations")
    matches = []
    for org in organizations:
        if not org.get("id"):
            raise SafeError("Buffer returned an organization without an ID")
        channels = (_req(channel_query(org["id"]), token).get("channels") or [])
        for channel in channels:
            name = _normalized(channel.get("name") or "").lstrip("@")
            link = urllib.parse.urlparse(channel.get("externalLink") or "")
            path_user = link.path.strip("/").split("/")[0].lstrip("@").casefold()
            if (str(channel.get("service", "")).casefold() == "instagram" and name == ACCOUNT and path_user == ACCOUNT
                    and link.scheme == "https" and link.hostname in ("instagram.com", "www.instagram.com")):
                matches.append((org["id"], channel))
    if len(matches) != 1:
        raise SafeError("read-only discovery did not find exactly one @artofseattleguide Instagram channel")
    discovered_org, channel = matches[0]
    if channel.get("organizationId") != discovered_org or channel.get("isDisconnected") or channel.get("isLocked") or channel.get("isQueuePaused"):
        raise SafeError("the unique @artofseattleguide channel is unhealthy or mismatched")
    return {"organization_id": discovered_org, "channel_id": channel["id"], "name": channel["name"], "service": channel["service"], "externalLink": channel["externalLink"], "connected": True}


def recent_posts(token: str, org_id: str, channel_id: str, now: datetime | None = None) -> list[dict]:
    """Read all scheduled rows and the last 28 days, with a 2,000-row safety cap."""
    qstr = json.dumps
    since = ((now or datetime.now(timezone.utc)).astimezone(timezone.utc) - RETENTION).isoformat()
    # Query the future queue separately. Buffer applies creation-date windows
    # differently to scheduled posts and posts already sent.
    rows = {}
    for where, order in (("status:[scheduled]", "dueAt,direction:asc"),
                         (f"status:[sent,sending,error],startDate:{qstr(since)}", "createdAt,direction:desc")):
        for row in _post_pages(token, org_id, channel_id, where, order):
            if row.get("channelId") != channel_id or not row.get("id"):
                raise SafeError("Buffer post returned without matching channel and post ID")
            rows[row["id"]] = row
    return list(rows.values())


def _post_pages(token: str, org_id: str, channel_id: str, where: str, order: str) -> list[dict]:
    qstr = json.dumps
    cursor = None
    seen_cursors = set()
    rows: list[dict] = []
    for _ in range(20):
        after = f",after:{qstr(cursor)}" if cursor else ""
        query = f'''query RecentPosts {{ posts(first:100{after},input:{{organizationId:{qstr(org_id)},filter:{{{where},channelIds:[{qstr(channel_id)}]}},sort:[{{field:{order}}}]}}) {{ edges {{ node {{ id text status dueAt sentAt externalLink channelId createdAt }} }} pageInfo {{hasNextPage endCursor}} }} }}'''
        result = (_req(query, token).get("posts") or {})
        if not isinstance(result.get("edges"), list) or "hasNextPage" not in (result.get("pageInfo") or {}):
            raise SafeError("Buffer did not return a complete posts page")
        rows.extend(edge["node"] for edge in result["edges"])
        page = result.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            return rows
        cursor = page.get("endCursor")
        if not cursor or cursor in seen_cursors:
            raise SafeError("Buffer pagination cursor was missing or repeated")
        seen_cursors.add(cursor)
    raise SafeError("Buffer recent-post pagination exceeded 2,000 rows; stop and reconcile manually")


def _post_time(post: dict) -> datetime | None:
    raw = post.get("sentAt") or post.get("dueAt") or post.get("createdAt")
    return _parse_dt(raw) if raw else None


def _instagram_post_permalink(value: str | None) -> str | None:
    if not value:
        return None
    parsed = urllib.parse.urlparse(value)
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if (parsed.scheme == "https" and parsed.hostname in ("instagram.com", "www.instagram.com")
            and len(parts) >= 2 and parts[0] in ("p", "reel", "tv") and re.fullmatch(r"[A-Za-z0-9_-]+", parts[1])):
        return value
    return None


def _event_recent(state: dict, event: dict, now: datetime) -> bool:
    key = _event_key(event)
    for post in state.get("posts", []):
        posted = _parse_dt(post["observed_at"]) if post.get("observed_at") else None
        if posted and timedelta(0) <= now.astimezone(timezone.utc) - posted <= RETENTION and (post.get("event_key") == key or post.get("event_id") == event["event_id"]):
            return True
    return False


def _weekly_count(state: dict, posts: list[dict], day: date) -> int:
    monday = day - timedelta(days=day.weekday())
    seen = set()
    count = 0
    for post in state.get("posts", []):
        when = _parse_dt(post["observed_at"]).astimezone(TZ).date() if post.get("observed_at") else None
        if when and monday <= when <= monday + timedelta(days=6):
            seen.add(post.get("id") or (post.get("event_key"), post.get("observed_at")))
    for post in posts:
        when_dt = _post_time(post)
        when = when_dt.astimezone(TZ).date() if when_dt else None
        if when and monday <= when <= monday + timedelta(days=6) and post.get("status") in ("scheduled", "sent", "sending"):
            seen.add(post.get("id") or (post.get("text"), post.get("dueAt")))
    return len(seen)


def _matching_posts(posts: list[dict], event: dict, due: datetime) -> list[dict]:
    out = []
    caption = _normalized(event["caption"])
    for post in posts:
        if _normalized(post.get("text", "")) == caption:
            post_due = _post_time(post)
            if post_due and abs(post_due - due.astimezone(timezone.utc)) < timedelta(hours=2):
                out.append(post)
    return out


def prepare(events_path: Path | None, state_path: Path, now: datetime, persist: bool, *, preview_checked_at: datetime | None = None) -> dict:
    if persist and preview_checked_at is not None:
        raise SafeError("preview timestamps cannot be used for publishing")
    state = _read_json(state_path, {"schemaVersion": 1, "account": ACCOUNT, "timezone": "America/Los_Angeles", "posts": [], "slotStates": {}, "attempts": []})
    if state.get("account") != ACCOUNT:
        raise SafeError("posting state account allowlist mismatch")
    slot = slot_for(now)
    if slot is None:
        return {"outcome": "outside_slot", "state": state, "persisted": False}
    slot_id, day = slot
    existing_slot = state.get("slotStates", {}).get(slot_id)
    current_run = f"{os.getenv('GITHUB_RUN_ID', '')}:{os.getenv('GITHUB_RUN_ATTEMPT', '')}"
    if existing_slot and (existing_slot.get("status") == "request_started" or
                          (existing_slot.get("status") == "armed" and existing_slot.get("armed_run") != current_run)):
        existing_slot["status"] = "uncertain"
        existing_slot["reason"] = "previous process ended after the create request checkpoint; read-only reconciliation required"
        if persist:
            _atomic_json(state_path, state)
        return {"outcome": "uncertain", "slot_id": slot_id, "state_status": "uncertain", "state": state, "persisted": persist}
    if existing_slot and existing_slot.get("status") == "prepared":
        return {"outcome": "prepared", "slot_id": slot_id, "intent": existing_slot, "state": state, "persisted": False}
    if existing_slot and existing_slot.get("status") in ("scheduled", "sent", "sent_unverified", "sending", "error", "uncertain", "held", "skipped"):
        return {"outcome": "already_handled", "slot_id": slot_id, "state_status": existing_slot.get("status"), "state": state, "persisted": False}
    if existing_slot:
        # Unknown lifecycle values must never reopen a slot and select a second event.
        existing_slot["status"] = "held"
        existing_slot["reason"] = "unrecognized prior slot state; manual review required"
        if persist:
            _atomic_json(state_path, state)
        return {"outcome": "held", "slot_id": slot_id, "state_status": "held", "state": state, "persisted": persist}
    try:
        feed = json.loads(events_path.read_text(encoding="utf-8")) if events_path else fetch_feed()
        validate_feed(feed, preview_checked_at or now)
    except (OSError, json.JSONDecodeError, KeyError, ValueError) as exc:
        raise SafeError("public event feed is missing or malformed") from exc
    window = 7 if day.weekday() == 0 else 4
    cutoff = day + timedelta(days=window)
    candidates = []
    for raw in feed.get("events", []):
        try:
            if raw.get("kind") == "event":
                start = date.fromisoformat(raw["eventDate"])
                if day <= start <= cutoff:
                    candidates.append(raw)
            elif raw.get("kind") == "exhibition":
                start, end = date.fromisoformat(raw["startDate"]), date.fromisoformat(raw["endDate"])
                if start <= day <= end:
                    candidates.append(raw)
        except (KeyError, ValueError, TypeError):
            continue
    candidates.sort(key=lambda item: (0 if item.get("kind") == "event" else 1,
                                      item.get("eventDate", item.get("endDate", "9999-12-31")),
                                      str(item.get("id", ""))))
    event = None
    skipped_candidates = []
    for candidate in candidates[:6]:
        try:
            card = _card_event(candidate, slot_id, day)
            if _event_recent(state, card, now):
                skipped_candidates.append({"event_id": _safe_id(str(candidate.get("id", "unknown"))), "reason": "same event identity/date posted within 28 days"})
                continue
            verify_event_source(candidate)
            render_card.validate(card)
            event = card
            break
        except (SafeError, KeyError, ValueError, TypeError) as exc:
            try:
                public_id = _safe_id(str(candidate.get("id", "unknown")))
            except SafeError:
                public_id = "invalid-event-id"
            skipped_candidates.append({"event_id": public_id, "reason": _public_skip_reason(exc)})
            continue
    if event is None:
        reason = "no eligible dated event or current exhibition" if not candidates else "no eligible event/exhibition with verified official-source evidence; checked at most six pages"
        state.setdefault("slotStates", {})[slot_id] = {"status": "skipped", "reason": reason, "candidate_checks": skipped_candidates, "updated_at": now.isoformat()}
        if persist:
            _atomic_json(state_path, state)
        return {"outcome": "skipped", "slot_id": slot_id, "state": state, "persisted": persist}
    image = _render_bytes(event)
    digest = hashlib.sha256(image).hexdigest()
    rel = f"cards/{digest}.png"
    asset = ROOT / rel
    event["asset_path"] = rel
    event["asset_sha256"] = digest
    due = datetime.combine(day, dtime(SLOT_HOUR), TZ)
    intent = {"slot_id": slot_id, "event_id": event["event_id"], "event_key": _event_key(event), "caption": event["caption"], "alt_text": event["alt_text"], "source_url": event["source_url"], "due_at": due.astimezone(timezone.utc).isoformat(), "asset_path": rel, "asset_sha256": digest, "asset_url": None, "status": "prepared", "created_at": now.isoformat()}
    intent["candidate_checks"] = skipped_candidates
    state.setdefault("slotStates", {})[slot_id] = intent
    if persist:
        asset.parent.mkdir(parents=True, exist_ok=True)
        if not asset.exists():
            asset.write_bytes(image)
        _atomic_json(state_path, state)
    return {"outcome": "prepared", "slot_id": slot_id, "intent": intent, "state": state, "persisted": persist}


def _render_bytes(event: dict) -> bytes:
    with tempfile.TemporaryDirectory() as td:
        src, dst = Path(td) / "card.json", Path(td) / "card.png"
        src.write_text(json.dumps(event), encoding="utf-8")
        render_card.main(str(src), str(dst))
        return dst.read_bytes()


def pin_asset_url(state_path: Path, slot_id: str, commit_sha: str) -> dict:
    if not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
        raise SafeError("asset checkpoint must be a full 40-character commit SHA")
    state = _read_json(state_path, {})
    intent = state.get("slotStates", {}).get(slot_id)
    if not intent or intent.get("status") != "prepared" or not intent.get("asset_path"):
        raise SafeError("no prepared intent/card exists to pin")
    if not (ROOT / intent["asset_path"]).is_file():
        raise SafeError("prepared image file is missing")
    intent["asset_commit"] = commit_sha
    intent["asset_url"] = f"https://raw.githubusercontent.com/strepper/art-of-seattle-social/{commit_sha}/{intent['asset_path']}"
    _atomic_json(state_path, state)
    return intent


def arm_slot(state_path: Path, slot_id: str, run_id: str, run_attempt: str) -> dict:
    if not run_id.isdigit() or not run_attempt.isdigit():
        raise SafeError("GitHub workflow run ID and attempt are required")
    state = _read_json(state_path, {})
    intent = state.get("slotStates", {}).get(slot_id)
    if not intent or intent.get("status") != "prepared" or not intent.get("asset_commit") or not intent.get("asset_url"):
        raise SafeError("an immutable prepared asset must be committed before arming")
    intent["status"] = "armed"
    intent["armed_run"] = f"{run_id}:{run_attempt}"
    intent["armed_at"] = datetime.now(timezone.utc).isoformat()
    _atomic_json(state_path, state)
    return intent


def verify_public_asset(intent: dict) -> None:
    _validate_public_https(intent.get("asset_url", ""))
    request = urllib.request.Request(intent["asset_url"], headers={"User-Agent": "ArtOfSeattleEventPublisher/1.0"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=15) as response:
            if response.status != 200 or response.headers.get_content_type() != "image/png":
                raise SafeError("pinned public card URL is not a successful PNG response")
            raw = response.read(2_000_001)
            if len(raw) > 2_000_000 or not raw.startswith(b"\x89PNG\r\n\x1a\n"):
                raise SafeError("pinned public card is oversized or not a PNG")
    except SafeError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SafeError("pinned public card URL is not fetchable") from exc
    if hashlib.sha256(raw).hexdigest() != intent.get("asset_sha256"):
        raise SafeError("pinned public card content hash does not match the durable intent")


def _create_query(intent: dict) -> str:
    return """mutation CreateEventPost {
 createPost(input:{text:%s,channelId:%s,schedulingType:automatic,mode:customScheduled,dueAt:%s,assets:[{image:{url:%s,metadata:{altText:%s}}}]}) {
  ... on PostActionSuccess { post { id text status dueAt sentAt externalLink channelId assets {id mimeType} } }
  ... on MutationError { message }
 }
}""" % tuple(json.dumps(intent[k]) for k in ("caption", "channel_id", "due_at", "asset_url", "alt_text"))


def publish(state_path: Path, slot_id: str, token: str, org_id: str, channel_id: str, now: datetime) -> dict:
    state = _read_json(state_path, {})
    intent = state.get("slotStates", {}).get(slot_id)
    current_run = f"{os.getenv('GITHUB_RUN_ID', '')}:{os.getenv('GITHUB_RUN_ATTEMPT', '')}"
    if not intent or intent.get("status") != "armed" or intent.get("armed_run") != current_run:
        raise SafeError("no intent armed for this exact GitHub run; mutation is blocked")
    if not token:
        intent["status"] = "held"
        intent["reason"] = "Buffer API key is unavailable"
        _atomic_json(state_path, state)
        return intent
    local_due = _parse_dt(intent["due_at"]).astimezone(TZ)
    local_now = now.astimezone(TZ)
    if local_now.date() != local_due.date() or local_now < local_due - timedelta(minutes=30) or local_now >= local_due + MAX_DELAY:
        intent["status"] = "held"
        intent["reason"] = "slot expired; no catch-up outside the same-day two-hour window"
        _atomic_json(state_path, state)
        return intent
    if not intent.get("asset_url") or not intent.get("asset_commit"):
        intent["status"] = "held"
        intent["reason"] = "immutable public image URL was not checkpointed"
        _atomic_json(state_path, state)
        return intent
    try:
        verify_public_asset(intent)
    except SafeError as exc:
        intent["status"] = "held"
        intent["reason"] = str(exc)
        _atomic_json(state_path, state)
        return intent
    try:
        channel = verify_channel(token, org_id, channel_id)
    except SafeError as exc:
        intent["status"] = "held"
        intent["reason"] = str(exc)
        _atomic_json(state_path, state)
        return intent
    intent["channel_id"] = channel_id
    # Buffer needs a future custom dueAt even if Actions starts a little late.
    target_due = _parse_dt(intent["due_at"])
    scheduled_due = max(target_due, now.astimezone(timezone.utc) + timedelta(minutes=2))
    if scheduled_due >= target_due + MAX_DELAY:
        intent["status"] = "held"
        intent["reason"] = "delayed run cannot schedule within the two-hour Pacific window"
        _atomic_json(state_path, state)
        return intent
    intent["due_at"] = scheduled_due.isoformat()
    try:
        existing = recent_posts(token, org_id, channel_id, now)
    except SafeError as exc:
        intent["status"] = "held"
        intent["reason"] = str(exc)
        _atomic_json(state_path, state)
        return intent
    matching = _matching_posts(existing, {"caption": intent["caption"]}, _parse_dt(intent["due_at"]))
    if matching:
        if len(matching) > 1:
            intent["status"] = "uncertain"
            intent["reason"] = "multiple exact queue matches; no create attempted"
            _atomic_json(state_path, state)
            return intent
        _record_post(state, intent, matching[0], now, "reconciled")
        _atomic_json(state_path, state)
        return intent
    if any(row.get("status") in ("scheduled", "sending", "sent") and _post_time(row)
           and _post_time(row).astimezone(TZ).date() == local_due.date() for row in existing):
        intent["status"] = "held"
        intent["reason"] = "a post already occupies this Pacific date"
        _atomic_json(state_path, state)
        return intent
    if _weekly_count(state, existing, local_due.date()) >= 2:
        intent["status"] = "held"
        intent["reason"] = "two posts already exist in this Pacific week"
        _atomic_json(state_path, state)
        return intent
    recent_same_caption = [p for p in existing if _normalized(p.get("text", "")) == _normalized(intent["caption"])
                           and _post_time(p) and now.astimezone(timezone.utc) - _post_time(p) <= RETENTION]
    if recent_same_caption:
        intent["status"] = "held"
        intent["reason"] = "same event caption already exists within 28 days"
        _atomic_json(state_path, state)
        return intent
    intent["status"] = "request_started"
    intent["request_started_at"] = now.isoformat()
    _atomic_json(state_path, state)
    try:
        result = _req(_create_query(intent), token)
    except SafeError as exc:
        # After request start, a timeout can mean Buffer accepted the post. Reads only for reconciliation.
        intent["status"] = "uncertain"
        intent["reason"] = str(exc)
        try:
            candidates = recent_posts(token, org_id, channel_id, now)
            matches = _matching_posts(candidates, {"caption": intent["caption"]}, _parse_dt(intent["due_at"]))
            if len(matches) == 1:
                _record_post(state, intent, matches[0], now, "reconciled_after_ambiguous_response")
            elif len(matches) > 1:
                intent["reason"] = "multiple exact matches after ambiguous response"
        except SafeError as read_exc:
            intent["reason"] += "; reconciliation read failed: " + str(read_exc)
        _atomic_json(state_path, state)
        return intent
    action = result.get("createPost") or {}
    post = action.get("post")
    if not post:
        intent["status"] = "held"
        # Error text is retained only from Buffer's typed mutation result.
        intent["reason"] = action.get("message", "Buffer returned no PostActionSuccess")
        intent["updated_at"] = now.isoformat()
        _atomic_json(state_path, state)
        return intent
    _record_post(state, intent, post, now, "scheduled")
    intent["channel_checked_name"] = channel.get("name")
    intent["channel_checked_url"] = channel.get("externalLink")
    intent["updated_at"] = now.isoformat()
    _atomic_json(state_path, state)
    return intent


def reconcile(state_path: Path, slot_id: str, token: str, org_id: str, channel_id: str, now: datetime) -> dict:
    state = _read_json(state_path, {})
    intent = state.get("slotStates", {}).get(slot_id)
    if not intent or intent.get("status") != "uncertain":
        raise SafeError("no uncertain slot is awaiting reconciliation")
    if not token:
        raise SafeError("Buffer API key is required for read-only reconciliation")
    try:
        verify_channel(token, org_id, channel_id)
        rows = recent_posts(token, org_id, channel_id, now)
    except SafeError as exc:
        intent["reconciliation_error"] = str(exc)
        intent["updated_at"] = now.isoformat()
        _atomic_json(state_path, state)
        return intent
    matches = _matching_posts(rows, {"caption": intent["caption"]}, _parse_dt(intent["due_at"]))
    if len(matches) == 1:
        _record_post(state, intent, matches[0], now, "reconciled_after_ambiguous_response")
    elif len(matches) > 1:
        intent["reason"] = "multiple exact Buffer posts remain; manual review required"
        intent["updated_at"] = now.isoformat()
    else:
        intent["reason"] = "no exact Buffer match found; mutation remains uncertain and will not be retried"
        intent["updated_at"] = now.isoformat()
    _atomic_json(state_path, state)
    return intent


def _queued_matches(state: dict, rows: list[dict], channel_id: str) -> list[tuple[dict, dict]]:
    """Identify only posts explicitly reserved in Buffer before automation started."""
    found = []
    for item in state.get("slotStates", {}).values():
        if item.get("origin") != "buffer_queue" or item.get("status") != "scheduled" or item.get("buffer_post_id"):
            continue
        due = _parse_dt(item["due_at"])
        matches = [r for r in rows if r.get("channelId") == channel_id and r.get("id")
                   and r.get("dueAt") and _parse_dt(r["dueAt"]).replace(second=0, microsecond=0) == due]
        if len(matches) != 1:
            active = [r for r in rows if r.get("status") == "scheduled"]
            same = [r for r in active if _normalized(r.get("text") or "") == _normalized(item["caption"])]
            shift = round((_parse_dt(same[0]["dueAt"]) - due).total_seconds()/60) if len(same) == 1 and same[0].get("dueAt") else None
            raise SafeError(f"reserved time matches={len(matches)}, scheduled={len(active)}, same caption={len(same)}, minute offset={shift}")
        row = matches[0]
        # The web editor can append an invisible marker after links.
        if ((row.get("text") or "").replace("\ufeff", "").strip() != item["caption"].strip()
                or row.get("status") not in ("scheduled", "sending", "sent")):
            similar = _normalized(row.get("text") or "") == _normalized(item["caption"])
            raise SafeError(f"reserved caption or status differs; normalized caption match={similar}")
        found.append((item, row))
    return found


def sync_status(state_path: Path, token: str, org_id: str, channel_id: str, now: datetime) -> dict:
    """Read Buffer post status for known IDs; this function never creates or edits posts."""
    state = _read_json(state_path, {})
    known = [(slot, item) for slot, item in state.get("slotStates", {}).items()
             if item.get("buffer_post_id") and item.get("status") in ("scheduled", "sent", "sent_unverified", "sending", "error")]
    reserved = any(i.get("origin") == "buffer_queue" and i.get("status") == "scheduled"
                   and not i.get("buffer_post_id") for i in state.get("slotStates", {}).values())
    if not known and not reserved:
        return {"updated": [], "state": state}
    try:
        verify_channel(token, org_id, channel_id)
        rows = recent_posts(token, org_id, channel_id, now)
        imported = _queued_matches(state, rows, channel_id)
    except SafeError as exc:
        # Read-only failure leaves publication state intact.
        for _, intent in known:
            intent["status_sync_error"] = str(exc)
        _atomic_json(state_path, state)
        return {"updated": [], "error": str(exc), "state": state}
    by_id = {str(row.get("id")): row for row in rows if row.get("id")}
    updated = []
    for intent, row in imported:
        intent["caption"] = row["text"]
        _record_post(state, intent, row, now, "preexisting_queue")
        updated.append({"slot_id": intent["slot_id"], "event_id": intent["event_id"], "status": intent["status"]})
    for slot, intent in known:
        cleared_error = intent.pop("status_sync_error", None) is not None
        row = by_id.get(str(intent["buffer_post_id"]))
        if not row:
            if cleared_error:
                updated.append({"slot_id": slot, "event_id": intent.get("event_id"), "status": intent.get("status")})
            continue
        if row.get("channelId") != channel_id or row.get("text") != intent.get("caption"):
            intent["status"] = "uncertain"
            intent["reason"] = "Buffer readback did not match the stored channel and exact caption"
            updated.append({"slot_id": slot, "event_id": intent.get("event_id"), "status": "uncertain"})
            continue
        buffer_status = row.get("status")
        permalink = _instagram_post_permalink(row.get("externalLink"))
        if buffer_status == "sent":
            new_status = "sent" if permalink else "sent_unverified"
        elif buffer_status in ("scheduled", "sending", "error"):
            new_status = buffer_status
        else:
            new_status = "uncertain"
        changed = (cleared_error or intent.get("status") != new_status or intent.get("buffer_status") != buffer_status
                   or intent.get("live_permalink") != permalink)
        if not changed:
            continue
        intent["status"] = new_status
        intent["buffer_status"] = buffer_status
        intent["buffer_due_at"] = row.get("dueAt")
        if permalink:
            intent["live_permalink"] = permalink
            intent["live_verified"] = True
        else:
            intent.pop("live_permalink", None)
            intent["live_verified"] = False
        intent["updated_at"] = now.isoformat()
        for record in state.get("posts", []):
            if str(record.get("id")) == str(intent["buffer_post_id"]):
                record["status"] = new_status
                record["external_link"] = permalink
                record["live_verified"] = bool(permalink and buffer_status == "sent")
        updated.append({"slot_id": slot, "event_id": intent.get("event_id"), "status": new_status, "live_permalink": permalink})
    if updated:
        _atomic_json(state_path, state)
    attention = [{"slot_id": slot, "event_id": item.get("event_id"), "status": item.get("status")}
                 for slot, item in known if item.get("status") in ("uncertain", "error", "sent_unverified")]
    return {"updated": updated, "attention": attention, "state": state}


def _record_post(state: dict, intent: dict, post: dict, now: datetime, status: str) -> None:
    buffer_status = post.get("status")
    if buffer_status not in ("scheduled", "sent", "sending", "error"):
        intent["status"] = "uncertain"
        intent["reason"] = "Buffer post was returned without a recognized lifecycle status"
        return
    permalink = _instagram_post_permalink(post.get("externalLink"))
    intent["status"] = ("sent" if permalink else "sent_unverified") if buffer_status == "sent" else ("scheduled" if buffer_status == "scheduled" else buffer_status)
    intent["reconciliation"] = status if status != intent["status"] else None
    intent["buffer_post_id"] = post.get("id")
    intent["buffer_status"] = post.get("status")
    intent["buffer_due_at"] = post.get("dueAt")
    intent["buffer_external_link"] = permalink
    intent["live_verified"] = bool(buffer_status == "sent" and permalink)
    if permalink and buffer_status == "sent":
        intent["live_permalink"] = permalink
    intent["updated_at"] = now.isoformat()
    record = {"id": post.get("id"), "event_id": intent["event_id"], "event_key": intent["event_key"], "status": intent["status"], "due_at": post.get("dueAt"), "external_link": permalink, "live_verified": bool(buffer_status == "sent" and permalink), "observed_at": now.astimezone(timezone.utc).isoformat()}
    prior = next((item for item in state.setdefault("posts", []) if str(item.get("id")) == str(post.get("id"))), None)
    if prior:
        prior.update(record)
        prior["observed_at"] = prior.get("observed_at") or record["observed_at"]
    else:
        state["posts"].append(record)


def next_preview_slot(now: datetime) -> datetime:
    """Choose the next Pacific publication without pretending today's feed is fresh then."""
    local = now.astimezone(TZ)
    for delta in range(8):
        day = local.date() + timedelta(days=delta)
        due = datetime.combine(day, dtime(SLOT_HOUR), TZ)
        if day.weekday() in (0, 3) and due > local:
            return due - timedelta(minutes=30)
    raise SafeError("cannot select preview slot")


def dry_run(events_path: Path | None, state_path: Path, now: datetime, github_summary: Path | None = None, *, upcoming: bool = False) -> dict:
    # Read-only: validate and render to memory, never touch state or cards and never load credentials.
    if upcoming:
        result = prepare(events_path, state_path, next_preview_slot(now), persist=False, preview_checked_at=now)
    else:
        result = prepare(events_path, state_path, now, persist=False)
    if result["outcome"] == "prepared":
        intent = result["intent"]
        report = {"outcome": "dry_run_ready", "slot_id": intent["slot_id"], "event_id": intent["event_id"], "caption": intent["caption"], "alt_text": intent["alt_text"], "asset_sha256": intent["asset_sha256"], "rendered_dimensions": "1080x1350 PNG (renderer validation passed)", "due_at": intent["due_at"], "send_performed": False}
    else:
        report = {"outcome": result["outcome"], "slot_id": result.get("slot_id"), "send_performed": False}
    report["candidate_checks"] = (result.get("intent") or {}).get("candidate_checks", [])
    if not report["candidate_checks"] and result.get("slot_id"):
        report["candidate_checks"] = (result.get("state", {}).get("slotStates", {}).get(result["slot_id"]) or {}).get("candidate_checks", [])
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if github_summary:
        github_summary.parent.mkdir(parents=True, exist_ok=True)
        with github_summary.open("a", encoding="utf-8") as summary:
            summary.write("## Art of Seattle Instagram dry run\n\n")
            summary.write(f"Result: **{report['outcome']}**. Send performed: **No**.\n\n")
            if result.get("outcome") == "prepared":
                summary.write(f"Candidate: `{result['intent']['event_id']}` · Slot: `{result['intent']['slot_id']}` · Buffer due: `{result['intent']['due_at']}`\n\n")
                summary.write("Rendered card passed 1080×1350 layout validation.\n\nCaption preview:\n\n")
                summary.write("```text\n" + result["intent"]["caption"] + "\n```\n\n")
                summary.write("Alt text: " + result["intent"]["alt_text"] + "\n")
            elif result.get("slot_id"):
                summary.write(f"Slot: `{result['slot_id']}`.\n")
            for check in report["candidate_checks"]:
                summary.write(f"- `{check['event_id']}`: {check['reason']}\n")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("preview-next", "dry-run", "prepare", "pin-asset-url", "arm", "check-access", "publish", "reconcile", "sync-status"))
    parser.add_argument("--now", help="UTC or timezone-aware ISO timestamp (dry-run only)")
    parser.add_argument("--events", type=Path, help="local feed fixture; default fetches the fixed public feed")
    parser.add_argument("--state", type=Path, default=ROOT / "posting-state.json")
    parser.add_argument("--slot-id")
    parser.add_argument("--commit-sha")
    parser.add_argument("--run-id")
    parser.add_argument("--run-attempt")
    parser.add_argument("--github-output", type=Path)
    parser.add_argument("--github-summary", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.now and args.mode != "dry-run":
            raise SafeError("--now can only be used in dry-run mode")
        now = _parse_dt(args.now) if args.now else datetime.now(timezone.utc)
        if args.mode == "preview-next":
            dry_run(args.events, args.state, now, args.github_summary, upcoming=True)
        elif args.mode == "dry-run":
            dry_run(args.events, args.state, now, args.github_summary)
        elif args.mode == "prepare":
            result = prepare(args.events, args.state, now, persist=True)
            checks = (result.get("intent") or {}).get("candidate_checks", [])
            if not checks and result.get("slot_id"):
                checks = (result.get("state", {}).get("slotStates", {}).get(result["slot_id"]) or {}).get("candidate_checks", [])
            print(json.dumps({"outcome": result["outcome"], "slot_id": result.get("slot_id"), "candidate_checks": checks}, indent=2))
            if args.github_output:
                with args.github_output.open("a", encoding="utf-8") as out:
                    out.write(f"outcome={result['outcome']}\n")
                    if result.get("slot_id"):
                        out.write(f"slot_id={result['slot_id']}\n")
                    if result.get("state_status"):
                        out.write(f"state_status={result['state_status']}\n")
        elif args.mode == "pin-asset-url":
            if not args.slot_id or not args.commit_sha:
                raise SafeError("pin-asset-url requires --slot-id and --commit-sha")
            result = pin_asset_url(args.state, args.slot_id, args.commit_sha)
            print(json.dumps({"slot_id": args.slot_id, "asset_commit": result["asset_commit"], "asset_url": result["asset_url"]}, indent=2))
        elif args.mode == "arm":
            if not args.slot_id or not args.run_id or not args.run_attempt:
                raise SafeError("arm requires --slot-id, --run-id and --run-attempt")
            arm_slot(args.state, args.slot_id, args.run_id, args.run_attempt)
            print(json.dumps({"slot_id": args.slot_id, "status": "armed"}, indent=2))
        else:
            token = os.getenv("BUFFER_API_KEY", "")
            if args.mode == "check-access":
                if not token:
                    raise SafeError("BUFFER_API_KEY is required for read-only channel verification")
                channel = check_access(token, ORG_ID, CHANNEL_ID)
                if ORG_ID and CHANNEL_ID:
                    rows = recent_posts(token, ORG_ID, CHANNEL_ID, now)
                    matches = _queued_matches(_read_json(args.state, {}), rows, CHANNEL_ID)
                    channel.update(queue_verified=True, matching_posts=len(matches), send_performed=False)
                print(json.dumps(channel, indent=2))
            elif args.mode == "sync-status":
                if not token:
                    raise SafeError("BUFFER_API_KEY is required for read-only status sync")
                result = sync_status(args.state, token, ORG_ID, CHANNEL_ID, now)
                print(json.dumps({"updated": result["updated"], "attention": result.get("attention", []), "error": result.get("error"), "send_performed": False}, indent=2))
                if result.get("error") or result.get("attention"):
                    return 3
            else:
                if not args.slot_id:
                    raise SafeError(f"{args.mode} requires --slot-id")
                if args.mode == "reconcile":
                    result = reconcile(args.state, args.slot_id, token, ORG_ID, CHANNEL_ID, now)
                    print(json.dumps({"slot_id": args.slot_id, "status": result.get("status"), "buffer_post_id": result.get("buffer_post_id"), "reason": result.get("reason")}, indent=2))
                    if result.get("status") in ("uncertain", "held", "error"):
                        return 3
                    return 0
                variable = os.getenv("PUBLISHING_ENABLED", "false").casefold()
                if variable != "true":
                    raise SafeError("PUBLISHING_ENABLED is not true")
                result = publish(args.state, args.slot_id, token, ORG_ID, CHANNEL_ID, now)
                print(json.dumps({"slot_id": args.slot_id, "status": result.get("status"), "buffer_post_id": result.get("buffer_post_id"), "reason": result.get("reason")}, indent=2))
                if result.get("status") in ("held", "uncertain", "error", "request_started", "sent_unverified"):
                    return 3
        return 0
    except SafeError as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
