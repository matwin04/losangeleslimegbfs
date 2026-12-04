"""Settings, read from environment variables (optionally loaded from a .env file)."""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_AREAS_FILE = REPO_ROOT / "config" / "la_areas.json"


def load_dotenv(path: str | os.PathLike = ".env") -> None:
    """Minimal .env loader: KEY=VALUE lines, no override of existing env vars."""
    p = Path(path)
    if not p.is_file():
        return
    for raw in p.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


@dataclass
class Settings:
    # Lime rider API credentials (never hardcode these).
    auth_token: str | None = None
    web_session: str | None = None
    device_token: str | None = None
    app_version: str = "3.248.1"
    platform: str = "Android"
    api_base: str = "https://web-production.lime.bike/api/rider"
    endpoint: str = "v1"  # "v1" (/v1/views/map) or "v2" (/v2/map/bike_pins)

    # Scanning behaviour.
    areas_file: Path = DEFAULT_AREAS_FILE
    request_delay: float = 1.0
    zoom: int = 16
    timeout: float = 15.0

    # Feed metadata.
    base_url: str = "http://localhost:8080"
    ttl: int = 60
    id_salt: str = ""
    system_id: str = "lime_los_angeles"
    timezone: str = "America/Los_Angeles"

    @classmethod
    def from_env(cls) -> "Settings":
        token = _env("LIME_AUTH_TOKEN")
        if token and token.lower().startswith("bearer "):
            token = token[7:].strip()
        return cls(
            auth_token=token,
            web_session=_env("LIME_WEB_SESSION"),
            device_token=_env("LIME_DEVICE_TOKEN"),
            app_version=_env("LIME_APP_VERSION", cls.app_version),
            platform=_env("LIME_PLATFORM", cls.platform),
            api_base=_env("LIME_API_BASE", cls.api_base).rstrip("/"),
            endpoint=_env("LIME_ENDPOINT", cls.endpoint),
            areas_file=Path(_env("LIME_AREAS_FILE", str(DEFAULT_AREAS_FILE))),
            request_delay=float(_env("LIME_REQUEST_DELAY", "1.0")),
            zoom=int(_env("LIME_ZOOM", "16")),
            timeout=float(_env("LIME_TIMEOUT", "15")),
            base_url=_env("GBFS_BASE_URL", cls.base_url).rstrip("/"),
            ttl=int(_env("GBFS_TTL", "60")),
            id_salt=_env("GBFS_ID_SALT", ""),
            system_id=_env("GBFS_SYSTEM_ID", cls.system_id),
        )


@dataclass
class Area:
    name: str
    sw_lat: float
    sw_lng: float
    ne_lat: float
    ne_lng: float

    def grid(self, step_km: float) -> list[tuple[float, float]]:
        """Centre points of a grid covering this box, spaced about step_km apart."""
        lat_step = step_km / 111.32
        mid_lat = (self.sw_lat + self.ne_lat) / 2
        lng_step = step_km / (111.32 * math.cos(math.radians(mid_lat)))
        rows = max(1, math.ceil((self.ne_lat - self.sw_lat) / lat_step))
        cols = max(1, math.ceil((self.ne_lng - self.sw_lng) / lng_step))
        dlat = (self.ne_lat - self.sw_lat) / rows
        dlng = (self.ne_lng - self.sw_lng) / cols
        return [
            (
                round(self.sw_lat + dlat * (r + 0.5), 6),
                round(self.sw_lng + dlng * (c + 0.5), 6),
            )
            for r in range(rows)
            for c in range(cols)
        ]


@dataclass
class Coverage:
    step_km: float
    areas: list[Area] = field(default_factory=list)

    @classmethod
    def load(cls, path: str | os.PathLike) -> "Coverage":
        data = json.loads(Path(path).read_text())
        areas = [Area(a["name"], *map(float, a["bbox"])) for a in data["areas"]]
        return cls(step_km=float(data.get("step_km", 1.0)), areas=areas)

    def points(self) -> list[tuple[float, float]]:
        seen: set[tuple[float, float]] = set()
        out = []
        for area in self.areas:
            for pt in area.grid(self.step_km):
                if pt not in seen:
                    seen.add(pt)
                    out.append(pt)
        return out

    def bounds(self) -> tuple[float, float, float, float]:
        return (
            min(a.sw_lat for a in self.areas),
            min(a.sw_lng for a in self.areas),
            max(a.ne_lat for a in self.areas),
            max(a.ne_lng for a in self.areas),
        )
