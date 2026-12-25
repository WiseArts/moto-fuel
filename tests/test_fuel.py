import io
import tempfile
import time as clock
import json
import os
import sys
import unittest
from unittest import mock
import urllib.parse
from datetime import date, datetime, time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import fuel

MILE = 1 / (fuel.math.radians(1) * fuel.EARTH_MILES)  # one mile in degrees of latitude


def north(miles, step=1):
    return [(35 + m * MILE, -120.0) for m in range(0, miles + 1, step)]


def place(pid, mile, off=0, **extra):
    lat = 35 + mile * MILE
    lng = -120 + off * MILE / fuel.math.cos(fuel.math.radians(lat))
    return {"id": pid, "userRatingCount": 50, "displayName": {"text": pid}, "location": {"latitude": lat, "longitude": lng}, **extra}


class FakeGoogle(fuel.Google):
    """Answers from a list of places: paged, and only a sample of a busy piece."""

    SAMPLE = 30

    def __init__(self, places, max_requests=60):
        super().__init__("fake", max_requests)
        self.places = places

    def leg_miles(self, start, end, via=()):
        def mile(point):
            if "address" in point:
                return float(point["address"])
            return next((p["location"]["latitude"] - 35) / MILE for p in self.places
                        if p["id"] == point["placeId"])
        self.legs_checked = getattr(self, "legs_checked", 0) + 1
        return mile(end) - mile(start) + getattr(self, "extra", {}).get(end.get("placeId"), 0)

    def post(self, url, body, fields):
        line = fuel.decode(body["searchAlongRouteParameters"]["polyline"]["encodedPolyline"])
        low, high = min(p[0] for p in line), max(p[0] for p in line)
        kinds = {"restaurant": "restaurant", "lodging": "hotel", "gas_station": None}
        wanted = kinds[body["includedType"]]
        hits = [p for p in self.places if p.get("types", [None])[0] == wanted
                if low - 1e-4 <= p["location"]["latitude"] <= high + 1e-4][:self.SAMPLE]
        at = int(body.get("pageToken", 0))
        page = {"places": hits[at:at + 20]}
        if at + 20 < len(hits):
            page["nextPageToken"] = str(at + 20)
        return page


