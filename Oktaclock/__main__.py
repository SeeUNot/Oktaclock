"""
OcktaClock — UFC Event Tracker for MMO Maid
=============================================

Commands:
    !ufc              Next upcoming event overview
    !ufc events       List upcoming events
    !ufc card <slug>  Full fight card for an event
    !ufc fighter <n>  Fighter record & stats
    !ufc rankings     Current P4P rankings
    !ufc countdown    Countdown to next event
    !ufc help         Show all commands
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from mmo_maid_sdk import Plugin, Context

plugin = Plugin()

# ── Constants ──────────────────────────────────────────────────────────────

UFC_BASE = "https://www.ufc.com"
EVENTS_URL = f"{UFC_BASE}/events"
RANKINGS_URL = f"{UFC_BASE}/rankings"

EMOJI = {
    "trophy": "🏆",
    "fire": "🔥",
    "clock": "⏰",
    "octagon": "🛑",
    "fist": "👊",
    "star": "⭐",
    "vs": "⚔️",
    "calendar": "📅",
    "pin": "📍",
    "tv": "📺",
    "chart": "📊",
    "info": "ℹ️",
    "belt": "🥋",
    "skull": "💀",
    "flag": "🏁",
}

HELP_TEXT = f"""{EMOJI['octagon']}  **OcktaClock — UFC Command Center**  {EMOJI['octagon']}

{EMOJI['fist']}  `!ufc`  — Next upcoming event at a glance
{EMOJI['calendar']}  `!ufc events`  — List the next upcoming events
{EMOJI['vs']}  `!ufc card <slug>`  — Full fight card for an event
{EMOJI['star']}  `!ufc fighter <name>`  — Fighter record & stats
{EMOJI['trophy']}  `!ufc rankings`  — Current P4P rankings
{EMOJI['clock']}  `!ufc countdown`  — Countdown to next event
{EMOJI['info']}  `!ufc help`  — This message

