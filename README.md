# losangeleslimegbfs

**NOT OFFICIAL.** An unofficial [GBFS](https://gbfs.org) feed for Lime scooters and e-bikes in the Los Angeles area.

Lime publishes official GBFS feeds for some cities, but not Los Angeles. This project builds one from Lime's undocumented rider API, as documented by the community in [WoBike/Lime.md](https://github.com/ubahnverleih/WoBike/blob/master/Lime.md). It scans a grid of points across LA, de-duplicates the vehicles it finds, and writes standard GBFS files.

Using the rider API this way is probably against Lime's terms of service, and the API can change or block you at any time. Use your own account, keep request rates low, and don't rely on this for anything important.

## What you get

GBFS **2.3** (default) or **3.0** (`--gbfs-version 3.0`), validated against the official [MobilityData schemas](https://github.com/MobilityData/gbfs-json-schema):

| File | Contents |
| --- | --- |
| `gbfs.json` | Auto-discovery file listing the feeds below |
| `gbfs_versions.json` | Versions available (2.3 only) |
| `system_information.json` | System name, operator, timezone, rental app links |
| `vehicle_types.json` | `lime_scooter` (standing e-scooter), `lime_ebike` (electric-assist bike), `lime_bike` (pedal bike) |
| `free_bike_status.json` (2.3) / `vehicle_status.json` (3.0) | Every available vehicle: position, type, range, battery %, reserved/disabled flags, `limebike://` deeplink |

Vehicle ids are anonymised: each is a salted hash of Lime's internal id plus the vehicle's `last_activity_at`, so it stays stable while a vehicle is parked and changes after each ride, as GBFS asks. The `rental_uris` deeplinks do contain Lime's internal id (Lime's own feeds do the same); set `GBFS_INCLUDE_RENTAL_URIS=0` to leave them out.

## Requirements

Python 3.10+ and nothing else. There are no third-party dependencies (`jsonschema` is only used by the optional validation script).

## Setup

### 1. Get Lime credentials

You need a Lime rider account. The built-in helper runs the login flow from Lime.md and prints the values to put in `.env`:

```bash
cp .env.example .env
python -m lime_gbfs login --phone +12135550100   # sends an SMS code, then prompts for it
# or
python -m lime_gbfs login --email you@example.com   # sends a magic link, then prompts for its token
```

It prints something like:

```
LIME_AUTH_TOKEN=eyJ0eXAiOiJKV1Qi...
LIME_WEB_SESSION=...
LIME_DEVICE_TOKEN=6f1c...
```

Paste those into `.env`. If you'd rather do it by hand, follow the curl examples in Lime.md: `LIME_AUTH_TOKEN` is the `token` field of the login response, and `LIME_WEB_SESSION` is the `_limebike-web_session` cookie it sets (use `--cookie-jar -` to see it).

Credentials are read only from environment variables (or `.env`, which is git-ignored). Nothing is hardcoded. Tokens expire eventually; when scans start failing with 401/403, log in again.

### 2. Configure

All settings are environment variables; see [`.env.example`](.env.example) for the full list. The important ones:

| Variable | Required | Meaning |
| --- | --- | --- |
| `LIME_AUTH_TOKEN` | yes | Bearer token from the Lime login |
| `LIME_WEB_SESSION` | for v1 | `_limebike-web_session` cookie; the v1 map endpoint needs it |
| `LIME_DEVICE_TOKEN` | no | Stable UUID sent as `X-Device-Token` |
| `LIME_ENDPOINT` | no | `v1` (`/v1/views/map`, default) or `v2` (`/v2/map/bike_pins`, bearer only) |
| `LIME_REQUEST_DELAY` | no | Seconds between map queries (default `1.0`) |
| `GBFS_BASE_URL` | no | Public URL the files will be served from; used in `gbfs.json` |
| `GBFS_ID_SALT` | recommended | Secret salt for the anonymised vehicle ids |
| `GBFS_VERSION` | no | `2.3` (default) or `3.0` |

### 3. Coverage area

[`config/la_areas.json`](config/la_areas.json) lists the parts of LA that get scanned: Downtown, Echo Park/Silver Lake, Hollywood, West Hollywood, Koreatown/Mid-City, USC, Westwood/UCLA, Santa Monica, Venice/Marina del Rey, Culver City and Long Beach. Each bounding box is split into query points about 1 km apart (329 points by default), and the map is queried at zoom 16 at each one so Lime returns individual vehicles rather than clusters. Add, remove or resize areas to match where Lime actually operates; vehicles outside the overall bounds are dropped.

A full scan takes roughly `points × LIME_REQUEST_DELAY` seconds, so about 5.5 minutes with the defaults.

## Usage

```bash
# One scan, write the files to ./public
python -m lime_gbfs build --out public --base-url https://example.com/lime

# Serve over HTTP (CORS enabled) and re-scan every 5 minutes
python -m lime_gbfs serve --port 8080 --interval 300
# -> http://localhost:8080/gbfs.json

# Build from saved Lime API responses, no credentials needed
python -m lime_gbfs from-file --out public tests/fixtures/v1_map_dtla.json

# GBFS 3.0 instead of 2.3
python -m lime_gbfs build --gbfs-version 3.0
```

`serve` keeps serving the last good feed if a scan fails. Files are written atomically.

### Publishing with GitHub Actions (optional)

[`.github/workflows/publish.yml`](.github/workflows/publish.yml) scans every 15 minutes and publishes `public/` to GitHub Pages. To turn it on, add the repository secrets `LIME_AUTH_TOKEN`, `LIME_WEB_SESSION`, `LIME_DEVICE_TOKEN` and `GBFS_ID_SALT`, and set Settings > Pages > Source to "GitHub Actions". Without `LIME_AUTH_TOKEN` the workflow skips itself. Lime may block requests from GitHub's IP ranges; if so, run `serve` on your own machine or server instead.

## Development

```bash
python -m unittest -v
pip install jsonschema
python -m lime_gbfs from-file --out /tmp/feed tests/fixtures/*.json
python scripts/validate.py /tmp/feed        # checks against the official GBFS schemas
```

## Known limits

- The response format of `/v1/views/map` comes from other community projects (`data.attributes.bikes[].attributes` with `latitude`, `longitude`, `type_name`, `battery_level`, `meter_range`, `status`, `last_activity_at`). The `/v2/map/bike_pins` format is undocumented, so for v2 the parser looks for any object with an id and coordinates. If Lime changes field names, update `lime_gbfs/client.py` and `lime_gbfs/gbfs.py`.
- Vehicle types are inferred from `type_name` (`scooter`, `electric`, `bike`). Max ranges in `vehicle_types.json` are estimates.
- Pricing plans and geofencing zones aren't included yet.

## License

GPL-3.0, see [LICENSE](LICENSE). Lime is a trademark of Neutron Holdings, Inc.; this project is not affiliated with Lime.