class Tests(unittest.TestCase):
    def test_polyline_matches_googles_published_example(self):
        text = "_p~iF~ps|U_ulLnnqC_mqNvxq`@"
        points = [(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)]
        self.assertEqual(fuel.decode(text), points)
        self.assertEqual(fuel.encode(points), text)

    def test_segments_cover_the_whole_route_in_short_pieces(self):
        for miles in (150, 200, 341, 1100):
            parts = fuel.Route(north(miles), miles).segments()
            self.assertEqual(parts[0][0], 0)
            self.assertAlmostEqual(parts[-1][1], miles)
            for (_, end), (start, _) in zip(parts, parts[1:]):
                self.assertAlmostEqual(end, start)
            for start, end in parts:
                self.assertTrue(15 <= end - start <= 25, (miles, end - start))

    def test_mile_marker_and_distance_off_route(self):
        [(mile, off)] = fuel.Route(north(200), 200).passes(fuel.where(place("a", 63.4, 1.5)), 2)
        self.assertAlmostEqual(mile, 63.4, places=1)
        self.assertAlmostEqual(off, 1.5, places=1)

    def test_markers_use_googles_road_distance(self):
        [(mile, _)] = fuel.Route(north(100), 110).passes(fuel.where(place("a", 50)), 2)
        self.assertAlmostEqual(mile, 55, places=1)

    def test_out_and_back_lists_station_both_ways(self):
        route = fuel.Route(north(100) + north(100)[-2::-1], 200)
        miles = [m for m, _ in route.passes(fuel.where(place("a", 30)), 2)]
        self.assertEqual([round(m) for m in miles], [30, 170])

    def test_dedupes_filters_and_finds_141_mile_gap(self):
        places = [place("a", 20), place("b", 85), place("far", 150, 9),
                  place("gone", 160, businessStatus="CLOSED_PERMANENTLY"), place("c", 226)]
        route = fuel.Route(north(255), 255)
        stations = fuel.find_stations(FakeGoogle(places), route, 2)
        self.assertEqual([s["id"] for s in stations], ["a", "b", "c"])
        self.assertAlmostEqual(
            max(fuel.gaps(fuel.usable_miles(stations), 0, 255))[0], 141, places=1)

    def test_gap_left_by_googles_sampling_is_searched_again(self):
        city = [place(f"city{i}", 40.2 + i * 0.02) for i in range(40)]
        google = FakeGoogle(city + [place("start", 38), place("hidden", 57), place("end", 66)])
        stations = fuel.find_stations(google, fuel.Route(north(80), 80), 2)
        self.assertIn("hidden", [s["id"] for s in stations])

    def test_doubtful_places_are_listed_but_dont_close_a_gap(self):
        places = [place("a", 10), place("Pacific Pride", 50),
                  place("shut", 60, businessStatus="CLOSED_TEMPORARILY"),
                  place("county yard", 70, userRatingCount=2), place("b", 100)]
        stations = fuel.find_stations(FakeGoogle(places), fuel.Route(north(100), 100), 2)
        self.assertEqual([s["doubt"] for s in stations],
                         ["", "cardlock/CNG", "temporarily closed", "unverified", ""])
        self.assertAlmostEqual(
            max(fuel.gaps(fuel.usable_miles(stations), 0, 100))[0], 90, places=1)

    def test_one_listing_per_address_keeps_the_one_with_fuel_data(self):
        premium = {"fuelOptions": {"fuelPrices": [{"type": "PREMIUM"}]}}
        shared = {"formattedAddress": "1 Main St"}
        merged = fuel.merge([{**place("shop", 5), **shared, "userRatingCount": 900},
                             {**place("pump", 5), **shared, **premium}])
        self.assertEqual([p["id"] for p in merged], ["pump"])
        self.assertEqual(len(fuel.merge([{**place("x", 5), "formattedAddress": "Weed, CA"},
                                         {**place("y", 6), "formattedAddress": "Weed, CA"}])), 2)

    def test_request_limit_stops_the_run(self):
        with self.assertRaises(fuel.FuelError):
            fuel.find_stations(FakeGoogle([], 2), fuel.Route(north(400), 400), 2)

    def test_missing_data_is_unknown_not_no(self):
        prices = lambda *types: {"fuelOptions": {"fuelPrices": [{"type": t} for t in types]}}
        self.assertEqual(fuel.grade({}), "unknown")
        self.assertEqual(fuel.grade(prices("DIESEL")), "unknown")
        self.assertEqual(fuel.grade(prices("REGULAR_UNLEADED")), "not listed")
        self.assertEqual(fuel.grade(prices("REGULAR_UNLEADED", "PREMIUM")), "yes")

    def test_fuel_grades(self):
        def ask(wanted, *types):
            return fuel.grade({"fuelOptions": {"fuelPrices": [{"type": t} for t in types]}}, wanted)
        for wanted, types, answer in (
                ("regular", ["REGULAR_UNLEADED"], "yes"), ("regular", ["PREMIUM"], "yes"),
                ("midgrade", ["REGULAR_UNLEADED"], "not listed"), ("midgrade", ["PREMIUM"], "yes"),
                ("premium", ["SP95"], "yes"), ("premium", ["SP91"], "not listed"),
                ("91", ["SP91"], "yes"), ("91", ["SP91_E10"], "not listed"), ("91", ["SP98"], "yes"),
                ("95", ["SP95_E10"], "not listed"), ("95 E10", ["SP95_E10"], "yes"),
                ("98", ["SP95", "PREMIUM"], "not listed"), ("98", ["SP100"], "yes"),
                ("95", ["DIESEL"], "unknown"), ("any", [], "yes")):
            self.assertEqual(ask(wanted, *types), answer, (wanted, types))

    def test_stations_without_prices(self):
        def names(country, *extra):
            def at(pid, mile, **more):
                return place(pid, mile, formattedAddress=f"{pid}, Town, {country}", **more)
            found = [at("big", 10), at("open", 30, userRatingCount=1, **GOOD_HOURS),
                     at("bare", 50, userRatingCount=1), at("odd lpg", 70, fuelOptions={
                         "fuelPrices": [{"type": "LPG"}]}), *(at(*e[:2], **e[2]) for e in extra)]
            stations = fuel.build(found, fuel.Route(north(100), 100), 2)
            return [s["id"] for s in stations if not s["doubt"]]
        self.assertEqual(names("USA"), ["big"])
        priced = {"fuelOptions": {"fuelPrices": [{"type": "SP95"}]}, "userRatingCount": 0}
        self.assertEqual(names("Germany", ("new", 90, priced)), ["big", "new"])
        # One LPG price among 12 stations isn't enough to call the country priced.
        many = [(f"m{n}", 80 + n, {}) for n in range(8)]
        self.assertEqual(names("Mexico", *many)[:2], ["big", "open"])
        self.assertNotIn("bare", names("Mexico", *many))

    def test_same_address_merges_only_when_close(self):
        street = {"formattedAddress": "Hauptstr. 5, Town, Germany"}
        road = {"formattedAddress": "Eyre Hwy, Nullarbor SA 5690, Australia"}
        merged = fuel.merge([place("a", 5, **street), place("b", 5.02, **{**street, "userRatingCount": 90}),
                             place("c", 20, **road), place("d", 60, **road), place("e", 60.03, **road)])
        self.assertEqual([p["id"] for p in merged], ["b", "c", "d"])

    def test_towns(self):
        for address, town in (
                ("1 Main St, Ely, NV 89301, USA", "Ely"),
                ("Hauptstr. 5, 87629 Füssen, Germany", "Füssen"),
                ("High St, Fort William PH33 6EU, UK", "Fort William"),
                ("Eyre Hwy, Yalata SA 5690, Australia", "Yalata"),
                ("Av. Reforma 298, Nueva Ensenada, 22840 Ensenada, B.C., Mexico", "Ensenada"),
                ("800 Fraser Ave, Hope, BC V0X 1L0, Canada", "Hope")):
            self.assertEqual(fuel.town_of(address), town)
        self.assertIsNone(fuel.open_24h({}))
        always = {"regularOpeningHours": {"periods": [{"open": {"day": 0, "hour": 0}}]}}
        self.assertTrue(fuel.open_24h(always))


