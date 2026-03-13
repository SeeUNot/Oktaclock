"""
OcktaClock v2.1 — Combat Sports Tracker & Notification Engine for MMO Maid
============================================================================

CRITICAL FIX:  v2.0 returned HTTP 0 / null because:
  1. ufc.com is a JS SPA — simple GET returns an empty shell, not data.
  2. ufc.com has Cloudflare/bot protection that blocks naive User-Agents.
  3. The proxy.request response was not inspected — errors were invisible.

This rewrite uses a MULTI-SOURCE FALLBACK strategy:
  Source 1:  ufc-data-api.ufc.com  (official JSON API, no JS required)
  Source 2:  TheSportsDB.com       (free JSON API, no key required for v1)
  Source 3:  www.ufc.com           (HTML scraping, last resort)

Each source has:
  - Full response diagnostics logged to the audit log
  - Retry with exponential backoff
  - Graceful null/empty/timeout handling
  - Automatic fallback to the next source on failure

Architecture:
  ┌───────────────────────────────────────────────────────────────┐
  │  LAYER 0 — HTTP Engine (retry, diagnostics, fallback)        │
  │  LAYER 1 — Data Sources (UFC API → TheSportsDB → HTML)       │
  │  LAYER 2 — Subscription Store (ctx.kv persistence)           │
  │  LAYER 3 — Scheduler (daemon thread, 60s tick)               │
  │  LAYER 4 — Formatters (dynamic Markdown tables)              │
  │  LAYER 5 — Command Router (!ufc … dispatch)                  │
  └───────────────────────────────────────────────────────────────┘
"""

from __future__ import annotations

import json
import re
import threading
import time
import traceback
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

from mmo_maid_sdk import Plugin, Context

plugin = Plugin()

# ═══════════════════════════════════════════════════════════════════════════
#  CONSTANTS
# ═══════════════════════════════════════════════════════════════════════════

# ── Data source URLs ───────────────────────────────────────────────────────
# Source 1: UFC's own undocumented JSON API (used by their mobile app)
UFC_API_BASE      = "http://ufc-data-api.ufc.com/api/v3/us"
UFC_API_EVENTS    = f"{UFC_API_BASE}/events"
UFC_API_FIGHTERS  = f"{UFC_API_BASE}/fighters"
UFC_API_TITLES    = f"{UFC_API_BASE}/titleHolders"

# Source 1b: UFC CloudFront CDN (per-event JSON)
UFC_CDN_EVENT     = "https://d29dxerjsp82wz.cloudfront.net/api/v3/event/live/{event_id}.json"

# Source 2: TheSportsDB free API (no key required for v1)
TSDB_BASE         = "https://www.thesportsdb.com/api/v1/json/3"
TSDB_NEXT_EVENTS  = f"{TSDB_BASE}/eventsnextleague.php?id=4443"
TSDB_PAST_EVENTS  = f"{TSDB_BASE}/eventspastleague.php?id=4443"
TSDB_SEASON       = f"{TSDB_BASE}/eventsseason.php?id=4443&s=2026"
TSDB_LOOKUP_EVENT = f"{TSDB_BASE}/lookupevent.php?id="

# Source 3: UFC website HTML (last resort — JS SPA, may return shell)
UFC_WEB_BASE      = "https://www.ufc.com"
UFC_WEB_EVENTS    = f"{UFC_WEB_BASE}/events"
UFC_WEB_RANKINGS  = f"{UFC_WEB_BASE}/rankings"

# ── Scheduler / Cache ──────────────────────────────────────────────────────
SCHEDULER_TICK_SECONDS  = 60
EVENT_CACHE_TTL_SECONDS = 900     # 15 min

# ── KV keys ────────────────────────────────────────────────────────────────
KV_SUBS        = "octaclock:subs"
KV_EVENT_CACHE = "octaclock:event_cache"
KV_NOTIFIED    = "octaclock:notified"
KV_TZ          = "octaclock:tz"

NOTIFY_TIERS = {"24h": 24, "1h": 1, "live": 0}

# ── Emoji ──────────────────────────────────────────────────────────────────
E = {
    "trophy": "🏆", "fire": "🔥", "clock": "⏰", "octagon": "🛑",
    "fist": "👊", "star": "⭐", "vs": "⚔️", "calendar": "📅",
    "pin": "📍", "tv": "📺", "chart": "📊", "info": "ℹ️",
    "belt": "🥋", "skull": "💀", "flag": "🏁", "bell": "🔔",
    "mute": "🔕", "globe": "🌐", "check": "✅", "x": "❌",
    "warn": "⚠️", "live": "🔴", "ring": "💍", "gloves": "🥊",
    "wrench": "🔧", "mag": "🔍",
}


# ═══════════════════════════════════════════════════════════════════════════
#  LAYER 0 — HTTP ENGINE (retry, diagnostics, fallback)
# ═══════════════════════════════════════════════════════════════════════════

# Rotate User-Agents to reduce bot-detection blocks
_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_4_1) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1",
]
_ua_index = 0


def _next_ua() -> str:
    global _ua_index
    ua = _USER_AGENTS[_ua_index % len(_USER_AGENTS)]
    _ua_index += 1
    return ua


