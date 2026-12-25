#!/usr/bin/env python3
"""Plan motorcycle fuel stops along a route, from real stations and distances."""
import argparse
import copy
import json
import math
import os
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from bisect import bisect_left
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta

ROUTES_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
ROUTE_FIELDS = ("routes.distanceMeters,routes.legs.distanceMeters,"
                "routes.polyline.encodedPolyline")
STATION_FIELDS = ",".join(
    ["nextPageToken"]
    + ["places." + f for f in (
        "id", "displayName", "formattedAddress", "location", "businessStatus",
        "rating", "userRatingCount", "regularOpeningHours", "currentOpeningHours",
        "fuelOptions")]
)
# No fuel fields here, which keeps these in a cheaper group with its own free searches.
MEAL_FIELDS = ",".join(
    ["nextPageToken"]
    + ["places." + f for f in (
        "id", "displayName", "formattedAddress", "location", "businessStatus", "rating",
        "userRatingCount", "regularOpeningHours", "currentOpeningHours", "types",
        "primaryTypeDisplayName")]
)
KEYCHAIN_SERVICE = "moto-fuel-google-key"
METERS_PER_MILE = 1609.344
EARTH_MILES = 3958.8
# Google returns only a sample (about 30 stations) for a long piece of route, well
# under its documented 60 limit. A 418-mile freeway route gave 144 stations in
# 85-mile pieces and 265 in 20-mile ones, so pieces are short and gaps re-searched.
SEGMENT_MILES = 20
RECHECK_GAP_MILES = 15   # search again inside any gap longer than this
MIN_REVIEWS = 10         # with no fuel prices, fewer reviews than this is doubtful
SAME_PASS_MILES = 10     # route returns to a station after this: a second pass

# Fleet-card or non-gasoline sites a rider can't count on.
NOT_PUBLIC = re.compile(r"pacific pride|\bcfn\b|card ?lock|petrocard|\bcng\b", re.I)

TRAVEL_CENTER = re.compile(
    r"flying j|\bpilot\b|love'?s|\bta\b|petro\b|space age|travel (center|stop|plaza)"
    r"|truck (stop|plaza)|truck & travel", re.I)

MPH = 65                 # average moving speed, for arrival estimates
STOP_MINUTES = 18
THIN_MILES = 25          # no usable station for this long: thin
DRY_MILES = 50           # and for this long: dry, so top off before it
GOOD_RATING = 4.2
ENOUGH_REVIEWS = 20
LUNCH_MINUTES = 50
LUNCH_CELL = 10          # miles of route in one restaurant search
LUNCH_WINDOW = 75        # most minutes a lunch place can be from the time asked for
LUNCH_CHOICES = 3
NEAR_FUEL = 1            # miles from a fuel stop that count as the same stop
NOT_SIT_DOWN = {
    "fast_food_restaurant", "meal_takeaway", "meal_delivery", "gas_station", "food_court",
    "convenience_store", "grocery_store", "supermarket", "coffee_shop", "donut_shop",
    "ice_cream_shop", "dessert_shop", "bakery", "sandwich_shop", "juice_shop", "lodging"}
LINK_STOPS = 9           # most waypoints Google allows in one Maps link
LINK_LENGTH = 2048       # and its most characters
MCP_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MCP_SEARCH_LIMIT = 300   # station searches per server run, over all calls
TRIP_SECONDS = 3600      # how long a trip's stations stay in memory
TRIP_COUNT = 10          # and how many trips
FREE_SEARCHES = 1000     # Google's free station searches a month (December 2026)
USAGE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "usage.log")


class FuelError(Exception):
    pass


# --- Google -----------------------------------------------------------------

def get_key():
    key = os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
    if not key and sys.platform == "darwin":
        found = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
            capture_output=True, text=True)
        key = found.stdout.strip() if found.returncode == 0 else ""
    if not key:
        raise FuelError("No Google key found. Set GOOGLE_MAPS_API_KEY or add it to "
                        f"the Keychain as '{KEYCHAIN_SERVICE}' (see README).")
    return key


class Usage:
    """Counts station searches by month. Holds no Google data.

    Each line is 'YYYY-MM count', plus 'meals' for restaurant searches, which Google
    counts separately. Only ever appending keeps it right when the page, the command
    line and an AI app run at once.
    """

    def __init__(self, path=USAGE_FILE):
        self.path = path

    def add(self, count=1, kind=""):
        try:
            with open(self.path, "a") as log:
                log.write(f"{date.today():%Y-%m} {count} {kind}".rstrip() + "\n")
        except OSError:
            pass   # a missing count mustn't stop a plan

    def month(self, kind=""):
        this, total = f"{date.today():%Y-%m}", 0
        try:
            with open(self.path) as log:
                for line in log:
                    parts = line.split()
                    if (len(parts) in (2, 3) and parts[0] == this and parts[1].isdigit()
                            and "".join(parts[2:]) == kind):
                        total += int(parts[1])
        except OSError:
            pass
        return total