GOOD = {"rating": 4.5, "userRatingCount": 500,
        "fuelOptions": {"fuelPrices": [{"type": "PREMIUM"}]},
        "regularOpeningHours": {"periods": [{"open": {"day": 0, "hour": 0}}]}}


def weekly(days, opens, closes):
    return {"regularOpeningHours": {"periods": [
        {"open": {"day": d, "hour": opens}, "close": {"day": d, "hour": closes}}
        for d in days]}}


class PlanTests(unittest.TestCase):
    def plan(self, places, miles, extra=None, **rules):
        google = FakeGoogle(places)
        google.extra = extra or {}
        route = fuel.Route(north(miles), miles)
        stations = fuel.find_stations(google, route, 2)
        rules = fuel.Rules(**rules)
        stops, legs = fuel.plan(google, "0", str(miles), route, stations, rules)
        notes = fuel.flags(stops, legs, fuel.stretches(stations, route, rules), route, rules)
        return [s["id"] for s in stops], legs, notes

    def every(self, step, miles, **changes):
        return [place(f"s{m}", m, **{**GOOD, **changes}) for m in range(step, miles, step)]

    def test_fewest_stops_and_no_leg_over_the_limit(self):
        stops, legs, _ = self.plan(self.every(10, 400), 400)
        self.assertEqual(len(stops), 3)
        self.assertLessEqual(max(legs), 115)
        self.assertEqual(self.plan(self.every(10, 100), 100)[0], [])

    def test_matches_brute_force(self):
        from itertools import combinations
        places = [place(f"p{m}", m, **{**GOOD, "rating": 3 + m % 19 / 10})
                  for m in (31, 58, 77, 95, 112, 140, 171, 188, 203, 230, 251)]
        rules, miles = fuel.Rules(), 300
        stations = fuel.build(places, fuel.Route(north(miles), miles), 2)

        def score(pick):
            marks = [0, *(stations[i]["mile"] for i in pick), miles]
            legs = [b - a for a, b in zip(marks, marks[1:])]
            return (round(sum(max(0, leg - 115) for leg in legs), 3), 0, len(pick),
                    sum(fuel.station_cost(stations[i], "premium") for i in pick)
                    + sum(rules.leg_cost(leg, n == len(pick)) for n, leg in enumerate(legs)))
        best = min(score(c) for n in range(6) for c in combinations(range(len(stations)), n))
        got = score(fuel.choose(stations, miles, rules, {}))
        self.assertEqual(got[:3], best[:3])
        self.assertAlmostEqual(got[3], best[3])

    def test_prefers_the_better_station_at_the_same_exit(self):
        places = [place("poor", 99, **{**GOOD, "rating": 3.1}), place("good", 98, **GOOD),
                  place("new", 100, **{**GOOD, "userRatingCount": 12})]
        self.assertEqual(self.plan(places, 180)[0], ["good"])

    def test_replans_when_google_says_a_leg_is_too_long(self):
        places = [place("a", 104, **GOOD), place("b", 100, **{**GOOD, "rating": 3.6})]
        self.assertEqual(self.plan(places, 204)[0], ["a"])
        stops, legs, _ = self.plan(places, 204, extra={"a": 37})
        self.assertEqual(stops, ["b"])
        self.assertLessEqual(max(legs), 115)

    def test_141_mile_gap_is_reported_not_hidden(self):
        places = [place("a", 50, **GOOD), place("b", 85, **GOOD), place("c", 226, **GOOD)]
        stops, legs, notes = self.plan(places, 255)
        self.assertEqual(stops, ["b", "c"])
        self.assertAlmostEqual(legs[1], 141, places=1)
        self.assertIn("MUST TOP OFF: 141 dry miles ahead", notes[0])
        self.assertIn("OVER 115 MILES", notes[1])

    def test_thin_and_premium_flags(self):
        places = [place("a", 100, **{**GOOD, "fuelOptions": {
            "fuelPrices": [{"type": "REGULAR_UNLEADED"}]}}), place("b", 135, **GOOD)]
        notes = self.plan(places, 180)[2][0]
        self.assertIn("thin: 45 miles without gas ahead", notes)
        self.assertIn("premium not listed", notes)

    def test_avoids_a_station_closed_on_the_travel_day(self):
        sunday, monday = date(2027, 6, 6), date(2027, 6, 7)
        places = [place("weekdays", 100, **{**GOOD, **weekly(range(1, 6), 6, 20)}),
                  place("always", 90, **{**GOOD, "rating": 3.6})]
        self.assertEqual(self.plan(places, 180, day=monday)[0], ["weekdays"])
        self.assertEqual(self.plan(places, 180, day=sunday)[0], ["always"])
        stops, _, notes = self.plan(places[:1], 180, day=sunday)
        self.assertEqual(stops, ["weekdays"])
        self.assertIn("CLOSED THAT DAY", notes[0])

    def test_early_departure_avoids_a_station_not_open_yet(self):
        places = [place("opens8", 100, **{**GOOD, **weekly(range(7), 8, 20)}),
                  place("always", 90, **{**GOOD, "rating": 3.6})]
        day = date(2027, 6, 7)
        self.assertEqual(self.plan(places, 180, day=day, depart=time(4))[0], ["always"])
        self.assertEqual(self.plan(places, 180, day=day, depart=time(9))[0], ["opens8"])

    def test_hours(self):
        late = {"regularOpeningHours": {"periods": [
            {"open": {"day": 6, "hour": 6}, "close": {"day": 0, "hour": 1}}]}}
        sat, sun = date(2027, 6, 5), date(2027, 6, 6)
        self.assertFalse(fuel.closed(late, sat, datetime(2027, 6, 5, 23, 30)))
        self.assertTrue(fuel.closed(late, sun, datetime(2027, 6, 6, 2)))
        self.assertTrue(fuel.closed(late, sun))
        self.assertIsNone(fuel.closed({}, sun))

    def test_holiday_hours_beat_regular_hours_within_a_week(self):
        def on(d, hour, **more):
            return {"day": 0, "hour": hour, "minute": more.pop("minute", 0),
                    "date": {"year": 2026, "month": 12, "day": d}, **more}
        shop = {**weekly(range(7), 6, 22), "currentOpeningHours": {"periods": [
            {"open": on(24, 6), "close": on(24, 18)}, {"open": on(26, 6), "close": on(26, 22)}]}}
        today = date(2026, 12, 24)
        self.assertTrue(fuel.closed(shop, date(2026, 12, 25), today=today))
        self.assertFalse(fuel.closed(shop, date(2026, 12, 26), today=today))
        self.assertFalse(fuel.closed(shop, date(2027, 1, 8), today=today))
        always = {**GOOD, "currentOpeningHours": {"periods": [
            {"open": on(24, 0, truncated=True),
             "close": on(30, 23, minute=59, truncated=True)}]}}
        self.assertFalse(fuel.closed(always, date(2026, 12, 30),
                                     datetime(2026, 12, 30, 23, 30), today))


