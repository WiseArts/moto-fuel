"""A local web page for fuel.py. Start it with: python3 fuel.py --web"""
import json
import os
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import fuel

PORT = 8765
PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "page.html")
MAX_BODY = 20_000


STATION = ("mile", "name", "address", "rating", "reviews", "open_24h")
LUNCH = ("mile", "name", "address", "rating", "reviews", "kind", "off_route",
         "hours_known", "fuel_miles")
HOTEL = ("name", "address", "rating", "reviews", "phone", "link", "fuel_miles",
         "dinner", "dinners")


def clock(at):
    return f"{at.hour % 12 or 12}:{at:%M %p}"


def moment(at):
    return f"{at:%a} {clock(at)}" if at else None


DISTANCES = {"mile", "miles", "legs", "used", "fuel_miles", "off_route", "from", "to"}


def convert(data, times, key=""):
    """The same data with every distance in the rider's units."""
    if isinstance(data, dict):
        return {k: convert(v, times, k) for k, v in data.items()}
    if isinstance(data, list):
        return [convert(v, times, key) for v in data]
    return data * times if key in DISTANCES and data is not None else data


def day_data(made):
    """One day as the page draws it. 'mile' is the position on that day's route."""
    def station(s):
        return {**{f: s[f] for f in STATION}, "fuel": fuel.grade(s["raw"], made.rules.fuel)}

    meal, (day, ends) = made.rules.meal, made.title()
    return {
        "day": day, "title": ends,
        "end_name": made.stay["name"] if made.stay else made.destination,
        "overnight": bool(made.stay), "used": made.rules.used,
        "miles": made.trip.route.miles, "legs": made.legs, "safe": made.safe,
        "stops": [{**station(s), "arrive": moment(made.arrival(i)),
                   "flags": made.flags[i]} for i, s in enumerate(made.stops)],
        "end": {"arrive": moment(made.arrival(len(made.stops))), "flags": made.flags[-1]},
        "lunch": {
            "choices": [{**{f: c[f] for f in LUNCH}, "stop": made.beside(c),
                         "chosen": c is meal} for c in made.lunches],
            "note": made.lunch_note},
        "extras": [{**{f: row[f] for f in ("mile", "place", "minutes", "after")},
                    "lunch": bool(row["meal"]), "arrive": moment(row["arrive"])}
                   for row in made.extras()],
        "hotels": [{**{f: h[f] for f in HOTEL}, "miles": h["mile"] - made.trip.start,
                    "chosen": h is made.stay} for h in made.hotels],
        "stretches": [{"miles": n, "from": a, "to": b, "dry": n >= fuel.DRY_MILES}
                      for n, a, b in made.bare],
        "stations": [station(s) for s in made.trip.stations if not s["doubt"]],
        "links": made.links,
    }


def plan_data(google, origin, destination, via, rules, trips, refresh=False):
    """Everything the page draws."""
    trip, reused = trips.load(google, origin, destination, via, refresh=refresh)
    days = fuel.plan_days(google, origin, destination, rules, trip)
    return {
        "days": [convert(day_data(made), rules.units.mile) for made in days],
        "limit": rules.units.of(rules.high), "fuel": rules.fuel,
        "unit": {"short": rules.units.short, "word": rules.units.word,
                 "mile": rules.units.mile},
        "safe": all(made.safe for made in days), "hours_checked": bool(rules.day),
        "reused": reused, "loaded": clock(trip.loaded), "searches": google.searches}


class Planner:
    """Runs one plan at a time and keeps count of paid searches."""

    def __init__(self, connect=None, usage=None):
        self.usage = usage or fuel.Usage()
        self.connect = connect or (
            lambda limit: fuel.Google(fuel.get_key(), limit, self.usage))
        self.trips = fuel.Trips()
        self.left = fuel.MCP_SEARCH_LIMIT
        self.lock = threading.Lock()

    def plan(self, args):
        origin, destination, via, rules = fuel.read_args(args)
        with self.lock:
            google = self.connect(min(fuel.PLAN_SEARCH_LIMIT, self.left))
            try:
                return {**plan_data(google, origin, destination, via, rules, self.trips,
                                    args.get("refresh") is True), "usage": self.used()}
            finally:
                self.left -= google.searches

    def used(self):
        return {"month": self.usage.month(), "meals": self.usage.month("meals"),
                "free": fuel.FREE_SEARCHES}


def handler(planner):
    class Handler(BaseHTTPRequestHandler):
        def ours(self):
            """Only this page may use the key: refuse other sites and hostnames."""
            port = self.server.server_address[1]
            hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
            origin = self.headers.get("Origin")
            return (self.headers.get("Host") in hosts
                    and (origin is None or origin in {"http://" + h for h in hosts}))

        def reply(self, code, body, kind="application/json"):
            body = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
                             "script-src 'unsafe-inline'; connect-src 'self'; "
                             "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self.ours():
                self.reply(403, {"error": "Not allowed."})
            elif self.path == "/":
                with open(PAGE, "rb") as page:
                    self.reply(200, page.read(), "text/html")
            elif self.path == "/usage":
                self.reply(200, planner.used())
            else:
                self.reply(404, {"error": "Not found."})

        def do_POST(self):
            kind = self.headers.get("Content-Type", "").split(";")[0]
            if not self.ours() or kind != "application/json":
                return self.reply(403, {"error": "Not allowed."})
            if self.path != "/plan":
                return self.reply(404, {"error": "Not found."})
            try:
                size = int(self.headers.get("Content-Length", 0))
                if not 0 < size <= MAX_BODY:
                    raise ValueError
                args = json.loads(self.rfile.read(size))
            except ValueError:
                return self.reply(400, {"error": "The page sent something unreadable."})
            try:
                self.reply(200, planner.plan(args))
            except fuel.FuelError as err:
                self.reply(400, {"error": str(err)})
            except Exception as err:
                print(f"moto-fuel: {err!r}", file=sys.stderr)
                self.reply(500, {"error": f"The planner failed ({type(err).__name__})."})

        def log_message(self, *args):
            pass
    return Handler


def serve(planner=None, port=PORT, open_browser=True):
    planner = planner or Planner()
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), handler(planner))
    except OSError:   # port in use: take any free one
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler(planner))
    url = f"http://localhost:{server.server_address[1]}/"
    print(f"moto-fuel is at {url}  (Ctrl-C to stop)", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