class Google:
    """Makes the calls, and refuses to go past max_requests searches."""

    def __init__(self, key, max_requests=100, usage=None):
        self.key = key
        self.usage = usage
        self.max_requests = max_requests
        self.searches = 0        # all of them
        self.meal_searches = 0
        self.lock = threading.Lock()

    def post(self, url, body, fields):
        request = urllib.request.Request(
            url, data=json.dumps(body).encode(), method="POST",
            headers={"Content-Type": "application/json",
                     "X-Goog-Api-Key": self.key, "X-Goog-FieldMask": fields})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as err:
            text = err.read().decode(errors="replace")
            try:
                text = json.loads(text)["error"]["message"]
            except (ValueError, KeyError, TypeError):
                text = text[:300]
            raise FuelError(f"Google returned {err.code}: {text}") from None
        except (urllib.error.URLError, TimeoutError) as err:
            raise FuelError(f"Couldn't reach Google: {err}") from None

    def route(self, origin, destination, via=()):
        if len(via) > 10:
            raise FuelError("Use 10 via stops or fewer (more costs a higher rate).")
        found = self.directions({"address": origin}, {"address": destination},
                                [{"address": stop} for stop in via], ROUTE_FIELDS)
        route = Route(decode(found["polyline"]["encodedPolyline"]),
                      found["distanceMeters"] / METERS_PER_MILE)
        mile = 0
        for stop, leg in zip(via, found["legs"]):
            mile += leg["distanceMeters"] / METERS_PER_MILE
            route.via.append((mile, {"address": stop}))
        return route

    def leg_miles(self, start, end, via=()):
        """Google's driving miles between two waypoints."""
        found = self.directions(start, end, list(via), "routes.distanceMeters")
        return found.get("distanceMeters", 0) / METERS_PER_MILE

    def directions(self, start, end, via, fields):
        body = {"origin": start, "destination": end, "travelMode": "DRIVE",
                "routingPreference": "TRAFFIC_UNAWARE"}
        if "polyline" in fields:   # Google rejects the setting otherwise
            body["polylineQuality"] = "HIGH_QUALITY"
        if via:
            body["intermediates"] = via
        routes = self.post(ROUTES_URL, body, fields).get("routes")
        if not routes:
            raise FuelError("Google found no route between those places.")
        return routes[0]

    def stations(self, points):
        """Every result Google gives for one piece of route."""
        return self.search(points, "gas station", "gas_station", STATION_FIELDS)

    def meals(self, points):
        """Every restaurant Google gives for one piece of route."""
        return self.search(points, "restaurant", "restaurant", MEAL_FIELDS, "meals")

    def search(self, points, text, kind, fields, count_as=""):
        body = {"textQuery": text, "includedType": kind,
                "strictTypeFiltering": True, "pageSize": 20,
                "searchAlongRouteParameters":
                    {"polyline": {"encodedPolyline": encode(points)}}}
        found = []
        while True:
            with self.lock:
                if self.max_requests <= 0:
                    raise FuelError("This session has used all its searches. "
                                    "Restart moto-fuel to continue.")
                if self.searches >= self.max_requests:
                    raise FuelError(f"Stopped at {self.max_requests} searches. "
                                    "Raise --max-requests to allow more.")
                self.searches += 1
                self.meal_searches += count_as == "meals"
                if self.usage:
                    self.usage.add(kind=count_as)
            page = self.post(SEARCH_URL, body, fields)
            found += page.get("places", [])
            token = page.get("nextPageToken")
            if not token:
                return found
            body = dict(body, pageToken=token)


# --- Geometry ---------------------------------------------------------------

def decode(text):
    points, lat, lng, i = [], 0, 0, 0
    while i < len(text):
        delta = []
        for _ in range(2):
            shift = value = 0
            while True:
                byte = ord(text[i]) - 63
                i += 1
                value |= (byte & 31) << shift
                shift += 5
                if byte < 32:
                    break
            delta.append(~(value >> 1) if value & 1 else value >> 1)
        lat += delta[0]
        lng += delta[1]
        points.append((lat / 1e5, lng / 1e5))
    return points


def encode(points):
    out, last = [], (0, 0)
    for point in points:
        now = tuple(round(c * 1e5) for c in point)
        for a, b in zip(now, last):
            value = (a - b) << 1
            if a < b:
                value = ~value
            while value >= 32:
                out.append(chr((32 | (value & 31)) + 63))
                value >>= 5
            out.append(chr(value + 63))
        last = now
    return "".join(out)


def miles_between(a, b):
    lat1, lng1, lat2, lng2 = map(math.radians, (*a, *b))
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2)
    return 2 * EARTH_MILES * math.asin(math.sqrt(min(1, h)))


def between(a, b, t):
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)


class Route:
    CHUNK = 100

    def __init__(self, points, miles):
        if len(points) < 2 or miles <= 0:
            raise FuelError("That route has no length.")
        self.points, self.miles, self.via = points, miles, []
        marks = [0.0]
        for a, b in zip(points, points[1:]):
            marks.append(marks[-1] + miles_between(a, b))
        # Drawn lines cut corners slightly; stretch to Google's road distance.
        scale = miles / marks[-1]
        self.marks = [m * scale for m in marks]
        self.boxes = []
        for i in range(0, len(points) - 1, self.CHUNK):
            part = points[i:i + self.CHUNK + 1]
            lats, lngs = [p[0] for p in part], [p[1] for p in part]
            self.boxes.append((i, min(lats), max(lats), min(lngs), max(lngs)))

    def point_at(self, mile):
        i = max(1, min(bisect_left(self.marks, mile), len(self.marks) - 1))
        span = self.marks[i] - self.marks[i - 1]
        t = (mile - self.marks[i - 1]) / span if span else 0
        return between(self.points[i - 1], self.points[i], max(0, min(1, t)))

    def cut(self, start, end):
        inside = [p for p, m in zip(self.points, self.marks) if start < m < end]
        return [self.point_at(start), *inside, self.point_at(end)]

    def segments(self, target=SEGMENT_MILES):
        count = max(1, round(self.miles / target))
        size = self.miles / count
        return [(i * size, (i + 1) * size) for i in range(count)]

    def passes(self, place, max_off):
        """(mile, miles off route) for each time the route goes by a place."""
        lat, lng = place
        per_lat = math.radians(1) * EARTH_MILES
        per_lng = per_lat * math.cos(math.radians(lat))
        pad_lat, pad_lng = max_off / per_lat, max_off / per_lng
        groups, last = [], None
        for first, south, north, west, east in self.boxes:
            if not (south - pad_lat <= lat <= north + pad_lat
                    and west - pad_lng <= lng <= east + pad_lng):
                continue
            for i in range(first, min(first + self.CHUNK, len(self.points) - 1)):
                a, b = self.points[i], self.points[i + 1]
                ax, ay = (a[1] - lng) * per_lng, (a[0] - lat) * per_lat
                dx, dy = (b[1] - a[1]) * per_lng, (b[0] - a[0]) * per_lat
                length = dx * dx + dy * dy
                t = max(0, min(1, -(ax * dx + ay * dy) / length)) if length else 0
                off = math.hypot(ax + t * dx, ay + t * dy)
                if off > max_off:
                    continue
                mile = self.marks[i] + t * (self.marks[i + 1] - self.marks[i])
                if last is None or mile - last > SAME_PASS_MILES:
                    groups.append((mile, off))
                elif off < groups[-1][1]:
                    groups[-1] = (mile, off)
                last = mile
        return groups