class LinkTests(unittest.TestCase):
    def stops(self, count, address="{} Main St, Town, CA 90000, USA"):
        return [{"mile": n * 10, "address": address.format(n), "id": f"id{n}"}
                for n in range(1, count + 1)]

    def read(self, link):
        return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(link).query))

    def test_one_link_with_addresses_and_ids_in_order(self):
        [link] = fuel.map_links("A & B", "Z", fuel.Route(north(50), 50), self.stops(2))
        query = self.read(link)
        self.assertEqual((query["origin"], query["destination"]), ("A & B", "Z"))
        self.assertEqual(query["waypoints"], "1 Main St, Town, CA 90000, USA|"
                                             "2 Main St, Town, CA 90000, USA")
        self.assertEqual(query["waypoint_place_ids"], "id1|id2")

    def test_long_trips_split_and_join_up(self):
        for address in ("{} Main St", "{} " + "Long Road Name " * 12):
            links = fuel.map_links("A", "Z", fuel.Route(north(300), 300),
                                   self.stops(25, address))
            parts = [self.read(link) for link in links]
            self.assertGreater(len(parts), 2)
            self.assertEqual((parts[0]["origin"], parts[-1]["destination"]), ("A", "Z"))
            for a, b in zip(parts, parts[1:]):
                self.assertEqual(a["destination_place_id"], b["origin_place_id"])
            for link, part in zip(links, parts):
                self.assertLessEqual(len(link), 2048)
                self.assertLessEqual(len(part.get("waypoints", "").split("|")), 9)

    def test_via_places_keep_their_order(self):
        route = fuel.Route(north(50), 50)
        route.via.append((15, {"address": "Via Town"}))
        query = self.read(fuel.map_links("A", "Z", route, self.stops(2, "s{}"))[0])
        self.assertEqual(query["waypoints"], "s1|Via Town|s2")
        self.assertNotIn("waypoint_place_ids", query)


class CountedGoogle(FakeGoogle):
    def route(self, origin, destination, via=()):
        return fuel.Route(north(200), 200)


class MemoryTests(unittest.TestCase):
    places = [place("a", 95, **GOOD), place("b", 60, **{**GOOD, "rating": 4.0})]

    def test_replanning_a_trip_makes_no_new_searches(self):
        trips = fuel.Trips()
        first, again, refreshed, other = (CountedGoogle(self.places) for _ in range(4))
        fuel.run_plan(first, "0", "200", [], fuel.Rules(), trips=trips)
        text, _ = fuel.run_plan(again, " 0 ", "200", [], fuel.Rules(50, 60, 145), trips=trips)
        self.assertGreater(first.searches, 0)
        self.assertEqual(again.searches, 0)
        self.assertIn("No new searches", text)
        trips.load(refreshed, "0", "200", refresh=True)
        self.assertEqual(refreshed.searches, first.searches)
        trips.load(other, "0", "200", ["50"])
        self.assertGreater(other.searches, 0)

    def test_reused_trip_plans_the_same_as_a_new_one(self):
        trips = fuel.Trips()
        for rules in (fuel.Rules(), fuel.Rules(40, 60, 140), fuel.Rules()):
            used, _ = trips.load(CountedGoogle(self.places), "0", "200")
            new, _ = fuel.Trips().load(CountedGoogle(self.places), "0", "200")
            plans = [fuel.plan(CountedGoogle(self.places), "0", "200", t.route, t.stations,
                               rules, t.known) for t in (used, new)]
            self.assertEqual([s["id"] for s in plans[0][0]], [s["id"] for s in plans[1][0]])
            self.assertEqual(plans[0][1], plans[1][1])

    def test_trips_are_forgotten(self):
        trips = fuel.Trips(seconds=0.05)
        trips.load(CountedGoogle(self.places), "0", "200")
        self.assertEqual(len(trips.trips), 1)
        clock.sleep(0.3)
        self.assertEqual(trips.trips, {})
        trips = fuel.Trips()
        for n in range(fuel.TRIP_COUNT + 3):
            trips.load(CountedGoogle(self.places), "0", "200", [str(n)])
        self.assertEqual(len(trips.trips), fuel.TRIP_COUNT)

    def test_usage_counts_this_month_only(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "usage.log")
            with open(path, "w") as log:
                log.write("2001-01 50\nnot a line\n")
            usage = fuel.Usage(path)
            google = CountedGoogle(self.places)
            google.usage = usage
            trips = fuel.Trips()
            trips.load(google, "0", "200")
            trips.load(google, "0", "200")
            self.assertEqual(usage.month(), google.searches)
            usage.add(7)
            self.assertEqual(usage.month(), google.searches + 7)
        self.assertEqual(fuel.Usage("/no/such/folder/usage.log").month(), 0)


