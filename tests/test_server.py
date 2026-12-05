from __future__ import annotations

import base64
import json
import time
from datetime import date, timedelta
from typing import Any

import anyio
import pytest
import requests
from garmin_personal_api import (
    GarminPersonalApiClient,
    GarminPersonalApiError,
    PersonalApiAuthenticator,
)
from mcp.client import Client

from garmin_personal_mcp.server import GarminSession, _compact, build_server

BASE = "https://personal.connectapi.garmin.com"
TOKEN_URL = f"{BASE}/personalapitoken-service/personal-api/personal-api-key/token"


def make_jwt(exp: float) -> str:
    def enc(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{enc({'alg': 'none'})}.{enc({'exp': exp})}.sig"


def response(status: int, body: Any = None, *, text: str | None = None) -> requests.Response:
    r = requests.Response()
    r.status_code = status
    if text is not None:
        r._content = text.encode()
    elif body is None:
        r._content = b""
    else:
        r._content = json.dumps(body).encode()
    return r


class FakeHttp:
    """requests.Session stand-in that routes by URL prefix and records calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.get_queue: list[requests.Response | Exception] = []
        self.tokens: list[str] = []
        self.delays: list[float] = []

    def post(self, url: str, **kwargs: Any) -> requests.Response:
        self.calls.append(("POST", url, kwargs))
        assert url == TOKEN_URL
        token = make_jwt(time.time() + 24 * 3600)
        self.tokens.append(token)
        return response(200, text=token)

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        self.calls.append(("GET", url, kwargs))
        result = self.get_queue.pop(0) if self.get_queue else response(200, {"ok": True})
        if isinstance(result, Exception):
            raise result
        return result

    def close(self) -> None:
        pass


@pytest.fixture
def http() -> FakeHttp:
    return FakeHttp()


def make_server(http: FakeHttp, tmp_path, *, max_retries: int = 2):
    auth = PersonalApiAuthenticator(session=http, bearer_token_cache_file=tmp_path / "cache.json")
    session = GarminSession(
        authenticator=auth,
        key_resolver=lambda: "test-key",
        client_factory=lambda token: GarminPersonalApiClient(token, session=http),
        max_retries=max_retries,
        sleep=http.delays.append,
    )
    return build_server(session)


@pytest.fixture
def server(http: FakeHttp, tmp_path):
    return make_server(http, tmp_path)


def call(server, name: str, args: dict | None = None):
    """Call a tool through a real in-memory MCP client, as Claude would."""

    async def run():
        async with Client(server) as client:
            return await client.call_tool(name, args or {})

    return anyio.run(run)


def list_tools(server):
    async def run():
        async with Client(server) as client:
            return (await client.list_tools()).tools

    return anyio.run(run)


def payload(result) -> Any:
    assert not result.is_error, result.content
    return json.loads(result.content[0].text)


def error_text(result) -> str:
    assert result.is_error
    return " ".join(getattr(c, "text", "") for c in result.content)


def test_exchanges_key_then_uses_bearer(server, http):
    http.get_queue.append(response(200, {"measurementSystem": "metric", "nothing": None}))
    data = payload(call(server, "get_profile_settings"))
    assert data == {"measurementSystem": "metric"}  # nulls dropped
    post, get = http.calls
    assert post[0] == "POST" and post[2]["headers"]["Authorization"] == "ApiKey test-key"
    assert get[1] == f"{BASE}/userprofile-service/userprofile/settings"
    assert get[2]["headers"]["Authorization"] == f"Bearer {http.tokens[0]}"


def test_token_reused_across_calls(server, http):
    call(server, "get_heart_rate_zones")
    call(server, "get_heart_rate_zones")
    assert [c[0] for c in http.calls] == ["POST", "GET", "GET"]


def test_401_forces_one_token_refresh(server, http):
    http.get_queue += [response(401, text="expired"), response(200, {"hrv": 55})]
    data = payload(call(server, "get_hrv", {"date": "2026-12-01"}))
    assert data == {"hrv": 55}
    assert [c[0] for c in http.calls] == ["POST", "GET", "POST", "GET"]
    assert http.calls[-1][2]["headers"]["Authorization"] == f"Bearer {http.tokens[1]}"
    assert http.calls[-1][1] == f"{BASE}/hrv-service/hrv/2026-12-01"
    assert http.delays == []


def test_retries_transient_http_error(server, http):
    http.get_queue += [response(503, text="unavailable"), response(200, {"ok": True})]
    assert payload(call(server, "get_profile_settings")) == {"ok": True}
    assert [c[0] for c in http.calls].count("GET") == 2
    assert http.delays == [1.0]


def test_rate_limit_retries_twice(server, http):
    http.get_queue += [response(429), response(429), response(429)]
    msg = error_text(call(server, "get_profile_settings"))
    assert "rate-limiting" in msg
    assert [c[0] for c in http.calls].count("GET") == 3
    assert http.delays == [1.0, 2.0]


def test_not_found_is_not_retried(server, http):
    http.get_queue.append(response(404))
    msg = error_text(call(server, "get_profile_settings"))
    assert "HTTP 404" in msg
    assert [c[0] for c in http.calls].count("GET") == 1
    assert http.delays == []


def test_connection_error_retries(server, http):
    http.get_queue += [requests.ConnectionError("offline"), response(200, {"ok": True})]
    assert payload(call(server, "get_profile_settings")) == {"ok": True}
    assert [c[0] for c in http.calls].count("GET") == 2
    assert http.delays == [1.0]


def test_persistent_connection_error_is_translated(server, http):
    http.get_queue += [requests.ConnectionError("offline") for _ in range(3)]
    msg = error_text(call(server, "get_profile_settings"))
    assert "Could not reach Garmin" in msg and "ConnectionError" in msg
    assert [c[0] for c in http.calls].count("GET") == 3
    assert http.delays == [1.0, 2.0]


def test_timeout_is_not_retried(server, http):
    http.get_queue.append(requests.Timeout("slow"))
    msg = error_text(call(server, "get_profile_settings"))
    assert "did not respond in time" in msg
    assert [c[0] for c in http.calls].count("GET") == 1
    assert http.delays == []


def test_connect_timeout_is_not_retried(server, http):
    http.get_queue.append(requests.ConnectTimeout("connect timed out"))
    msg = error_text(call(server, "get_profile_settings"))
    assert "did not respond in time" in msg
    assert [c[0] for c in http.calls].count("GET") == 1
    assert http.delays == []


def test_zero_retries_reports_temporary_server_error(http, tmp_path):
    http.get_queue.append(response(503))
    srv = make_server(http, tmp_path, max_retries=0)
    msg = error_text(call(srv, "get_profile_settings"))
    assert "usually temporary" in msg
    assert [c[0] for c in http.calls].count("GET") == 1
    assert http.delays == []


def test_persistent_401_reports_key_problem(server, http):
    http.get_queue += [response(401), response(401)]
    msg = error_text(call(server, "get_hrv", {"date": "2026-12-01"}))
    assert "personalApiToken" in msg


def test_rejected_key_message(http, tmp_path):
    def bad_post(url, **kw):
        return response(401, text="invalid key")

    http.post = bad_post
    auth = PersonalApiAuthenticator(session=http, bearer_token_cache_file=tmp_path / "c.json")
    srv = build_server(GarminSession(authenticator=auth, key_resolver=lambda: "k"))
    msg = error_text(call(srv, "get_profile_settings"))
    assert "rejected the Personal API key" in msg and "test-key" not in msg


def test_missing_key_message(tmp_path):
    def no_key() -> str:
        raise GarminPersonalApiError("No personal API key was provided.")

    srv = build_server(GarminSession(key_resolver=no_key, authenticator=PersonalApiAuthenticator(
        bearer_token_cache_file=tmp_path / "c.json")))
    msg = error_text(call(srv, "get_profile_settings"))
    assert "connect-personal-api-key" in msg and "GARMIN_PERSONAL_API_KEY" in msg


def test_range_limits_enforced_before_calling_garmin(server, http):
    msg = error_text(call(server, "get_stress", {"start_date": "2026-01-01", "end_date": "2026-03-01"}))
    assert "at most 28 days" in msg
    msg = error_text(call(server, "get_sleep_summaries", {"start_date": "2026-02-01", "end_date": "2026-01-01"}))
    assert "after end_date" in msg
    msg = error_text(call(server, "get_sleep", {"date": "01/12/2026"}))
    assert "YYYY-MM-DD" in msg
    assert http.calls == []


def test_default_range_is_last_7_days(server, http):
    call(server, "get_sleep_summaries")
    params = http.calls[-1][2]["params"]
    today = date.today()
    assert params == {"startDate": (today - timedelta(days=6)).isoformat(), "endDate": today.isoformat()}


def test_search_activities_params_and_list_wrapping(server, http):
    http.get_queue.append(response(200, [{"activityId": 1, "x": None}, {"activityId": 2}]))
    data = payload(call(server, "search_activities", {
        "start_date": "2026-11-01", "activity_type": "running", "search": "park", "limit": 5,
    }))
    assert data == {"items": [{"activityId": 1}, {"activityId": 2}], "count": 2}
    assert http.calls[-1][1] == f"{BASE}/activitylist-service/activities/search/activities"
    assert http.calls[-1][2]["params"] == {
        "start": 0, "limit": 5, "sortOrder": "desc", "startDate": "2026-11-01",
        "activityType": "running", "search": "park",
    }


def test_download_activity_file(server, http, tmp_path, monkeypatch):
    monkeypatch.setenv("GARMIN_MCP_DOWNLOAD_DIR", str(tmp_path / "dl"))
    zipped = response(200)
    zipped._content = b"PK\x03\x04fake"
    http.get_queue.append(zipped)
    data = payload(call(server, "download_activity_file", {"activity_id": 42}))
    assert data["saved_to"].endswith("activity_42.zip") and data["bytes"] == 8
    assert (tmp_path / "dl" / "activity_42.zip").read_bytes() == b"PK\x03\x04fake"
    http.get_queue.append(zipped)
    assert "already exists" in error_text(call(server, "download_activity_file", {"activity_id": 42}))


def test_api_get_rejects_other_hosts(server, http):
    assert "path must be" in error_text(call(server, "api_get", {"path": "https://evil.example/x"}))
    payload(call(server, "api_get", {"path": "/usersummary-service/usersummary/daily",
                                     "params": {"calendarDate": "2026-12-01"}}))
    assert http.calls[-1][1].startswith(BASE + "/usersummary-service")


def test_empty_response(server, http):
    http.get_queue.append(response(200))
    assert payload(call(server, "get_spo2", {"date": "yesterday"})) == {"result": "No data returned for this request."}


def test_all_tools_listed_and_read_only_except_download(server):
    tools = list_tools(server)
    names = {t.name for t in tools}
    assert len(names) == 26
    for t in tools:
        assert t.annotations.read_only_hint is (t.name != "download_activity_file")


def test_compact():
    assert _compact({"a": None, "b": [], "c": {"d": None}, "e": [1, {"f": None}], "g": 0}) == {"e": [1, {}], "g": 0}


def test_env_file_loading(tmp_path, monkeypatch):
    from garmin_personal_mcp.server import _configure_environment

    for name in ("GARMIN_PERSONAL_API_KEY", "GARMIN_API_KEY", "GARMIN_MCP_ENV_FILE", "OTHER"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    env.write_text('# comment\nexport GARMIN_API_KEY="abc 123"\nOTHER=x # note\n\nBAD LINE\n')
    monkeypatch.chdir(tmp_path)
    _configure_environment()
    import os

    assert os.environ["GARMIN_PERSONAL_API_KEY"] == "abc 123"
    assert os.environ["OTHER"] == "x"


def test_env_file_does_not_override(tmp_path, monkeypatch):
    from garmin_personal_mcp.server import load_env_file

    monkeypatch.setenv("GARMIN_PERSONAL_API_KEY", "from-env")
    f = tmp_path / "x.env"
    f.write_text("GARMIN_PERSONAL_API_KEY=from-file\n")
    assert load_env_file(f) == []
