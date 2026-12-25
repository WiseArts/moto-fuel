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
from itertools import zip_longest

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
HOTEL_FIELDS = MEAL_FIELDS + ",places.nationalPhoneNumber,places.googleMapsUri"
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
NOT_PUBLIC = re.compile(r"pacific pride|\bcfn\b|card ?lock|petrocard|\bcng\b|\bas ?24\b",
                        re.I)

TRAVEL_CENTER = re.compile(
    r"flying j|\bpilot\b|love'?s|\bta\b|petro\b(?!.canada)|space age"
    r"|travel (center|centre|stop|plaza)|truck ?(stop|plaza)|truck & travel|roadhouse|autohof"
    r"|rastst(ä|ae)tte|autogrill|roadchef|welcome break|motorway services|onroute"
    r"|[áa]rea de servicio|aire de ", re.I)

HIGH_OCTANE = {"SP98", "SP99", "SP100"}
REGULAR_UP = {"REGULAR_UNLEADED", "MIDGRADE", "PREMIUM", "SP91", "SP92", "SP95", *HIGH_OCTANE}
GASOLINE = REGULAR_UP | {"SP91_E10", "SP95_E10"}
# Google's names for fuel that suits a bike needing each grade: that one or better.
# Numbers are the octane on pumps outside North America, where 95 is about US 91.
GRADES = {
    "premium": {"PREMIUM", "SP95", "SP95_E10", *HIGH_OCTANE},
    "midgrade": {"MIDGRADE", "PREMIUM", "SP95", "SP95_E10", *HIGH_OCTANE},
    "regular": GASOLINE,
    "91": REGULAR_UP,
    "95": {"PREMIUM", "SP95", *HIGH_OCTANE},
    "95 E10": {"PREMIUM", "SP95", "SP95_E10", *HIGH_OCTANE},
    "98": HIGH_OCTANE,
    "any": None,
}
STOP_MINUTES = 18
THIN_MILES = 25          # no usable station for this long: thin
DRY_MILES = 50           # and for this long: dry, so top off before it
GOOD_RATING = 4.2
ENOUGH_REVIEWS = 20
LUNCH_MINUTES = 50
LUNCH_WINDOW = 75        # most minutes a lunch place can be from the time asked for
CHOICES = 3              # most lunch places, or hotels, to offer
CELLS = {"meals": 10, "hotels": 20}   # miles of route in one search
NEAR_FUEL = 1            # miles from a fuel stop that count as the same stop
NOT_SIT_DOWN = {
    "fast_food_restaurant", "meal_takeaway", "meal_delivery", "gas_station", "food_court",
    "convenience_store", "grocery_store", "supermarket", "coffee_shop", "donut_shop",
    "ice_cream_shop", "dessert_shop", "bakery", "sandwich_shop", "juice_shop", "lodging"}
HOTEL_TYPES = {"hotel", "motel", "inn", "resort_hotel", "extended_stay_hotel",
               "bed_and_breakfast"}
MIN_DAY = 150            # shortest day length to plan
WALK = 0.5               # miles to dinner that count as walking distance
FILL_NEAR = 3            # most miles from a hotel to the evening fill-up
FILL_BEFORE = 25         # and, for the rider's own place, how far back to look
LINK_STOPS = 9           # most waypoints Google allows in one Maps link
LINK_LENGTH = 2048       # and its most characters
MCP_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
PLAN_SEARCH_LIMIT = 200  # searches in one plan
MCP_SEARCH_LIMIT = 300   # searches per server run, over all calls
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

    Each line is 'YYYY-MM count', plus 'meals' for food and hotel searches, which Google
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

    def __init__(self, key, max_requests=PLAN_SEARCH_LIMIT, usage=None):
        self.key = key
        self.usage = usage
        self.max_requests = max_requests
        self.searches = 0        # all of them
        self.meal_searches = 0   # food and hotels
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
            mile += leg.get("distanceMeters", 0) / METERS_PER_MILE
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

    def hotels(self, points):
        """Every place to stay Google gives for one piece of route."""
        return self.search(points, "hotel", "lodging", HOTEL_FIELDS, "meals")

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

def fuels(place):
    """The kinds of fuel Google has prices for."""
    return {p.get("type") for p in place.get("fuelOptions", {}).get("fuelPrices", [])} - {None}


def grade(place, wanted="premium"):
    """'yes', 'not listed' (other gasoline is priced), or 'unknown' (no data)."""
    if wanted == "any" or fuels(place) & GRADES[wanted]:
        return "yes"
    return "not listed" if fuels(place) & GASOLINE else "unknown"


def open_24h(place):
    """True, False, or None when Google has no hours."""
    periods = place.get("regularOpeningHours", {}).get("periods")
    if not periods:
        return None
    return len(periods) == 1 and "close" not in periods[0]


def doubt(place, priced_here=True):
    """Why a rider shouldn't count on this place for gas, or '' if it looks fine.

    'priced_here' is whether Google has fuel prices in this country at all.
    """
    if place.get("businessStatus") == "CLOSED_TEMPORARILY":
        return "temporarily closed"
    if NOT_PUBLIC.search(name_of(place)):
        return "cardlock/CNG"
    sold = fuels(place)
    if sold and sold <= {"LPG", "METHANE"}:
        return "LPG/CNG only"
    if not sold & GASOLINE and place.get("userRatingCount", 0) < MIN_REVIEWS:
        # With no prices to go by, posted hours are a sign of a real station.
        if priced_here or open_24h(place) is None:
            return "unverified"
    return ""


def unpriced_countries(places):
    """Countries where Google seems to have no fuel prices, such as Mexico."""
    seen = {}
    for place in places:
        country = place.get("formattedAddress", "").split(", ")[-1]
        seen.setdefault(country, []).append(bool(fuels(place)))
    return {country for country, priced in seen.items()
            if country not in ("", "USA", "Canada") and sum(priced) < len(priced) / 10}


def gaps(miles, start, end):
    """(length, from, to) between neighbouring stations, ends included."""
    marks = [start, *sorted(m for m in miles if start <= m <= end), end]
    return [(b - a, a, b) for a, b in zip(marks, marks[1:])]


