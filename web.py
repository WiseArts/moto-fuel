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


def plan_data(google, origin, destination, via, rules):
    """Everything the page draws. 'mile' is the position on the route."""
    route = google.route(origin, destination, via)
    stations = fuel.find_stations(google, route, 2)
    stops, legs = fuel.plan(google, origin, destination, route, stations, rules)
    bare = fuel.stretches(stations, route, rules)
    notes = fuel.flags(stops, legs, bare, route, rules)
    fields = ("mile", "name", "address", "rating", "reviews", "open_24h", "premium")

    def arrive(i):
        at = rules.arrival(sum(legs[:i + 1]), i)
        return f"{at:%a} {at.hour % 12 or 12}:{at:%M %p}" if at else None

    return {
        "origin": origin, "destination": destination,
        "miles": route.miles, "legs": legs, "limit": rules.high,
        "safe": max(legs) <= rules.high, "hours_checked": bool(rules.day),
        "stops": [{**{f: s[f] for f in fields}, "arrive": arrive(i), "flags": notes[i]}
                  for i, s in enumerate(stops)],
        "end": {"arrive": arrive(len(stops)), "flags": notes[-1]},
        "stretches": [{"miles": n, "from": a, "to": b, "dry": n >= fuel.DRY_MILES}
                      for n, a, b in bare],
        "stations": [{f: s[f] for f in fields} for s in stations if not s["doubt"]],
        "links": fuel.map_links(origin, destination, route, stops),
    }


class Planner:
    """Runs one plan at a time and keeps count of paid searches."""

    def __init__(self, connect=lambda limit: fuel.Google(fuel.get_key(), limit)):
        self.connect = connect
        self.left = fuel.MCP_SEARCH_LIMIT
        self.lock = threading.Lock()

    def plan(self, args):
        origin, destination, via, rules = fuel.read_args(args)
        with self.lock:
            if self.left <= 0:
                raise fuel.FuelError(
                    f"This run has used its {fuel.MCP_SEARCH_LIMIT} station searches. "
                    "Stop and start the page to continue.")
            google = self.connect(min(100, self.left))
            try:
                return plan_data(google, origin, destination, via, rules)
            finally:
                self.left -= google.searches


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