GOOD_HOURS = {"regularOpeningHours": GOOD["regularOpeningHours"]}


def cafe(pid, mile, off=0.1, **changes):
    return place(pid, mile, off, **{
        "types": ["restaurant"], "rating": 4.6, "userRatingCount": 400,
        "formattedAddress": f"{pid} St", "regularOpeningHours": GOOD["regularOpeningHours"],
        **changes})


class DetourGoogle(CountedGoogle):
    """Lunch adds 8 miles to the leg it's in."""

    def route(self, origin, destination, via=()):
        return fuel.Route(north(400), 400)

    def leg_miles(self, start, end, via=()):
        return super().leg_miles(start, end) + 8 * len(via)


class LunchTests(unittest.TestCase):
    gas = [place(f"s{m}", m, **GOOD) for m in range(10, 400, 10)]

    def make(self, cafes, trips=None, **rules):
        google = DetourGoogle(self.gas + cafes)
        trip, reused = (trips or fuel.Trips()).load(google, "0", "400")
        rules = {"day": date(2027, 6, 5), "depart": time(8), "lunch": time(12), **rules}
        self.google = google
        return fuel.Plan(google, "0", "400", fuel.Rules(**rules), trip, reused)

    def names(self, made):
        return [c["name"] for c in made.lunches]

    def test_finds_a_place_near_lunchtime_and_not_elsewhere(self):
        made = self.make([cafe("breakfast", 60), cafe("noon", 215), cafe("late", 390)])
        self.assertEqual(self.names(made), ["noon"])
        late = made.meal_arrival() - datetime(2027, 6, 5, 12)
        self.assertLess(abs(late.total_seconds()), 20 * 60)

    def test_leaves_out_fast_food_poor_closed_and_little_known_places(self):
        made = self.make([
            cafe("burgers", 211, types=["restaurant", "fast_food_restaurant"]),
            cafe("poor", 212, rating=3.4), cafe("new", 213, userRatingCount=5),
            cafe("saturday off", 214, **weekly([0, 1, 2, 3, 4, 5], 10, 20)),
            cafe("dinner only", 215, **weekly(range(7), 17, 22)),
            cafe("shut", 216, businessStatus="CLOSED_TEMPORARILY"), cafe("good", 217)])
        self.assertEqual(self.names(made), ["good"])

    def test_prefers_a_place_beside_a_fuel_stop(self):
        stop = min((s["mile"] for s in self.make([]).stops), key=lambda m: abs(m - 215))
        made = self.make([cafe("alone", 224), cafe("beside", stop - 0.3)])
        self.assertEqual(self.names(made)[0], "beside")
        self.assertEqual(made.stops[made.beside(made.lunches[0]) - 1]["mile"], stop)
        self.assertEqual(made.meal_after(), made.beside(made.lunches[0]))   # fuel, then eat

    def test_later_arrivals_move_and_earlier_ones_dont(self):
        plain, made = self.make([]), self.make([cafe("noon", 215)])
        self.assertEqual(plain.arrival(0), made.arrival(0))
        moved = made.arrival(len(made.stops)) - plain.arrival(len(plain.stops))
        self.assertGreaterEqual(moved.total_seconds() / 60, fuel.LUNCH_MINUTES)

    def test_detour_counts_toward_the_limit(self):
        made = self.make([cafe("noon", 215, 1.5)])
        self.assertAlmostEqual(sum(made.legs), 408, places=1)
        self.assertTrue(made.safe)
        self.assertLessEqual(max(made.legs), 115)

    def test_replans_when_lunch_makes_a_later_station_close(self):
        shuts = {**GOOD, **weekly(range(7), 6, 15)}
        gas, self.gas = self.gas, [
            {**s, **shuts} if s["id"] == "s310" else s for s in self.gas]
        made = self.make([cafe("noon", 215)])
        self.gas = gas
        self.assertNotIn("CLOSED AT ARRIVAL", str(made.flags))

    def test_warns_if_replanning_moves_lunch_past_closing(self):
        self.assertEqual(self.make([cafe("noon", 215)]).lunch_note, "")
        with mock.patch.object(fuel.Plan, "meal_arrival",
                               return_value=datetime(2027, 6, 5, 23, 30)):
            made = self.make([cafe("noon", 215, **weekly(range(7), 10, 20))])
        self.assertIn("looks closed", made.lunch_note)

    def test_picking_another_place_is_free_and_undoes_cleanly(self):
        cafes, trips = [cafe("one", 210), cafe("two", 222, rating=4.3)], fuel.Trips()
        first = self.make(cafes, trips)
        second = self.make(cafes, trips, lunch_pick=2)
        self.assertEqual(self.google.searches, 0)
        self.assertEqual(second.rules.meal["name"], self.names(first)[1])
        without = self.make(cafes, trips, lunch=None)
        self.assertAlmostEqual(sum(without.legs), 400, places=1)
        self.assertEqual(self.google.searches, 0)

    def test_says_when_there_is_no_lunch(self):
        self.assertIn("No well-rated", self.make([]).lunch_note)
        made = self.make([cafe("noon", 215)], lunch=time(22))
        self.assertIn("outside", made.lunch_note)
        self.assertEqual(self.google.meal_searches, 0)
        with self.assertRaises(fuel.FuelError):
            fuel.Rules(lunch=time(12))

    def test_text_link_and_counts(self):
        with tempfile.TemporaryDirectory() as folder:
            google = DetourGoogle(self.gas + [cafe("noon", 215), cafe("other", 222)])
            google.usage = fuel.Usage(os.path.join(folder, "usage.log"))
            text, _ = fuel.run_plan(google, "0", "400", [], fuel.Rules(
                day=date(2027, 6, 5), depart=time(8), lunch=time(12)))
            self.assertEqual(google.usage.month("meals"), google.meal_searches)
            self.assertEqual(google.usage.month(), google.searches - google.meal_searches)
        self.assertGreater(google.meal_searches, 0)
        self.assertIn("LUNCH: ", text)
        self.assertIn("Other lunch choices:", text)
        self.assertIn("+St", text[text.index("https://"):])


