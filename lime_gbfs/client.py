"""Thin client for Lime's (unofficial, undocumented) rider API.

Endpoints and auth flow follow https://github.com/ubahnverleih/WoBike/blob/master/Lime.md
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Iterable

from .config import Settings

log = logging.getLogger(__name__)


class LimeAPIError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"Lime API error {status}: {message}")
        self.status = status


class LimeClient:
    def __init__(self, settings: Settings):
        self.s = settings
        self.device_token = settings.device_token or str(uuid.uuid4())

    # -- low level -----------------------------------------------------------

    def _headers(self, authed: bool = True) -> dict[str, str]:
        h = {
            "Accept": "application/json",
            "Platform": self.s.platform,
            "App-Version": self.s.app_version,
            "X-Device-Token": self.device_token,
            "User-Agent": f"{self.s.platform} Lime/{self.s.app_version}",
        }
        if authed:
            if not self.s.auth_token:
                raise LimeAPIError(0, "LIME_AUTH_TOKEN is not set; see README for setup")
            h["Authorization"] = f"Bearer {self.s.auth_token}"
            if self.s.web_session:
                h["Cookie"] = f"_limebike-web_session={self.s.web_session}"
        return h

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: bytes | None = None,
        content_type: str | None = None,
        authed: bool = True,
    ) -> tuple[Any, dict[str, str]]:
        url = f"{self.s.api_base}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = self._headers(authed)
        if content_type:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.s.timeout) as resp:
                raw = resp.read()
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                set_cookies = resp.headers.get_all("Set-Cookie") or []
                resp_headers["set-cookie"] = "\n".join(set_cookies)
        except urllib.error.HTTPError as e:
            detail = e.read()[:500].decode("utf-8", "replace")
            raise LimeAPIError(e.code, detail) from None
        try:
            return (json.loads(raw) if raw else None), resp_headers
        except json.JSONDecodeError:
            raise LimeAPIError(200, "response was not JSON (blocked or logged out?)") from None

    # -- auth ----------------------------------------------------------------

    def request_sms_code(self, phone: str) -> None:
        self._request("GET", "/v1/login", {"phone": phone}, authed=False)

    def login_with_sms_code(self, phone: str, code: str) -> dict[str, str | None]:
        body = json.dumps({"phone": phone, "login_code": code}).encode()
        data, headers = self._request(
            "POST", "/v1/login", body=body, content_type="application/json", authed=False
        )
        return {"token": (data or {}).get("token"), "web_session": _session_cookie(headers)}

    def send_magic_link(self, email: str, country: str = "US") -> None:
        body = urllib.parse.urlencode(
            {"email": email, "user_agreement_version": 4, "user_agreement_country_code": country}
        ).encode()
        self._request(
            "POST", "/v2/onboarding/magic-link", body=body,
            content_type="application/x-www-form-urlencoded", authed=False,
        )

    def login_with_magic_link(self, magic_link_token: str) -> dict[str, str | None]:
        body = urllib.parse.urlencode({"magic_link_token": magic_link_token}).encode()
        data, headers = self._request(
            "POST", "/v2/onboarding/login", body=body,
            content_type="application/x-www-form-urlencoded", authed=False,
        )
        return {"token": (data or {}).get("token"), "web_session": _session_cookie(headers)}

    # -- vehicles ------------------------------------------------------------

    def map_query(self, lat: float, lng: float, half_span_deg: float) -> Any:
        params = {
            "ne_lat": round(lat + half_span_deg, 6),
            "ne_lng": round(lng + half_span_deg, 6),
            "sw_lat": round(lat - half_span_deg, 6),
            "sw_lng": round(lng - half_span_deg, 6),
            "user_latitude": lat,
            "user_longitude": lng,
            "zoom": self.s.zoom,
        }
        path = "/v2/map/bike_pins" if self.s.endpoint == "v2" else "/v1/views/map"
        data, _ = self._request("GET", path, params)
        return data

    def scan(self, points: Iterable[tuple[float, float]], step_km: float) -> list[dict]:
        """Query every grid point and return de-duplicated raw vehicle records."""
        if not self.s.auth_token:
            raise LimeAPIError(0, "LIME_AUTH_TOKEN is not set; see README for setup")
        half_span = step_km / 111.32 / 2 * 1.2  # small overlap between cells
        vehicles: dict[str, dict] = {}
        points = list(points)
        failures = 0
        for i, (lat, lng) in enumerate(points):
            try:
                data = self.map_query(lat, lng, half_span)
            except LimeAPIError as e:
                failures += 1
                log.warning("point %d/%d (%s,%s) failed: %s", i + 1, len(points), lat, lng, e)
                if e.status in (401, 403):
                    raise
                if e.status == 429:
                    time.sleep(max(5.0, self.s.request_delay * 5))
                continue
            found = extract_vehicles(data)
            for v in found:
                vehicles.setdefault(v["id"], v)
            log.info("point %d/%d: %d vehicles (%d unique so far)",
                     i + 1, len(points), len(found), len(vehicles))
            if i + 1 < len(points):
                time.sleep(self.s.request_delay)
        if points and failures == len(points):
            raise LimeAPIError(0, "every map query failed")
        return list(vehicles.values())


def _session_cookie(headers: dict[str, str]) -> str | None:
    for line in headers.get("set-cookie", "").split("\n"):
        name, _, rest = line.partition("=")
        if name.strip() == "_limebike-web_session":
            return rest.split(";", 1)[0]
    return None


def extract_vehicles(data: Any) -> list[dict]:
    """Pull vehicle records out of a map response.

    The v1 response is JSON:API shaped: data.attributes.bikes[] where each item is
    {"id": ..., "type": "bikes", "attributes": {latitude, longitude, type_name, ...}}.
    The v2 bike_pins shape is not documented, so fall back to walking the document
    for any object that carries an id plus latitude/longitude.
    Returns flat dicts: {"id", "latitude", "longitude", ...other attributes}.
    """
    out: list[dict] = []
    try:
        bikes = data["data"]["attributes"]["bikes"]
    except (KeyError, TypeError):
        bikes = None
    if isinstance(bikes, list):
        for item in bikes:
            rec = _flatten(item)
            if rec:
                out.append(rec)
        return out

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            rec = _flatten(node)
            if rec:
                out.append(rec)
                return
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(data)
    return out


def _flatten(item: Any) -> dict | None:
    if not isinstance(item, dict):
        return None
    attrs = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
    rec = {**item, **attrs}
    rec.pop("attributes", None)
    lat = rec.get("latitude", rec.get("lat"))
    lng = rec.get("longitude", rec.get("lng", rec.get("lon")))
    vid = rec.get("id") or rec.get("bike_id") or rec.get("vehicle_id")
    if vid is None or lat is None or lng is None:
        return None
    # Cluster pins (zoom < 15) have no real id and carry a count; skip them.
    if rec.get("type") in ("clusters", "cluster") or "cluster_size" in rec:
        return None
    try:
        rec["latitude"], rec["longitude"] = float(lat), float(lng)
    except (TypeError, ValueError):
        return None
    rec["id"] = str(vid)
    return rec
