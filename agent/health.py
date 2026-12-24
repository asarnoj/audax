"""Google Health as a read-only window (docs/TRAINING.md): what the owner's tracker measured.

Three read-only scopes and nothing else: the engine refuses a token that can do more. The client itself refuses
every request that isn't a read of the owner's own data points, before it leaves the machine.

The refresh token is kept encrypted (Google's policy for health data asks for it): .env holds the encrypted token,
and the key lies in a file of its own. Set up once with `uv run python -m agent.health_auth`.

Only the chat uses this, when the owner asks (agent/training.py). Nothing read here is stored by the engine, and a
run's saved transcript leaves it out (agent/claude_gate.py).
"""

from __future__ import annotations

import asyncio
import os
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
from cryptography.fernet import Fernet, InvalidToken

from agent.mail import TOKEN_URL, ScopeError

HOST = "health.googleapis.com"
ROOT = "/v4/users/me/dataTypes/"
_SCOPE = "https://www.googleapis.com/auth/googlehealth."
SCOPES = {_SCOPE + s for s in ("activity_and_fitness.readonly", "health_metrics_and_measurements.readonly", "sleep.readonly")}
ENV = ("HEALTH_CLIENT_ID", "HEALTH_CLIENT_SECRET", "HEALTH_REFRESH_TOKEN")
SEALED = "enc:"
MAX_PAGES = 40
# How each kind of data is filtered on time; the rest are daily summaries, filtered on their date.
SESSION_TIME = {"sleep": "interval.civil_end_time", "exercise": "interval.civil_start_time"}


class NotARead(RuntimeError):
    pass


class KeyMissing(RuntimeError):
    pass


def key_file() -> Path:
    if path := os.getenv("HEALTH_KEY_FILE", "").strip():
        return Path(path).expanduser()
    home = os.getenv("AUDAX_HOME", "").strip()   # a friend's instance has a key of its own
    return Path(home) / "health.key" if home else Path.home() / ".config" / "audax" / "health.key"


def seal(token: str, key: bytes) -> str:
    return SEALED + Fernet(key).encrypt(token.encode()).decode()


def unseal(value: str, path: Path) -> str:
    if not value.startswith(SEALED):
        raise KeyMissing("HEALTH_REFRESH_TOKEN is not encrypted: run agent.health_auth again")
    try:
        return Fernet(path.read_bytes().strip()).decrypt(value.removeprefix(SEALED).encode()).decode()
    except (OSError, ValueError, InvalidToken) as e:
        raise KeyMissing(f"the key in {path} is missing or doesn't fit HEALTH_REFRESH_TOKEN") from e


class HealthReader:
    def __init__(self, client_id: str | None = None, client_secret: str | None = None, refresh_token: str | None = None,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.client_id = client_id or os.getenv("HEALTH_CLIENT_ID", "").strip()
        self.client_secret = client_secret or os.getenv("HEALTH_CLIENT_SECRET", "").strip()
        self._refresh = refresh_token   # tests; otherwise read and decrypted when first needed
        self._transport = transport     # tests
        self._access: str | None = None
        self._expires = 0.0

    @staticmethod
    def configured() -> bool:
        return all(os.getenv(k, "").strip() for k in ENV)

    async def _token(self) -> str:
        if self._access and time.time() < self._expires - 60:
            return self._access
        refresh = self._refresh or unseal(os.getenv("HEALTH_REFRESH_TOKEN", "").strip(), key_file())
        async with httpx.AsyncClient(timeout=20, transport=self._transport) as c:
            r = await c.post(TOKEN_URL, data={
                "client_id": self.client_id, "client_secret": self.client_secret,
                "refresh_token": refresh, "grant_type": "refresh_token",
            })
        r.raise_for_status()
        body = r.json()
        scopes = set(body.get("scope", "").split())
        if scopes != SCOPES:
            raise ScopeError(f"the Google Health token must have exactly the three read-only scopes, it has: {' '.join(sorted(scopes)) or 'none'}")
        self._access, self._expires = body["access_token"], time.time() + float(body.get("expires_in", 3600))
        return self._access

    async def ready(self) -> None:
        """Signed in, or the reason why not is raised."""
        await self._token()

    def _client(self) -> httpx.AsyncClient:
        async def reads_only(request: httpx.Request) -> None:
            path = request.url.path
            # rollUp is a read, sent as a POST because its question is a body
            read = request.method == "GET" or (request.method == "POST" and path.endswith("/dataPoints:rollUp"))
            if not read or request.url.scheme != "https" or request.url.host != HOST or not path.startswith(ROOT):
                raise NotARead(f"Google Health is read-only: refused {request.method} {request.url.host}{path}")

        return httpx.AsyncClient(base_url=f"https://{HOST}", timeout=40, transport=self._transport,
                                 event_hooks={"request": [reads_only]})

    async def _ask(self, c: httpx.AsyncClient, method: str, path: str, **kw) -> dict:
        for attempt in range(3):
            r = await c.request(method, path, headers={"Authorization": f"Bearer {await self._token()}"}, **kw)
            if r.status_code not in (429, 503, 504) or attempt == 2:
                break
            await asyncio.sleep(2 ** attempt)
        r.raise_for_status()
        return r.json()

    async def points(self, kind: str, start: date, end: date) -> list[dict]:
        """The data points of a kind from `start` up to but not including `end`, in the owner's local days. Reconciled:
        the same night or workout from two sources comes once."""
        field = f"{kind.replace('-', '_')}.{SESSION_TIME.get(kind, 'date')}"
        params = {"filter": f'{field} >= "{start}" AND {field} < "{end}"', "pageSize": 25 if kind in SESSION_TIME else 1000}
        out: list[dict] = []
        async with self._client() as c:
            for _ in range(MAX_PAGES):
                body = await self._ask(c, "GET", f"{ROOT}{kind}/dataPoints:reconcile", params=params)
                out += body.get("dataPoints", [])
                if not body.get("nextPageToken"):
                    break
                params = {**params, "pageToken": body["nextPageToken"]}
        name = _camel(kind)
        return [p[name] for p in out if name in p]

    async def pulse(self, start: datetime, end: datetime) -> list[tuple[datetime, float]]:
        """The heart rate minute by minute, from the owner's own tracker."""
        out: list[tuple[datetime, float]] = []
        async with self._client() as c:
            while start < end:
                stop = min(start + timedelta(days=6), end)   # a page holds 10 000 minutes, nearly seven days
                ask = {"range": {"startTime": _utc(start), "endTime": _utc(stop)}, "windowSize": "60s", "pageSize": 10000,
                       "dataSourceFamily": "users/me/dataSourceFamilies/google-wearables"}
                for _ in range(MAX_PAGES):
                    body = await self._ask(c, "POST", f"{ROOT}heart-rate/dataPoints:rollUp", json=ask)
                    out += [(instant(p["startTime"]), float(p["heartRate"]["beatsPerMinuteAvg"]))
                            for p in body.get("rollupDataPoints", []) if p.get("heartRate", {}).get("beatsPerMinuteAvg")]
                    if not body.get("nextPageToken"):
                        break
                    ask = {**ask, "pageToken": body["nextPageToken"]}
                start = stop
        return out


def instant(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _utc(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _camel(kind: str) -> str:
    """The field a data point carries its value in: daily-vo2-max → dailyVo2Max."""
    first, *rest = kind.split("-")
    return first + "".join(w.capitalize() for w in rest)