def merge(places, doubt=doubt):
    """One place per street address: a pump and its shop are often listed apart."""
    groups = {}
    for place in places:
        address = place.get("formattedAddress", "").lower()
        if address[:1].isdigit():
            groups.setdefault(address, []).append(place)
            continue
        # "Hauptstr. 5" is one spot but "Eyre Hwy" is a long road, so check distance too.
        for n in range(len(groups) + 1):
            group = groups.setdefault((address or place["id"], n), [])
            if not group or miles_between(where(group[0]), where(place)) < 0.1:
                group.append(place)
                break
    # Best listing: usable, then has fuel data, then most reviewed.
    return [max(group, key=lambda p: (not doubt(p), bool(fuels(p) & GASOLINE),
                                      p.get("userRatingCount", 0)))
            for group in groups.values()]


def build(places, route, max_off):
    places = [p for p in places if p.get("businessStatus") != "CLOSED_PERMANENTLY"]
    unpriced = unpriced_countries(places)
    check = lambda p: doubt(p, p.get("formattedAddress", "").split(", ")[-1] not in unpriced)
    stations = []
    for place in merge(places, check):
        for mile, off in route.passes(where(place), max_off):
            stations.append({
                "id": place["id"], "mile": mile, "off_route": off,
                "name": name_of(place),
                "address": place.get("formattedAddress", ""),
                "rating": place.get("rating"), "reviews": place.get("userRatingCount", 0),
                "open_24h": open_24h(place), "doubt": check(place), "raw": place})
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


def name_of(place):
    return place.get("displayName", {}).get("text", "(no name)")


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

def picks(value):
    """[choice for day 1, day 2, ...] from 2, "1,2" or [1, 2]."""
    if isinstance(value, str):
        value = value.split(",") if value.strip() else []
    elif not isinstance(value, (list, tuple)):
        value = [] if value is None else [value]
    try:
        found = [int(v) for v in value]
    except (TypeError, ValueError):
        found = [0]
    if not all(1 <= v <= CHOICES for v in found):
        raise FuelError(f"Lunch and hotel picks must be 1 to {CHOICES}, one per day.")
    return found


class Units:
    """How distances are typed and shown. Everything inside is in miles."""

    def __init__(self, short, word, mile, speed, legs, day):
        self.short, self.word, self.mile = short, word, mile   # 'mile': units in one
        self.speed, self.legs, self.day = speed, legs, day     # usual values

    def of(self, miles):
        return miles * self.mile

    def far(self, miles, digits=0):
        return f"{self.of(miles):.{digits}f} {self.short}"


UNITS = {"mi": Units("mi", "miles", 1, 65, (70, 100, 115), MIN_DAY),
         "km": Units("km", "km", METERS_PER_MILE / 1000, 100, (110, 160, 185), 240)}


class Rules:
    """What the rider wants. Distances and speed come in their units, and are kept in miles."""

    def __init__(self, low=None, target=None, high=None, day=None, depart=None, today=None,
                 lunch=None, lunch_pick=1, day_miles=None, hotel_pick=1,
                 visits=(), units="mi", fuel="premium", speed=None):
        if units not in UNITS:
            raise FuelError("Units must be mi or km.")
        if fuel not in GRADES:
            raise FuelError(f"Fuel must be one of: {', '.join(GRADES)}.")
        self.units, self.fuel = UNITS[units], fuel
        speed = self.units.speed if speed is None else speed
        if not 10 <= speed <= 200:
            raise FuelError("Average speed must be 10 to 200.")
        low, target, high = (usual if n is None else n for n, usual
                             in zip((low, target, high), self.units.legs))
        if not 0 < low <= target <= high:
            raise FuelError("Leg lengths must go up: min, target, max.")
        self.low, self.target, self.high, self.speed = (
            n / self.units.mile for n in (low, target, high, speed))
        self.day, self.depart, self.today = day, depart, today
        if lunch and not (day and depart):
            raise FuelError("A lunch time needs a travel day and a departure time.")
        if day_miles and not day_miles >= self.units.day:
            raise FuelError(f"Distance per day must be {self.units.day} {self.units.word} "
                            "or more.")
        self.lunch, self.lunch_picks = lunch, picks(lunch_pick)
        self.day_miles = day_miles and day_miles / self.units.mile
        self.hotel_picks = picks(hotel_pick)
        self.number = 0    # which day of the trip, from 0
        self.used = 0      # miles already on the tank at the start
        self.visits = visits   # for each via place: (minutes there, whether overnight)
        self.waits = []    # (mile, minutes) spent at the rider's own stops that day
        self.meal = None   # the chosen place, once there is one

    def on_day(self, number, used, waits):
        """These rules for a later day of the trip."""
        rules = copy.copy(self)
        rules.number, rules.used, rules.waits = number, used, waits
        rules.day = self.day and self.day + timedelta(number)
        return rules

    def pick(self, chosen, choices):
        """The rider's choice for this day, or the first."""
        at = chosen[self.number] if self.number < len(chosen) else 1
        return choices[min(at, len(choices)) - 1]

    def arrival(self, mile, stops_before, marker=None):
        """'marker' is the place on the route, when 'mile' is Google's running total."""
        if not (self.day and self.depart):
            return None
        at = mile if marker is None else marker
        waits = self.waits + ([(self.meal["mile"], LUNCH_MINUTES)] if self.meal else [])
        return datetime.combine(self.day, self.depart) + timedelta(
            hours=mile / self.speed, minutes=stops_before * STOP_MINUTES
            + sum(minutes for place, minutes in waits if at > place))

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


def station_cost(s, fuel):
    """How much worse than ideal: 24h travel center, 4.2+ stars, right fuel, at the exit."""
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
    cost += {"yes": 0, "unknown": 1, "not listed": 2.5}[grade(s["raw"], fuel)]
    return cost + max(0, s["off_route"] - 0.5) * 2


