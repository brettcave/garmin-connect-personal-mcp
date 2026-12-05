"""MCP server exposing your own Garmin Connect data through Garmin's Personal API.

Authentication uses Garmin's official ``garmin-connect-personal-api-python``
library: the Personal API key is read from ``GARMIN_PERSONAL_API_KEY`` or
``~/.config/garmin/connect-personal-api-key`` and exchanged for a 24-hour bearer
token, which the library caches in
``~/.config/garmin/connect-personal-api-bearer-token.json``.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from time import sleep as _sleep
from time import time
from typing import Any, TypeVar

import requests
from garmin_personal_api import (
    GarminPersonalApiClient,
    GarminPersonalApiError,
    HttpError,
    PersonalApiAuthenticator,
    resolve_api_key,
)
from garmin_personal_api.downloads import save_download
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

T = TypeVar("T")

KEY_PAGE = "https://connect.garmin.com/app/settings/personalApiToken"
DOWNLOAD_DIR_ENV_VAR = "GARMIN_MCP_DOWNLOAD_DIR"
DEFAULT_DOWNLOAD_DIR = Path("~/Downloads/garmin-activities")

# A cached client is replaced this many seconds before its token expires.
_TOKEN_REFRESH_WINDOW_SECONDS = 60 * 60

_LOGGER = logging.getLogger("garmin_personal_mcp")


# --------------------------------------------------------------------------- #
# Garmin access
# --------------------------------------------------------------------------- #


class GarminSession:
    """Lazily authenticate, reuse one client, and retry transient failures."""

    def __init__(
        self,
        *,
        authenticator: PersonalApiAuthenticator | None = None,
        key_resolver: Callable[[], str] = resolve_api_key,
        client_factory: Callable[[str], GarminPersonalApiClient] = GarminPersonalApiClient,
        clock: Callable[[], float] = time,
        max_retries: int = 2,
        sleep: Callable[[float], None] = _sleep,
    ) -> None:
        self._authenticator = authenticator
        self._key_resolver = key_resolver
        self._client_factory = client_factory
        self._clock = clock
        if max_retries < 0:
            raise ValueError("max_retries must be 0 or greater")
        self._max_retries = max_retries
        self._sleep = sleep
        self._client: GarminPersonalApiClient | None = None
        self._expires_at = 0.0

    def _get_client(self, *, force_refresh: bool = False) -> GarminPersonalApiClient:
        fresh = self._expires_at - self._clock() > _TOKEN_REFRESH_WINDOW_SECONDS
        if self._client is not None and fresh and not force_refresh:
            return self._client
        if self._authenticator is None:
            self._authenticator = PersonalApiAuthenticator()
        token = self._authenticator.obtain_token(self._key_resolver(), force_refresh=force_refresh)
        if self._client is None:
            self._client = self._client_factory(token.access_token)
        else:
            self._client.update_bearer_token(token.access_token)
        self._expires_at = token.expires_at
        return self._client

    def call(self, operation: Callable[[GarminPersonalApiClient], T]) -> T:
        """Run ``operation`` with an authenticated client, translating errors for the model."""
        retryable_statuses = {429, 500, 502, 503, 504}
        for retry in range(self._max_retries + 1):
            try:
                try:
                    return operation(self._get_client())
                except HttpError as exc:
                    if exc.status_code != 401:
                        raise
                    # The token may have been revoked early; get a new one and try once more.
                    return operation(self._get_client(force_refresh=True))
            except HttpError as exc:
                if exc.status_code in retryable_statuses and retry < self._max_retries:
                    attempt = retry + 1
                    _LOGGER.warning("Retrying Garmin request (attempt %d) after HTTP %d", attempt, exc.status_code)
                    self._sleep(min(1.0 * 2 ** (attempt - 1), 8.0))
                    continue
                raise ToolError(_describe_http_error(exc)) from exc
            except requests.Timeout as exc:
                raise ToolError(
                    "Garmin did not respond in time. Check the network connection and try again."
                ) from exc
            except requests.ConnectionError as exc:
                if retry < self._max_retries:
                    attempt = retry + 1
                    _LOGGER.warning(
                        "Retrying Garmin request (attempt %d) after %s", attempt, type(exc).__name__
                    )
                    self._sleep(min(1.0 * 2 ** (attempt - 1), 8.0))
                    continue
                raise ToolError(
                    f"Could not reach Garmin ({type(exc).__name__}). "
                    "Check the network connection and try again."
                ) from exc
            except requests.RequestException as exc:
                raise ToolError(f"Request to Garmin failed ({type(exc).__name__}).") from exc
            except GarminPersonalApiError as exc:
                raise ToolError(_describe_library_error(exc)) from exc
        raise AssertionError("unreachable")


def _describe_http_error(exc: HttpError) -> str:
    path = re.sub(r"^https?://[^/]+", "", exc.url)
    body = exc.response_text.strip()[:500]
    is_token_call = exc.method == "POST"
    if exc.status_code in (401, 403) and is_token_call:
        return (
            f"Garmin rejected the Personal API key (HTTP {exc.status_code}). It may have expired "
            f"or been deleted. Create a new key at {KEY_PAGE} and update your key file or "
            "GARMIN_PERSONAL_API_KEY."
        )
    if exc.status_code == 401:
        return (
            "Garmin rejected the access token even after requesting a fresh one (HTTP 401). "
            f"Check that your Personal API key is still active at {KEY_PAGE}."
        )
    if exc.status_code == 403:
        return f"Garmin denied access to {path} (HTTP 403). {body}".strip()
    if exc.status_code == 404:
        return f"Garmin found nothing at {path} (HTTP 404). {body}".strip()
    if exc.status_code == 429:
        return "Garmin is rate-limiting requests (HTTP 429). Wait a while and try again."
    if exc.status_code >= 500:
        return (
            f"Garmin's servers returned HTTP {exc.status_code} for {path}. "
            "This is usually temporary; try again in a few minutes."
        )
    if exc.status_code == 400:
        return f"Garmin rejected the request to {path} (HTTP 400): {body}"
    return f"Garmin returned HTTP {exc.status_code} for {path}. {body}".strip()


def _describe_library_error(exc: GarminPersonalApiError) -> str:
    message = str(exc)
    if "No personal API key" in message or "does not exist" in message or "empty" in message:
        return (
            f"{message} Create a key at {KEY_PAGE}, then either save it (only the key) to "
            "~/.config/garmin/connect-personal-api-key with permissions 600, or set "
            "GARMIN_PERSONAL_API_KEY in this MCP server's environment."
        )
    return message


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _parse_date(value: str | None, default: date, name: str) -> date:
    if value is None or value == "":
        return default
    text = value.strip().lower()
    if text == "today":
        return date.today()
    if text == "yesterday":
        return date.today() - timedelta(days=1)
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ToolError(f"{name} must be a date in YYYY-MM-DD format, got {value!r}.") from exc


def _date_range(
    start_date: str | None,
    end_date: str | None,
    *,
    max_days: int | None,
    default_days: int = 7,
) -> tuple[date, date]:
    """Resolve an inclusive date range, defaulting to the last ``default_days`` days."""
    end = _parse_date(end_date, date.today(), "end_date")
    start = _parse_date(start_date, end - timedelta(days=default_days - 1), "start_date")
    if start > end:
        raise ToolError(f"start_date {start} is after end_date {end}.")
    days = (end - start).days + 1
    if max_days is not None and days > max_days:
        raise ToolError(
            f"This endpoint allows at most {max_days} days per request; {start}..{end} is "
            f"{days} days. Split the range into smaller requests."
        )
    return start, end


def _compact(value: Any) -> Any:
    """Drop null values and empty containers to keep responses small."""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            item = _compact(item)
            if item is None or item == {} or item == []:
                continue
            out[key] = item
        return out
    if isinstance(value, list):
        return [_compact(item) for item in value]
    return value


def _result(value: Any) -> Any:
    compacted = _compact(value)
    if compacted is None or compacted == {} or compacted == []:
        return {"result": "No data returned for this request."}
    if isinstance(compacted, list):
        # Structured tool output must be an object.
        return {"items": compacted, "count": len(compacted)}
    return compacted


# --------------------------------------------------------------------------- #
# Server and tools
# --------------------------------------------------------------------------- #

INSTRUCTIONS = """\
Read-only access to the user's own Garmin Connect data (activities, sleep, HRV,
Body Battery, stress, heart rate, steps, VO2 Max, weight, nutrition and more)
through Garmin's official Personal API. Dates are YYYY-MM-DD in the user's local
calendar; most range tools default to the last 7 days. Several endpoints cap the
range per request (noted in each tool), so split long periods into chunks.
Null fields and empty lists are removed from responses. Personal API access is
read-only: it cannot create workouts or send anything to the watch.
"""

READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True)
WRITE_LOCAL = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)


def build_server(garmin: GarminSession | None = None) -> MCPServer:
    """Create the MCP server; ``garmin`` can be injected for testing."""
    g = garmin or GarminSession()
    mcp = MCPServer("garmin-personal", instructions=INSTRUCTIONS, version="0.1.0")

    # ---- Profile ---------------------------------------------------------- #

    @mcp.tool(annotations=READ)
    def get_profile_settings() -> dict:
        """Get the user's Garmin profile settings (units, measurement system, birth date,
        height, weight, sleep times, etc.)."""
        return _result(g.call(lambda c: c.get_user_profile_settings()))

    @mcp.tool(annotations=READ)
    def get_heart_rate_zones() -> dict:
        """Get the user's configured heart rate zones."""
        return _result(g.call(lambda c: c.get_heart_rate_zones()))

    # ---- Activities ------------------------------------------------------- #

    @mcp.tool(annotations=READ)
    def search_activities(
        start_date: str | None = None,
        end_date: str | None = None,
        activity_type: str | None = None,
        activity_sub_type: str | None = None,
        search: str | None = None,
        limit: int = 20,
        start: int = 0,
        sort_by: str | None = None,
        sort_order: str = "desc",
    ) -> dict:
        """Search recorded activities (runs, rides, swims, strength, etc.), newest first.

        Args:
            start_date: Earliest local start date, YYYY-MM-DD (optional).
            end_date: Latest local start date, YYYY-MM-DD (optional).
            activity_type: Parent type key such as "running", "cycling", "swimming".
                Use list_activity_types to see valid keys.
            activity_sub_type: Subtype key such as "trail_running" (optional).
            search: Text to match in activity names and descriptions (optional).
            limit: Number of activities to return, 1-100 (default 20).
            start: Zero-based offset for paging (default 0).
            sort_by: Field to sort by, e.g. "distance" or "duration" (default start time).
            sort_order: "asc" or "desc" (default "desc").
        """
        if not 1 <= limit <= 100:
            raise ToolError("limit must be between 1 and 100.")
        if start < 0:
            raise ToolError("start must be 0 or greater.")
        params: dict[str, Any] = {"start": start, "limit": limit, "sortOrder": sort_order}
        if start_date:
            params["startDate"] = _parse_date(start_date, date.today(), "start_date").isoformat()
        if end_date:
            params["endDate"] = _parse_date(end_date, date.today(), "end_date").isoformat()
        optional = {
            "activityType": activity_type,
            "activitySubType": activity_sub_type,
            "search": search,
            "sortBy": sort_by,
        }
        params.update({k: v for k, v in optional.items() if v})
        return _result(
            g.call(lambda c: c.get("/activitylist-service/activities/search/activities", params=params))
        )

    @mcp.tool(annotations=READ)
    def get_activity(activity_id: int) -> dict:
        """Get full details for one activity: summary, metadata, measurements and splits."""
        return _result(g.call(lambda c: c.get_activity(activity_id)))

    @mcp.tool(annotations=READ)
    def get_activity_workouts(activity_id: int) -> dict:
        """Get the structured workouts performed during an activity."""
        return _result(g.call(lambda c: c.get_activity_workouts(activity_id)))

    @mcp.tool(annotations=READ)
    def list_activity_types() -> dict:
        """List all activity type keys (parent types and subtypes) for search_activities."""
        return _result(g.call(lambda c: c.get_activity_types()))

    @mcp.tool(annotations=WRITE_LOCAL)
    def download_activity_file(activity_id: int, overwrite: bool = False) -> dict:
        """Download an activity's original file (a ZIP, usually containing a .fit file) to
        the user's computer and return the saved path. Saves to GARMIN_MCP_DOWNLOAD_DIR,
        default ~/Downloads/garmin-activities."""
        if activity_id <= 0:
            raise ToolError("activity_id must be a positive integer.")
        content = g.call(lambda c: c.download_activity(activity_id))
        directory = Path(os.environ.get(DOWNLOAD_DIR_ENV_VAR) or DEFAULT_DOWNLOAD_DIR).expanduser()
        directory.mkdir(parents=True, exist_ok=True)
        try:
            path = save_download(content, directory / f"activity_{activity_id}.zip", overwrite=overwrite)
        except GarminPersonalApiError as exc:
            raise ToolError(str(exc)) from exc
        return {"saved_to": str(path), "bytes": len(content)}

    # ---- Daily summaries & wellness -------------------------------------- #

    @mcp.tool(annotations=READ)
    def get_daily_summaries(start_date: str | None = None, end_date: str | None = None) -> dict:
        """Get daily wellness summaries (steps, calories, distance, stress, Body Battery,
        resting HR, intensity minutes, floors, etc.) for a date range of up to 1 year.
        Defaults to the last 7 days. Use the same date for a single day."""
        start, end = _date_range(start_date, end_date, max_days=366)
        return _result(g.call(lambda c: c.get_daily_summaries(start, end)))

    @mcp.tool(annotations=READ)
    def get_steps(start_date: str | None = None, end_date: str | None = None) -> dict:
        """Get daily step totals and goals for up to 28 days (default last 7 days)."""
        start, end = _date_range(start_date, end_date, max_days=28)
        return _result(g.call(lambda c: c.get_daily_steps(start, end)))

    @mcp.tool(annotations=READ)
    def get_stress(start_date: str | None = None, end_date: str | None = None) -> dict:
        """Get daily stress levels for up to 28 days (default last 7 days)."""
        start, end = _date_range(start_date, end_date, max_days=28)
        return _result(g.call(lambda c: c.get_daily_stress(start, end)))

    @mcp.tool(annotations=READ)
    def get_body_battery(
        start_date: str | None = None,
        end_date: str | None = None,
        chunks: int | None = None,
    ) -> dict:
        """Get daily Body Battery reports for up to 31 days (default last 7 days).

        Args:
            chunks: Optional number of intervals to split each day into; the response
                then includes the low and high Body Battery for each interval.
        """
        start, end = _date_range(start_date, end_date, max_days=31)
        if chunks is not None and chunks < 1:
            raise ToolError("chunks must be 1 or greater.")
        return _result(g.call(lambda c: c.get_daily_body_battery(start, end, chunks=chunks)))

    @mcp.tool(annotations=READ)
    def get_hydration(start_date: str | None = None, end_date: str | None = None) -> dict:
        """Get daily hydration intake for up to 31 days (default last 7 days)."""
        start, end = _date_range(start_date, end_date, max_days=31)
        return _result(g.call(lambda c: c.get_daily_hydration(start, end)))

    @mcp.tool(annotations=READ)
    def get_wellness_activities(start_date: str | None = None, end_date: str | None = None) -> dict:
        """Get wellness activity summaries (auto-detected moves etc.) for a date range
        (default last 7 days)."""
        start, end = _date_range(start_date, end_date, max_days=None)
        return _result(g.call(lambda c: c.get_wellness_activity_summaries(start, end)))

    # ---- Sleep ----------------------------------------------------------- #

    @mcp.tool(annotations=READ)
    def get_sleep(date: str | None = None) -> dict:
        """Get detailed sleep for one night: stages, score, timings, and related HR, SpO2,
        respiration and stress. The date is the morning you woke up (default today)."""
        day = _parse_date(date, _today(), "date")
        return _result(g.call(lambda c: c.get_daily_sleep(day)))

    @mcp.tool(annotations=READ)
    def get_sleep_summaries(start_date: str | None = None, end_date: str | None = None) -> dict:
        """Get nightly sleep summaries for up to 31 days (default last 7 days)."""
        start, end = _date_range(start_date, end_date, max_days=31)
        return _result(g.call(lambda c: c.get_daily_sleep_summaries(start, end)))

    # ---- Heart ----------------------------------------------------------- #

    @mcp.tool(annotations=READ)
    def get_hrv(date: str | None = None) -> dict:
        """Get overnight heart rate variability (HRV) summary and readings for one date
        (default today)."""
        day = _parse_date(date, _today(), "date")
        return _result(g.call(lambda c: c.get_daily_hrv(day)))

    @mcp.tool(annotations=READ)
    def get_hrv_summaries(start_date: str | None = None, end_date: str | None = None) -> dict:
        """Get daily HRV summaries (nightly average, baseline, status) for a date range
        (default last 7 days)."""
        start, end = _date_range(start_date, end_date, max_days=None)
        return _result(g.call(lambda c: c.get_daily_hrv_summaries(start, end)))

    @mcp.tool(annotations=READ)
    def get_heart_rate(date: str | None = None) -> dict:
        """Get all-day heart rate for one date: resting, min, max and the time series
        (default today)."""
        day = _parse_date(date, _today(), "date")
        return _result(g.call(lambda c: c.get_daily_heart_rate(day)))

    @mcp.tool(annotations=READ)
    def get_spo2(date: str | None = None) -> dict:
        """Get pulse ox (SpO2) readings and altitude acclimation for one date (default today)."""
        day = _parse_date(date, _today(), "date")
        return _result(g.call(lambda c: c.get_daily_spo2(day)))

    # ---- Fitness metrics ------------------------------------------------- #

    @mcp.tool(annotations=READ)
    def get_vo2_max(
        start_date: str | None = None,
        end_date: str | None = None,
        sport: list[str] | None = None,
    ) -> dict:
        """Get daily VO2 Max estimates for a date range (default last 30 days).

        Args:
            sport: Optional FIT sport names to filter by, e.g. ["RUNNING"] or ["CYCLING"].
        """
        start, end = _date_range(start_date, end_date, max_days=None, default_days=30)
        return _result(g.call(lambda c: c.get_daily_vo2_max(start, end, sport=sport)))

    @mcp.tool(annotations=READ)
    def get_fitness_age(date: str | None = None) -> dict:
        """Get the latest Fitness Age as of a date (default today)."""
        day = _parse_date(date, _today(), "date")
        return _result(g.call(lambda c: c.get_fitness_age(day)))

    # ---- Body & nutrition ------------------------------------------------ #

    @mcp.tool(annotations=READ)
    def get_weight(start_date: str | None = None, end_date: str | None = None) -> dict:
        """Get weight and body composition entries for up to 364 days (default last 30 days)."""
        start, end = _date_range(start_date, end_date, max_days=364, default_days=30)
        return _result(g.call(lambda c: c.get_weight_measurements(start, end)))

    @mcp.tool(annotations=READ)
    def get_weight_goals(start_date: str | None = None, end_date: str | None = None) -> dict:
        """Get the user's weight goals in effect over a date range (default last 30 days)."""
        start, end = _date_range(start_date, end_date, max_days=None, default_days=30)
        return _result(g.call(lambda c: c.get_effective_weight_goals(start, end)))

    @mcp.tool(annotations=READ)
    def get_nutrition(date: str | None = None) -> dict:
        """Get the food log and nutrition totals/goals for one date (default today)."""
        day = _parse_date(date, _today(), "date")
        return _result(g.call(lambda c: c.get_daily_food_logs(day)))

    @mcp.tool(annotations=READ)
    def get_menstrual_cycle(date: str | None = None, detailed: bool = False) -> dict:
        """Get menstrual cycle tracking for a date (default today). Set detailed=true for
        the full day view (logged symptoms, predictions)."""
        day = _parse_date(date, _today(), "date")
        if detailed:
            return _result(g.call(lambda c: c.get_menstrual_cycle_day_view(day, _today())))
        return _result(g.call(lambda c: c.get_menstrual_cycle_summary(day)))

    # ---- Escape hatch ---------------------------------------------------- #

    @mcp.tool(annotations=READ)
    def api_get(path: str, params: dict[str, str] | None = None) -> dict:
        """Call any GET endpoint of the Garmin Personal API directly, for data the other
        tools don't cover. ``path`` is relative to https://personal.connectapi.garmin.com,
        e.g. "/usersummary-service/usersummary/daily" with params {"calendarDate":
        "2026-12-01"}. See Garmin's Personal API Swagger docs for available paths."""
        if not path.startswith("/") or "://" in path or ".." in path:
            raise ToolError('path must be an API path starting with "/", e.g. "/hrv-service/hrv/2026-12-01".')
        return _result(g.call(lambda c: c.get(path, params=params)))

    return mcp


