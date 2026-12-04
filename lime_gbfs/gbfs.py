"""Turn raw Lime vehicle records into GBFS feeds (v2.3 or v3.0)."""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

log = logging.getLogger(__name__)

SUPPORTED_VERSIONS = ("2.3", "3.0")


@dataclass(frozen=True)
class VehicleType:
    id: str
    name: str
    form_factor: str
    propulsion_type: str
    max_range_meters: float | None  # None for human-powered vehicles
    wheel_count: int


# Range figures are estimates: Lime does not publish them. 40,233 m (25 mi) is the
# full-charge value other Lime scrapers observe for scooters' meter_range.
VEHICLE_TYPES: dict[str, VehicleType] = {
    "lime_scooter": VehicleType("lime_scooter", "Lime Scooter", "scooter_standing", "electric", 40233, 2),
    "lime_ebike": VehicleType("lime_ebike", "Lime E-Bike", "bicycle", "electric_assist", 64374, 2),
    "lime_bike": VehicleType("lime_bike", "Lime Bike", "bicycle", "human", None, 2),
}

_BATTERY_WORDS = {"high": 0.8, "medium": 0.5, "low": 0.2, "critical": 0.05, "empty": 0.0}
_UNAVAILABLE_STATUSES = {"disabled", "maintenance", "unavailable", "broken", "missing", "out_of_service"}


def classify(rec: dict) -> VehicleType:
    raw = " ".join(
        str(rec.get(k, "")) for k in ("type_name", "vehicle_type", "bike_type", "type")
    ).lower()
    if "scooter" in raw or "moped" in raw:
        return VEHICLE_TYPES["lime_scooter"]
    if any(w in raw for w in ("electric", "ebike", "e-bike", "e_bike", "assist")):
        return VEHICLE_TYPES["lime_ebike"]
    if "bike" in raw.replace("bikes", "") or "pedal" in raw or "bicycle" in raw:
        return VEHICLE_TYPES["lime_bike"]
    # Lime's LA fleet is overwhelmingly scooters.
    log.debug("unknown vehicle type %r, treating as scooter", raw)
    return VEHICLE_TYPES["lime_scooter"]


def _parse_time(value: Any) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return int(value / 1000) if value > 1e11 else int(value)
    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _range_and_fuel(rec: dict, vt: VehicleType) -> tuple[float | None, float | None]:
    if vt.max_range_meters is None:
        return None, None
    rng = rec.get("meter_range")
    try:
        rng = float(rng) if rng is not None else None
    except (TypeError, ValueError):
        rng = None
    level = rec.get("battery_level")
    pct: float | None = None
    if isinstance(level, (int, float)):
        pct = level / 100 if level > 1 else float(level)
    elif isinstance(level, str):
        if level.strip().lower() in _BATTERY_WORDS:
            pct = _BATTERY_WORDS[level.strip().lower()]
        else:
            try:
                n = float(level.strip().rstrip("%"))
                pct = n / 100 if n > 1 else n
            except ValueError:
                pass
    if rng is None and pct is not None:
        rng = pct * vt.max_range_meters
    if rng is None:
        rng = 0.0
    if pct is None:
        pct = rng / vt.max_range_meters
    return round(max(rng, 0.0), 1), round(min(max(pct, 0.0), 1.0), 2)


def public_vehicle_id(rec: dict, salt: str) -> str:
    """Stable-per-trip anonymous id.

    GBFS asks for vehicle ids to be rotated after each trip. Lime's last_activity_at
    changes whenever a vehicle is ridden, so hashing it with the internal id gives
    an id that is stable while the vehicle sits and changes after each ride.
    """
    basis = f"{salt}|{rec['id']}|{rec.get('last_activity_at', '')}"
    return hashlib.sha256(basis.encode()).hexdigest()[:24]


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass
class FeedOptions:
    base_url: str
    version: str = "2.3"
    ttl: int = 60
    id_salt: str = ""
    system_id: str = "lime_los_angeles"
    timezone: str = "America/Los_Angeles"
    language: str = "en"
    contact_email: str | None = None
    include_rental_uris: bool = True
    bounds: tuple[float, float, float, float] | None = None  # sw_lat, sw_lng, ne_lat, ne_lng