def inn(pid, mile, off=0.1, town=None, **changes):
    return place(pid, mile, off, **{
        "types": ["hotel"], "rating": 4.5, "userRatingCount": 600,
        "nationalPhoneNumber": "(555) 010-0000",
        "formattedAddress": f"1 {pid} St, {town or pid}, NV 89000, USA", **changes})


class LongGoogle(DetourGoogle):
    """A 1,000-mile road. Via places are typed as their mile number."""

    LONG = 1000

    def route(self, origin, destination, via=()):
        route = fuel.Route(north(self.LONG), self.LONG)
        route.via = [(float(v), {"address": v}) for v in via]
        return route

    def leg_miles(self, start, end, via=()):
        return CountedGoogle.leg_miles(self, start, end)


class DayTests(unittest.TestCase):
    gas = [place(f"s{m}", m, **GOOD) for m in range(10, 1000, 10)]

    def go(self, places=(), via=(), gas=None, trips=None, **rules):
        self.google = LongGoogle((self.gas if gas is None else gas) + list(places), 200)
        self.trip, _ = (trips or fuel.Trips()).load(self.google, "0", "1000", via)
        self.rules = fuel.Rules(**{"day": date(2027, 6, 4), "depart": time(8), **rules})
        return fuel.plan_days(self.google, "0", "1000", self.rules, self.trip)

    def beds(self, days):
        return [d.stay["name"] for d in days if d.stay]

    def check(self, days):
        """Every mile is ridden once, and no tank runs past the limit, nights included."""
        self.assertAlmostEqual(sum(d.trip.route.miles for d in days), 1000, places=3)
        tank = 0
        for d in days:
            for i, leg in enumerate(d.legs):
                tank += leg
                self.assertLessEqual(tank, 115.01)
                if i < len(d.stops):
                    tank = 0
        self.assertTrue(all(d.safe for d in days))

    def test_splits_into_days_that_end_at_hotels_with_a_full_tank(self):
        days = self.go([inn("A", 391), inn("B", 790)], day_miles=400)
        self.assertEqual(self.beds(days), ["A", "B"])
        self.check(days)
        self.assertEqual([d.rules.day.day for d in days], [4, 5, 6])
        for d in days[:2]:
            self.assertIn("fill up for tomorrow", d.flags[-2])
            self.assertLessEqual(abs(d.stops[-1]["mile"] - d.trip.route.miles), 3)
        self.assertAlmostEqual(days[1].rules.used, 1, places=1)
        self.assertEqual(days[1].arrival(0).date(), date(2027, 6, 5))

    def test_a_short_trip_or_no_day_length_stays_one_day(self):
        self.assertEqual(len(self.go()), 1)
        self.assertEqual(len(self.go(day_miles=950)), 1)
        self.assertEqual(self.google.meal_searches, 0)

    def test_hotel_shortlist(self):
        gas = [s for s in self.gas if s["id"] != "s380"]
        days = self.go([
            inn("Good", 400, town="X"), inn("Good too", 401, town="X"),
            inn("Next town", 370), inn("Poor", 399, rating=3.2), inn("New", 398, userRatingCount=9),
            inn("Tents", 400, types=["campground"]), inn("No gas", 380),
            inn("B", 790)], day_miles=400, gas=gas)
        self.assertEqual([h["name"] for h in days[0].hotels], ["Good", "Next town", "Good too"])

    def test_prefers_dinner_in_walking_distance_that_is_open(self):
        places = [inn("Plain", 400), inn("Fed", 390), inn("B", 790), cafe("Diner", 390.2),
                  cafe("Lunch only", 400.1, **weekly(range(7), 7, 14))]
        first = self.go(places, day_miles=400)[0]
        self.assertEqual(self.beds([first]), ["Fed"])
        self.assertEqual(first.stay["dinner"]["name"], "Diner")
        self.assertIsNone(first.hotels[1]["dinner"])

    def test_picking_another_hotel_moves_the_next_day(self):
        places, trips = [inn("A", 391), inn("A2", 380, rating=4.3), inn("B", 790)], fuel.Trips()
        self.go(places, trips=trips, day_miles=400)
        days = self.go(places, trips=trips, day_miles=400, hotel_pick=[2])
        self.assertEqual(self.beds(days), ["A2", "B"])
        self.assertAlmostEqual(days[1].trip.start, 380, places=1)
        # The next night's search area moves a little; the stations are all reused.
        self.assertEqual(self.google.searches, self.google.meal_searches)
        self.assertLessEqual(self.google.searches, 3)
        self.check(days)

    def test_no_hotel_is_a_clear_error(self):
        with self.assertRaisesRegex(fuel.FuelError, "end of day 2"):
            self.go([inn("A", 391)], day_miles=400)

    def test_own_stay_needs_no_hotel_search(self):
        days = self.go(via=["333"], visits=[(0, True)])
        self.assertEqual(self.beds(days), ["333"])
        self.assertEqual(len(days), 2)
        self.assertEqual(self.google.meal_searches, 0)
        self.check(days)
        self.assertEqual(days[0].stops[-1]["id"], "s330")
        self.assertAlmostEqual(days[1].rules.used, 3, places=1)

    def test_own_stay_mixes_with_hotels(self):
        days = self.go([inn("A", 391), inn("B", 900)], via=["520"], visits=[(0, True)],
                       day_miles=400)
        self.assertEqual(self.beds(days), ["A", "520", "B"])
        self.check(days)

    def test_own_stay_far_from_gas_counts_the_miles_on_the_tank(self):
        gas = [s for s in self.gas if not 320 <= int(s["id"][1:]) <= 380]
        days = self.go(via=["330"], visits=[(0, True)], gas=gas)
        self.assertEqual(days[0].stops[-1]["id"], "s310")
        self.assertAlmostEqual(days[1].rules.used, 20, places=1)
        self.check(days)
        gas = [s for s in self.gas if not 300 <= int(s["id"][1:]) <= 380]
        days = self.go(via=["330"], visits=[(0, True)], gas=gas)
        self.assertIn("no gas within 25", str(days[0].flags[-1]))
        self.assertAlmostEqual(days[1].rules.used, days[0].legs[-1], places=1)
        self.assertGreater(days[1].rules.used, 39)

    def test_unsafe_when_the_tank_cant_reach_across_the_night(self):
        gas = [s for s in self.gas if not 300 <= int(s["id"][1:]) <= 420]
        days = self.go(via=["360"], visits=[(0, True)], gas=gas)
        self.assertFalse(days[1].safe)
        self.assertIn("OVER 115 MILES", days[1].flags[0])

    def test_own_stop_takes_time_and_keeps_its_place(self):
        plain = self.go(via=["250"])[0]
        made = self.go(via=["250"], visits=[(45, False)])[0]
        self.assertEqual((made.arrival(0), plain.arrival(9)), (plain.arrival(0), plain.arrival(9)))
        self.assertEqual((made.arrival(len(made.stops)) - plain.arrival(len(plain.stops))).seconds,
                         45 * 60)
        [stop] = made.extras()
        self.assertEqual((stop["place"], stop["minutes"]), ("250", 45))
        self.assertEqual(stop["arrive"], plain.extras()[0]["arrive"])

    def test_stays_in_the_same_place_are_refused(self):
        for via in (["500", "500"], ["0"], ["1000"]):
            with self.assertRaisesRegex(fuel.FuelError, "overnight stay"):
                self.go(via=via, visits=[(0, True)] * len(via))

    def test_text(self):
        google = LongGoogle(self.gas + [inn("A", 391), inn("A2", 380, rating=4.3), inn("B", 790)], 200)
        text, safe = fuel.run_plan(google, "0", "1000", ["100"], fuel.Rules(
            day=date(2027, 6, 4), depart=time(8), day_miles=400, visits=[(20, False)]))
        self.assertTrue(safe)
        for words in ("Day 1, Fri Jun 4: 0 to A", "Day 3, Sun Jun 6: B to 1000", "HOTEL: A, ",
                      "(555) 010-0000", "STOP: 100", "Other hotel choices", "before booking"):
            self.assertIn(words, text)
        self.assertEqual(text.count("Data: Google Maps"), 1)


