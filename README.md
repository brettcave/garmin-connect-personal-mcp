# garmin-personal-mcp

An MCP server that gives Claude read access to **your own** Garmin Connect
data through Garmin's official
[Personal API](https://developer.garmin.com/gc-developer-program/personal/personal-api/).
It's built on Garmin's own client library,
[`garmin-connect-personal-api-python`](https://github.com/garmin/connect-personal-api-python),
which exchanges your Personal API key for a 24-hour bearer token and caches it.

The Personal API is read-only. You can read activities, sleep, HRV, Body Battery
and similar data, but you can't create workouts or send anything to your watch.

## 1. Create a Personal API key

1. Sign in to Garmin Connect on the web and open
   <https://connect.garmin.com/app/settings/personalApiToken>.
2. Select **Create Key**, accept the terms, choose an expiry (30 days to 1 year)
   and select **Create**.
3. Copy the key now. Garmin shows it only once.

## 2. Store the key (pick one)

**`.env` in the project folder.** Copy `.env.example` to `.env` and set
`GARMIN_PERSONAL_API_KEY=...` (`GARMIN_API_KEY` is accepted too). The server
loads `.env` from its working directory, or from the path in
`GARMIN_MCP_ENV_FILE`. Existing environment variables win. `.env` is
git-ignored; keep it that way and `chmod 600 .env`.

**Key file.** The server finds it automatically:

```bash
mkdir -p ~/.config/garmin
```

```bash
read -rs -p "Garmin Personal API key: " KEY && printf '%s' "$KEY" > ~/.config/garmin/connect-personal-api-key && unset KEY && echo
```

```bash
chmod 600 ~/.config/garmin/connect-personal-api-key
```

**Environment variable:** set `GARMIN_PERSONAL_API_KEY` in the MCP server's
`env` (see below). That puts the key in plain text in your Claude config file,
so the key file is safer.

The bearer token is cached at
`~/.config/garmin/connect-personal-api-bearer-token.json` (mode 600).

## 3. Install

You need [uv](https://docs.astral.sh/uv/) and Python 3.12 or newer (uv can
install Python for you).

**Run from the project folder (works with `.env`).** No install step; uv
creates the virtual environment on first run:

```bash
claude mcp add --scope user garmin -- uv run --directory /path/to/garmin-personal-mcp garmin-personal-mcp
```

On Windows with the project in WSL, Claude Desktop can launch it through
`wsl.exe`:

```json
{
  "mcpServers": {
    "garmin": {
      "command": "wsl.exe",
      "args": ["bash", "-lc", "uv run --directory ~/code/garmin-mcp garmin-personal-mcp"]
    }
  }
}
```

**Or install it as a tool** (then use the key file or an env var, since the
working directory isn't the project folder):

```bash
uv tool install /path/to/garmin-personal-mcp
```

This installs a `garmin-personal-mcp` command. Check where it went with
`which garmin-personal-mcp`.

## 4. Register with Claude

**Claude Code:**

```bash
claude mcp add --scope user garmin -- garmin-personal-mcp
```

**Claude Desktop:** add this to `claude_desktop_config.json` (Settings →
Developer → Edit Config). Use the full path from `which garmin-personal-mcp`,
because Desktop doesn't load your shell's PATH:

```json
{
  "mcpServers": {
    "garmin": {
      "command": "/Users/you/.local/bin/garmin-personal-mcp"
    }
  }
}
```

Restart Claude Desktop afterwards.

## Tools

| Tool | What it returns | Range limit |
|---|---|---|
| `search_activities` | Activities filtered by date, type, text; paged | 100 per page |
| `get_activity` | Full details and splits for one activity | |
| `get_activity_workouts` | Structured workouts in an activity | |
| `list_activity_types` | Valid activity type and subtype keys | |
| `download_activity_file` | Saves the original file (ZIP/FIT) to `~/Downloads/garmin-activities` | |
| `get_daily_summaries` | Steps, calories, stress, Body Battery, resting HR, intensity minutes | 1 year |
| `get_steps` / `get_stress` | Daily totals | 28 days |
| `get_body_battery` / `get_hydration` | Daily reports | 31 days |
| `get_sleep` | One night in detail (stages, score) | 1 day |
| `get_sleep_summaries` | Nightly summaries | 31 days |
| `get_hrv` / `get_hrv_summaries` | Overnight HRV and status | |
| `get_heart_rate` | All-day HR for one date | 1 day |
| `get_spo2` | Pulse ox and acclimation | 1 day |
| `get_vo2_max` / `get_fitness_age` | Fitness metrics | |
| `get_weight` / `get_weight_goals` | Weight and body composition | 364 days |
| `get_nutrition` | Food log for a date | 1 day |
| `get_wellness_activities` | Wellness activity summaries | |
| `get_menstrual_cycle` | Cycle summary or detailed day view | 1 day |
| `get_profile_settings` / `get_heart_rate_zones` | Profile and HR zones | |
| `api_get` | Any other GET path on the Personal API | |

Rate limits (HTTP 429), temporary server errors (5xx) and dropped connections
are retried twice with backoff before an error is reported.

Dates are `YYYY-MM-DD`; `today` and `yesterday` also work. Range tools default
to the last 7 days (30 for VO2 Max and weight). Null fields and empty lists are
removed from responses to save context.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `GARMIN_PERSONAL_API_KEY` | (unset) | API key, if you don't use the key file |
| `GARMIN_MCP_DOWNLOAD_DIR` | `~/Downloads/garmin-activities` | Where `download_activity_file` saves files |
| `GARMIN_PERSONAL_API_BASE_URL` | `https://personal.connectapi.garmin.com` | Use `https://personal.connectapi.garmin.cn` for Garmin China accounts |

## When the key expires

Garmin emails you about a week before. Create a new key, overwrite the key file,
and restart Claude. If calls fail with a "rejected the Personal API key" message,
that's the cause.

## Development

CI comes from the shared brettcave/CaVeAt workflows: tests on Python 3.12/3.13, plus lint on published PRs.

```bash
uv run --group dev pytest
```