class FeedBuilder:
    def __init__(self, opts: FeedOptions):
        if opts.version not in SUPPORTED_VERSIONS:
            raise ValueError(f"unsupported GBFS version {opts.version}")
        self.o = opts
        self.v3 = opts.version.startswith("3")

    # helpers -----------------------------------------------------------------

    def _envelope(self, data: dict, now: int) -> dict:
        return {
            "last_updated": _iso(now) if self.v3 else now,
            "ttl": self.o.ttl,
            "version": self.o.version,
            "data": data,
        }

    def _text(self, text: str) -> Any:
        return [{"text": text, "language": self.o.language}] if self.v3 else text

    def _url(self, name: str) -> str:
        return f"{self.o.base_url}/{name}.json"

    @property
    def status_feed_name(self) -> str:
        return "vehicle_status" if self.v3 else "free_bike_status"

    # feeds -------------------------------------------------------------------

    def build_all(self, vehicles: list[dict], now: int | None = None) -> dict[str, dict]:
        now = int(now if now is not None else time.time())
        feeds = {
            "system_information": self.system_information(now),
            "vehicle_types": self.vehicle_types(now),
            self.status_feed_name: self.vehicle_status(vehicles, now),
        }
        feeds["gbfs"] = self.gbfs(list(feeds), now)
        if not self.v3:
            feeds["gbfs_versions"] = self._envelope(
                {"versions": [{"version": self.o.version, "url": self._url("gbfs")}]}, now
            )
            feeds["gbfs"]["data"][self.o.language]["feeds"].append(
                {"name": "gbfs_versions", "url": self._url("gbfs_versions")}
            )
        return feeds

    def gbfs(self, names: list[str], now: int) -> dict:
        feeds = [{"name": "gbfs", "url": self._url("gbfs")}] if self.v3 else []
        feeds += [{"name": n, "url": self._url(n)} for n in names]
        data = {"feeds": feeds} if self.v3 else {self.o.language: {"feeds": feeds}}
        return self._envelope(data, now)

    def system_information(self, now: int) -> dict:
        data: dict[str, Any] = {
            "system_id": self.o.system_id,
            "name": self._text("Lime Los Angeles (unofficial)"),
            "operator": self._text("Neutron Holdings, Inc. (Lime)"),
            "url": "https://www.li.me/",
            "timezone": self.o.timezone,
            "license_url": "https://github.com/matwin04/losangeleslimegbfs/blob/main/LICENSE",
            "rental_apps": {
                "android": {
                    "store_uri": "https://play.google.com/store/apps/details?id=com.limebike",
                    "discovery_uri": "limebike://",
                },
                "ios": {
                    "store_uri": "https://apps.apple.com/app/id1199780189",
                    "discovery_uri": "limebike://",
                },
            },
        }
        if self.o.contact_email:
            data["feed_contact_email"] = self.o.contact_email
        if self.v3:
            data["languages"] = [self.o.language]
            data["opening_hours"] = "24/7"
            data.setdefault("feed_contact_email", "unset@example.com")
        else:
            data["language"] = self.o.language
        return self._envelope(data, now)

    def vehicle_types(self, now: int) -> dict:
        out = []
        for vt in VEHICLE_TYPES.values():
            item: dict[str, Any] = {
                "vehicle_type_id": vt.id,
                "form_factor": vt.form_factor,
                "propulsion_type": vt.propulsion_type,
                "name": self._text(vt.name),
                "wheel_count": vt.wheel_count,
            }
            if vt.max_range_meters is not None:
                item["max_range_meters"] = vt.max_range_meters
            out.append(item)
        return self._envelope({"vehicle_types": out}, now)

    def vehicle_status(self, vehicles: list[dict], now: int) -> dict:
        out = []
        for rec in vehicles:
            if not self._in_bounds(rec):
                continue
            vt = classify(rec)
            rng, pct = _range_and_fuel(rec, vt)
            status = str(rec.get("status", "")).lower()
            item: dict[str, Any] = {
                ("vehicle_id" if self.v3 else "bike_id"): public_vehicle_id(rec, self.o.id_salt),
                "lat": round(rec["latitude"], 6),
                "lon": round(rec["longitude"], 6),
                "is_reserved": bool(rec.get("reserved") or rec.get("is_reserved") or status == "reserved"),
                "is_disabled": status in _UNAVAILABLE_STATUSES,
                "vehicle_type_id": vt.id,
            }
            reported = _parse_time(rec.get("last_activity_at"))
            if reported is not None and reported <= now:
                item["last_reported"] = _iso(reported) if self.v3 else reported
            if rng is not None:
                item["current_range_meters"] = rng
                item["current_fuel_percent"] = pct
            if self.o.include_rental_uris:
                uri = f"limebike://map?selected_vehicle_id={rec['id']}"
                item["rental_uris"] = {"android": uri, "ios": uri}
            out.append(item)
        out.sort(key=lambda i: i.get("vehicle_id") or i.get("bike_id"))
        key = "vehicles" if self.v3 else "bikes"
        return self._envelope({key: out}, now)

    def _in_bounds(self, rec: dict) -> bool:
        if not self.o.bounds:
            return True
        s, w, n, e = self.o.bounds
        return s <= rec["latitude"] <= n and w <= rec["longitude"] <= e