def _today() -> date:
    return date.today()


ENV_FILE_ENV_VAR = "GARMIN_MCP_ENV_FILE"
_KEY_ALIASES = ("GARMIN_API_KEY", "GARMIN_PERSONAL_API_TOKEN")


def load_env_file(path: Path) -> list[str]:
    """Load KEY=VALUE lines from ``path`` into os.environ without overriding existing
    variables. Returns the names that were set. Values are never logged."""
    loaded = []
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        name, _, value = line.partition("=")
        name, value = name.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if name and name not in os.environ:
            os.environ[name] = value
            loaded.append(name)
    return loaded


def _configure_environment() -> None:
    """Load .env (GARMIN_MCP_ENV_FILE, else ./.env) and accept common key-name aliases."""
    explicit = os.environ.get(ENV_FILE_ENV_VAR)
    env_file = Path(explicit).expanduser() if explicit else Path.cwd() / ".env"
    if env_file.is_file():
        names = load_env_file(env_file)
        _LOGGER.info("Loaded %s from %s", ", ".join(names) or "nothing", env_file)
    elif explicit:
        _LOGGER.warning("%s points to %s, which does not exist", ENV_FILE_ENV_VAR, env_file)
    if not os.environ.get("GARMIN_PERSONAL_API_KEY"):
        for alias in _KEY_ALIASES:
            if os.environ.get(alias):
                os.environ["GARMIN_PERSONAL_API_KEY"] = os.environ[alias]
                break


def main() -> None:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    _configure_environment()
    build_server().run()


if __name__ == "__main__":
    main()
