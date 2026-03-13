# 🥊 OcktaClock — UFC Tracker for MMO Maid

A Discord plugin that delivers live UFC event data directly to your server. Scrapes ufc.com in real-time for upcoming events, fight cards, fighter stats, and rankings.

## Commands

| Command | Description |
|---------|-------------|
| `!ufc` | Quick view of the next upcoming event |
| `!ufc events` | List upcoming UFC events |
| `!ufc card <slug>` | Full fight card for a specific event |
| `!ufc fighter <name>` | Fighter profile, record & stats |
| `!ufc rankings` | Current P4P and division rankings |
| `!ufc countdown` | Countdown to next event |
| `!ufc help` | Show all commands |
| `!octaclock` | Alias — shows help |

## How It Works

OcktaClock uses the MMO Maid SDK's HTTP proxy to scrape pages directly from **ufc.com** — no third-party API keys needed. All data is parsed on-the-fly from the official UFC website.

### Event Slugs

When you run `!ufc events`, each event shows its slug. Copy that slug into `!ufc card <slug>` to see the full fight card. For example:

```
!ufc card ufc-fight-night-march-14-2026
```

### Fighter Lookups

Use the fighter's full name as it appears on ufc.com:

```
!ufc fighter Jon Jones
!ufc fighter Islam Makhachev
!ufc fighter Amanda Lemos
```

## Required Capabilities

- `discord:send_message` — Post responses to channels
- `proxy:http` — Fetch pages from ufc.com
- `storage:kv` — Cache data (optional, for future use)

## Approved Domains

- `www.ufc.com`
- `ufc.com`

## Installation

1. Place the `octaclock/` folder in your MMO Maid plugins directory.
2. Ensure the SDK (`mmo_maid_sdk`) is installed.
3. The plugin runner will auto-discover `plugin.json` and start `__main__.py`.

## File Structure

```
octaclock/
├── plugin.json      # Plugin manifest & capability declarations
├── __main__.py      # All plugin logic — commands, parsers, formatters
└── README.md        # This file
```