class UnitTests(unittest.TestCase):
    def run_plan(self, **rules):
        google = DetourGoogle([place(f"s{m}", m, **GOOD) for m in range(10, 400, 10) if m != 200])
        trip, _ = fuel.Trips().load(google, "0", "400")
        [made] = fuel.plan_days(google, "0", "400", fuel.Rules(**rules), trip)
        return made

    def test_km_gives_the_same_plan_as_the_same_miles(self):
        km = self.run_plan(low=112.65408, target=160.9344, high=185.07456, units="km")
        self.assertEqual([s["id"] for s in km.stops], [s["id"] for s in self.run_plan().stops])

    def test_km_defaults_and_text(self):
        rules = fuel.Rules(units="km")
        self.assertAlmostEqual(rules.high * 1.609344, 185)
        self.assertLessEqual(rules.high, 115)
        text = fuel.trip_text([self.run_plan(units="km", low=100, target=150, high=170,
                                             day=date(2027, 6, 5), depart=time(8))])
        self.assertIn("644 km", text)
        self.assertIn("100 km/h", text)
        self.assertNotRegex(text, r"\bmiles?\b|\bmi\b|Mile")
        short = fuel.trip_text([self.run_plan(units="km", low=20, target=20, high=25)])
        self.assertIn("OVER 25 KM", short)
        self.assertNotRegex(short, r"\bmiles?\b|\bMILES\b")

    def test_speed_changes_arrival(self):
        when = {"day": date(2027, 6, 5), "depart": time(8)}
        self.assertEqual(fuel.Rules(speed=50, **when).arrival(100, 0), datetime(2027, 6, 5, 10))
        self.assertEqual(fuel.Rules(units="km", speed=80, **when).arrival(160 / 1.609344, 0),
                         datetime(2027, 6, 5, 10))

    def test_the_rider_chooses_the_grade(self):
        def sells(*types):
            return {**GOOD, "fuelOptions": {"fuelPrices": [{"type": t} for t in types]}}
        google = CountedGoogle([place("regular only", 100, **sells("REGULAR_UNLEADED")),
                                place("both", 101, **{**sells("REGULAR_UNLEADED", "PREMIUM"),
                                                      "rating": 4.1})])
        trip, _ = fuel.Trips().load(google, "0", "200")
        for wanted, name in (("premium", "both"), ("regular", "regular only")):
            [made] = fuel.plan_days(google, "0", "200", fuel.Rules(fuel=wanted), trip)
            self.assertEqual([s["id"] for s in made.stops], [name])
            self.assertNotIn("listed", str(made.flags))