def _http_get(
    ctx: Context,
    url: str,
    *,
    retries: int = 2,
    accept: str = "text/html,application/xhtml+xml,application/json,*/*",
    label: str = "",
) -> Optional[str]:
    """
    Robust HTTP GET with:
      - Full response diagnostics logged on failure
      - Retry with rotating User-Agents
      - Graceful handling of null/empty/timeout responses
    """
    tag = label or url.split("//")[-1][:60]

    for attempt in range(1, retries + 1):
        try:
            headers = {
                "User-Agent": _next_ua(),
                "Accept": accept,
                "Accept-Language": "en-US,en;q=0.9",
                "Accept-Encoding": "identity",
                "Cache-Control": "no-cache",
            }
            resp = ctx.http.get(url, headers=headers)

            # ── DIAGNOSTIC: inspect what the proxy actually returned ───
            if resp is None:
                ctx.log(
                    f"[HTTP] {tag} attempt {attempt}/{retries}: "
                    f"proxy returned None (timeout or connection refused)",
                    level="warn",
                )
                continue

            if not isinstance(resp, dict):
                ctx.log(
                    f"[HTTP] {tag} attempt {attempt}/{retries}: "
                    f"proxy returned non-dict type={type(resp).__name__} val={str(resp)[:200]}",
                    level="warn",
                )
                continue

            status = resp.get("status") or resp.get("statusCode") or 0
            body   = resp.get("body") or resp.get("data") or ""
            trunc  = resp.get("truncated", False)
            resp_headers = resp.get("headers") or {}

            # Log response shape on first attempt or on failure
            if status == 0 or not body:
                resp_keys = list(resp.keys()) if isinstance(resp, dict) else "N/A"
                body_len  = len(body) if body else 0
                ctx.log(
                    f"[HTTP] {tag} attempt {attempt}/{retries}: "
                    f"status={status} body_len={body_len} truncated={trunc} "
                    f"resp_keys={resp_keys} "
                    f"content-type={resp_headers.get('content-type', 'unknown')}",
                    level="warn",
                )
                if status == 0:
                    # Wait before retry
                    time.sleep(min(attempt * 2, 5))
                    continue

            # Accept any 2xx or 3xx
            if 200 <= status < 400 and body:
                if attempt > 1:
                    ctx.log(f"[HTTP] {tag} succeeded on attempt {attempt}")
                return body

            # 403/429 — try again with different UA
            if status in (403, 429, 503):
                ctx.log(
                    f"[HTTP] {tag} attempt {attempt}/{retries}: "
                    f"status={status} (blocked/rate-limited), rotating UA",
                    level="warn",
                )
                time.sleep(min(attempt * 2, 6))
                continue

            # Other error codes
            ctx.log(
                f"[HTTP] {tag} attempt {attempt}/{retries}: "
                f"status={status} body_preview={str(body)[:150]}",
                level="warn",
            )

        except Exception as exc:
            ctx.log(
                f"[HTTP] {tag} attempt {attempt}/{retries}: "
                f"exception={type(exc).__name__}: {exc}",
                level="error",
            )
            time.sleep(min(attempt * 2, 5))

    ctx.log(f"[HTTP] {tag}: ALL {retries} attempts failed", level="error")
    return None


def _try_json(body: str) -> Optional[Any]:
    """Safely parse JSON, return None on failure."""
    if not body:
        return None
    try:
        return json.loads(body)
    except (json.JSONDecodeError, ValueError):
        return None


# ═══════════════════════════════════════════════════════════════════════════
#  LAYER 1 — DATA SOURCES (multi-source with fallback)
# ═══════════════════════════════════════════════════════════════════════════