def choose(stations, miles, rules, known):
    """The best chain of stops: [index, ...] into stations.

    Compared in order: miles over the limit, stops that would be closed, number of
    stops, then quality. 'known' holds Google's distance for legs already checked.
    """
    start, end = -1, len(stations)
    mile = lambda i: 0 if i == start else miles if i == end else stations[i]["mile"]
    used = lambda i: rules.used if i == start else 0
    quality = [station_cost(s, rules.fuel) for s in stations]
    layer, best = {start: ((0, 0, 0, 0), [])}, None
    # Two legs in a row that fit in one tank never need the stop between them,
    # so no sensible plan has more stops than this.
    for count in range(int(2 * miles / rules.high) + 3):
        following = {}
        for i, (cost, path) in layer.items():
            leg = known.get((i, end), miles - mile(i))
            over_end = max(0, leg + used(i) - rules.high)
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
                total = (round(cost[0] + max(0, leg + used(i) - rules.high), 3), cost[1] + shut,
                         count + 1, cost[3] + quality[j] + rules.leg_cost(leg, False))
                if j not in following or total < following[j][0]:
                    following[j] = (total, path + [j])
        # Another stop can't help once a plan has no long legs and no closed stops.
        if best[0][:2] == (0, 0) or not following:
            break
        layer = following
    return best[1]