**Slug example:** For the event at ufc.com/event/ufc-fight-night-march-14-2026
use `!ufc card ufc-fight-night-march-14-2026`
"""

# ── HTML Helpers (lightweight, no external deps) ───────────────────────────

def _fetch_page(ctx: Context, url: str) -> Optional[str]:
    """Fetch a page via the sandbox HTTP proxy. Returns body text or None."""
    try:
        resp = ctx.http.get(url, headers={
            "User-Agent": "Mozilla/5.0 (compatible; OcktaClock/1.0)",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
        })
        status = resp.get("status", 0)
        if status and 200 <= status < 400:
            return resp.get("body", "")
        ctx.log(f"HTTP {status} fetching {url}", level="warn")
        return None
    except Exception as e:
        ctx.log(f"Fetch error for {url}: {e}", level="error")
        return None


def _strip_tags(html: str) -> str:
    """Remove HTML tags and collapse whitespace."""
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"&#\d+;", "", text)
    text = re.sub(r"&\w+;", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _find_all(html: str, pattern: str) -> List[str]:
    """Return all regex matches."""
    return re.findall(pattern, html, re.DOTALL | re.IGNORECASE)


def _find_first(html: str, pattern: str) -> Optional[str]:
    """Return first regex match group or None."""
    m = re.search(pattern, html, re.DOTALL | re.IGNORECASE)
    return m.group(1).strip() if m else None


# ── Parsers ────────────────────────────────────────────────────────────────

def _parse_upcoming_events(html: str) -> List[Dict[str, str]]:
    """
    Parse the UFC events page for upcoming event cards.
    Returns list of dicts with keys: name, date, slug, venue, url.
    """
    events: List[Dict[str, str]] = []

    # Event links follow the pattern /event/<slug>
    # They appear inside event listing sections
    event_links = _find_all(
        html,
        r'href="(/event/[^"]+)"'
    )
    seen_slugs: set = set()
    unique_links: List[str] = []
    for link in event_links:
        slug = link.split("/event/")[-1].rstrip("/")
        if slug not in seen_slugs:
            seen_slugs.add(slug)
            unique_links.append(link)

    # Try to extract event names from headings near the links
    # The page uses structured blocks per event — we extract what we can
    for link in unique_links[:10]:
        slug = link.split("/event/")[-1].rstrip("/")
        pretty_name = slug.replace("-", " ").title()
        events.append({
            "name": pretty_name,
            "slug": slug,
            "url": f"{UFC_BASE}{link}",
        })

    return events


def _parse_event_detail(html: str) -> Dict[str, Any]:
    """Parse an individual event page for fight card info."""
    info: Dict[str, Any] = {"fights": []}

    # Event headline / name
    name = _find_first(html, r'<h1[^>]*>(.*?)</h1>')
    if name:
        info["name"] = _strip_tags(name)

    # Date
    date = _find_first(html, r'class="[^"]*date[^"]*"[^>]*>(.*?)</') or \
           _find_first(html, r'<time[^>]*datetime="([^"]+)"')
    if date:
        info["date"] = _strip_tags(date)

    # Location / venue
    venue = _find_first(html, r'class="[^"]*location[^"]*"[^>]*>(.*?)</')
    if venue:
        info["venue"] = _strip_tags(venue)

    # Fight rows — look for fighter name pairs
    # UFC structures fights with red/blue corner athlete names
    fight_blocks = _find_all(
        html,
        r'(?:class="[^"]*fight-card[^"]*"[^>]*>)(.*?)(?=class="[^"]*fight-card|$)'
    )

    if not fight_blocks:
        # Fallback: grab all athlete name pairs from links
        athletes = _find_all(html, r'/athlete/([^"]+)"')
        # Pair them up
        seen = []
        for a in athletes:
            name_clean = a.replace("-", " ").title()
            if name_clean not in seen:
                seen.append(name_clean)

        for i in range(0, len(seen) - 1, 2):
            info["fights"].append({
                "red": seen[i],
                "blue": seen[i + 1],
            })
    else:
        for block in fight_blocks:
            athletes_in_block = _find_all(block, r'/athlete/([^"]+)"')
            names = []
            for a in athletes_in_block:
                n = a.replace("-", " ").title()
                if n not in names:
                    names.append(n)
            if len(names) >= 2:
                weight = _find_first(block, r'class="[^"]*weight[^"]*"[^>]*>(.*?)</')
                info["fights"].append({
                    "red": names[0],
                    "blue": names[1],
                    "weight_class": _strip_tags(weight) if weight else None,
                })

    return info


def _parse_fighter(html: str) -> Dict[str, Any]:
    """Parse a UFC athlete profile page."""
    info: Dict[str, Any] = {}

    info["name"] = _find_first(html, r'<h1[^>]*>(.*?)</h1>')
    if info["name"]:
        info["name"] = _strip_tags(info["name"])

    # Record (wins-losses-draws)
    record = _find_first(html, r'(?:record|Record)[^>]*>[\s]*([\d]+-[\d]+-[\d]+)')
    if record:
        info["record"] = record

    # Nickname
    nick = _find_first(html, r'class="[^"]*nickname[^"]*"[^>]*>(.*?)</')
    if nick:
        info["nickname"] = _strip_tags(nick).strip('"').strip("'")

    # Physical stats
    for label in ("Age", "Height", "Weight", "Reach", "Leg Reach"):
        val = _find_first(
            html,
            rf'{label}\s*</[^>]+>\s*<[^>]+>\s*(.*?)\s*</'
        )
        if val:
            info[label.lower().replace(" ", "_")] = _strip_tags(val)

    # Win method stats
    for method in ("KO/TKO", "SUB", "DEC"):
        val = _find_first(html, rf'{method}\s*</[^>]+>\s*<[^>]+>\s*(\d+)')
        if val:
            info[f"wins_{method.lower().replace('/', '_')}"] = val

    # Striking / grappling accuracy
    str_acc = _find_first(html, r'(?:Striking [Aa]ccuracy|Str\. Acc\.?)[^>]*>\s*(\d+%?)')
    if str_acc:
        info["striking_accuracy"] = str_acc

    td_acc = _find_first(html, r'(?:Takedown [Aa]ccuracy|TD Acc\.?)[^>]*>\s*(\d+%?)')
    if td_acc:
        info["takedown_accuracy"] = td_acc

    # Significant strikes per minute
    slpm = _find_first(html, r'(?:SLpM|Sig\. Str\. Landed)[^>]*>\s*([\d.]+)')
    if slpm:
        info["sig_str_landed_pm"] = slpm

    td_avg = _find_first(html, r'(?:TD Avg|Takedown avg)[^>]*>\s*([\d.]+)')
    if td_avg:
        info["takedown_avg"] = td_avg

    # Division
    division = _find_first(html, r'class="[^"]*division[^"]*"[^>]*>(.*?)</')
    if division:
        info["division"] = _strip_tags(division)

    return info


def _parse_rankings(html: str) -> Dict[str, List[str]]:
    """Parse the UFC rankings page. Returns dict of category -> list of names."""
    rankings: Dict[str, List[str]] = {}

    # P4P section
    sections = re.split(r'<h[2-4][^>]*>', html)
    current_heading = "Pound-for-Pound"

    for section in sections:
        heading_match = re.match(r'(.*?)</h[2-4]>', section, re.DOTALL)
        if heading_match:
            current_heading = _strip_tags(heading_match.group(1))

        athletes = _find_all(section, r'/athlete/([^"]+)"')
        names = []
        for a in athletes:
            n = a.replace("-", " ").title()
            if n not in names:
                names.append(n)
        if names:
            rankings[current_heading] = names[:15]

    return rankings


# ── Formatters ─────────────────────────────────────────────────────────────

def _fmt_events(events: List[Dict[str, str]]) -> str:
    if not events:
        return f"{EMOJI['clock']}  No upcoming events found — check back soon!"

    lines = [f"{EMOJI['octagon']}  **Upcoming UFC Events**\n"]
    for i, ev in enumerate(events[:8], 1):
        lines.append(f"**{i}.** {ev['name']}")
        lines.append(f"    {EMOJI['info']}  `!ufc card {ev['slug']}`")
    lines.append(f"\n{EMOJI['fist']}  Use `!ufc card <slug>` for the full fight card.")
    return "\n".join(lines)


def _fmt_event_detail(info: Dict[str, Any]) -> str:
    lines = []
    name = info.get("name", "UFC Event")
    lines.append(f"{EMOJI['octagon']}  **{name}**")

    if info.get("date"):
        lines.append(f"{EMOJI['calendar']}  {info['date']}")
    if info.get("venue"):
        lines.append(f"{EMOJI['pin']}  {info['venue']}")

    fights = info.get("fights", [])
    if fights:
        lines.append(f"\n{EMOJI['vs']}  **Fight Card** ({len(fights)} bouts)\n")
        for i, f in enumerate(fights, 1):
            wc = f""" — *{f['weight_class']}*""" if f.get("weight_class") else ""
            tag = f"{EMOJI['trophy']} " if i <= 1 else ""
            lines.append(f"{tag}**{i}.** {f['red']}  vs  {f['blue']}{wc}")
    else:
        lines.append(f"\n{EMOJI['info']}  Fight card details not yet available.")

    return "\n".join(lines)


def _fmt_fighter(info: Dict[str, Any]) -> str:
    if not info.get("name"):
        return f"{EMOJI['info']}  Could not find that fighter. Try the full name as it appears on ufc.com."

    lines = []
    name = info["name"]
    nick = f' "{info["nickname"]}"' if info.get("nickname") else ""
    lines.append(f"{EMOJI['star']}  **{name}**{nick}")

    if info.get("record"):
        lines.append(f"{EMOJI['fist']}  Record: **{info['record']}**")
    if info.get("division"):
        lines.append(f"{EMOJI['belt']}  Division: {info['division']}")

    # Physical
    phys_parts = []
    for key, label in [("age", "Age"), ("height", "Ht"), ("weight", "Wt"), ("reach", "Reach")]:
        if info.get(key):
            phys_parts.append(f"{label}: {info[key]}")
    if phys_parts:
        lines.append(f"{EMOJI['chart']}  {' | '.join(phys_parts)}")

    # Win methods
    methods = []
    for key, label in [("wins_ko_tko", "KO/TKO"), ("wins_sub", "SUB"), ("wins_dec", "DEC")]:
        if info.get(key):
            methods.append(f"{label}: {info[key]}")
    if methods:
        lines.append(f"{EMOJI['skull']}  Win Methods — {' | '.join(methods)}")

    # Performance
    perf_parts = []
    if info.get("striking_accuracy"):
        perf_parts.append(f"Str. Acc: {info['striking_accuracy']}")
    if info.get("sig_str_landed_pm"):
        perf_parts.append(f"SLpM: {info['sig_str_landed_pm']}")
    if info.get("takedown_accuracy"):
        perf_parts.append(f"TD Acc: {info['takedown_accuracy']}")
    if info.get("takedown_avg"):
        perf_parts.append(f"TD Avg: {info['takedown_avg']}")
    if perf_parts:
        lines.append(f"{EMOJI['fire']}  {' | '.join(perf_parts)}")

    return "\n".join(lines)


def _fmt_rankings(rankings: Dict[str, List[str]]) -> str:
    if not rankings:
        return f"{EMOJI['info']}  Could not load rankings right now."

    lines = [f"{EMOJI['trophy']}  **UFC Rankings**\n"]
    count = 0
    for category, names in rankings.items():
        if count >= 3:
            break
        lines.append(f"**{category}**")
        for i, name in enumerate(names[:10], 1):
            prefix = f"{EMOJI['trophy']} C" if i == 1 else str(i - 1)
            lines.append(f"  {prefix}. {name}")
        lines.append("")
        count += 1

    lines.append(f"{EMOJI['info']}  Showing top divisions. Full rankings at ufc.com/rankings")
    return "\n".join(lines)


def _fmt_countdown(events: List[Dict[str, str]]) -> str:
    if not events:
        return f"{EMOJI['clock']}  No upcoming events found."
    ev = events[0]
    return (
        f"{EMOJI['clock']}  **Next UFC Event**\n"
        f"{EMOJI['octagon']}  **{ev['name']}**\n"
        f"{EMOJI['info']}  `!ufc card {ev['slug']}` for the full card\n"
        f"{EMOJI['tv']}  Check ufc.com for broadcast times"
    )


# ── Command Router ─────────────────────────────────────────────────────────

def _send(ctx: Context, channel_id: str, content: str) -> None:
    """Send a message, truncating if it exceeds Discord's limit."""
    if len(content) > 1950:
        content = content[:1950] + "\n…(truncated)"
    ctx.discord.send_message(channel_id=channel_id, content=content)


