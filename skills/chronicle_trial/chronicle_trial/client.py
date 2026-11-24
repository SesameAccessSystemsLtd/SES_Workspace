"""Chronicle Online API client (OAuth2 client credentials, skip/take paging, per-endpoint rate limit).

Facts this is built on (checked 24 Nov 2026, before a key was issued):
  * Swagger: https://chronicleonlineapi.azurewebsites.net/swagger/ui/index (spec /swagger/docs/v1).
  * Token: POST https://chronicleonlineapi.azurewebsites.net/token, form-encoded, grant_type=client_credentials.
    The swagger's own tokenUrl (https://localhost:44333/token) is a placeholder. With no credentials the real
    endpoint answers 400 {"error": "invalid_client"}, so it exists. Tokens last 20 minutes.
  * Every /api/* call without a token answers 401 with "WWW-Authenticate: Bearer".
  * Rate limit (vendor API page): "Each endpoint allows a maximum of 10 requests every 10 minutes".
  * Collections are plain JSON arrays, paged with skip/take; no webhooks.
"""
from __future__ import annotations

import base64
import time
from collections import defaultdict, deque

from .shared import HttpError, request

API = "https://chronicleonlineapi.azurewebsites.net"


class RateLimited(Exception):
    """Waiting for the rate limit would take longer than the caller allows."""

    def __init__(self, endpoint: str, wait_s: float):
        self.endpoint, self.wait_s = endpoint, wait_s
        super().__init__(f"Chronicle rate limit on {endpoint}: next call allowed in {wait_s:.0f}s")


class RateLimiter:
    """At most `limit` calls per endpoint in any `window` seconds (Chronicle: 10 per 600 s).

    State lives in this process only: two runs started within 10 minutes share Chronicle's
    limit without knowing it, which surfaces as HTTP 429.
    """

    def __init__(self, limit: int = 10, window: float = 600.0, *, max_wait: float | None = None,
                 clock=time.monotonic, sleep=time.sleep, log=None):
        self.limit, self.window, self.max_wait = limit, window, max_wait
        self._clock, self._sleep = clock, sleep
        self.log = log or (lambda *a, **k: None)
        self.calls: dict[str, deque] = defaultdict(deque)

    def _purge(self, q: deque, now: float):
        while q and now - q[0] >= self.window:
            q.popleft()

    def acquire(self, endpoint: str):
        q = self.calls[endpoint]
        now = self._clock()
        self._purge(q, now)
        if len(q) >= self.limit:
            wait = self.window - (now - q[0]) + 0.5
            if self.max_wait is not None and wait > self.max_wait:
                raise RateLimited(endpoint, wait)
            self.log(f"Chronicle rate limit: waiting {wait:.0f}s before the next call to {endpoint}")
            self._sleep(wait)
            now = self._clock()
            self._purge(q, now)
        q.append(now)

    def used(self, endpoint: str) -> int:
        q = self.calls[endpoint]
        self._purge(q, self._clock())
        return len(q)


def endpoint_of(path: str) -> str:
    """'/api/CostCentres/12' -> '/api/CostCentres' (the unit Chronicle rate-limits)."""
    parts = [p for p in path.split("?")[0].split("/") if p]
    if parts[:1] == ["api"] and len(parts) >= 2:
        return f"/api/{parts[1]}"
    return "/" + "/".join(parts[:1])