def waypoint(end):
    """Google's form of a place the rider typed, or of a hotel or station."""
    if isinstance(end, str):
        return {"address": end}
    return {"placeId": end["id"]} if end["id"] else {"address": end["address"]}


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
            waypoint(origin) if a == start else {"placeId": usable[a]["id"]},
            waypoint(destination) if b == end else {"placeId": usable[b]["id"]},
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
    """A route and its stations, or one day of a longer one."""

    def __init__(self, route, stations, whole=None, start=0):
        self.route, self.stations, self.known = route, stations, {}
        self.whole, self.start = whole or self, start
        self.found = {}   # food and hotels so far, by kind and piece of the whole route
        self.days, self.hops = {}, {}
        self.loaded = datetime.now()

    def day(self, start, end, key):
        """The part of this trip from one mile to another."""
        if start == 0 and end == self.route.miles:
            return self
        if key not in self.days:
            route = Route(self.route.cut(start, end), end - start)
            route.via = [(m - start, stop) for m, stop in self.route.via if start < m < end]
            self.days[key] = Trip(
                route, [{**s, "mile": s["mile"] - start} for s in self.stations
                        if start < s["mile"] < end], self, start)
        return self.days[key]

    def search(self, google, kind, spans):
        """'meals' or 'hotels' near some stretches of this day, reusing past searches."""
        whole, size, cells = self.whole, CELLS[kind], set()
        for low, high in spans:
            low = self.start + max(0, low)
            high = self.start + min(self.route.miles - 0.01, high)
            cells.update(range(int(low // size), int(high // size) + 1))
        new = [cell for cell in sorted(cells) if (kind, cell) not in whole.found]
        with ThreadPoolExecutor(6) as pool:
            for cell, places in zip(new, pool.map(
                    lambda cell: getattr(google, kind)(whole.route.cut(
                        cell * size, min(whole.route.miles, (cell + 1) * size))), new)):
                whole.found[kind, cell] = places
        return list({p["id"]: p for cell in sorted(cells)
                     for p in whole.found[kind, cell]}.values())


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


def sit_down(place):
    """Whether this is a well-rated place to sit down and eat."""
    return (place.get("businessStatus", "OPERATIONAL") == "OPERATIONAL"
            and not NOT_SIT_DOWN & set(place.get("types", []))
            and (place.get("rating") or 0) >= 4 and place.get("userRatingCount", 0) >= 30)


def review_cost(rating, reviews):
    cost = (4.8 - rating) * 4 + (rating < GOOD_RATING or reviews < 100) * 3
    return cost - (min(2, math.log10(reviews / 100)) if reviews > 100 else 0)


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
    choices = []
    for place in filter(sit_down, trip.search(google, "meals", spans)):
        rating, reviews = place["rating"], place["userRatingCount"]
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
            cost = wait / 15 + off + (0 if beside else 3) + (shut is None) * 3
            choices.append((cost + review_cost(rating, reviews), {
                "raw": place,
                "id": place["id"], "mile": mile, "off_route": off,
                "name": name_of(place),
                "address": place.get("formattedAddress", ""),
                "kind": place.get("primaryTypeDisplayName", {}).get("text", ""),
                "rating": rating, "reviews": reviews, "hours_known": shut is not None,
                "fuel_miles": fuel_miles if beside else None,
                "fuel_id": stops[stop]["id"] if beside else None}))
    best = {}
    for cost, choice in sorted(choices, key=lambda c: c[0]):
        best.setdefault(choice["id"], choice)
    if not best:
        return [], (f"No well-rated sit-down place was found open near "
                    f"{rules.units.short} {rules.units.of(middle):.0f} "
                    "at lunchtime.")
    return list(best.values())[:CHOICES], ""


# --- Overnight stops ----------------------------------------------------------

def town_of(address):
    """'Ely' from '1 Main St, Ely, NV 89301, USA', and the like in other countries."""
    parts = address.split(", ")
    if len(parts) < 3:
        return address
    # These put a state or province between the town and the country.
    town = parts[-3 if parts[-1] in ("USA", "Canada", "Mexico", "Japan") else -2]
    words = [w for w in town.split() if not re.search(r"\d", w)]   # drop postal codes
    if len(words) > 1 and re.fullmatch(r"[A-Z]{2,3}", words[-1]):   # and 'SA' or 'BZ'
        words.pop()
    return " ".join(words) or town


def one_per_town(hotels):
    """The same hotels, with each town's best ahead of any town's second."""
    seen, ranked = {}, []
    for hotel in hotels:
        seen[hotel["town"]] = seen.get(hotel["town"], 0) + 1
        ranked.append((seen[hotel["town"]], hotel))
    return [hotel for _, hotel in sorted(ranked, key=lambda pair: pair[0])]


def evening(rules, miles):
    """About when a day of this many miles ends, or None without a departure time."""
    at = rules.arrival(miles, int(miles / rules.target) + 1)
    return at and at + timedelta(minutes=LUNCH_MINUTES if rules.lunch else 0)


def shut_at(place, at, rules):
    """True if closed then, None if unknown. With no travel day, False."""
    return bool(rules.day) and closed(place, at.date() if at else rules.day, at, rules.today)


def hotel_choices(google, trip, start, end, rules):
    """The best places to end a day that began at mile 'start' of the trip.

    Each has gas close by, so the next day can begin on a full tank.
    """
    arrive = lambda mile: evening(rules, mile - start)
    shut = lambda place, at: shut_at(place, at, rules)

    def fill_up(hotel, mile):
        options = []
        for s in trip.stations:
            if s["doubt"] or abs(s["mile"] - mile) > 5 or s["mile"] <= start:
                continue
            miles = miles_between(where(hotel), where(s["raw"]))
            closing = shut(s["raw"], arrive(mile))
            if miles <= FILL_NEAR and not closing:
                cost = station_cost(s, rules.fuel) + miles * 2 + (closing is None)
                options.append((cost, miles, s))
        return min(options, key=lambda o: o[0], default=None)

    ideal = start + rules.day_miles
    hotels = []
    for back in (50, 110):   # look further back only if there's nothing close
        low, high = ideal - back, min(ideal + 15, end - 1)
        for place in trip.search(google, "hotels", [(low, high)]):
            rating, reviews = place.get("rating") or 0, place.get("userRatingCount", 0)
            if (place.get("businessStatus", "OPERATIONAL") != "OPERATIONAL"
                    or not HOTEL_TYPES & set(place.get("types", []))
                    or rating < 4 or reviews < 50):
                continue
            for mile, off in trip.route.passes(where(place), 2):
                fill = low <= mile <= high and fill_up(place, mile)
                if not fill:
                    continue
                address = place.get("formattedAddress", "")
                hotels.append({
                    "id": place["id"], "mile": mile, "off_route": off,
                    "name": name_of(place), "address": address, "town": town_of(address),
                    "rating": rating, "reviews": reviews,
                    "phone": place.get("nationalPhoneNumber", ""),
                    "link": place.get("googleMapsUri", "").split("&g_mp=")[0],
                    "fill": fill[2], "fuel_miles": fill[1], "raw": place,
                    "cost": review_cost(rating, reviews) + off + abs(ideal - mile) / 20
                    + fill[0] / 3})
                break
        if hotels:
            break
    if not hotels:
        raise FuelError(
            "No well-reviewed hotel with gas nearby was found near "
            f"{rules.units.short} {rules.units.of(ideal):.0f} (end of day "
            f"{rules.number + 1}). Try another distance per day.")

    # Looking for dinner costs searches, so only do it for the likeliest hotels.
    likely = one_per_town(sorted(hotels, key=lambda h: h["cost"]))[:CHOICES * 2]
    food = list(filter(sit_down, trip.search(
        google, "meals", [(h["mile"] - 1, h["mile"] + 1) for h in likely])))
    for hotel in likely:
        at = arrive(hotel["mile"])
        if at:   # an hour to check in, and not before 17:30
            at = max(at + timedelta(hours=1), datetime.combine(at.date(), time(17, 30)))
        near = []
        for place in food:
            miles = miles_between(where(hotel["raw"]), where(place))
            if miles <= 2:
                closing = shut(place, at)
                if not closing:
                    near.append((miles > WALK, closing is None and bool(rules.day),
                                 review_cost(place["rating"], place["userRatingCount"]),
                                 miles, place))
        hotel["dinner"], hotel["dinners"] = None, sum(not far for far, *_ in near)
        if near:
            far, unknown, _, miles, place = min(near, key=lambda n: n[:3])
            hotel["dinner"] = {
                "name": name_of(place), "miles": miles, "rating": place["rating"],
                "reviews": place["userRatingCount"],
                "hours_known": bool(rules.day) and not unknown}
        hotel["cost"] += 4 if not hotel["dinners"] else 1 if hotel["dinners"] < 3 else 0
    return one_per_town(sorted(likely, key=lambda h: h["cost"]))[:CHOICES]


def place_key(end):
    return end if isinstance(end, str) else end["id"] or end["address"]


def own_stay(trip, place, mile, start, rules):
    """The rider's own place for the night, with the best station to fill up at."""
    spot = trip.route.point_at(mile)
    options = [(miles_between(spot, where(s["raw"])), s) for s in trip.stations
               if not s["doubt"] and start < s["mile"] and abs(s["mile"] - mile) <= FILL_BEFORE]
    at = evening(rules, mile - start)
    options = [o for o in options if not shut_at(o[1]["raw"], at, rules)] or options
    near = [(station_cost(s, rules.fuel) + miles * 2, miles, s) for miles, s in options
            if miles <= FILL_NEAR and abs(s["mile"] - mile) <= 5]
    before = [(mile - s["mile"], miles, s) for miles, s in options if s["mile"] <= mile]
    best = min(near or before, key=lambda o: o[0], default=(0, None, None))
    return {"id": "", "name": place, "address": place, "town": place, "mile": mile,
            "fill": best[2], "fuel_miles": best[1]}


def plan_days(google, origin, destination, rules, trip):
    """[Plan, ...], one for each riding day. Every day but the last ends at a bed."""
    visits = [(mile, stop["address"], *(visit or (0, False))) for (mile, stop), visit
              in zip_longest(trip.route.via, rules.visits[:len(trip.route.via)])]
    nights = [(mile, place) for mile, place, _, night in visits if night]
    marks = [0, *(mile for mile, _ in nights), trip.route.miles]
    if any(b - a < 1 for a, b in zip(marks, marks[1:])):
        raise FuelError("An overnight stay is at the start, the end or another stay. "
                        "Plan the trip as two if you're staying put for a day.")
    days, here, start, used = [], origin, 0, 0
    while True:
        today = rules.on_day(len(days), used, [
            (mile - start, minutes) for mile, _, minutes, night in visits
            if mile > start and minutes and not night])
        # Ride to the next place the rider chose to sleep, or to the end of the trip.
        end, bed = next((n for n in nights if n[0] > start), (trip.route.miles, None))
        hotels = []
        # A day may run 10% long, to save stopping just short of it.
        if rules.day_miles and end - start > rules.day_miles * 1.1:
            hotels = hotel_choices(google, trip, start, end, today)
            stay = today.pick(rules.hotel_picks, hotels)
        elif bed:
            stay = own_stay(trip, bed, end, start, today)
        else:
            part = trip.day(start, end, (place_key(here), destination))
            return days + [Plan(google, here, destination, today, part)]
        fill, hop = stay["fill"], 0
        key = (place_key(stay), fill and fill["id"])
        if fill:
            if key not in trip.hops:
                trip.hops[key] = google.leg_miles(waypoint(fill), waypoint(stay))
            hop = trip.hops[key]
        part = trip.day(start, stay["mile"], (place_key(here), *key))
        days.append(Plan(google, here, stay, today, part, hotels, hop))
        # With nowhere to fill up by the bed, tomorrow starts on what's left.
        used = days[-1].legs[-1] + (0 if days[-1].stops else used)
        here, start = stay, stay["mile"]


class Plan:
    """One finished day: stops, legs, lunch if asked for, and where the rider sleeps."""

    def __init__(self, google, origin, destination, rules, trip, hotels=(), hop=0):
        self.origin, self.destination, self.trip = origin, destination, trip
        self.rules = rules = copy.copy(rules)
        self.lunches, self.lunch_note = [], ""
        self.hotels = hotels
        self.stay = None if isinstance(destination, str) else destination
        fill = self.stay and self.stay["fill"]

        def choose_stops():
            if not fill:
                return plan(google, origin, destination, trip.route, trip.stations, rules,
                            trip.known)
            # The day's riding ends at the evening fill-up, then a short hop to bed.
            stops, legs = plan(google, origin, fill, trip.route, trip.stations, rules,
                               trip.known)
            mile = min(fill["mile"] - trip.start, trip.route.miles)
            return stops + [{**fill, "mile": mile}], legs + [hop]
        self.stops, self.legs = choose_stops()
        if rules.lunch:
            self.lunches, self.lunch_note = lunch_choices(google, trip, self.stops, rules)
            if self.lunches:
                rules.meal = rules.pick(rules.lunch_picks, self.lunches)
                # Eating moves later arrivals and adds a detour, so choose again.
                self.stops, self.legs = choose_stops()
                # New stops can shift lunch itself, so check its hours again.
                if closed(rules.meal["raw"], rules.day, self.meal_arrival(), rules.today):
                    self.lunch_note = (f"{rules.meal['name']} looks closed when you'd get "
                                       "there. Pick another place or lunch time.")
        self.bare = stretches(trip.stations, trip.route, rules)
        self.flags = flags(self.stops, self.legs, self.bare, trip.route, rules)
        if fill:
            self.flags[-2].append("fill up for tomorrow")
        elif self.stay:
            self.flags[-1].append(
                f"no gas within {rules.units.far(FILL_BEFORE)} before here")
        self.safe = max([self.legs[0] + rules.used, *self.legs]) <= rules.high
        self.links = map_links(origin, destination, trip.route, self.stops, rules.meal)

    def title(self):
        ends = [end if isinstance(end, str) else end["town"]
                for end in (self.origin, self.destination)]
        day = self.rules.day
        return (f"Day {self.rules.number + 1}" + (f", {day:%a %b} {day.day}" if day else ""),
                " to ".join(ends))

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

    def extras(self):
        """Lunch and the rider's own stops, in order, with the row each comes before."""
        route, meal = self.trip.route, self.rules.meal
        rows = [{"mile": mile, "place": stop["address"], "meal": None,
                 "minutes": sum(m for at, m in self.rules.waits if at == mile)}
                for mile, stop in route.via]
        if meal:
            rows.append({"mile": meal["mile"], "place": meal["name"], "meal": meal,
                         "minutes": LUNCH_MINUTES})
        for row in rows:
            row["after"] = sum(s["mile"] <= row["mile"] for s in self.stops)
            row["arrive"] = self.rules.arrival(row["mile"], row["after"])
        return sorted(rows, key=lambda row: row["mile"])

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
    rows, units = [], rules.units
    ends = [s["mile"] for s in stops] + [route.miles]
    for i, leg in enumerate(legs):
        notes = []
        if leg + (0 if i else rules.used) > rules.high:
            notes.append(f"OVER {units.of(rules.high):.0f} {units.word.upper()}")
        elif leg > rules.target:
            notes.append("long leg")
        if i < len(stops):
            s = stops[i]
            ahead = [g[0] for g in bare if g[1] < ends[i + 1] and g[2] > s["mile"]]
            if ahead and max(ahead) >= DRY_MILES:
                notes.append(f"MUST TOP OFF: {units.of(max(ahead)):.0f} dry {units.word} "
                             "ahead")
            elif ahead:
                notes.append(f"thin: {units.of(max(ahead)):.0f} {units.word} without gas ahead")
            shut = rules.closed(s, i)
            if shut:
                notes.append("CLOSED AT ARRIVAL" if rules.depart else "CLOSED THAT DAY")
            elif rules.day and shut is None:
                notes.append("hours unknown")
            listed = grade(s["raw"], rules.fuel)
            if listed != "yes":
                notes.append(f"{rules.fuel}{' octane' * rules.fuel.isdigit()} {listed}")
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
    ends = [(end, "") if isinstance(end, str) else (end["address"], end["id"])
            for end in (origin, destination)]
    points = [ends[0], *((a, i) for _, a, i in points), ends[1]]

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
    units = made.rules.units
    stop = made.beside(choice)
    facts = [f"{choice['rating']} stars ({choice['reviews']})", choice["kind"],
             f"{units.far(choice['fuel_miles'], 1)} from fuel stop {stop}" if stop
             else f"{units.short} {units.of(choice['mile']):.0f}, "
                  f"{units.far(choice['off_route'], 1)} off route",
             "" if choice["hours_known"] else "hours unknown"]
    return " | ".join(f for f in facts if f)


def hotel_text(h, units):
    dinner = h["dinner"]
    facts = [f"{h['rating']} stars ({h['reviews']})", h["phone"],
             f"gas {units.far(h['fuel_miles'], 1)}"]
    if dinner:
        facts.append(f"dinner {units.far(dinner['miles'], 1)}: {dinner['name']}, "
                     f"{dinner['rating']} stars{'' if dinner['hours_known'] else ', check hours'}")
        if h["dinners"]:
            facts.append(f"{h['dinners']} good place{'' if h['dinners'] == 1 else 's'} "
                         f"to eat within {units.far(WALK, 1)}")
    else:
        facts.append("no good sit-down dinner found nearby")
    return " | ".join(f for f in facts if f)


def trip_text(days):
    """The whole trip as text, one section for each day."""
    if len(days) == 1:
        return f"{plan_text(days[0])}\n{notes_text(days)}"
    units = days[0].rules.units
    parts = [f"{units.of(sum(sum(d.legs) for d in days)):.0f} {units.word} in {len(days)} days."]
    for made in days:
        day, ends = made.title()
        parts.append(f"=== {day}: {ends} ===\n{plan_text(made)}")
    return "\n\n".join([*parts, notes_text(days)])


def notes_text(days):
    rules, units, lines = days[0].rules, days[0].rules.units, []
    if len(days) > 1:
        lines.append("Each evening ends with a fill-up, and the distance from there to bed counts "
                     "toward the next morning's first leg.")
    if any(d.hotels for d in days):
        lines.append("Hotels are a shortlist: check rooms, prices and recent reviews before "
                     "booking. Distances to gas and dinner are straight lines.")
    if not rules.day:
        lines.append("Opening hours weren't checked. Add --date (and --depart) to check them.")
    elif rules.depart:
        meals = (f"{LUNCH_MINUTES} minutes for lunch" if any(d.rules.meal for d in days)
                 else "no meals")
        if any(d.rules.waits for d in days):
            meals += ", plus the time at your own stops"
        lines.append(f"Arrival times assume {units.of(rules.speed):.0f} "
                     f"{'mph' if units.mile == 1 else 'km/h'}, {STOP_MINUTES} minutes per fuel "
                     f"stop and {meals}, in the starting point's time zone. After a zone change, "
                     "check hours yourself.")
    lines.append("Data: Google Maps")
    if not all(d.safe for d in days):
        lines.append(f"\nNOT SAFE AS PLANNED: a leg is over "
                     f"{units.of(rules.high):.0f} {units.word} and no usable "
                     "station can split it. Change the route or carry fuel.")
    return "\n".join(lines)


def plan_text(made):
    lines, rules, stops, legs = [], made.rules, made.stops, made.legs
    units = rules.units
    say = lines.append
    pad = " " * 27

    def clock(at):
        return at.strftime("%a %H:%M") if at else "-"

    def extra_rows(i):
        for row in made.extras():
            if row["after"] == i:
                meal = row["meal"]
                kind = "LUNCH" if meal else "STOP" if row["minutes"] else "VIA"
                name = f"{row['place']}, {meal['address']}" if meal else row["place"]
                say(f"{'':>2} {'':>6} {'':>5}  {clock(row['arrive']):<9} {kind}: {name}")
                if meal:
                    say(pad + lunch_text(made, meal))
                elif row["minutes"]:
                    say(f"{pad}{row['minutes']:.0f} minutes")

    mile = 0
    say(f"{'#':>2} {'Mile' if units.mile == 1 else 'Km':>6} {'Leg':>5}  {'Arrive':<9} Stop")
    for i, leg in enumerate(legs):
        extra_rows(i)
        mile += leg
        last = i == len(stops)
        end = made.stay if last else stops[i]
        name = f"{end['name']}, {end['address']}" if end else made.destination
        if last and end:
            name = f"HOTEL: {name}" if made.hotels else f"STAY: {end['name']}"
        say(f"{'' if last else i + 1:>2} {units.of(mile):6.0f} {units.of(leg):5.0f}  "
            f"{clock(made.arrival(i)):<9} {name}")
        detail = [hotel_text(end, units)] if last and made.hotels else [] if last else [
            f"{stops[i]['rating']} stars ({stops[i]['reviews']})" if stops[i]["rating"]
            else "no rating",
            {True: "24h", False: "not 24h", None: "24h unknown"}[stops[i]["open_24h"]]]
        if detail + made.flags[i]:
            say(pad + " | ".join(detail + made.flags[i]))
    say(f"\n{units.of(sum(legs)):.0f} {units.word}, {len(stops)} fuel "
        f"stop{'' if len(stops) == 1 else 's'}. "
        f"{'' if rules.number else 'Assumes a full tank at the start. '}"
        "Legs are Google's driving distances"
        + (", including the lunch detour." if rules.meal else "."))
    if made.safe and not made.stay:
        left = rules.high - legs[-1] - (0 if stops else rules.used)
        say(f"You arrive with about {units.of(left):.0f} {units.word} left before "
            f"your {units.far(rules.high)} limit.")
    others = [(n, c) for n, c in enumerate(made.lunches, 1) if c is not rules.meal]
    if others:
        say("Other lunch choices:")
        for n, choice in others:
            say(f"  {n}. {choice['name']}, {choice['address']} ({lunch_text(made, choice)})")
    if made.lunch_note:
        say(made.lunch_note)
    others = [(n, h) for n, h in enumerate(made.hotels, 1) if h is not made.stay]
    if others:
        say("Other hotel choices:")
        for n, h in others:
            say(f"  {n}. {h['name']}, {h['address']} (day of "
                f"{units.far(h['mile'] - made.trip.start)} | {hotel_text(h, units)})")
    for n, h in enumerate(made.hotels, 1):
        if h["link"]:
            say(f"Reviews for hotel {n}: {h['link']}")
    for length, a, b in made.bare:
        kind = "Dry" if length >= DRY_MILES else "Thin"
        say(f"{kind} stretch: {units.of(length):.0f} {units.word}, from {units.short} "
            f"{units.of(a):.0f} to {units.of(b):.0f}.")
        for s in made.trip.stations:
            if a < s["mile"] < b and s["doubt"]:
                say(f"  Not counted, {s['doubt']}: {s['name']}, {s['address']} "
                    f"({units.short} {units.of(s['mile']):.0f})")
    for n, link in enumerate(made.links, 1):
        part = f" part {n} of {len(made.links)}" if len(made.links) > 1 else ""
        say(f"\nGoogle Maps{part}: {link}")
    return "\n".join(lines)


def list_text(route, stations, searches, rules):
    lines, units = [], rules.units
    say = lines.append
    fuel = rules.fuel.capitalize()
    say(f"{'Mile' if units.mile == 1 else 'Km':>6}  {'Off':>4}  {'Rating':<11} {'24h':<4} "
        f"{fuel:<11} Station")
    for s in stations:
        rating = f"{s['rating']} ({s['reviews']})" if s["rating"] else "-"
        hours = {True: "yes", False: "no", None: "?"}[s["open_24h"]]
        note = f" [{s['doubt'].upper()}]" if s["doubt"] else ""
        say(f"{units.of(s['mile']):6.1f}  {units.of(s['off_route']):4.1f}  {rating:<11} "
            f"{hours:<4} {grade(s['raw'], rules.fuel):<11} {s['name']}{note}, {s['address']}")
    usable = usable_miles(stations)
    gap, start, end = max(gaps(usable, 0, route.miles))
    say(f"\n{units.of(route.miles):.0f} {units.word}, {len(stations)} stations "
        f"({len(usable)} usable), {searches} station searches used.")
    say(f"Longest stretch without a usable station: {units.of(gap):.0f} {units.word} "
        f"({units.short} {units.of(start):.0f} to {units.of(end):.0f}).")
    say(f"'Off' is straight-line {units.word} from the route. Data: Google Maps")
    return "\n".join(lines)


# --- MCP server ---------------------------------------------------------------

TOOL = {
    "name": "plan_fuel_stops",
    "title": "Plan motorcycle fuel stops",
    "description": (
        "Plan fuel stops for a motorcycle trip, using real gas stations and Google "
        "driving distances. Use this instead of estimating fuel legs from exit numbers or "
        "memory. Returns each stop's leg miles, street address, rating, 24-hour status and "
        "warnings (over the leg limit, mandatory top-off, closed, fuel grade not listed), plus a "
        "Google Maps link. For a trip of several days, set distance_per_day "
        "to split it and get hotel choices for each night; they're a shortlist, so tell the "
        "rider to read reviews before booking. Otherwise call it once per riding day. "
        "Uses about 7 paid Google searches per 100 miles, plus about 10 to 20 a night. "
        "Planning the same places again within an hour, with another "
        "date or leg lengths, uses none. Keep every warning when reporting the plan."),
    "inputSchema": {
        "type": "object",
        "properties": {
            "origin": {"type": "string", "description": "Start, ideally a street address"},
            "destination": {"type": "string", "description": "End, ideally a street address"},
            "via": {"type": "array", "maxItems": 10,
                    "description": "The rider's own places, in order along the route: "
                                   "somewhere to pass through, to stop for some minutes, or "
                                   "to sleep (a friend's house, a booked hotel or rental)",
                    "items": {"anyOf": [{"type": "string"}, {
                        "type": "object", "required": ["place"], "properties": {
                            "place": {"type": "string"},
                            "minutes": {"type": "number", "minimum": 0,
                                        "description": "Time spent there"},
                            "overnight": {"type": "boolean",
                                          "description": "End the day here"}}}]}},
            "date": {"type": "string", "description": "Travel day, YYYY-MM-DD"},
            "depart": {"type": "string",
                       "description": "Start time, 24-hour HH:MM. Needs date."},
            "lunch": {"type": "string",
                      "description": "When the rider wants to eat, 24-hour HH:MM. Finds "
                                     "sit-down places. Needs date and depart."},
            "lunch_pick": {"type": "array",
                           "items": {"type": "integer", "minimum": 1, "maximum": CHOICES},
                           "description": "Which lunch choice to use, one number per day. "
                                          "Default 1"},
            "units": {"type": "string", "enum": list(UNITS),
                      "description": "Units for every distance and speed here and in the "
                                     "answer. Default mi"},
            "fuel": {"type": "string", "enum": list(GRADES),
                     "description": "Lowest grade the bike needs; better ones count too. "
                                    "Numbers are octane outside North America. '95 E10' "
                                    "means E10 is fine. Default premium"},
            "speed": {"type": "number",
                      "description": "Average moving speed, default 65 mph or 100 km/h"},
            "distance_per_day": {"type": "number", "minimum": MIN_DAY,
                                 "description": "Split the trip into days of about this "
                                                "length, each ending at a hotel near gas"},
            "hotel_pick": {"type": "array",
                           "items": {"type": "integer", "minimum": 1, "maximum": CHOICES},
                           "description": "Which hotel choice to use, one number per night. "
                                          "Default 1. Changing one changes later days"},
            "min_leg": {"type": "number", "description": "Default 70 mi or 110 km"},
            "target_leg": {"type": "number", "description": "Default 100 mi or 160 km"},
            "max_leg": {"type": "number", "description": "Hard limit, default 115 mi or 185 km"},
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
    via = via if isinstance(via, list) else [None]
    via = [{"place": v} if isinstance(v, str) else v for v in via]
    if not all(isinstance(v, dict) and isinstance(v.get("place"), str) and v["place"].strip()
               for v in via):
        raise FuelError("'via' must be a list of places.")
    if args.get("depart") and not args.get("date"):
        raise FuelError("'depart' needs 'date'.")
    try:
        day = date.fromisoformat(args["date"]) if args.get("date") else None
        depart = time.fromisoformat(args["depart"]) if args.get("depart") else None
        lunch = time.fromisoformat(args["lunch"]) if args.get("lunch") else None
        number = lambda name: float(args[name]) if args.get(name) else None
        day_miles, speed = number("distance_per_day"), number("speed")
        visits = [(float(v.get("minutes") or 0), v.get("overnight") is True) for v in via]
        if not all(0 <= minutes <= 720 for minutes, _ in visits):
            raise FuelError("Time at a stop must be 0 to 720 minutes.")
        legs = [number(name) for name in ("min_leg", "target_leg", "max_leg")]
    except (TypeError, ValueError) as err:
        raise FuelError(f"Bad value: {err}") from None
    return args["origin"], args["destination"], [v["place"] for v in via], Rules(
        *legs, day=day, depart=depart, lunch=lunch, day_miles=day_miles, visits=visits, speed=speed,
        units=args.get("units") or "mi", fuel=args.get("fuel") or "premium",
        lunch_pick=args.get("lunch_pick"), hotel_pick=args.get("hotel_pick"))


class Server:
    """A minimal MCP server over stdio: one JSON message per line."""

    def __init__(self, connect=lambda limit: Google(get_key(), limit, Usage())):
        self.connect = connect
        self.trips = Trips()
        self.left = MCP_SEARCH_LIMIT

    def call(self, args):
        origin, destination, via, rules = read_args(args)
        google = self.connect(min(PLAN_SEARCH_LIMIT, self.left))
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
        text += f" {google.meal_searches} food and hotel searches used."
    if reused and not google.searches:
        text += " No new searches."
    if google.usage:
        text += (f" This month: about {google.usage.month():,} of {FREE_SEARCHES:,} free "
                 f"station searches and {google.usage.month('meals'):,} of "
                 f"{FREE_SEARCHES:,} free food and hotel searches.")
    return text


def run_plan(google, origin, destination, via, rules, max_off=2, trips=None, refresh=False):
    """(plan as text, whether every leg is within the limit)"""
    trip, reused = (trips or Trips()).load(google, origin, destination, via, max_off, refresh)
    days = plan_days(google, origin, destination, rules, trip)
    return f"{trip_text(days)}\n{usage_text(google, reused)}", all(d.safe for d in days)


class Visit(argparse.Action):
    """Collects --via, --stop and --sleep as (place, minutes, overnight), in order."""

    def __call__(self, parser, args, value, option=None):
        minutes, place = value if option == "--stop" else (0, value)
        try:
            minutes = float(minutes)
        except ValueError:
            parser.error("--stop needs minutes, then a place")
        args.via = [*args.via, (place, minutes, option == "--sleep")]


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
    # All three go in one list, because their order along the route matters.
    parser.add_argument("--via", action=Visit, default=[], dest="via", metavar="PLACE",
                        help="place to pass through; repeatable, in route order")
    parser.add_argument("--stop", action=Visit, default=[], dest="via", nargs=2,
                        metavar=("MINUTES", "PLACE"), help="your own stop, with time spent")
    parser.add_argument("--sleep", action=Visit, default=[], dest="via", metavar="PLACE",
                        help="your own overnight stay: a friend's house, a booking")
    parser.add_argument("--max-off", type=float,
                        help="how far from the route to look (default 2 miles)")
    parser.add_argument("--max-requests", type=int, default=PLAN_SEARCH_LIMIT,
                        help=f"most searches to make (default {PLAN_SEARCH_LIMIT})")
    parser.add_argument("--legs", type=float, nargs=3, default=(None,) * 3,
                        metavar=("MIN", "TARGET", "MAX"),
                        help="leg lengths (default 70 100 115 mi, or 110 160 185 km)")
    parser.add_argument("--units", choices=UNITS, default="mi",
                        help="for every distance and speed (default mi)")
    parser.add_argument("--fuel", choices=GRADES, default="premium",
                        help="lowest grade your bike needs (default premium)")
    parser.add_argument("--speed", type=float,
                        help="average moving speed (default 65 mph or 100 km/h)")
    parser.add_argument("--date", type=date.fromisoformat, help="travel day, YYYY-MM-DD")
    parser.add_argument("--depart", type=time.fromisoformat, help="start time, HH:MM (24h)")
    parser.add_argument("--lunch", type=time.fromisoformat,
                        help="when to eat, HH:MM (24h); needs --date and --depart")
    parser.add_argument("--lunch-pick", metavar="N,N",
                        help="plan around lunch choice N, one per day (default 1)")
    parser.add_argument("--per-day", type=float, metavar="DISTANCE",
                        help="split the trip into days of about this length")
    parser.add_argument("--hotel-pick", metavar="N,N",
                        help="use hotel choice N, one per night (default 1)")
    parser.add_argument("--all", action="store_true",
                        help="list every station instead of planning stops")
    parser.add_argument("--inspect", action="store_true",
                        help="print one raw station and a count of fuel data, not the table")
    args = parser.parse_args()
    visits = [(minutes, night) for _, minutes, night in args.via]
    args.via = [place for place, _, _ in args.via]
    if args.depart and not args.date:
        parser.error("--depart needs --date")
    try:
        rules = Rules(*args.legs, day=args.date, depart=args.depart,
                      lunch=args.lunch, lunch_pick=args.lunch_pick,
                      day_miles=args.per_day, hotel_pick=args.hotel_pick, visits=visits,
                      units=args.units, fuel=args.fuel, speed=args.speed)
        max_off = 2 if args.max_off is None else args.max_off / rules.units.mile
        google = Google(get_key(), args.max_requests, Usage())
        if not (args.all or args.inspect):
            text, safe = run_plan(google, args.origin, args.destination, args.via, rules,
                                  max_off)
            print(text)
            sys.exit(0 if safe else 2)
        route = google.route(args.origin, args.destination, args.via)
        stations = find_stations(google, route, max_off)
    except FuelError as err:
        sys.exit(str(err))
    if args.inspect:
        unique = {s["id"]: s for s in stations}.values()
        priced = [s for s in unique if fuels(s["raw"]) & GASOLINE]
        if unique:
            print(json.dumps((priced or list(unique))[0]["raw"], indent=2))
        for answer in ("yes", "not listed", "unknown"):
            count = sum(grade(s["raw"], args.fuel) == answer for s in unique)
            print(f"{args.fuel} {answer}: {count}")
        print(f"hours known: {sum(s['open_24h'] is not None for s in unique)} of {len(unique)}")
        return
    print(list_text(route, stations, google.searches, rules))
    print(usage_text(google))


if __name__ == "__main__":
    main()
