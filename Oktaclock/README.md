# 🥊 OcktaClock v2.1 — UFC Tracker & Notification Engine

Multi-source combat sports plugin for **MMO Maid** with automatic fallback, full diagnostics, and event notifications.

## What Changed in v2.1 (the fix)

v2.0 returned `HTTP 0` / null because:
1. **ufc.com is a JS SPA** — a plain GET returns an empty shell, not actual event data
2. **Cloudflare bot protection** blocks naive User-Agent strings
3. **No diagnostics** — the plugin was blind to what the proxy actually returned

v2.1 fixes all of this with:
- **3 data sources** with automatic fallback (UFC JSON API → TheSportsDB → HTML)
- **Full response diagnostics** logged on every failure (status, body length, response keys, content-type)
- **Retry with rotating User-Agents** (4 browser-realistic UAs)
- **`!ufc diag` command** to test all sources live from Discord

## Data Source Priority

```
Source 1: ufc-data-api.ufc.com     (UFC's own JSON API — structured data, no JS)
Source 2: thesportsdb.com           (Free JSON API — no key required, very reliable)
Source 3: www.ufc.com               (HTML scraping — last resort, flaky due to JS SPA)
```

Each source has:
- Retry with exponential backoff (2 attempts per source)
- Rotating User-Agent headers
- Full response shape logged on failure
- Graceful null/empty/timeout handling
- Content validation (body length, key markers)

## Commands

| Command | Description |
|---------|-------------|
| `!ufc` | Countdown to next event |
| `!ufc events` | List upcoming events with dates |
| `!ufc card <slug>` | Full fight card (main + prelims) |
| `!ufc fighter <n>` | Fighter stats & record |
| `!ufc rankings` | P4P rankings |
| `!ufc countdown` | Detailed countdown |
| `!ufc notify on [dm]` | Subscribe to alerts |
| `!ufc notify off` | Unsubscribe |
| `!ufc tz -5` | Set timezone |
| `!ufc diag` | Test all data sources |
| `!ufc help` | All commands |

## Diagnostics

Run `!ufc diag` in Discord to get a live report:

```
🔧  OcktaClock Diagnostic — testing all sources...
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
✅  UFC Official API — 12 events (1.2s)
✅  TheSportsDB — 8 events (0.8s)
❌  UFC Website HTML — failed (3.1s)

📊  Cache: 12 events cached
🔔  Subs: 3 active subscribers
```

## Approved Domains

All must be listed in `plugin.json` for the MMO Maid sandbox proxy:

```
www.ufc.com, ufc.com, ufc-data-api.ufc.com,
d29dxerjsp82wz.cloudfront.net, www.thesportsdb.com, thesportsdb.com
```

## Required Capabilities

- `discord:send_message` — post responses & alerts
- `proxy:http` — fetch from all approved domains
- `storage:kv` — persist subs, timezone, cache, notify state

## File Structure

```
octaclock/
├── plugin.json      # Manifest with all 6 approved domains
├── __main__.py      # 1340 lines — all plugin logic
└── README.md        # This file
```