def _handle_command(ctx: Context, channel_id: str, args: str) -> None:
    """Route a !ufc command to the right handler."""
    args = args.strip()
    cmd = args.split()[0].lower() if args else ""
    rest = args[len(cmd):].strip() if cmd else ""

    try:
        if cmd == "help" or args == "":
            # No subcommand or help → show next event for bare !ufc, help for !ufc help
            if args == "help":
                _send(ctx, channel_id, HELP_TEXT)
                return
            # Bare !ufc → show next upcoming event quick view
            html = _fetch_page(ctx, EVENTS_URL)
            if html:
                events = _parse_upcoming_events(html)
                _send(ctx, channel_id, _fmt_countdown(events))
            else:
                _send(ctx, channel_id, f"{EMOJI['info']}  Couldn't reach ufc.com right now. Try again shortly!")
            return

        if cmd == "events":
            html = _fetch_page(ctx, EVENTS_URL)
            if html:
                events = _parse_upcoming_events(html)
                _send(ctx, channel_id, _fmt_events(events))
            else:
                _send(ctx, channel_id, f"{EMOJI['info']}  Couldn't reach ufc.com right now.")
            return

        if cmd == "card":
            if not rest:
                _send(ctx, channel_id, f"{EMOJI['info']}  Usage: `!ufc card <event-slug>`\nExample: `!ufc card ufc-fight-night-march-14-2026`")
                return
            slug = rest.strip().strip("/")
            url = f"{UFC_BASE}/event/{slug}"
            html = _fetch_page(ctx, url)
            if html:
                info = _parse_event_detail(html)
                _send(ctx, channel_id, _fmt_event_detail(info))
            else:
                _send(ctx, channel_id, f"{EMOJI['info']}  Could not load that event. Double-check the slug.")
            return

        if cmd == "fighter":
            if not rest:
                _send(ctx, channel_id, f"{EMOJI['info']}  Usage: `!ufc fighter <name>`\nExample: `!ufc fighter Jon Jones`")
                return
            # Convert name to URL slug: "Jon Jones" -> "jon-jones"
            slug = rest.lower().strip().replace(" ", "-")
            slug = re.sub(r"[^a-z0-9\-]", "", slug)
            url = f"{UFC_BASE}/athlete/{slug}"
            html = _fetch_page(ctx, url)
            if html:
                info = _parse_fighter(html)
                _send(ctx, channel_id, _fmt_fighter(info))
            else:
                _send(ctx, channel_id, f"{EMOJI['info']}  Could not find **{rest}**. Try the full name as shown on ufc.com.")
            return

        if cmd == "rankings":
            html = _fetch_page(ctx, RANKINGS_URL)
            if html:
                rankings = _parse_rankings(html)
                _send(ctx, channel_id, _fmt_rankings(rankings))
            else:
                _send(ctx, channel_id, f"{EMOJI['info']}  Couldn't load rankings right now.")
            return

        if cmd == "countdown":
            html = _fetch_page(ctx, EVENTS_URL)
            if html:
                events = _parse_upcoming_events(html)
                _send(ctx, channel_id, _fmt_countdown(events))
            else:
                _send(ctx, channel_id, f"{EMOJI['info']}  Couldn't reach ufc.com right now.")
            return

        # Unknown subcommand
        _send(ctx, channel_id, f"{EMOJI['info']}  Unknown command `!ufc {cmd}`. Use `!ufc help` to see all commands.")

    except Exception as e:
        ctx.log(f"Command error (!ufc {args}): {e}", level="error")
        _send(ctx, channel_id, f"{EMOJI['info']}  Something went wrong. Try again in a moment!")


# ── Event Handlers ─────────────────────────────────────────────────────────

@plugin.on_ready
def ready(ctx: Context):
    ctx.log("OcktaClock v1.0.0 loaded — UFC tracker ready! 🥊")


@plugin.on_event("message_create")
def on_message(ctx: Context, event: dict):
    content = event.get("content", "").strip()
    channel_id = event.get("channel_id", "")

    if not content or not channel_id:
        return

    lower = content.lower()

    # Primary trigger: !ufc
    if lower.startswith("!ufc"):
        args = content[4:].strip()
        _handle_command(ctx, channel_id, args)
        return

    # Alias trigger: !octaclock
    if lower.startswith("!octaclock"):
        args = content[10:].strip()
        if not args:
            args = "help"
        _handle_command(ctx, channel_id, args)
        return


# ── Entrypoint ─────────────────────────────────────────────────────────────

plugin.run()