# --- Stations ---------------------------------------------------------------

def premium(place):
    """'yes', 'not listed' (other grades are priced), or 'unknown' (no data)."""
    types = {p.get("type") for p in place.get("fuelOptions", {}).get("fuelPrices", [])}
    if "PREMIUM" in types:
        return "yes"
    return "not listed" if types & {"REGULAR_UNLEADED", "MIDGRADE"} else "unknown"


def open_24h(place):
    """True, False, or None when Google has no hours."""
    periods = place.get("regularOpeningHours", {}).get("periods")
    if not periods:
        return None
    return len(periods) == 1 and "close" not in periods[0]


def doubt(place):
    """Why a rider shouldn't count on this place for gas, or '' if it looks fine."""
    if place.get("businessStatus") == "CLOSED_TEMPORARILY":
        return "temporarily closed"
    if NOT_PUBLIC.search(place.get("displayName", {}).get("text", "")):
        return "cardlock/CNG"
    if premium(place) == "unknown" and place.get("userRatingCount", 0) < MIN_REVIEWS:
        return "unverified"
    return ""


def gaps(miles, start, end):
    """(length, from, to) between neighbouring stations, ends included."""
    marks = [start, *sorted(m for m in miles if start <= m <= end), end]
    return [(b - a, a, b) for a, b in zip(marks, marks[1:])]


def merge(places):
    """One place per street address: a pump and its shop are often listed apart."""
    groups = {}
    for place in places:
        address = place.get("formattedAddress", "")
        key = address.lower() if address[:1].isdigit() else place["id"]
        groups.setdefault(key, []).append(place)
    # Best listing: usable, then has fuel data, then most reviewed.
    return [max(group, key=lambda p: (not doubt(p), premium(p) != "unknown",
                                      p.get("userRatingCount", 0)))
            for group in groups.values()]


def build(places, route, max_off):
    stations = []
    for place in merge(p for p in places
                       if p.get("businessStatus") != "CLOSED_PERMANENTLY"):
        for mile, off in route.passes(where(place), max_off):
            stations.append({
                "id": place["id"], "mile": mile, "off_route": off,
                "name": place.get("displayName", {}).get("text", "(no name)"),
                "address": place.get("formattedAddress", ""),
                "rating": place.get("rating"), "reviews": place.get("userRatingCount", 0),
                "open_24h": open_24h(place), "premium": premium(place),
                "doubt": doubt(place), "raw": place})
    return sorted(stations, key=lambda s: s["mile"])


def usable_miles(stations):
    return [s["mile"] for s in stations if not s["doubt"]]


def find_stations(google, route, max_off):
    """Stations sorted by mile. Every long gap has been searched on its own."""
    places, checked = {}, set()
    with ThreadPoolExecutor(6) as pool:
        for found in pool.map(lambda part: google.stations(route.cut(*part)),
                              route.segments()):
            places.update((p["id"], p) for p in found)
    while True:
        stations = build(places.values(), route, max_off)
        todo = [(a, b) for length, a, b in gaps(usable_miles(stations), 0, route.miles)
                if length > RECHECK_GAP_MILES and (a, b) not in checked]
        if not todo:
            return stations
        for a, b in todo:
            checked.add((a, b))
            places.update((p["id"], p) for p in google.stations(route.cut(a, b)))


def where(place):
    return place["location"]["latitude"], place["location"]["longitude"]


# --- Opening hours ----------------------------------------------------------

def hours(place, day, today=None):
    """Opening spans [(from, to)] around a date, or None when Google has no hours.

    Google's current hours include holidays but cover only the next 7 days.
    """
    today = today or date.today()
    current = place.get("currentOpeningHours", {}).get("periods")
    regular = place.get("regularOpeningHours", {}).get("periods")
    if current and today <= day < today + timedelta(7):
        def moment(point):
            d = point["date"]
            at = datetime(d["year"], d["month"], d["day"],
                          point.get("hour", 0), point.get("minute", 0))
            # 'Truncated' means still open when the 7 days run out.
            return at + timedelta(days=1) if point.get("truncated") and at.hour else at
        if all("date" in p.get(edge, {"date": 1}) for p in current for edge in ("open", "close")):
            return [(moment(p["open"]), moment(p["close"]) if "close" in p else datetime.max)
                    for p in current]
    if not regular:
        return None
    spans = []
    for period in regular:
        if "close" not in period:
            return [(datetime.min, datetime.max)]
        opens, closes = ((p["day"] * 24 + p.get("hour", 0)) * 60 + p.get("minute", 0)
                         for p in (period["open"], period["close"]))
        length = timedelta(minutes=(closes - opens) % (7 * 24 * 60))
        for back in range(-1, 8):
            start = day - timedelta(back)
            if start.isoweekday() % 7 == period["open"]["day"]:
                at = datetime.combine(start, time(period["open"].get("hour", 0),
                                                  period["open"].get("minute", 0)))
                spans.append((at, at + length))
    return spans


def closed(place, day, arrive=None, today=None):
    """True if closed that day, or at the arrival time or an hour after it.

    None means unknown. The extra hour allows for running late.
    """
    if arrive:
        answers = []
        for at in (arrive, arrive + timedelta(hours=1)):
            spans = hours(place, at.date(), today)
            if spans is None:
                return None
            answers.append(any(a <= at < b for a, b in spans))
        return not all(answers)
    spans = hours(place, day, today)
    if spans is None:
        return None
    noon = datetime.combine(day, time(12))
    return not any(a.date() == day or a <= noon < b for a, b in spans)


# --- Choosing stops ---------------------------------------------------------