class McpTests(unittest.TestCase):
    def talk(self, *messages, places=()):
        class Trip(FakeGoogle):
            def route(self, origin, destination, via=()):
                return fuel.Route(north(200), 200)
        out = io.StringIO()
        server = fuel.Server(lambda limit: Trip(list(places), limit))
        server.serve([m if isinstance(m, str) else json.dumps(m) for m in messages], out)
        self.server = server
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def ask(self, **arguments):
        return {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": {"name": "plan_fuel_stops", "arguments": arguments}}

    def test_handshake(self):
        first, listing, ping, unknown, bad = self.talk(
            {"jsonrpc": "2.0", "id": 0, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "server/discover"}, "{oops")
        self.assertEqual(first["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(listing["result"]["tools"][0]["name"], "plan_fuel_stops")
        self.assertEqual(ping["result"], {})
        self.assertEqual(unknown["error"]["code"], -32601)
        self.assertEqual(bad["error"]["code"], -32700)

    def test_plan_call(self):
        [reply] = self.talk(self.ask(origin="0", destination="200", date="2027-06-05",
                                     depart="06:00"), places=[place("Good Gas", 100, **GOOD)])
        self.assertFalse(reply["result"]["isError"])
        text = reply["result"]["content"][0]["text"]
        self.assertIn("Good Gas", text)
        self.assertIn("https://www.google.com/maps/dir/?api=1", text)
        self.assertLess(self.server.left, fuel.MCP_SEARCH_LIMIT)

    def test_unsafe_plan_says_so(self):
        [reply] = self.talk(self.ask(origin="0", destination="200"))
        self.assertIn("NOT SAFE AS PLANNED", reply["result"]["content"][0]["text"])

    def test_bad_arguments_are_tool_errors(self):
        for bad in ({"origin": "0"}, {"origin": "0", "destination": "200", "date": "June"},
                    {"origin": "0", "destination": "200", "depart": "06:00"},
                    {"origin": "0", "destination": "200", "lunch": "12:00"},
                    {"origin": "0", "destination": "200", "lunch_pick": 9},
                    {"origin": "0", "destination": "200", "hotel_pick": [1, "x"]},
                    {"origin": "0", "destination": "200", "distance_per_day": 20},
                    {"origin": "0", "destination": "200", "units": "leagues"},
                    {"origin": "0", "destination": "200", "fuel": "rocket"},
                    {"origin": "0", "destination": "200", "speed": 5},
                    {"origin": "0", "destination": "200", "via": "Reno"},
                    {"origin": "0", "destination": "200", "via": [{"minutes": 5}]},
                    {"origin": "0", "destination": "200", "via": [{"place": "x", "minutes": -1}]},
                    {"origin": "0", "destination": "200", "max_leg": 50}):
            [reply] = self.talk(self.ask(**bad))
            self.assertTrue(reply["result"]["isError"], bad)


if __name__ == "__main__":
    unittest.main()