class Chronicle:
    def __init__(self, client_id: str, client_secret: str, *, dry_run: bool = False, log=None,
                 http=request, base: str = API, token_url: str | None = None, scope: str | None = None,
                 limiter: RateLimiter | None = None, page_size: int = 500, clock=time.monotonic):
        self._id, self._secret = client_id, client_secret
        self.base = base.rstrip("/")
        self.token_url = token_url or f"{self.base}/token"
        self.scope = scope
        self.dry_run = dry_run
        self.log = log or (lambda *a, **k: None)
        self._http = http
        self._clock = clock
        self.limiter = limiter or RateLimiter(log=self.log)
        self.page_size = page_size
        self._token: str | None = None
        self._expires = 0.0
        self.auth_mode: str | None = None  # 'body' or 'basic', learnt on the first token request

    # -- auth -----------------------------------------------------------------
    def _token_request(self, mode: str) -> dict:
        self.limiter.acquire("/token")
        form = {"grant_type": "client_credentials"}
        if self.scope:
            form["scope"] = self.scope
        if mode == "body":
            return self._http("POST", self.token_url, form={**form, "client_id": self._id, "client_secret": self._secret})
        basic = base64.b64encode(f"{self._id}:{self._secret}".encode()).decode()
        return self._http("POST", self.token_url, form=form, headers={"Authorization": f"Basic {basic}"})

    def _auth(self) -> str:
        if self._token and self._clock() < self._expires - 60:
            return self._token
        if self.auth_mode:
            resp = self._token_request(self.auth_mode)
        else:
            # OWIN token endpoints accept the client in the form body or as HTTP Basic; the docs do not say which.
            try:
                resp = self._token_request("body")
                self.auth_mode = "body"
            except HttpError as e:
                if e.status not in (400, 401):
                    raise
                resp = self._token_request("basic")
                self.auth_mode = "basic"
        self._token = resp["access_token"]
        self._expires = self._clock() + float(resp.get("expires_in") or 1200)
        return self._token

    # -- calls ----------------------------------------------------------------
    def _call(self, method: str, path: str, **kw):
        for attempt in (0, 1):
            self.limiter.acquire(endpoint_of(path))
            headers = {"Authorization": f"Bearer {self._auth()}"}
            try:
                return self._http(method, self.base + path, headers=headers, **kw)
            except HttpError as e:
                if e.status == 401 and attempt == 0:
                    self._token = None  # expired or revoked mid-run: one fresh token, then give up
                    continue
                raise

    def get(self, path: str, params: dict | None = None):
        return self._call("GET", path, params=params)

    def get_all(self, path: str, params: dict | None = None, *, max_pages: int = 20) -> list[dict]:
        """Every row of a skip/take collection.

        A short page ends the read only when it is clearly not a server-side cap (not a multiple of 50);
        otherwise one more page is asked for, because a silently truncated read would look like missing time.
        A read that cannot finish raises rather than returning part of the data.
        """
        out: list[dict] = []
        skip, take = 0, self.page_size
        for _ in range(max_pages):
            rows = self.get(path, {**(params or {}), "skip": skip, "take": take})
            if rows is None:
                rows = []
            if not isinstance(rows, list):
                raise RuntimeError(f"Unexpected response shape from {endpoint_of(path)} (not a list)")
            out.extend(rows)
            if not rows or (len(rows) < take and len(rows) % 50):
                return out
            skip += len(rows)
        raise RuntimeError(f"Chronicle paging on {endpoint_of(path)} did not finish within {max_pages} pages")

    def _write(self, method: str, path: str, body: dict, what: str):
        if self.dry_run:
            self.log(f"[dry-run] Chronicle {method} {endpoint_of(path)} ({what})")
            return None
        return self._call(method, path, json_body=body)

    # -- reads ----------------------------------------------------------------
    def absence_types(self) -> list[dict]:
        return self.get("/api/AbsenceTypes") or []  # not paged

    def employees(self) -> list[dict]:
        return self.get_all("/api/Employees")

    def leavers(self) -> list[dict]:
        return self.get_all("/api/Leavers")

    def activities(self) -> list[dict]:
        return self.get_all("/api/Activities")

    def cost_centres(self) -> list[dict]:
        return self.get_all("/api/CostCentres")

    def absences(self) -> list[dict]:
        return self.get_all("/api/Absences")

    def absentee_records(self) -> list[dict]:
        return self.get_all("/api/AbsenteeRecords")

    def breaks(self) -> list[dict]:
        return self.get_all("/api/Breaks")

    def shifts(self) -> list[dict]:
        return self.get_all("/api/Shifts")

    def work_records(self, start: str, end: str, employee_id: int | None = None) -> list[dict]:
        return self.get_all("/api/WorkRecords", {"startDate": start, "endDate": end, "employeeId": employee_id})

    def scheduled_shifts(self, start: str, end: str) -> list[dict]:
        return self.get_all("/api/ScheduledShifts", {"startDate": start, "endDate": end})

    def real_clockings(self, take: int = 200, order_by: str | None = "ClockingTime desc") -> list[dict]:
        """Newest raw clock events with GPS. The endpoint has no date filter, so only one page is read."""
        return self.get("/api/RealClockings", {"orderBy": order_by, "skip": 0, "take": take}) or []

    # -- writes (dry-run aware) ---------------------------------------------------
    def create_cost_centre(self, body: dict):
        return self._write("POST", "/api/CostCentres", body, f"create cost centre {body.get('Code')}")

    def update_cost_centre(self, body: dict):
        return self._write("PUT", "/api/CostCentres", body, f"update cost centre {body.get('Code')}")

    def create_activity(self, body: dict):
        return self._write("POST", "/api/Activities", body, f"create activity {body.get('Code')}")