class Rules:
    def __init__(self, low=70, target=100, high=115, day=None, depart=None, today=None,
                 lunch=None, lunch_pick=1):
        if not 0 < low <= target <= high:
            raise FuelError("Leg lengths must go up: min, target, max.")
        self.low, self.target, self.high = low, target, high
        self.day, self.depart, self.today = day, depart, today
        if lunch and not (day and depart):
            raise FuelError("A lunch time needs a travel day and a departure time.")
        if lunch_pick not in range(1, LUNCH_CHOICES + 1):
            raise FuelError(f"Pick lunch 1 to {LUNCH_CHOICES}.")
        self.lunch, self.lunch_pick = lunch, lunch_pick
        self.meal = None   # the chosen place, once there is one

    def arrival(self, mile, stops_before, marker=None):
        """'marker' is the place on the route, when 'mile' is Google's running total."""
        if not (self.day and self.depart):
            return None
        eaten = self.meal and (mile if marker is None else marker) > self.meal["mile"]
        return datetime.combine(self.day, self.depart) + timedelta(
            hours=mile / MPH,
            minutes=stops_before * STOP_MINUTES + (LUNCH_MINUTES if eaten else 0))

    def closed(self, station, stops_before):
        if not self.day:
            return None
        return closed(station["raw"], self.day,
                      self.arrival(station["mile"], stops_before), self.today)

    def leg_cost(self, miles, last):
        if miles > self.target:
            return (miles - self.target) / 5
        if last:
            return 0
        return (self.target - miles) / 20 + max(0, self.low - miles) / 5


def station_cost(s):
    """How much worse than ideal: 24h travel center, 4.2+ stars, premium, at the exit."""
    cost = {True: 0, None: 1.5, False: 2}[s["open_24h"]]
    if not TRAVEL_CENTER.search(s["name"]):
        cost += 1
    if s["reviews"] < ENOUGH_REVIEWS or not s["rating"]:
        cost += 2.5
    elif s["rating"] < 3.5:
        cost += 6
    elif s["rating"] < 4:
        cost += 2.5
    elif s["rating"] < GOOD_RATING:
        cost += 1
    cost += {"yes": 0, "unknown": 1, "not listed": 2.5}[s["premium"]]
    return cost + max(0, s["off_route"] - 0.5) * 2


def choose(stations, miles, rules, known):
    """The best chain of stops: [index, ...] into stations.

    Compared in order: miles over the limit, stops that would be closed, number of
    stops, then quality. 'known' holds Google's distance for legs already checked.
    """
    start, end = -1, len(stations)
    mile = lambda i: 0 if i == start else miles if i == end else stations[i]["mile"]
    quality = [station_cost(s) for s in stations]
    layer, best = {start: ((0, 0, 0, 0), [])}, None
    # Two legs in a row that fit in one tank never need the stop between them,
    # so no sensible plan has more stops than this.
    for count in range(int(2 * miles / rules.high) + 3):
        following = {}
        for i, (cost, path) in layer.items():
            over_end = max(0, known.get((i, end), miles - mile(i)) - rules.high)
            leg = known.get((i, end), miles - mile(i))
            total = (round(cost[0] + over_end, 3), cost[1], count,
                     cost[3] + rules.leg_cost(leg, True))
            if best is None or total < best[0]:
                best = (total, path)
        for j in range(len(stations)):
            shut = int(rules.closed(stations[j], count) is True)
            for i, (cost, path) in layer.items():
                if mile(i) >= mile(j):
                    continue
                leg = known.get((i, j), mile(j) - mile(i))
                total = (round(cost[0] + max(0, leg - rules.high), 3), cost[1] + shut,
                         count + 1, cost[3] + quality[j] + rules.leg_cost(leg, False))
                if j not in following or total < following[j][0]:
                    following[j] = (total, path + [j])
        # Another stop can't help once a plan has no long legs and no closed stops.
        if best[0][:2] == (0, 0) or not following:
            break
        layer = following
    return best[1]


def plan(google, origin, destination, route, stations, rules, known=None):
    """Choose stops, check every leg with Google, and choose again if one is long.

    'known' collects checked legs. Pass it again only with the same stations.
    """
    usable = [s for s in stations if not s["doubt"]]
    start, end, known = -1, len(usable), {} if known is None else known
    meal = rules.meal
    waypoints = list(route.via)
    if meal:
        waypoints = sorted([*waypoints, (meal["mile"], {"placeId": meal["id"]})],
                           key=lambda point: point[0])

    def ends(leg):
        a, b = leg
        return (0 if a == start else usable[a]["mile"],
                route.miles if b == end else usable[b]["mile"])

    def has_meal(leg):
        low, high = ends(leg)
        return bool(meal) and low <= meal["mile"] < high

    # The leg with lunch in it includes the detour, so it's measured afresh.
    everyday, known = known, {leg: far for leg, far in known.items() if not has_meal(leg)}

    def check(leg):
        a, b = leg
        low, high = ends(leg)
        return google.leg_miles(
            {"address": origin} if a == start else {"placeId": usable[a]["id"]},
            {"address": destination} if b == end else {"placeId": usable[b]["id"]},
            [stop for mile, stop in waypoints
             if low < mile < high or (has_meal(leg) and mile == low == meal["mile"])])

    while True:
        path = [start, *choose(usable, route.miles, rules, known), end]
        legs = list(zip(path, path[1:]))
        new = [leg for leg in legs if leg not in known]
        if not new:
            everyday.update((leg, far) for leg, far in known.items() if not has_meal(leg))
            return [usable[i] for i in path[1:-1]], [known[leg] for leg in legs]
        with ThreadPoolExecutor(6) as pool:
            known.update(zip(new, pool.map(check, new)))


class Trip:
    def __init__(self, route, stations):
        self.route, self.stations, self.known = route, stations, {}
        self.meals = {}   # restaurants found so far, by piece of route
        self.loaded = datetime.now()