def _strip(html: str) -> str:
    t = re.sub(r"<[^>]+>", " ", html)
    t = re.sub(r"&(?:amp|nbsp|#\d+|\w+);", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _find(html: str, pat: str) -> Optional[str]:
    m = re.search(pat, html, re.DOTALL | re.IGNORECASE)
    return m.group(1).strip() if m else None


def _find_all(html: str, pat: str) -> List[str]:
    return re.findall(pat, html, re.DOTALL | re.IGNORECASE)


# ── Standardised Event Dict ───────────────────────────────────────────────
# Every source normalises into this shape:
# {
#     "name": str,
#     "slug": str,           # for !ufc card <slug>
#     "url": str,            # link to event page
#     "date_str": str|None,  # raw date string
#     "date_utc": datetime|None,
#     "venue": str|None,
#     "location": str|None,
#     "source": str,         # which source produced this
#     "event_id": int|None,  # UFC API event ID if known
#     "fights": [...],       # list of bout dicts (may be empty)
# }


# ── Source 1: UFC Official JSON API ────────────────────────────────────────

def _fetch_events_ufc_api(ctx: Context) -> Optional[List[Dict]]:
    """Try the UFC official JSON API."""
    body = _http_get(ctx, UFC_API_EVENTS, label="UFC-API/events",
                     accept="application/json", retries=2)
    data = _try_json(body)
    if not data or not isinstance(data, list):
        return None

    ctx.log(f"[Source:UFC-API] Got {len(data)} raw events")
    events = []
    now = datetime.now(timezone.utc)

    for item in data:
        if not isinstance(item, dict):
            continue
        try:
            # Parse date
            date_utc = None
            date_str = item.get("event_date") or item.get("date") or item.get("start_time")
            if date_str:
                try:
                    date_utc = datetime.fromisoformat(
                        str(date_str).replace("Z", "+00:00")
                    ).astimezone(timezone.utc)
                except Exception:
                    pass

            # Build slug from URL or name
            ufc_url = item.get("url_name") or item.get("event_url") or ""
            if ufc_url and "/" in ufc_url:
                slug = ufc_url.rstrip("/").split("/")[-1]
            else:
                slug = (item.get("title_tag_line") or item.get("base_title") or "unknown")
                slug = re.sub(r"[^a-zA-Z0-9\s-]", "", slug).strip().lower().replace(" ", "-")

            name = item.get("title_tag_line") or item.get("base_title") or slug.replace("-", " ").title()

            events.append({
                "name": name,
                "slug": slug,
                "url": f"{UFC_WEB_BASE}/event/{slug}" if slug else "",
                "date_str": date_str,
                "date_utc": date_utc,
                "venue": item.get("venue") or item.get("arena"),
                "location": item.get("location"),
                "source": "ufc-api",
                "event_id": item.get("id") or item.get("event_id"),
                "fights": [],
            })
        except Exception as exc:
            ctx.log(f"[Source:UFC-API] Parse error: {exc}", level="warn")

    # Sort by date, filter to future only
    upcoming = [e for e in events if e.get("date_utc") and e["date_utc"] > now]
    upcoming.sort(key=lambda e: e["date_utc"])

    # If no dated future events, return all with dates
    if not upcoming:
        upcoming = [e for e in events if e.get("date_utc")]
        upcoming.sort(key=lambda e: e["date_utc"])

    return upcoming[:15] if upcoming else None


# ── Source 2: TheSportsDB (free, reliable, no key needed) ──────────────────

def _fetch_events_thesportsdb(ctx: Context) -> Optional[List[Dict]]:
    """TheSportsDB free API — most reliable fallback."""
    body = _http_get(ctx, TSDB_NEXT_EVENTS, label="TheSportsDB/next",
                     accept="application/json", retries=2)
    data = _try_json(body)

    # The API returns {"events": [...]} or {"events": null}
    raw_events = []
    if data and isinstance(data, dict):
        raw_events = data.get("events") or []

    # If no upcoming, try the season endpoint
    if not raw_events:
        ctx.log("[Source:TheSportsDB] No upcoming events, trying season endpoint")
        body2 = _http_get(ctx, TSDB_SEASON, label="TheSportsDB/season",
                          accept="application/json", retries=2)
        data2 = _try_json(body2)
        if data2 and isinstance(data2, dict):
            raw_events = data2.get("events") or []

    if not raw_events:
        return None

    ctx.log(f"[Source:TheSportsDB] Got {len(raw_events)} raw events")
    events = []
    now = datetime.now(timezone.utc)

    for item in raw_events:
        if not isinstance(item, dict):
            continue
        try:
            date_utc = None
            date_str = item.get("strTimestamp") or item.get("dateEvent")
            if date_str:
                try:
                    date_utc = datetime.fromisoformat(
                        str(date_str).replace("Z", "+00:00")
                    ).astimezone(timezone.utc)
                except Exception:
                    # Try date-only
                    try:
                        date_utc = datetime.strptime(
                            str(date_str)[:10], "%Y-%m-%d"
                        ).replace(tzinfo=timezone.utc)
                    except Exception:
                        pass

            name = item.get("strEvent") or item.get("strEventAlternate") or "UFC Event"

            # Build a slug from the event name
            slug = re.sub(r"[^a-zA-Z0-9\s-]", "", name).strip().lower().replace(" ", "-")
            slug = re.sub(r"-+", "-", slug)

            # Parse fighters from "Fighter A vs. Fighter B" or "Fighter A vs Fighter B"
            fights = []
            vs_match = re.match(r"^(.+?)\s+vs\.?\s+(.+?)$", name, re.IGNORECASE)
            if vs_match:
                fights.append({
                    "red": vs_match.group(1).strip(),
                    "blue": vs_match.group(2).strip(),
                    "weight_class": item.get("strSport") or None,
                })

            venue = item.get("strVenue")
            location_parts = [
                item.get("strCity"),
                item.get("strCountry"),
            ]
            location = ", ".join(p for p in location_parts if p)

            events.append({
                "name": name,
                "slug": slug,
                "url": f"{UFC_WEB_BASE}/event/{slug}",
                "date_str": date_str,
                "date_utc": date_utc,
                "venue": venue,
                "location": location or None,
                "source": "thesportsdb",
                "event_id": item.get("idEvent"),
                "fights": fights,
            })
        except Exception as exc:
            ctx.log(f"[Source:TheSportsDB] Parse error: {exc}", level="warn")

    upcoming = [e for e in events if e.get("date_utc") and e["date_utc"] > now]
    upcoming.sort(key=lambda e: e["date_utc"])
    if not upcoming:
        upcoming = sorted(
            [e for e in events if e.get("date_utc")],
            key=lambda e: e["date_utc"]
        )

    return upcoming[:15] if upcoming else None


# ── Source 3: UFC Website HTML Scraping (last resort) ──────────────────────

def _fetch_events_html(ctx: Context) -> Optional[List[Dict]]:
    """Scrape ufc.com HTML — unreliable due to JS rendering."""
    body = _http_get(ctx, UFC_WEB_EVENTS, label="UFC-HTML/events", retries=2)
    if not body:
        return None

    # Check if we got actual content or a JS shell
    if len(body) < 2000:
        ctx.log(f"[Source:UFC-HTML] Body too short ({len(body)} bytes) — likely JS shell", level="warn")
        return None

    # Check for key content markers
    if "/event/" not in body:
        ctx.log("[Source:UFC-HTML] No /event/ links found — page may be JS-rendered shell", level="warn")
        return None

    # Extract event links
    links = _find_all(body, r'href="(/event/([^"]+))"')
    if not links:
        ctx.log("[Source:UFC-HTML] Regex found 0 event links", level="warn")
        return None

    ctx.log(f"[Source:UFC-HTML] Found {len(links)} raw event link(s)")

    seen: set = set()
    events: List[Dict] = []
    for full_path, slug in links:
        slug = slug.rstrip("/")
        if slug in seen:
            continue
        seen.add(slug)
        events.append({
            "name": slug.replace("-", " ").title(),
            "slug": slug,
            "url": f"{UFC_WEB_BASE}{full_path}",
            "date_str": None,
            "date_utc": None,
            "venue": None,
            "location": None,
            "source": "ufc-html",
            "event_id": None,
            "fights": [],
        })

    # Try to pull <time datetime="..."> values
    time_tags = _find_all(body, r'<time[^>]*datetime="([^"]+)"')
    for i, dt_str in enumerate(time_tags):
        if i < len(events):
            events[i]["date_str"] = dt_str
            try:
                events[i]["date_utc"] = datetime.fromisoformat(
                    dt_str.replace("Z", "+00:00")
                ).astimezone(timezone.utc)
            except Exception:
                pass

    return events[:15] if events else None


# ── Master Fetch: Fallback Chain ──────────────────────────────────────────

def fetch_upcoming_events(ctx: Context) -> Tuple[List[Dict], str]:
    """
    Try all sources in priority order. Returns (events, source_name).
    The source_name tells the user which source answered.
    """
    # Source 1: UFC Official API
    ctx.log("[Fetch] Trying Source 1: UFC Official API...")
    events = _fetch_events_ufc_api(ctx)
    if events:
        ctx.log(f"[Fetch] Source 1 SUCCESS: {len(events)} events")
        return events, "UFC Official API"

    # Source 2: TheSportsDB
    ctx.log("[Fetch] Source 1 failed. Trying Source 2: TheSportsDB...")
    events = _fetch_events_thesportsdb(ctx)
    if events:
        ctx.log(f"[Fetch] Source 2 SUCCESS: {len(events)} events")
        return events, "TheSportsDB"

    # Source 3: UFC Website HTML
    ctx.log("[Fetch] Source 2 failed. Trying Source 3: UFC Website HTML...")
    events = _fetch_events_html(ctx)
    if events:
        ctx.log(f"[Fetch] Source 3 SUCCESS: {len(events)} events")
        return events, "UFC Website"

    ctx.log("[Fetch] ALL SOURCES FAILED", level="error")
    return [], "none"


# ── Event Detail Fetch (for fight cards) ──────────────────────────────────

def fetch_event_detail(ctx: Context, slug: str, event_id: Optional[int] = None) -> Dict:
    """Fetch full fight card details for a specific event."""
    info: Dict[str, Any] = {
        "name": slug.replace("-", " ").title(),
        "slug": slug,
        "date_str": None, "date_utc": None,
        "venue": None, "location": None,
        "main_card": [], "prelims": [],
        "source": "none",
    }

    # ── Try UFC CDN JSON (if we have an event_id) ──────────────────────
    if event_id:
        url = UFC_CDN_EVENT.format(event_id=event_id)
        body = _http_get(ctx, url, label=f"UFC-CDN/event/{event_id}",
                         accept="application/json", retries=2)
        data = _try_json(body)
        if data and isinstance(data, dict):
            info["source"] = "ufc-cdn"
            info["name"] = data.get("title_tag_line") or data.get("base_title") or info["name"]
            info["venue"] = data.get("venue") or data.get("arena")
            info["location"] = data.get("location")

            dt = data.get("event_date") or data.get("start_time")
            if dt:
                info["date_str"] = dt
                try:
                    info["date_utc"] = datetime.fromisoformat(
                        str(dt).replace("Z", "+00:00")
                    ).astimezone(timezone.utc)
                except Exception:
                    pass

            # Parse fights from CDN data
            fight_card = data.get("fight_card") or data.get("fights") or []
            if isinstance(fight_card, list):
                for fight in fight_card:
                    if not isinstance(fight, dict):
                        continue
                    bout = {
                        "red": _fighter_name(fight.get("fighter1") or fight.get("red_corner")),
                        "blue": _fighter_name(fight.get("fighter2") or fight.get("blue_corner")),
                        "weight_class": fight.get("weight_class") or fight.get("weightclass"),
                    }
                    if bout["red"] and bout["blue"]:
                        card_seg = (fight.get("card_segment") or "").lower()
                        if "prelim" in card_seg:
                            info["prelims"].append(bout)
                        else:
                            info["main_card"].append(bout)

            if info["main_card"] or info["prelims"]:
                return info

    # ── Try UFC Event page HTML ────────────────────────────────────────
    url = f"{UFC_WEB_BASE}/event/{slug}"
    body = _http_get(ctx, url, label=f"UFC-HTML/event/{slug}", retries=2)
    if body and len(body) > 3000 and "/athlete/" in body:
        info["source"] = "ufc-html"
        _parse_event_html(body, info)
        if info["main_card"] or info["prelims"]:
            return info

    # ── Try TheSportsDB event lookup (if we have an idEvent) ───────────
    if event_id:
        url = f"{TSDB_LOOKUP_EVENT}{event_id}"
        body = _http_get(ctx, url, label=f"TheSportsDB/event/{event_id}",
                         accept="application/json", retries=1)
        data = _try_json(body)
        if data and isinstance(data, dict):
            ev_list = data.get("events") or []
            if ev_list and isinstance(ev_list[0], dict):
                item = ev_list[0]
                info["source"] = "thesportsdb"
                info["name"] = item.get("strEvent") or info["name"]
                info["venue"] = item.get("strVenue")

    return info


def _fighter_name(fighter: Any) -> Optional[str]:
    """Extract a display name from various fighter data shapes."""
    if not fighter:
        return None
    if isinstance(fighter, str):
        return fighter
    if isinstance(fighter, dict):
        first = fighter.get("first_name") or fighter.get("firstName") or ""
        last = fighter.get("last_name") or fighter.get("lastName") or ""
        full = f"{first} {last}".strip()
        return full or fighter.get("name") or fighter.get("fighter_name") or None
    return None


def _parse_event_html(body: str, info: Dict) -> None:
    """Parse HTML event page into the info dict."""
    h1 = _find(body, r'<h1[^>]*>(.*?)</h1>')
    if h1:
        info["name"] = _strip(h1)

    dt = _find(body, r'<time[^>]*datetime="([^"]+)"')
    if dt:
        info["date_str"] = dt
        try:
            info["date_utc"] = datetime.fromisoformat(
                dt.replace("Z", "+00:00")
            ).astimezone(timezone.utc)
        except Exception:
            pass

    venue = _find(body, r'class="[^"]*venue[^"]*"[^>]*>(.*?)</')
    if venue:
        info["venue"] = _strip(venue)
    loc = _find(body, r'class="[^"]*location[^"]*"[^>]*>(.*?)</')
    if loc:
        info["location"] = _strip(loc)

    # Split at prelim boundary
    parts = re.split(r'(?:Prelim|PRELIM|prelim|Early Prelim)', body, maxsplit=1)
    main_html = parts[0]
    prelim_html = parts[1] if len(parts) > 1 else ""

    info["main_card"] = _extract_bouts_html(main_html)
    info["prelims"]   = _extract_bouts_html(prelim_html)

    if not info["main_card"] and not info["prelims"]:
        info["main_card"] = _extract_bouts_html(body)


def _extract_bouts_html(section: str) -> List[Dict[str, str]]:
    """Extract fighter pairs from HTML."""
    athletes = _find_all(section, r'/athlete/([^"]+)"')
    unique: List[str] = []
    for a in athletes:
        s = a.rstrip("/")
        if s not in unique:
            unique.append(s)

    bouts = []
    for i in range(0, len(unique) - 1, 2):
        bouts.append({
            "red": unique[i].replace("-", " ").title(),
            "blue": unique[i + 1].replace("-", " ").title(),
            "weight_class": None,
        })

    weights = _find_all(section, r'class="[^"]*(?:weight|class|division)[^"]*"[^>]*>(.*?)</')
    for j, bout in enumerate(bouts):
        if j < len(weights):
            w = _strip(weights[j])
            if w:
                bout["weight_class"] = w

    return bouts


# ── Fighter Fetch ──────────────────────────────────────────────────────────

def fetch_fighter(ctx: Context, name_slug: str) -> Dict[str, Any]:
    """Fetch fighter data — try API first, then HTML."""
    info: Dict[str, Any] = {"source": "none"}

    # Try UFC HTML athlete page
    url = f"{UFC_WEB_BASE}/athlete/{name_slug}"
    body = _http_get(ctx, url, label=f"UFC-HTML/athlete/{name_slug}", retries=2)
    if body and len(body) > 2000:
        info = _parse_fighter_html(body)
        info["source"] = "ufc-html"

    return info


def _parse_fighter_html(html: str) -> Dict[str, Any]:
    """Parse a UFC /athlete/ page."""
    f: Dict[str, Any] = {}
    n = _find(html, r'<h1[^>]*>(.*?)</h1>')
    f["name"] = _strip(n) if n else None

    nick = _find(html, r'class="[^"]*nickname[^"]*"[^>]*>(.*?)</')
    if nick:
        f["nickname"] = _strip(nick).strip('"\'')

    rec = _find(html, r'(?:record|Record)[^>]*>[\s]*([\d]+-[\d]+-[\d]+)')
    if rec:
        f["record"] = rec

    div = _find(html, r'class="[^"]*division[^"]*"[^>]*>(.*?)</')
    if div:
        f["division"] = _strip(div)

    for label in ("Age", "Height", "Weight", "Reach", "Leg Reach"):
        v = _find(html, rf'{label}\s*</[^>]+>\s*<[^>]+>\s*(.*?)\s*</')
        if v:
            f[label.lower().replace(" ", "_")] = _strip(v)

    for method in ("KO/TKO", "SUB", "DEC"):
        v = _find(html, rf'{method}\s*</[^>]+>\s*<[^>]+>\s*(\d+)')
        if v:
            f[f"wins_{method.lower().replace('/', '_')}"] = v

    for (pat, key) in [
        (r'(?:Striking [Aa]ccuracy|Str\. Acc\.?)[^>]*>\s*(\d+%?)', "str_acc"),
        (r'(?:Takedown [Aa]ccuracy|TD Acc\.?)[^>]*>\s*(\d+%?)',    "td_acc"),
        (r'(?:SLpM|Sig\. Str\. Landed)[^>]*>\s*([\d.]+)',          "slpm"),
        (r'(?:TD Avg|Takedown avg)[^>]*>\s*([\d.]+)',               "td_avg"),
        (r'(?:Str\. Def|Striking [Dd]ef)[^>]*>\s*(\d+%?)',         "str_def"),
        (r'(?:TD Def|Takedown [Dd]ef)[^>]*>\s*(\d+%?)',            "td_def"),
        (r'(?:SApM|Sig\. Str\. Absorbed)[^>]*>\s*([\d.]+)',        "sapm"),
        (r'(?:Sub\. Avg)[^>]*>\s*([\d.]+)',                         "sub_avg"),
    ]:
        v = _find(html, pat)
        if v:
            f[key] = v

    return f


# ── Rankings Fetch ─────────────────────────────────────────────────────────

def fetch_rankings(ctx: Context) -> Dict[str, List[str]]:
    """Fetch rankings — try HTML scrape."""
    body = _http_get(ctx, UFC_WEB_RANKINGS, label="UFC-HTML/rankings", retries=2)
    if not body or "/athlete/" not in body:
        return {}

    rankings: Dict[str, List[str]] = {}
    sections = re.split(r'<h[2-4][^>]*>', body)
    heading = "Pound-for-Pound"
    for sec in sections:
        hm = re.match(r'(.*?)</h[2-4]>', sec, re.DOTALL)
        if hm:
            heading = _strip(hm.group(1))
        athletes = _find_all(sec, r'/athlete/([^"]+)"')
        names: List[str] = []
        for a in athletes:
            n = a.replace("-", " ").title()
            if n not in names:
                names.append(n)
        if names:
            rankings[heading] = names[:15]
    return rankings


# ═══════════════════════════════════════════════════════════════════════════
#  LAYER 2 — KV STORES (subscriptions, tz, notify state)
# ═══════════════════════════════════════════════════════════════════════════

class SubStore:
    @staticmethod
    def _load(ctx: Context) -> Dict[str, dict]:
        raw = ctx.kv.get(KV_SUBS)
        return raw if isinstance(raw, dict) else {}

    @staticmethod
    def _save(ctx: Context, data: Dict[str, dict]) -> None:
        ctx.kv.set(KV_SUBS, data)

    @classmethod
    def subscribe(cls, ctx, user_id, channel_id, delivery, utc_offset):
        subs = cls._load(ctx)
        subs[user_id] = {
            "user_id": user_id, "channel_id": channel_id,
            "delivery": delivery, "utc_offset": utc_offset, "active": True,
        }
        cls._save(ctx, subs)

    @classmethod
    def unsubscribe(cls, ctx, user_id):
        subs = cls._load(ctx)
        if user_id in subs:
            del subs[user_id]
            cls._save(ctx, subs)
            return True
        return False

    @classmethod
    def get(cls, ctx, user_id):
        return cls._load(ctx).get(user_id)

    @classmethod
    def all_active(cls, ctx):
        return [s for s in cls._load(ctx).values() if s.get("active")]


class TzStore:
    @staticmethod
    def _load(ctx): return ctx.kv.get(KV_TZ) if isinstance(ctx.kv.get(KV_TZ), dict) else {}
    @staticmethod
    def set_offset(ctx, user_id, offset):
        d = TzStore._load(ctx); d[user_id] = offset; ctx.kv.set(KV_TZ, d)
    @staticmethod
    def get_offset(ctx, user_id):
        return TzStore._load(ctx).get(user_id, 0)


class NotifyState:
    @staticmethod
    def _load(ctx): return ctx.kv.get(KV_NOTIFIED) if isinstance(ctx.kv.get(KV_NOTIFIED), dict) else {}
    @staticmethod
    def was_sent(ctx, slug, tier): return NotifyState._load(ctx).get(f"{slug}:{tier}", False)
    @staticmethod
    def mark_sent(ctx, slug, tier):
        d = NotifyState._load(ctx); d[f"{slug}:{tier}"] = True; ctx.kv.set(KV_NOTIFIED, d)
    @staticmethod
    def cleanup(ctx, keep_slugs):
        d = NotifyState._load(ctx)
        c = {k: v for k, v in d.items() if k.split(":")[0] in keep_slugs}
        if len(c) != len(d): ctx.kv.set(KV_NOTIFIED, c)


# ═══════════════════════════════════════════════════════════════════════════
#  LAYER 3 — SCHEDULER
# ═══════════════════════════════════════════════════════════════════════════

class Scheduler:
    def __init__(self):
        self._ctx = None
        self._thread = None
        self._stop = threading.Event()
        self._last_scrape = 0.0
        self._cached_events: List[Dict] = []

    def start(self, ctx):
        self._ctx = ctx
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        ctx.log("Scheduler started — ticking every 60s")

    def stop(self):
        self._stop.set()

    def get_cached_events(self) -> List[Dict]:
        return self._cached_events

    def _loop(self):
        time.sleep(5)
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception as exc:
                if self._ctx:
                    self._ctx.log(f"Scheduler error: {exc}", level="error")
            self._stop.wait(timeout=SCHEDULER_TICK_SECONDS)

    def _tick(self):
        ctx = self._ctx
        if not ctx:
            return
        now = datetime.now(timezone.utc)

        # Refresh cache
        if time.time() - self._last_scrape > EVENT_CACHE_TTL_SECONDS:
            events, source = fetch_upcoming_events(ctx)
            if events:
                self._cached_events = events
                self._last_scrape = time.time()
                ctx.log(f"Scheduler cache refreshed: {len(events)} events from {source}")
                NotifyState.cleanup(ctx, {e["slug"] for e in events})

        # Notifications
        subs = SubStore.all_active(ctx)
        if not subs:
            return
        for ev in self._cached_events:
            dt = ev.get("date_utc")
            if not dt:
                continue
            hours_left = (dt - now).total_seconds() / 3600
            for tier, threshold in NOTIFY_TIERS.items():
                if hours_left <= threshold and not NotifyState.was_sent(ctx, ev["slug"], tier):
                    self._broadcast(ctx, ev, tier, subs)
                    NotifyState.mark_sent(ctx, ev["slug"], tier)

    def _broadcast(self, ctx, event, tier, subscribers):
        ctx.log(f"Broadcasting {tier} for {event['slug']}")
        msg = _build_notification(ctx, event, tier)
        for sub in subscribers:
            try:
                ch = sub.get("channel_id") if sub.get("delivery") == "channel" else sub["user_id"]
                _safe_send(ctx, ch or sub["user_id"], msg)
            except Exception as exc:
                ctx.log(f"Notify error {sub.get('user_id')}: {exc}", level="warn")


scheduler = Scheduler()


def _build_notification(ctx, event, tier):
    name = event.get("name", "UFC Event")
    url = event.get("url", "")

    if tier == "live":
        return (
            f"{E['live']}  **IT'S GO TIME — LIVE NOW**  {E['live']}\n"
            f"{'━' * 38}\n"
            f"{E['octagon']}  **{name}**\n"
            f"{E['tv']}  The fights are starting NOW!\n"
            f"{E['fist']}  {url}"
        )
    elif tier == "1h":
        return (
            f"{E['bell']}  **1 HOUR WARNING**  {E['bell']}\n"
            f"{'━' * 38}\n"
            f"{E['octagon']}  **{name}**\n"
            f"{E['clock']}  Fights begin in ~**1 hour**\n"
            f"{E['tv']}  Get your snacks ready!\n"
            f"{E['fist']}  {url}"
        )
    else:
        header = f"{E['calendar']}  **TOMORROW — FULL CARD PREVIEW**  {E['calendar']}"
        body = f"{E['octagon']}  **{name}**\n"
        detail = fetch_event_detail(ctx, event["slug"], event.get("event_id"))
        if detail.get("main_card"):
            body += f"\n**MAIN CARD** ({len(detail['main_card'])} bouts)\n"
            body += _fmt_bout_table(detail["main_card"])
        if detail.get("prelims"):
            body += f"\n**PRELIMS** ({len(detail['prelims'])} bouts)\n"
            body += _fmt_bout_table(detail["prelims"])
        if not detail.get("main_card") and not detail.get("prelims"):
            body += f"\n{E['info']}  `!ufc card {event['slug']}` for the full card"
        return f"{header}\n{'━' * 38}\n{body}"


# ═══════════════════════════════════════════════════════════════════════════
#  LAYER 4 — FORMATTERS
# ═══════════════════════════════════════════════════════════════════════════

def _fmt_bout_table(bouts):
    if not bouts:
        return f"  {E['info']}  No bouts announced yet.\n"
    max_r = max(max((len(b["red"]) for b in bouts), default=10), 10)
    max_b = max(max((len(b["blue"]) for b in bouts), default=10), 10)
    lines = ["```"]
    lines.append(f" #  {'RED CORNER':<{max_r}}   vs   {'BLUE CORNER':<{max_b}}   WEIGHT CLASS")
    lines.append(f" {'─'*3}{'─'*(max_r+2)}{'─'*6}{'─'*(max_b+2)}{'─'*18}")
    for i, b in enumerate(bouts, 1):
        wc = b.get("weight_class") or ""
        m = "★" if i == 1 else " "
        lines.append(f"{m}{i:>2}  {b['red']:<{max_r}}   vs   {b['blue']:<{max_b}}   {wc}")
    lines.append("```")
    return "\n".join(lines) + "\n"


def _fmt_local_time(dt, offset):
    if not dt:
        return "TBD"
    local = dt + timedelta(hours=offset)
    tz = f"UTC{'+' if offset >= 0 else ''}{offset}" if offset else "UTC"
    return f"{local.strftime('%A, %b %d %Y • %I:%M %p')} {tz}"


def _fmt_events_list(events, offset=0, source=""):
    if not events:
        return f"{E['clock']}  No upcoming events found — check back soon!"
    lines = [f"{E['octagon']}  **Upcoming UFC Events**"]
    if source:
        lines[0] += f"  *(via {source})*"
    lines.append("")
    for i, ev in enumerate(events[:8], 1):
        date_part = ""
        if ev.get("date_utc"):
            date_part = f"  —  {_fmt_local_time(ev['date_utc'], offset)}"
        elif ev.get("date_str"):
            date_part = f"  —  {ev['date_str']}"
        lines.append(f"**{i}.** {ev['name']}{date_part}")
        lines.append(f"    {E['info']}  `!ufc card {ev['slug']}`")
    lines.append(f"\n{E['fist']}  Use `!ufc card <slug>` for the full fight card.")
    return "\n".join(lines)


def _fmt_event_detail(info, offset=0):
    lines = [f"{E['octagon']}  **{info.get('name', 'UFC Event')}**"]
    if info.get("source") != "none":
        lines[0] += f"  *(via {info['source']})*"
    if info.get("date_utc"):
        lines.append(f"{E['calendar']}  {_fmt_local_time(info['date_utc'], offset)}")
    elif info.get("date_str"):
        lines.append(f"{E['calendar']}  {info['date_str']}")
    if info.get("venue"):
        lines.append(f"{E['pin']}  {info['venue']}")
    if info.get("location"):
        lines.append(f"    {info['location']}")
    mc, pl = info.get("main_card", []), info.get("prelims", [])
    if mc:
        lines.append(f"\n{E['trophy']}  **MAIN CARD** — {len(mc)} bouts")
        lines.append(_fmt_bout_table(mc))
    if pl:
        lines.append(f"{E['gloves']}  **PRELIMS** — {len(pl)} bouts")
        lines.append(_fmt_bout_table(pl))
    if not mc and not pl:
        lines.append(f"\n{E['info']}  Fight card details not yet available from any source.")
    else:
        lines.append(f"{E['chart']}  **{len(mc) + len(pl)} total bouts** on this card")
    return "\n".join(lines)


def _fmt_fighter(info):
    if not info.get("name"):
        return f"{E['info']}  Fighter not found. Use the full name from ufc.com."
    lines = []
    nick = f' "{info["nickname"]}"' if info.get("nickname") else ""
    lines.append(f"{E['star']}  **{info['name']}**{nick}")
    lines.append(f"{'━' * 34}")
    if info.get("record"): lines.append(f"{E['fist']}  Record: **{info['record']}**")
    if info.get("division"): lines.append(f"{E['belt']}  Division: {info['division']}")
    phys = [f"{l}: {info[k]}" for k, l in [("age","Age"),("height","Ht"),("weight","Wt"),("reach","Reach")] if info.get(k)]
    if phys: lines.append(f"{E['chart']}  {' │ '.join(phys)}")
    meths = [f"{l}: {info[k]}" for k, l in [("wins_ko_tko","KO/TKO"),("wins_sub","SUB"),("wins_dec","DEC")] if info.get(k)]
    if meths: lines.append(f"{E['skull']}  Win Methods — {' │ '.join(meths)}")
    off = [f"{l}: {info[k]}" for k, l in [("str_acc","Str Acc"),("slpm","SLpM"),("td_acc","TD Acc"),("td_avg","TD Avg")] if info.get(k)]
    if off: lines.append(f"{E['fire']}  **Offense** — {' │ '.join(off)}")
    defs = [f"{l}: {info[k]}" for k, l in [("str_def","Str Def"),("td_def","TD Def"),("sapm","SApM")] if info.get(k)]
    if defs: lines.append(f"🛡️  **Defense** — {' │ '.join(defs)}")
    return "\n".join(lines)


def _fmt_rankings(rankings):
    if not rankings:
        return f"{E['info']}  Could not load rankings from any source."
    lines = [f"{E['trophy']}  **UFC Rankings**\n"]
    for i, (cat, names) in enumerate(rankings.items()):
        if i >= 4: break
        lines.append(f"**{cat}**")
        for j, name in enumerate(names[:10], 1):
            pre = f"{E['trophy']} C" if j == 1 else f"{j-1:>2}"
            lines.append(f"  {pre}. {name}")
        lines.append("")
    lines.append(f"{E['info']}  Full rankings: ufc.com/rankings")
    return "\n".join(lines)


def _fmt_countdown(events, offset=0, source=""):
    now = datetime.now(timezone.utc)
    for ev in events:
        if ev.get("date_utc") and ev["date_utc"] > now:
            d = ev["date_utc"] - now
            parts = []
            if d.days: parts.append(f"**{d.days}** day{'s' if d.days != 1 else ''}")
            hrs = d.seconds // 3600
            if hrs: parts.append(f"**{hrs}** hr{'s' if hrs != 1 else ''}")
            mins = (d.seconds % 3600) // 60
            parts.append(f"**{mins}** min")
            return (
                f"{E['clock']}  **COUNTDOWN**  *(via {source})*\n{'━'*34}\n"
                f"{E['octagon']}  **{ev['name']}**\n"
                f"{E['calendar']}  {_fmt_local_time(ev['date_utc'], offset)}\n\n"
                f"{E['fire']}  {', '.join(parts)} to go!\n\n"
                f"{E['info']}  `!ufc card {ev['slug']}` for the fight card"
            )
    if events:
        return f"{E['clock']}  **Next Up:** {events[0]['name']}\n{E['info']}  `!ufc card {events[0]['slug']}`"
    return f"{E['clock']}  No upcoming events found."


# ═══════════════════════════════════════════════════════════════════════════
#  LAYER 5 — COMMAND ROUTER
# ═══════════════════════════════════════════════════════════════════════════

def _safe_send(ctx, channel_id, content):
    MAX = 1950
    if len(content) <= MAX:
        ctx.discord.send_message(channel_id=channel_id, content=content)
        return
    cur = ""
    for line in content.split("\n"):
        if len(cur) + len(line) + 1 > MAX:
            ctx.discord.send_message(channel_id=channel_id, content=cur)
            cur = line
        else:
            cur += ("\n" if cur else "") + line
    if cur:
        ctx.discord.send_message(channel_id=channel_id, content=cur)


HELP_TEXT = f"""{E['octagon']}  **OcktaClock v2.1 — UFC Command Center**  {E['octagon']}
{'━' * 42}

{E['fist']}  `!ufc`  — Next event at a glance
{E['calendar']}  `!ufc events`  — Upcoming events list
{E['vs']}  `!ufc card <slug>`  — Full fight card
{E['star']}  `!ufc fighter <n>`  — Fighter stats
{E['trophy']}  `!ufc rankings`  — P4P rankings
{E['clock']}  `!ufc countdown`  — Countdown timer

{E['bell']}  **Notifications**
  `!ufc notify on` / `on dm` / `on channel`
  `!ufc notify off` / `status`

{E['globe']}  `!ufc tz -5`  — Set timezone (EST)
{E['wrench']}  `!ufc diag`  — Test all data sources

{E['info']}  `!ufc help`  — This message
{E['gloves']}  `!octaclock`  — Alias for help

{E['bell']}  Alerts fire at **24h** / **1h** / **LIVE**
{E['mag']}  Uses multi-source fallback (UFC API → TheSportsDB → HTML)
"""


def _route(ctx, channel_id, user_id, raw_args):
    args = raw_args.strip()
    parts = args.split(None, 1)
    cmd = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    offset = TzStore.get_offset(ctx, user_id)

    try:
        # ── bare !ufc ──────────────────────────────────────────────
        if not cmd:
            cached = scheduler.get_cached_events()
            if cached:
                _safe_send(ctx, channel_id, _fmt_countdown(cached, offset, "cache"))
            else:
                events, source = fetch_upcoming_events(ctx)
                _safe_send(ctx, channel_id, _fmt_countdown(events, offset, source))
            return

        if cmd == "help":
            _safe_send(ctx, channel_id, HELP_TEXT)
            return

        if cmd == "events":
            events, source = fetch_upcoming_events(ctx)
            _safe_send(ctx, channel_id, _fmt_events_list(events, offset, source))
            return

        if cmd == "card":
            if not rest:
                _safe_send(ctx, channel_id,
                    f"{E['info']}  Usage: `!ufc card <slug>`\nRun `!ufc events` to see slugs.")
                return
            slug = rest.strip().strip("/")
            # Check cache for event_id
            ev_id = None
            for ev in scheduler.get_cached_events():
                if ev.get("slug") == slug:
                    ev_id = ev.get("event_id")
                    break
            detail = fetch_event_detail(ctx, slug, ev_id)
            _safe_send(ctx, channel_id, _fmt_event_detail(detail, offset))
            return

        if cmd == "fighter":
            if not rest:
                _safe_send(ctx, channel_id,
                    f"{E['info']}  Usage: `!ufc fighter <n>`\nExample: `!ufc fighter Jon Jones`")
                return
            slug = re.sub(r"[^a-z0-9\-]", "", rest.lower().strip().replace(" ", "-"))
            info = fetch_fighter(ctx, slug)
            _safe_send(ctx, channel_id, _fmt_fighter(info))
            return

        if cmd == "rankings":
            rankings = fetch_rankings(ctx)
            _safe_send(ctx, channel_id, _fmt_rankings(rankings))
            return

        if cmd == "countdown":
            events, source = fetch_upcoming_events(ctx)
            _safe_send(ctx, channel_id, _fmt_countdown(events, offset, source))
            return

        if cmd == "tz":
            if not rest:
                cur = TzStore.get_offset(ctx, user_id)
                s = "+" if cur >= 0 else ""
                _safe_send(ctx, channel_id,
                    f"{E['globe']}  Your timezone: **UTC{s}{cur}**\nChange: `!ufc tz -5`")
                return
            try:
                val = int(rest.replace("+", ""))
                assert -12 <= val <= 14
            except (ValueError, AssertionError):
                _safe_send(ctx, channel_id, f"{E['x']}  Use a number from -12 to +14.")
                return
            TzStore.set_offset(ctx, user_id, val)
            s = "+" if val >= 0 else ""
            _safe_send(ctx, channel_id, f"{E['check']}  Timezone set to **UTC{s}{val}**")
            return

        if cmd == "notify":
            _handle_notify(ctx, channel_id, user_id, rest)
            return

        if cmd == "diag":
            _handle_diag(ctx, channel_id)
            return

        _safe_send(ctx, channel_id, f"{E['info']}  Unknown: `!ufc {cmd}`. Try `!ufc help`.")

    except Exception as exc:
        ctx.log(f"Command error (!ufc {args}): {exc}\n{traceback.format_exc()}", level="error")
        _safe_send(ctx, channel_id, f"{E['warn']}  Something went wrong — check `!ufc diag` for source status.")


# ── Notify Subcommand ──────────────────────────────────────────────────────

def _handle_notify(ctx, channel_id, user_id, args):
    parts = args.strip().lower().split()
    action = parts[0] if parts else "status"

    if action == "off":
        if SubStore.unsubscribe(ctx, user_id):
            _safe_send(ctx, channel_id, f"{E['mute']}  Unsubscribed from fight alerts.")
        else:
            _safe_send(ctx, channel_id, f"{E['info']}  You weren't subscribed.")
        return

    if action == "status":
        sub = SubStore.get(ctx, user_id)
        if sub and sub.get("active"):
            d = sub.get("delivery", "channel")
            o = TzStore.get_offset(ctx, user_id)
            s = "+" if o >= 0 else ""
            _safe_send(ctx, channel_id,
                f"{E['bell']}  **Active** — Delivery: **{d}** — TZ: **UTC{s}{o}**")
        else:
            _safe_send(ctx, channel_id, f"{E['mute']}  Not subscribed. `!ufc notify on`")
        return

    if action == "on":
        delivery = "channel"
        tz_val = None
        for p in parts[1:]:
            if p in ("dm", "pm"): delivery = "dm"
            elif p in ("channel", "ch", "here"): delivery = "channel"
            else:
                try: tz_val = int(p.replace("+", ""))
                except ValueError: pass
        if tz_val is not None and -12 <= tz_val <= 14:
            TzStore.set_offset(ctx, user_id, tz_val)
        o = TzStore.get_offset(ctx, user_id)
        target = channel_id if delivery == "channel" else None
        SubStore.subscribe(ctx, user_id, target, delivery, o)
        s = "+" if o >= 0 else ""
        where = "this channel" if delivery == "channel" else "DMs"
        _safe_send(ctx, channel_id,
            f"{E['check']}  Subscribed! Alerts → **{where}** (UTC{s}{o})")
        return

    _safe_send(ctx, channel_id,
        f"{E['info']}  `!ufc notify on` / `on dm` / `off` / `status`")


# ── Diagnostic Command ─────────────────────────────────────────────────────

def _handle_diag(ctx, channel_id):
    """Test all data sources and report which ones work."""
    _safe_send(ctx, channel_id,
        f"{E['wrench']}  **OcktaClock Diagnostic** — testing all sources...\n"
        f"{'━' * 38}")

    results = []

    # Source 1
    t0 = time.time()
    events = _fetch_events_ufc_api(ctx)
    dt = time.time() - t0
    if events:
        results.append(f"{E['check']}  **UFC Official API** — {len(events)} events ({dt:.1f}s)")
    else:
        results.append(f"{E['x']}  **UFC Official API** — failed ({dt:.1f}s)")

    # Source 2
    t0 = time.time()
    events = _fetch_events_thesportsdb(ctx)
    dt = time.time() - t0
    if events:
        results.append(f"{E['check']}  **TheSportsDB** — {len(events)} events ({dt:.1f}s)")
    else:
        results.append(f"{E['x']}  **TheSportsDB** — failed ({dt:.1f}s)")

    # Source 3
    t0 = time.time()
    events = _fetch_events_html(ctx)
    dt = time.time() - t0
    if events:
        results.append(f"{E['check']}  **UFC Website HTML** — {len(events)} events ({dt:.1f}s)")
    else:
        results.append(f"{E['x']}  **UFC Website HTML** — failed ({dt:.1f}s)")

    # Cache status
    cached = scheduler.get_cached_events()
    results.append("")
    results.append(f"{E['chart']}  **Cache:** {len(cached)} events cached")
    results.append(f"{E['bell']}  **Subs:** {len(SubStore.all_active(ctx))} active subscribers")

    _safe_send(ctx, channel_id, "\n".join(results))


# ═══════════════════════════════════════════════════════════════════════════
#  EVENT HANDLERS
# ═══════════════════════════════════════════════════════════════════════════

@plugin.on_ready
def ready(ctx: Context):
    ctx.log(f"OcktaClock v2.1.0 loaded {E['gloves']}  — multi-source UFC tracker ready!")
    scheduler.start(ctx)


@plugin.on_event("message_create")
def on_message(ctx: Context, event: dict):
    content = event.get("content", "").strip()
    channel_id = event.get("channel_id", "")
    user_id = event.get("user_id", "") or event.get("author", {}).get("id", "")
    if not content or not channel_id:
        return
    lower = content.lower()
    if lower.startswith("!ufc"):
        _route(ctx, channel_id, user_id, content[4:].strip())
    elif lower.startswith("!octaclock"):
        _route(ctx, channel_id, user_id, content[10:].strip() or "help")


# ═══════════════════════════════════════════════════════════════════════════
#  ENTRYPOINT
# ═══════════════════════════════════════════════════════════════════════════

plugin.run()
