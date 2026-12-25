import http.client
import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

from test_fuel import GOOD, FakeGoogle, cafe, fuel, north, place
import web


class Trip(FakeGoogle):
    def route(self, origin, destination, via=()):
        route = fuel.Route(north(200), 200)
        route.via = [(float(v), {"address": v}) for v in via]
        return route


class WebTests(unittest.TestCase):
    def setUp(self):
        places = [place("Good Gas", 100, **GOOD), cafe("Diner", 100.4), cafe("Grill", 103)]
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        usage = fuel.Usage(os.path.join(folder.name, "usage.log"))

        def connect(limit):
            google = Trip(places, limit)
            google.usage = usage
            return google
        self.planner = web.Planner(connect, usage)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), web.handler(self.planner))
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def send(self, method="POST", path="/plan", body=None, **headers):
        link = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {k.replace("_", "-"): v for k, v in headers.items()}
        if body is not None:
            headers.setdefault("Content-Type", "application/json")
        link.request(method, path, json.dumps(body) if body is not None else None, headers)
        reply = link.getresponse()
        text = reply.read()
        link.close()
        return reply.status, text

    def test_page_and_plan(self):
        status, page = self.send("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"moto-fuel", page)
        status, body = self.send(body={"origin": "0", "destination": "200", "via": [],
                                       "date": "", "depart": "", "max_leg": "115"})
        plan = json.loads(body)
        self.assertEqual((status, plan["safe"]), (200, True))
        self.assertEqual([s["name"] for s in plan["days"][0]["stops"]], ["Good Gas"])
        self.assertAlmostEqual(sum(plan["days"][0]["legs"]), 200, places=1)
        self.assertLess(self.planner.left, fuel.MCP_SEARCH_LIMIT)

    def test_replan_is_free_even_when_searches_run_out(self):
        trip = {"origin": "0", "destination": "200"}
        first = json.loads(self.send(body=trip)[1])
        self.planner.left = 0
        again = json.loads(self.send(body={**trip, "date": "2027-06-05"})[1])
        self.assertEqual((first["reused"], again["reused"], again["searches"]), (False, True, 0))
        self.assertEqual(again["usage"]["month"], first["searches"])
        self.assertEqual(json.loads(self.send("GET", "/usage")[1])["month"], first["searches"])
        status, body = self.send(body={**trip, "refresh": True})
        self.assertEqual(status, 400)
        self.assertIn("Restart", json.loads(body)["error"])

    def test_lunch(self):
        trip = {"origin": "0", "destination": "200", "date": "2027-06-05", "depart": "10:00",
                "lunch": "12:00"}
        [day] = json.loads(self.send(body=trip)[1])["days"]
        lunch = day["lunch"]
        self.assertEqual([c["name"] for c in lunch["choices"]], ["Diner", "Grill"])
        self.assertEqual([c["chosen"] for c in lunch["choices"]], [True, False])
        self.assertEqual((day["extras"][0]["after"], lunch["choices"][0]["stop"]), (1, 1))
        other = json.loads(self.send(body={**trip, "lunch_pick": [2]})[1])
        self.assertTrue(other["days"][0]["lunch"]["choices"][1]["chosen"])
        self.assertEqual(other["searches"], 0)
        plain = json.loads(self.send(body={"origin": "0", "destination": "200"})[1])
        self.assertEqual(plain["days"][0]["lunch"]["choices"], [])

    def test_own_stop_and_stay(self):
        trip = {"origin": "0", "destination": "200", "via": [
            {"place": "50", "minutes": 20, "overnight": False},
            {"place": "110", "minutes": 0, "overnight": True}]}
        first, second = json.loads(self.send(body=trip)[1])["days"]
        self.assertEqual((first["overnight"], first["end_name"]), (True, "110"))
        self.assertEqual([(e["place"], e["minutes"]) for e in first["extras"]], [("50", 20)])
        self.assertEqual((second["day"], second["title"]), ("Day 2", "110 to 200"))

    def test_km_and_fuel(self):
        trip = {"origin": "0", "destination": "200", "units": "km", "fuel": "98"}
        plan = json.loads(self.send(body=trip)[1])
        [day] = plan["days"]
        self.assertAlmostEqual(day["miles"], 321.9, places=1)
        self.assertAlmostEqual(sum(day["legs"]), 321.9, places=1)
        self.assertAlmostEqual(day["stops"][0]["mile"], 160.9, places=1)
        self.assertAlmostEqual(plan["limit"], 185)
        self.assertEqual((plan["unit"]["short"], day["stops"][0]["fuel"]), ("km", "not listed"))

    def test_errors_are_readable(self):
        status, body = self.send(body={"origin": "0"})
        self.assertEqual(status, 400)
        self.assertIn("destination", json.loads(body)["error"])
        self.assertEqual(self.send(body=[1])[0], 400)

    def test_other_sites_cant_use_the_key(self):
        trip = {"origin": "0", "destination": "200"}
        self.assertEqual(self.send(body=trip, Origin="https://evil.example")[0], 403)
        self.assertEqual(self.send(body=trip, Host="evil.example")[0], 403)
        self.assertEqual(self.send(body=trip, Content_Type="text/plain")[0], 403)
        self.assertEqual(self.send("GET", "/fuel.py")[0], 404)
        self.assertEqual(self.planner.left, fuel.MCP_SEARCH_LIMIT)


if __name__ == "__main__":
    unittest.main()