class Trips:
    """Recent trips, so changing the date or leg lengths needs no new searches.

    In memory only, and only briefly: Google's terms don't allow keeping station
    details.
    """

    def __init__(self, seconds=TRIP_SECONDS):
        self.seconds = seconds
        self.trips = {}
        self.lock = threading.Lock()

    def load(self, google, origin, destination, via=(), max_off=2, refresh=False):
        """(trip, whether it was already in memory)"""
        key = (*(" ".join(p.lower().split()) for p in (origin, destination, *via)), max_off)
        with self.lock:
            trip = self.trips.get(key)
        if trip and not refresh:
            return trip, True
        route = google.route(origin, destination, via)
        trip = Trip(route, find_stations(google, route, max_off))
        with self.lock:
            self.trips.pop(key, None)
            self.trips[key] = trip
            while len(self.trips) > TRIP_COUNT:
                del self.trips[next(iter(self.trips))]
        timer = threading.Timer(self.seconds, self.forget, (key, trip))
        timer.daemon = True
        timer.start()
        return trip, False

    def forget(self, key, trip):
        with self.lock:
            if self.trips.get(key) is trip:
                del self.trips[key]


# --- Lunch ------------------------------------------------------------------

def stops_before(stops, mile):
    return sum(s["mile"] < mile for s in stops)


def lunch_mile(route, stops, rules, when):
    """Where the rider is at lunchtime, or None if they aren't riding then."""
    first = rules.arrival(0, 0)
    last = rules.arrival(route.miles, len(stops))
    if not first + timedelta(minutes=30) <= when <= last:
        return None
    return min(range(int(route.miles) + 1),
               key=lambda m: abs(rules.arrival(m, stops_before(stops, m)) - when))


