import http.client
import json
import threading
import unittest
from http.server import ThreadingHTTPServer

from test_fuel import GOOD, FakeGoogle, fuel, north, place
import web


class Trip(FakeGoogle):
    def route(self, origin, destination, via=()):
        return fuel.Route(north(200), 200)


class WebTests(unittest.TestCase):
    def setUp(self):
        places = [place("Good Gas", 100, **GOOD)]
        self.planner = web.Planner(lambda limit: Trip(places, limit))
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
        self.assertEqual([s["name"] for s in plan["stops"]], ["Good Gas"])
        self.assertAlmostEqual(sum(plan["legs"]), 200, places=1)
        self.assertLess(self.planner.left, fuel.MCP_SEARCH_LIMIT)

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
