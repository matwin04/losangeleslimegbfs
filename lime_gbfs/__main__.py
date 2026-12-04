"""Command line entry point: python -m lime_gbfs {build,serve,login,from-file}."""

from __future__ import annotations

import argparse
import functools
import getpass
import http.server
import json
import logging
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

from .client import LimeAPIError, LimeClient, extract_vehicles
from .config import Coverage, Settings, load_dotenv
from .gbfs import FeedBuilder, FeedOptions, SUPPORTED_VERSIONS

log = logging.getLogger("lime_gbfs")


def write_feeds(feeds: dict[str, dict], out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, doc in feeds.items():
        target = out_dir / f"{name}.json"
        fd, tmp = tempfile.mkstemp(dir=out_dir, prefix=f".{name}.", suffix=".tmp")
        with os.fdopen(fd, "w") as fh:
            json.dump(doc, fh, separators=(",", ":"))
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)


def _published(feeds: dict[str, dict], builder: FeedBuilder) -> int:
    data = feeds[builder.status_feed_name]["data"]
    return len(data.get("vehicles", data.get("bikes", [])))


def make_builder(settings: Settings, args: argparse.Namespace, coverage: Coverage) -> FeedBuilder:
    return FeedBuilder(
        FeedOptions(
            base_url=(args.base_url or settings.base_url).rstrip("/"),
            version=args.gbfs_version,
            ttl=settings.ttl,
            id_salt=settings.id_salt,
            system_id=settings.system_id,
            timezone=settings.timezone,
            contact_email=os.environ.get("GBFS_CONTACT_EMAIL") or None,
            include_rental_uris=os.environ.get("GBFS_INCLUDE_RENTAL_URIS", "1") not in ("0", "false", "no"),
            bounds=coverage.bounds(),
        )
    )


def run_build(settings: Settings, args: argparse.Namespace) -> int:
    coverage = Coverage.load(settings.areas_file)
    builder = make_builder(settings, args, coverage)
    points = coverage.points()
    log.info("scanning %d grid points across %d areas", len(points), len(coverage.areas))
    vehicles = LimeClient(settings).scan(points, coverage.step_km)
    feeds = builder.build_all(vehicles)
    write_feeds(feeds, Path(args.out))
    log.info("found %d vehicles, published %d in LA bounds to %s",
             len(vehicles), _published(feeds, builder), args.out)
    return len(vehicles)


def cmd_build(settings: Settings, args: argparse.Namespace) -> int:
    try:
        run_build(settings, args)
    except LimeAPIError as e:
        log.error("%s", e)
        return 1
    return 0


def cmd_from_file(settings: Settings, args: argparse.Namespace) -> int:
    """Build feeds from saved Lime map responses (handy for testing without credentials)."""
    coverage = Coverage.load(settings.areas_file)
    vehicles: dict[str, dict] = {}
    for path in args.files:
        for rec in extract_vehicles(json.loads(Path(path).read_text())):
            vehicles.setdefault(rec["id"], rec)
    builder = make_builder(settings, args, coverage)
    feeds = builder.build_all(list(vehicles.values()))
    write_feeds(feeds, Path(args.out))
    log.info("read %d vehicles, published %d in LA bounds to %s",
             len(vehicles), _published(feeds, builder), args.out)
    return 0


def cmd_serve(settings: Settings, args: argparse.Namespace) -> int:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    def refresher() -> None:
        while True:
            started = time.time()
            try:
                run_build(settings, args)
            except LimeAPIError as e:
                log.error("refresh failed: %s", e)
                if e.status in (401, 403):
                    log.error("credentials rejected; refresh LIME_AUTH_TOKEN / LIME_WEB_SESSION")
            except Exception:  # keep serving the last good feed
                log.exception("refresh crashed")
            time.sleep(max(5.0, args.interval - (time.time() - started)))

    threading.Thread(target=refresher, daemon=True).start()

    class Handler(http.server.SimpleHTTPRequestHandler):
        def end_headers(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", f"max-age={settings.ttl}")
            super().end_headers()

        def do_GET(self) -> None:  # allow /gbfs as well as /gbfs.json
            path = self.path.split("?", 1)[0]
            if path in ("", "/"):
                self.path = "/gbfs.json"
            elif not path.endswith(".json") and (out / f"{path.lstrip('/')}.json").is_file():
                self.path = path + ".json"
            super().do_GET()

        def log_message(self, fmt: str, *a) -> None:
            log.debug(fmt, *a)

    handler = functools.partial(Handler, directory=str(out))
    server = http.server.ThreadingHTTPServer((args.host, args.port), handler)
    log.info("serving %s on http://%s:%d/gbfs.json", out, args.host, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def cmd_login(settings: Settings, args: argparse.Namespace) -> int:
    client = LimeClient(settings)
    try:
        if args.email:
            client.send_magic_link(args.email)
            print("Magic link sent. Open the email and copy the magic_link_token value from the link.")
            token = input("magic_link_token: ").strip()
            result = client.login_with_magic_link(token)
        else:
            phone = args.phone or input("Phone (international format, e.g. +12135550100): ").strip()
            client.request_sms_code(phone)
            code = getpass.getpass("6-digit SMS code: ").strip()
            result = client.login_with_sms_code(phone, code)
    except LimeAPIError as e:
        print(f"Login failed: {e}", file=sys.stderr)
        return 1
    if not result.get("token"):
        print("Login response contained no token.", file=sys.stderr)
        return 1
    print("\nAdd these to your .env (keep it private, it is git-ignored):\n")
    print(f"LIME_AUTH_TOKEN={result['token']}")
    if result.get("web_session"):
        print(f"LIME_WEB_SESSION={result['web_session']}")
    else:
        print("# No _limebike-web_session cookie was returned; the v1 map endpoint may need one.")
    print(f"LIME_DEVICE_TOKEN={client.device_token}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lime_gbfs", description=__doc__)
    parser.add_argument("--env-file", default=".env", help="dotenv file to load (default: .env)")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def feed_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--out", default="public", help="output directory (default: public)")
        p.add_argument("--base-url", help="public URL the feed is served from (overrides GBFS_BASE_URL)")
        p.add_argument("--gbfs-version", choices=SUPPORTED_VERSIONS, default=os.environ.get("GBFS_VERSION", "2.3"))

    p = sub.add_parser("build", help="scan Lime once and write the GBFS files")
    feed_args(p)
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("serve", help="serve the feed over HTTP and refresh it periodically")
    feed_args(p)
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))
    p.add_argument("--interval", type=float, default=float(os.environ.get("REFRESH_INTERVAL", "300")),
                   help="seconds between Lime scans (default 300)")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("from-file", help="build feeds from saved Lime map JSON responses")
    feed_args(p)
    p.add_argument("files", nargs="+")
    p.set_defaults(func=cmd_from_file)

    p = sub.add_parser("login", help="get a Lime token via SMS code or email magic link")
    p.add_argument("--phone")
    p.add_argument("--email")
    p.set_defaults(func=cmd_login)

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    load_dotenv(args.env_file)
    return args.func(Settings.from_env(), args)


if __name__ == "__main__":
    sys.exit(main())