def lunch_choices(google, trip, stops, rules):
    """(best sit-down places near lunchtime, a note if there are none)"""
    route = trip.route
    when = datetime.combine(rules.day, rules.lunch)
    middle = lunch_mile(route, stops, rules, when)
    if middle is None:
        return [], "Lunch time is outside your riding hours, so no places were searched."

    def late(mile, count):
        return abs((rules.arrival(mile, count) - when).total_seconds()) / 60

    # Search around lunchtime, and around any fuel stop within an hour of it.
    spans = [(middle - 10, middle + 10)]
    spans += [(s["mile"] - 5, s["mile"] + 5) for n, s in enumerate(stops)
              if late(s["mile"], n) <= 60]
    cells = {cell for a, b in spans
             for cell in range(int(max(0, a) // LUNCH_CELL),
                               int(min(route.miles - 0.01, b) // LUNCH_CELL) + 1)}
    new = [cell for cell in sorted(cells) if cell not in trip.meals]
    with ThreadPoolExecutor(6) as pool:
        trip.meals.update(zip(new, pool.map(
            lambda cell: google.meals(route.cut(
                cell * LUNCH_CELL, min(route.miles, (cell + 1) * LUNCH_CELL))), new)))

    choices = []
    for place in {p["id"]: p for cell in sorted(cells) for p in trip.meals[cell]}.values():
        rating, reviews = place.get("rating") or 0, place.get("userRatingCount", 0)
        if (place.get("businessStatus", "OPERATIONAL") != "OPERATIONAL"
                or NOT_SIT_DOWN & set(place.get("types", []))
                or rating < 4 or reviews < 30):
            continue
        fuel_miles, stop = min(
            ((miles_between(where(place), where(s["raw"])), n) for n, s in enumerate(stops)),
            default=(math.inf, 0))
        for mile, off in route.passes(where(place), 2):
            beside = fuel_miles <= NEAR_FUEL and abs(stops[stop]["mile"] - mile) < 5
            if beside:   # fill up, then eat
                mile = max(mile, stops[stop]["mile"])
            count = stops_before(stops, mile) + (beside and stops[stop]["mile"] == mile)
            wait = late(mile, count)
            shut = closed(place, rules.day, rules.arrival(mile, count), rules.today)
            if wait > LUNCH_WINDOW or shut:
                continue
            cost = wait / 15 + off + (0 if beside else 3) + (4.8 - rating) * 4
            cost += (rating < GOOD_RATING or reviews < 100) * 3 + (shut is None) * 3
            cost -= min(2, math.log10(reviews / 100)) if reviews > 100 else 0
            choices.append((cost, {
                "id": place["id"], "mile": mile, "off_route": off,
                "name": place.get("displayName", {}).get("text", "(no name)"),
                "address": place.get("formattedAddress", ""),
                "kind": place.get("primaryTypeDisplayName", {}).get("text", ""),
                "rating": rating, "reviews": reviews, "hours_known": shut is not None,
                "fuel_miles": fuel_miles if beside else None,
                "fuel_id": stops[stop]["id"] if beside else None}))
    best = {}
    for cost, choice in sorted(choices, key=lambda c: c[0]):
        best.setdefault(choice["id"], choice)
    if not best:
        return [], (f"No well-rated sit-down place was found open near mile {middle} "
                    "at lunchtime.")
    return list(best.values())[:LUNCH_CHOICES], ""


class Plan:
    """A finished plan: stops, legs, and lunch if asked for."""

    def __init__(self, google, origin, destination, rules, trip, reused):
        self.origin, self.destination = origin, destination
        self.trip, self.reused = trip, reused
        self.rules = rules = copy.copy(rules)
        self.lunches, self.lunch_note = [], ""

        def choose_stops():
            return plan(google, origin, destination, trip.route, trip.stations, rules,
                        trip.known)
        self.stops, self.legs = choose_stops()
        if rules.lunch:
            self.lunches, self.lunch_note = lunch_choices(google, trip, self.stops, rules)
            if self.lunches:
                rules.meal = self.lunches[min(rules.lunch_pick, len(self.lunches)) - 1]
                # Eating moves later arrivals and adds a detour, so choose again.
                self.stops, self.legs = choose_stops()
                # New stops can shift lunch itself, so check its hours again.
                raw = next(p for found in trip.meals.values() for p in found
                           if p["id"] == rules.meal["id"])
                if closed(raw, rules.day, self.meal_arrival(), rules.today):
                    self.lunch_note = (f"{rules.meal['name']} looks closed when you'd get "
                                       "there. Pick another place or lunch time.")
        self.bare = stretches(trip.stations, trip.route, rules)
        self.flags = flags(self.stops, self.legs, self.bare, trip.route, rules)
        self.safe = max(self.legs) <= rules.high
        self.links = map_links(origin, destination, trip.route, self.stops, rules.meal)

    def arrival(self, i):
        """When the rider reaches stop i, or the end."""
        marker = self.stops[i]["mile"] if i < len(self.stops) else self.trip.route.miles
        return self.rules.arrival(sum(self.legs[:i + 1]), i, marker)

    def meal_after(self):
        """How many fuel stops come before lunch."""
        return sum(s["mile"] <= self.rules.meal["mile"] for s in self.stops)

    def meal_arrival(self):
        meal, count = self.rules.meal, self.meal_after()
        return self.rules.arrival(meal["mile"], count)

    def beside(self, choice):
        """The number of the fuel stop a lunch place is next to, or None."""
        ids = [s["id"] for s in self.stops]
        return ids.index(choice["fuel_id"]) + 1 if choice["fuel_id"] in ids else None


def stretches(stations, route, rules):
    """Gaps of THIN_MILES or more between stations usable on the travel day."""
    miles = [s["mile"] for s in stations if not s["doubt"]
             and not (rules.day and closed(s["raw"], rules.day, None, rules.today))]
    return [g for g in gaps(miles, 0, route.miles) if g[0] >= THIN_MILES]


def flags(stops, legs, bare, route, rules):
    """Warnings for each row: every stop, then the destination."""
    rows = []
    ends = [s["mile"] for s in stops] + [route.miles]
    for i, leg in enumerate(legs):
        notes = []
        if leg > rules.high:
            notes.append(f"OVER {rules.high:g} MILES")
        elif leg > rules.target:
            notes.append("long leg")
        if i < len(stops):
            s = stops[i]
            ahead = [g[0] for g in bare if g[1] < ends[i + 1] and g[2] > s["mile"]]
            if ahead and max(ahead) >= DRY_MILES:
                notes.append(f"MUST TOP OFF: {max(ahead):.0f} dry miles ahead")
            elif ahead:
                notes.append(f"thin: {max(ahead):.0f} miles without gas ahead")
            shut = rules.closed(s, i)
            if shut:
                notes.append("CLOSED AT ARRIVAL" if rules.depart else "CLOSED THAT DAY")
            elif rules.day and shut is None:
                notes.append("hours unknown")
            if s["premium"] != "yes":
                notes.append("premium " + s["premium"])
            if not s["rating"] or s["reviews"] < ENOUGH_REVIEWS:
                notes.append("few reviews")
            elif s["rating"] < 4:
                notes.append("low rating")
        rows.append(notes)
    return rows


# --- Command line -----------------------------------------------------------

def map_links(origin, destination, route, stops, meal=None):
    """Google Maps directions links through every stop, split to fit its limits."""
    points = [(s["mile"], s["address"], s["id"]) for s in stops]
    if meal:   # after a fuel stop at the same mile, because sorting keeps this order
        points.append((meal["mile"], meal["address"], meal["id"]))
    points += [(mile, stop["address"], "") for mile, stop in route.via]
    points.sort(key=lambda point: point[0])
    points = [(origin, ""), *((a, i) for _, a, i in points), (destination, "")]

    def link(part):
        query = {"api": 1, "travelmode": "driving",
                 "origin": part[0][0], "destination": part[-1][0]}
        if part[0][1]:
            query["origin_place_id"] = part[0][1]
        if part[-1][1]:
            query["destination_place_id"] = part[-1][1]
        if part[1:-1]:
            query["waypoints"] = "|".join(address for address, _ in part[1:-1])
            # IDs must pair up with waypoints, so send them only if all have one.
            if all(place for _, place in part[1:-1]):
                query["waypoint_place_ids"] = "|".join(place for _, place in part[1:-1])
        return "https://www.google.com/maps/dir/?" + urllib.parse.urlencode(query)

    links, at = [], 0
    while at < len(points) - 1:
        end = min(at + LINK_STOPS + 1, len(points) - 1)
        while end > at + 1 and len(link(points[at:end + 1])) > LINK_LENGTH:
            end -= 1
        links.append(link(points[at:end + 1]))
        at = end
    return links


def lunch_text(made, choice):
    stop = made.beside(choice)
    facts = [f"{choice['rating']} stars ({choice['reviews']})", choice["kind"],
             f"{choice['fuel_miles']:.1f} mi from fuel stop {stop}" if stop
             else f"mile {choice['mile']:.0f}, {choice['off_route']:.1f} mi off route",
             "" if choice["hours_known"] else "hours unknown"]
    return " | ".join(f for f in facts if f)


def plan_text(made):
    lines, rules, stops, legs = [], made.rules, made.stops, made.legs
    say = lines.append
    pad = " " * 27

    def clock(at):
        return at.strftime("%a %H:%M") if at else "-"

    def lunch_row(i):
        if rules.meal and made.meal_after() == i:
            say(f"{'':>2} {'':>6} {'':>5}  {clock(made.meal_arrival()):<9} "
                f"LUNCH: {rules.meal['name']}, {rules.meal['address']}")
            say(pad + lunch_text(made, rules.meal))

    mile = 0
    say(f"{'#':>2} {'Mile':>6} {'Leg':>5}  {'Arrive':<9} Stop")
    for i, leg in enumerate(legs):
        lunch_row(i)
        mile += leg
        last = i == len(stops)
        name = made.destination if last else f"{stops[i]['name']}, {stops[i]['address']}"
        say(f"{'' if last else i + 1:>2} {mile:6.0f} {leg:5.0f}  "
            f"{clock(made.arrival(i)):<9} {name}")
        detail = [] if last else [
            f"{stops[i]['rating']} stars ({stops[i]['reviews']})" if stops[i]["rating"]
            else "no rating",
            {True: "24h", False: "not 24h", None: "24h unknown"}[stops[i]["open_24h"]]]
        if detail + made.flags[i]:
            say(pad + " | ".join(detail + made.flags[i]))
    say(f"\n{sum(legs):.0f} miles, {len(stops)} fuel stops. Assumes a full tank at the "
        "start. Leg miles are Google's driving distances"
        + (", including the lunch detour." if rules.meal else "."))
    if stops or legs[0] <= rules.high:
        say(f"You arrive with about {max(0, rules.high - legs[-1]):.0f} miles left before "
            f"your {rules.high:g}-mile limit.")
    others = [(n, c) for n, c in enumerate(made.lunches, 1) if c is not rules.meal]
    if others:
        say("Other lunch choices:")
        for n, choice in others:
            say(f"  {n}. {choice['name']}, {choice['address']} ({lunch_text(made, choice)})")
    if made.lunch_note:
        say(made.lunch_note)
    for length, a, b in made.bare:
        kind = "Dry" if length >= DRY_MILES else "Thin"
        say(f"{kind} stretch: {length:.0f} miles, from mile {a:.0f} to {b:.0f}.")
        for s in made.trip.stations:
            if a < s["mile"] < b and s["doubt"]:
                say(f"  Not counted, {s['doubt']}: {s['name']}, {s['address']} "
                    f"(mile {s['mile']:.0f})")
    if not rules.day:
        say("Opening hours weren't checked. Add --date (and --depart) to check them.")
    elif rules.depart:
        meals = f"{LUNCH_MINUTES} minutes for lunch" if rules.meal else "no meals"
        say(f"Arrival times assume {MPH} mph, {STOP_MINUTES} minutes per fuel stop and "
            f"{meals}, in the starting point's time zone. After a zone change, "
            "check hours yourself.")
    for n, link in enumerate(made.links, 1):
        part = f" part {n} of {len(made.links)}" if len(made.links) > 1 else ""
        say(f"\nGoogle Maps{part}: {link}")
    say("Data: Google Maps")
    if not made.safe:
        say(f"\nNOT SAFE AS PLANNED: a leg is over {rules.high:g} miles and no usable "
            "station can split it. Change the route or carry fuel.")
    return "\n".join(lines)


def list_text(route, stations, searches):
    lines = []
    say = lines.append
    say(f"{'Mile':>6}  {'Off':>4}  {'Rating':<11} {'24h':<4} {'Premium':<11} Station")
    for s in stations:
        rating = f"{s['rating']} ({s['reviews']})" if s["rating"] else "-"
        hours = {True: "yes", False: "no", None: "?"}[s["open_24h"]]
        note = f" [{s['doubt'].upper()}]" if s["doubt"] else ""
        say(f"{s['mile']:6.1f}  {s['off_route']:4.1f}  {rating:<11} {hours:<4} "
              f"{s['premium']:<11} {s['name']}{note}, {s['address']}")
    usable = usable_miles(stations)
    gap, start, end = max(gaps(usable, 0, route.miles))
    say(f"\n{route.miles:.0f} miles, {len(stations)} stations ({len(usable)} usable), "
          f"{searches} station searches used.")
    say(f"Longest stretch without a usable station: {gap:.0f} miles "
          f"(mile {start:.0f} to {end:.0f}).")
    say("'Off' is straight-line miles from the route. Data: Google Maps")
    return "\n".join(lines)


# --- MCP server ---------------------------------------------------------------

TOOL = {
    "name": "plan_fuel_stops",
    "title": "Plan motorcycle fuel stops",
    "description": (
        "Plan fuel stops for one motorcycle riding day, using real gas stations and Google "
        "driving distances. Use this instead of estimating fuel legs from exit numbers or "
        "memory. Returns each stop's leg miles, street address, rating, 24-hour status and "
        "warnings (over the leg limit, mandatory top-off, closed, premium not listed), plus a "
        "Google Maps link. Call it once per riding day; each call uses about 7 paid Google "
        "searches per 100 miles. Planning the same places again within an hour, with another "
        "date or leg lengths, uses none. Keep every warning when reporting the plan."),
    "inputSchema": {
        "type": "object",
        "properties": {
            "origin": {"type": "string", "description": "Start, ideally a street address"},
            "destination": {"type": "string", "description": "End, ideally a street address"},
            "via": {"type": "array", "items": {"type": "string"}, "maxItems": 10,
                    "description": "Places the route must pass through, in order"},
            "date": {"type": "string", "description": "Travel day, YYYY-MM-DD"},
            "depart": {"type": "string",
                       "description": "Start time, 24-hour HH:MM. Needs date."},
            "lunch": {"type": "string",
                      "description": "When the rider wants to eat, 24-hour HH:MM. Finds "
                                     "sit-down places. Needs date and depart."},
            "lunch_pick": {"type": "integer", "minimum": 1, "maximum": LUNCH_CHOICES,
                           "description": "Which of the lunch choices to plan around, "
                                          "default 1"},
            "min_leg": {"type": "number", "description": "Miles, default 70"},
            "target_leg": {"type": "number", "description": "Miles, default 100"},
            "max_leg": {"type": "number", "description": "Hard limit in miles, default 115"},
            "refresh": {"type": "boolean",
                        "description": "Search again instead of reusing recent stations"},
        },
        "required": ["origin", "destination"],
    },
    "annotations": {"readOnlyHint": True, "openWorldHint": True},
}


def read_args(args):
    """(origin, destination, via, rules) from an app's JSON, checked."""
    if not isinstance(args, dict):
        raise FuelError("Expected a set of named values.")
    for name in ("origin", "destination"):
        if not isinstance(args.get(name), str) or not args[name].strip():
            raise FuelError(f"'{name}' is required.")
    via = args.get("via") or []
    if not isinstance(via, list) or not all(isinstance(v, str) for v in via):
        raise FuelError("'via' must be a list of places.")
    if args.get("depart") and not args.get("date"):
        raise FuelError("'depart' needs 'date'.")
    try:
        day = date.fromisoformat(args["date"]) if args.get("date") else None
        depart = time.fromisoformat(args["depart"]) if args.get("depart") else None
        lunch = time.fromisoformat(args["lunch"]) if args.get("lunch") else None
        pick = int(args.get("lunch_pick") or 1)
        legs = [float(args.get(name) or usual) for name, usual in
                (("min_leg", 70), ("target_leg", 100), ("max_leg", 115))]
    except (TypeError, ValueError) as err:
        raise FuelError(f"Bad value: {err}") from None
    return args["origin"], args["destination"], via, Rules(
        *legs, day=day, depart=depart, lunch=lunch, lunch_pick=pick)


class Server:
    """A minimal MCP server over stdio: one JSON message per line."""

    def __init__(self, connect=lambda limit: Google(get_key(), limit, Usage())):
        self.connect = connect
        self.trips = Trips()
        self.left = MCP_SEARCH_LIMIT

    def call(self, args):
        origin, destination, via, rules = read_args(args)
        google = self.connect(min(100, self.left))
        try:
            return run_plan(google, origin, destination, via, rules, trips=self.trips,
                            refresh=args.get("refresh") is True)[0]
        finally:
            self.left -= google.searches

    def answer(self, message):
        """The reply to one message, or None if it needs none."""
        if not isinstance(message, dict) or "method" not in message:
            return None
        if "id" not in message:
            return None
        method, params = message["method"], message.get("params") or {}
        reply = {"jsonrpc": "2.0", "id": message["id"]}
        if method == "initialize":
            asked = params.get("protocolVersion")
            reply["result"] = {
                "protocolVersion": asked if asked in MCP_VERSIONS else MCP_VERSIONS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "moto-fuel", "version": "0.1.0"}}
        elif method == "ping":
            reply["result"] = {}
        elif method == "tools/list":
            reply["result"] = {"tools": [TOOL]}
        elif method == "tools/call" and params.get("name") == TOOL["name"]:
            try:
                text, failed = self.call(params.get("arguments") or {}), False
            except FuelError as err:
                text, failed = str(err), True
            except Exception as err:   # keep serving; the details go to the log
                print(f"moto-fuel: {err!r}", file=sys.stderr)
                text, failed = f"The planner failed ({type(err).__name__}).", True
            reply["result"] = {"content": [{"type": "text", "text": text}], "isError": failed}
        elif method == "tools/call":
            reply["error"] = {"code": -32602, "message": f"Unknown tool: {params.get('name')}"}
        else:
            reply["error"] = {"code": -32601, "message": f"Method not found: {method}"}
        return reply

    def serve(self, lines, out):
        for line in lines:
            if not line.strip():
                continue
            try:
                reply = self.answer(json.loads(line))
            except ValueError:
                reply = {"jsonrpc": "2.0", "id": None,
                         "error": {"code": -32700, "message": "Parse error"}}
            if reply:
                out.write(json.dumps(reply) + "\n")
                out.flush()


def usage_text(google, reused=False):
    stations = google.searches - google.meal_searches
    text = ("Reused this trip's stations." if reused else f"{stations} station searches used.")
    if google.meal_searches:
        text += f" {google.meal_searches} restaurant searches used."
    if reused and not google.searches:
        text += " No new searches."
    if google.usage:
        text += (f" This month: about {google.usage.month():,} of {FREE_SEARCHES:,} free "
                 f"station searches and {google.usage.month('meals'):,} of "
                 f"{FREE_SEARCHES:,} free restaurant searches.")
    return text


def run_plan(google, origin, destination, via, rules, max_off=2, trips=None, refresh=False):
    """(plan as text, whether every leg is within the limit)"""
    trip, reused = (trips or Trips()).load(google, origin, destination, via, max_off, refresh)
    made = Plan(google, origin, destination, rules, trip, reused)
    return f"{plan_text(made)}\n{usage_text(google, reused)}", made.safe


def main():
    if sys.argv[1:2] == ["--web"]:
        import web
        web.serve(open_browser="--no-open" not in sys.argv[2:])
        return
    if sys.argv[1:] == ["--mcp"]:
        Server().serve(sys.stdin, sys.stdout)
        return
    parser = argparse.ArgumentParser(
        description=__doc__, epilog="Run with only --web for a page in your browser, or "
        "only --mcp to serve AI apps over MCP.")
    parser.add_argument("origin")
    parser.add_argument("destination")
    parser.add_argument("--via", action="append", default=[], help="stop on the way; repeatable")
    parser.add_argument("--max-off", type=float, default=2, help="miles from route (default 2)")
    parser.add_argument("--max-requests", type=int, default=100,
                        help="most searches to make (default 100)")
    parser.add_argument("--legs", type=float, nargs=3, default=(70, 100, 115),
                        metavar=("MIN", "TARGET", "MAX"), help="miles (default 70 100 115)")
    parser.add_argument("--date", type=date.fromisoformat, help="travel day, YYYY-MM-DD")
    parser.add_argument("--depart", type=time.fromisoformat, help="start time, HH:MM (24h)")
    parser.add_argument("--lunch", type=time.fromisoformat,
                        help="when to eat, HH:MM (24h); needs --date and --depart")
    parser.add_argument("--lunch-pick", type=int, default=1, metavar="N",
                        help="plan around lunch choice N (default 1)")
    parser.add_argument("--all", action="store_true",
                        help="list every station instead of planning stops")
    parser.add_argument("--inspect", action="store_true",
                        help="print one raw station and a count of fuel data, not the table")
    args = parser.parse_args()
    if args.depart and not args.date:
        parser.error("--depart needs --date")
    try:
        rules = Rules(*args.legs, day=args.date, depart=args.depart,
                      lunch=args.lunch, lunch_pick=args.lunch_pick)
        google = Google(get_key(), args.max_requests, Usage())
        if not (args.all or args.inspect):
            text, safe = run_plan(google, args.origin, args.destination, args.via, rules,
                                  args.max_off)
            print(text)
            sys.exit(0 if safe else 2)
        route = google.route(args.origin, args.destination, args.via)
        stations = find_stations(google, route, args.max_off)
    except FuelError as err:
        sys.exit(str(err))
    if args.inspect:
        unique = {s["id"]: s for s in stations}.values()
        priced = [s for s in unique if s["premium"] != "unknown"]
        if unique:
            print(json.dumps((priced or list(unique))[0]["raw"], indent=2))
        for answer in ("yes", "not listed", "unknown"):
            print(f"premium {answer}: {sum(s['premium'] == answer for s in unique)}")
        print(f"hours known: {sum(s['open_24h'] is not None for s in unique)} of {len(unique)}")
        return
    print(list_text(route, stations, google.searches))
    print(usage_text(google))


if __name__ == "__main__":
    main()
