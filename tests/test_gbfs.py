import json
import os
import tempfile
import unittest
from pathlib import Path

from lime_gbfs.__main__ import main
from lime_gbfs.client import _session_cookie, extract_vehicles
from lime_gbfs.config import Area, Coverage, DEFAULT_AREAS_FILE
from lime_gbfs.gbfs import FeedBuilder, FeedOptions, classify, public_vehicle_id

FIXTURES = Path(__file__).parent / "fixtures"
NOW = 1796408400  # 2026-12-04T18:20:00Z


def load(name):
    return json.loads((FIXTURES / name).read_text())


def builder(version="2.3", **kw):
    cov = Coverage.load(DEFAULT_AREAS_FILE)
    return FeedBuilder(FeedOptions(base_url="https://example.org/lime", version=version,
                                   bounds=cov.bounds(), id_salt="s", **kw))


class ExtractTests(unittest.TestCase):
    def test_v1_shape(self):
        recs = extract_vehicles(load("v1_map_dtla.json"))
        self.assertEqual(len(recs), 4)
        self.assertEqual(recs[0]["type_name"], "scooter")
        self.assertIsInstance(recs[0]["latitude"], float)

    def test_fallback_walk_skips_clusters_and_reads_lat_lng(self):
        recs = extract_vehicles(load("v2_bike_pins_guess.json"))
        self.assertEqual({r["id"] for r in recs},
                         {"ET-BBBBBBBBBBBBBBBBBBBBBBBBBBBB", "ET-DDDDDDDDDDDDDDDDDDDDDDDDDDDD"})
        self.assertEqual(extract_vehicles({"clusters": [{"id": "x", "latitude": 1, "longitude": 2, "cluster_size": 3}]}), [])

    def test_session_cookie(self):
        h = {"set-cookie": "a=b; path=/\n_limebike-web_session=abc123; path=/; HttpOnly"}
        self.assertEqual(_session_cookie(h), "abc123")


class FeedTests(unittest.TestCase):
    def setUp(self):
        self.vehicles = extract_vehicles(load("v1_map_dtla.json"))

    def test_v23(self):
        feeds = builder().build_all(self.vehicles, now=NOW)
        self.assertEqual(set(feeds), {"gbfs", "gbfs_versions", "system_information", "vehicle_types", "free_bike_status"})
        urls = [f["url"] for f in feeds["gbfs"]["data"]["en"]["feeds"]]
        self.assertIn("https://example.org/lime/free_bike_status.json", urls)
        bikes = feeds["free_bike_status"]["data"]["bikes"]
        self.assertEqual(len(bikes), 3, "San Francisco vehicle is outside LA bounds")
        by_type = {b["vehicle_type_id"] for b in bikes}
        self.assertEqual(by_type, {"lime_scooter", "lime_ebike"})
        scooter = next(b for b in bikes if b["current_range_meters"] == 32186)
        self.assertEqual(scooter["current_fuel_percent"], 0.8)
        self.assertFalse(scooter["is_disabled"])
        self.assertEqual(scooter["last_reported"], 1796406912)
        self.assertTrue(any(b["is_disabled"] for b in bikes))
        for b in bikes:
            self.assertNotIn("ET-", b["bike_id"])
            self.assertTrue(b["rental_uris"]["ios"].startswith("limebike://map?selected_vehicle_id=ET-"))
        self.assertIsInstance(feeds["gbfs"]["last_updated"], int)

    def test_v30(self):
        feeds = builder("3.0").build_all(self.vehicles, now=NOW)
        self.assertIn("vehicle_status", feeds)
        self.assertNotIn("free_bike_status", feeds)
        v = feeds["vehicle_status"]["data"]["vehicles"][0]
        self.assertIn("vehicle_id", v)
        self.assertTrue(feeds["gbfs"]["last_updated"].endswith("Z"))
        self.assertEqual(feeds["system_information"]["data"]["name"][0]["language"], "en")

    def test_no_rental_uris(self):
        feeds = builder(include_rental_uris=False).build_all(self.vehicles, now=NOW)
        self.assertTrue(all("rental_uris" not in b for b in feeds["free_bike_status"]["data"]["bikes"]))

    def test_id_rotates_after_trip(self):
        rec = {"id": "ET-1", "last_activity_at": "2026-12-04T10:00:00Z"}
        a = public_vehicle_id(rec, "salt")
        self.assertEqual(a, public_vehicle_id(dict(rec), "salt"))
        self.assertNotEqual(a, public_vehicle_id({**rec, "last_activity_at": "2026-12-04T11:00:00Z"}, "salt"))
        self.assertNotEqual(a, public_vehicle_id(rec, "other"))

    def test_classify(self):
        self.assertEqual(classify({"type_name": "scooter"}).id, "lime_scooter")
        self.assertEqual(classify({"type_name": "electric"}).id, "lime_ebike")
        self.assertEqual(classify({"type_name": "bike"}).id, "lime_bike")
        self.assertEqual(classify({"type": "bikes"}).id, "lime_scooter")


class CoverageTests(unittest.TestCase):
    def test_grid_spacing(self):
        pts = Area("x", 34.0, -118.3, 34.05, -118.25).grid(1.0)
        self.assertGreater(len(pts), 20)
        self.assertLess(len(pts), 40)

    def test_default_coverage_size(self):
        n = len(Coverage.load(DEFAULT_AREAS_FILE).points())
        self.assertGreater(n, 50)
        self.assertLess(n, 1000)


class CliTests(unittest.TestCase):
    def test_from_file(self):
        with tempfile.TemporaryDirectory() as d:
            rc = main(["--env-file", "/nonexistent", "from-file", "--out", d,
                       str(FIXTURES / "v1_map_dtla.json"), str(FIXTURES / "v2_bike_pins_guess.json")])
            self.assertEqual(rc, 0)
            fbs = json.loads((Path(d) / "free_bike_status.json").read_text())
            self.assertEqual(len(fbs["data"]["bikes"]), 4)

    def test_build_without_token_fails_cleanly(self):
        old = os.environ.pop("LIME_AUTH_TOKEN", None)
        try:
            with tempfile.TemporaryDirectory() as d:
                self.assertEqual(main(["--env-file", "/nonexistent", "build", "--out", d]), 1)
        finally:
            if old is not None:
                os.environ["LIME_AUTH_TOKEN"] = old


if __name__ == "__main__":
    unittest.main()
