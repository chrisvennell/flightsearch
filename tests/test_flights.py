import json
import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agents import discover  # noqa: E402
from agents.flight_rules import (  # noqa: E402
    airport_list,
    decide_reasons,
    expand_dates,
    expand_queries,
    is_valid,
    normalize,
    price_cap,
    search_plan,
    stitch,
    sweep_calls,
)
from agents.flights import FlightsAgent  # noqa: E402
from core.base import AgentError, Context  # noqa: E402
from core.http import HttpError  # noqa: E402

ME = {"DXB", "DOH"}
NOW = datetime(2026, 11, 13, 3, 0, tzinfo=timezone.utc)
RULES = {"base_cap": 1300, "no_middle_east_cap": 1600, "per_overnight_drop": 200}


def leg(frm, to, dep, arr, airline="Test Air", minutes=600):
    return {
        "departure_airport": {"id": frm, "time": dep},
        "arrival_airport": {"id": to, "time": arr},
        "airline": airline,
        "duration": minutes,
    }


def raw(price, legs, layovers=None, total=None):
    out = {"price": price, "flights": legs, "layovers": layovers or []}
    if total is not None:
        out["total_duration"] = total
    return out


def it(price=1000, airports=("DUD", "SIN", "MAD"), overnights=(), nights_extra=0, to=None):
    return {
        "price": price,
        "airports": list(airports),
        "overnights": list(overnights),
        "nights_extra": nights_extra,
        "to": to or airports[-1],
    }


class Parsing(unittest.TestCase):
    def test_normalize_path_overnights_and_airports(self):
        r = raw(
            1100,
            [
                leg("DUD", "SIN", "2027-07-24 10:00", "2027-07-24 20:00", "Air NZ"),
                leg("SIN", "MAD", "2027-07-25 09:00", "2027-07-25 17:00", "Singapore Airlines"),
            ],
            layovers=[{"id": "SIN", "duration": 780, "overnight": True}],
            total=1500,
        )
        n = normalize(r)
        self.assertEqual(n["path"], ["DUD", "SIN", "MAD"])
        self.assertEqual(n["overnights"], ["SIN"])
        self.assertEqual(n["stops"], 1)
        self.assertEqual(n["duration"], 1500)
        self.assertEqual(n["airlines"], ["Air NZ", "Singapore Airlines"])
        self.assertEqual(n["arrives"], "2027-07-25 17:00")

    def test_normalize_sums_duration_when_total_missing(self):
        r = raw(900, [leg("A", "B", "x", "y", minutes=100), leg("B", "C", "x", "y", minutes=200)],
                layovers=[{"id": "B", "duration": 60}])
        self.assertEqual(normalize(r)["duration"], 360)

    def test_normalize_rejects_unpriced_or_empty(self):
        self.assertIsNone(normalize({"flights": [leg("A", "B", "x", "y")]}))
        self.assertIsNone(normalize({"price": 100, "flights": []}))
        self.assertIsNone(normalize({"price": True, "flights": [leg("A", "B", "x", "y")]}))

    def test_expand_dates(self):
        self.assertEqual(expand_dates("2027-07-24"), ["2027-07-24"])
        self.assertEqual(len(expand_dates({"from": "2027-07-24", "to": "2027-07-28"})), 5)
        with self.assertRaises(ValueError):
            expand_dates({"from": "2027-07-28", "to": "2027-07-24"})

    def test_airport_sets(self):
        sets = {"a": ["mad", "BCN"], "b": ["@a", "AGP"]}
        self.assertEqual(airport_list("@b", sets), ["MAD", "BCN", "AGP"])
        with self.assertRaises(ValueError):
            airport_list("@nope", sets)

    def test_expand_queries_skips_return_before_depart(self):
        block = {"from": "DUD", "to": "WLG", "depart": ["2026-12-17", "2026-12-22"], "return": "2026-12-21"}
        qs = expand_queries(block, {}, {})
        self.assertEqual([q["depart"] for q in qs], ["2026-12-17"])

    def test_multi_airport_query_is_comma_joined(self):
        q = expand_queries({"from": ["SYD", "WSI"], "to": "@s", "depart": "2027-07-24"}, {}, {"s": ["MAD", "AGP"]})
        self.assertEqual((q[0]["from"], q[0]["to"]), ("SYD,WSI", "MAD,AGP"))


class Caps(unittest.TestCase):
    def test_no_overnight(self):
        self.assertEqual(price_cap(it(airports=("DUD", "DXB", "MAD")), RULES, ME), 1300)
        self.assertEqual(price_cap(it(), RULES, ME), 1600)

    def test_overnights_reduce_by_200_each(self):
        me = ("DUD", "DXB", "MAD")
        self.assertEqual(price_cap(it(airports=me, overnights=["DXB"]), RULES, ME), 1100)
        self.assertEqual(price_cap(it(airports=me, overnights=["DXB", "DXB"]), RULES, ME), 900)
        self.assertEqual(price_cap(it(overnights=["SIN"]), RULES, ME), 1400)

    def test_gap_nights_count_as_overnights(self):
        self.assertEqual(price_cap(it(airports=("DUD", "DXB", "MAD"), nights_extra=2), RULES, ME), 900)

    def test_return_rules_and_dunedin_alternative(self):
        rules = {"base_cap": 1100, "per_overnight_drop": 200, "cap_by_destination": {"DUD": 1300}}
        self.assertEqual(price_cap(it(to="BNE"), rules, ME), 1100)
        self.assertEqual(price_cap(it(to="BNE", overnights=["SIN"]), rules, ME), 900)
        self.assertEqual(price_cap(it(to="BNE", overnights=["SIN", "KUL"]), rules, ME), 700)
        self.assertEqual(price_cap(it(to="DUD"), rules, ME), 1300)

    def test_no_cap(self):
        self.assertIsNone(price_cap(it(), {}, ME))


class Validity(unittest.TestCase):
    SEARCH = {"arrive_between": ["2027-07-26", "2027-07-30"]}

    def test_arrival_window(self):
        base = {"stops": 1, "overnights": [], "arrives": "2027-07-26 08:00"}
        self.assertTrue(is_valid(base, self.SEARCH, None))
        self.assertTrue(is_valid({**base, "arrives": "2027-07-30 23:59"}, self.SEARCH, None))
        self.assertFalse(is_valid({**base, "arrives": "2027-07-25 23:59"}, self.SEARCH, None))
        self.assertFalse(is_valid({**base, "arrives": "2027-07-31 00:01"}, self.SEARCH, None))
        self.assertFalse(is_valid({**base, "arrives": None}, self.SEARCH, None))

    def test_overnight_only_at_allowed_airports(self):
        base = {"stops": 1, "arrives": "2027-07-26 08:00"}
        ok = {"SIN", "CHC"}
        self.assertTrue(is_valid({**base, "overnights": ["SIN"]}, self.SEARCH, ok))
        self.assertFalse(is_valid({**base, "overnights": ["SIN", "LHR"]}, self.SEARCH, ok))
        self.assertTrue(is_valid({**base, "overnights": ["LHR"]}, self.SEARCH, None))

    def test_via_any_needs_a_listed_airport_on_the_route(self):
        base = {"stops": 1, "overnights": [], "arrives": "2026-11-17 08:00", "airports": ["DUD", "SIN", "CMB"]}
        search = {"via_any": ["chc", "AKL", "OOL"]}
        self.assertFalse(is_valid(base, search, None))
        self.assertTrue(is_valid({**base, "airports": ["DUD", "CHC", "SIN", "CMB"]}, search, None))
        self.assertTrue(is_valid({**base, "airports": ["DUD", "AKL", "CMB"]}, search, None))

    def test_max_stops(self):
        base = {"stops": 2, "overnights": [], "arrives": "2027-07-26 08:00"}
        self.assertFalse(is_valid(base, {**self.SEARCH, "max_stops": 1}, None))


class HomeRules(unittest.TestCase):
    BASE = {"stops": 0, "overnights": [], "arrives": "2026-12-27 12:00", "from": "OOL", "departs": "2026-12-26 12:00"}

    def test_only_from(self):
        search = {"only_from": ["ool"]}
        self.assertTrue(is_valid(self.BASE, search, None))
        self.assertFalse(is_valid({**self.BASE, "from": "BNE"}, search, None))

    def test_not_before_applies_to_that_airport_and_date_only(self):
        search = {"depart_not_before": [{"from": "OOL", "date": "2026-12-26", "time": "10:00"}]}
        self.assertFalse(is_valid({**self.BASE, "departs": "2026-12-26 09:59"}, search, None))
        self.assertTrue(is_valid({**self.BASE, "departs": "2026-12-26 10:00"}, search, None))
        self.assertTrue(is_valid({**self.BASE, "departs": "2026-12-27 06:00"}, search, None))
        self.assertTrue(is_valid({**self.BASE, "from": "BNE", "departs": "2026-12-26 06:00"}, search, None))

    def test_arrive_by(self):
        search = {"arrive_by": "2026-12-31 13:00"}
        self.assertTrue(is_valid({**self.BASE, "arrives": "2026-12-31 13:00"}, search, None))
        self.assertFalse(is_valid({**self.BASE, "arrives": "2026-12-31 13:01"}, search, None))
        self.assertFalse(is_valid({**self.BASE, "arrives": None}, search, None))

    def test_same_airport_pairing(self):
        def one(price, frm, to, dep, arr):
            return normalize(raw(price, [leg(frm, to, dep, arr)], total=120))

        first = [one(100, "OOL", "AKL", "2026-12-27 08:00", "2026-12-27 13:00"),
                 one(90, "OOL", "WLG", "2026-12-27 08:00", "2026-12-27 13:00")]
        second = [one(50, "AKL", "DUD", "2026-12-27 18:00", "2026-12-27 19:30"),
                  one(40, "WLG", "DUD", "2026-12-27 18:00", "2026-12-27 19:30")]
        mixed = stitch(first, second, 3, 96)
        self.assertEqual(len(mixed), 4)
        same = stitch(first, second, 3, 96, same_airport=True)
        self.assertEqual(sorted(j["price"] for j in same), [130, 150])


class Stitching(unittest.TestCase):
    def a(self, arrives="2027-07-25 14:00"):
        return {"price": 300, "duration": 240, "departs": "2027-07-25 08:00", "arrives": arrives,
                "from": "DUD", "to": "OOL", "path": ["DUD", "OOL"], "stops": 0, "airlines": ["Jetstar"],
                "overnights": [], "nights_extra": 0, "airports": ["DUD", "OOL"], "stitched": False}

    def b(self, departs):
        return {"price": 700, "duration": 1400, "departs": departs, "arrives": "2027-07-27 06:00",
                "from": "BNE", "to": "MAD", "path": ["BNE", "SIN", "MAD"], "stops": 1, "airlines": ["Qantas"],
                "overnights": [], "nights_extra": 0, "airports": ["BNE", "SIN", "MAD"], "stitched": False}

    def test_gap_bounds(self):
        first = [self.a()]
        second = [self.b("2027-07-25 17:00"), self.b("2027-07-25 20:00"), self.b("2027-07-28 14:00"),
                  self.b("2027-07-28 14:01")]
        out = stitch(first, second, 5, 72)
        # 3h gap too short, 6h ok, exactly 72h ok, 72h01 too long
        self.assertEqual([o["departs"] for o in out], ["2027-07-25 08:00"] * 2)
        self.assertEqual(len(out), 2)

    def test_combined_fields(self):
        out = stitch([self.a()], [self.b("2027-07-26 09:00")], 5, 72)[0]
        self.assertEqual(out["price"], 1000)
        self.assertEqual(out["path"], ["DUD", "OOL", "|", "BNE", "SIN", "MAD"])
        self.assertEqual(out["nights_extra"], 1)
        self.assertEqual(out["duration"], 240 + 19 * 60 + 1400)
        self.assertEqual(out["to"], "MAD")
        self.assertTrue(out["stitched"])
        self.assertIn("BNE", out["airports"])

    def test_links_of_both_tickets_are_kept(self):
        a = {**self.a(), "link": "https://www.google.com/travel/flights?first"}
        b = {**self.b("2027-07-26 09:00"), "link": "https://www.google.com/travel/flights?second"}
        out = stitch([a], [b], 5, 72)[0]
        self.assertEqual((out["link"], out["link2"]), (a["link"], b["link"]))

    def test_minimum_gap_can_differ_by_departure_airport(self):
        first = [self.a()]  # lands 14:00
        at_ool = {**self.b("2027-07-25 17:30"), "from": "OOL", "price": 700}  # 3.5h gap
        at_bne = {**self.b("2027-07-25 17:30"), "from": "BNE", "price": 800}  # 3.5h gap, needs 7h
        out = stitch(first, [at_ool, at_bne], 3, 72, min_gap_by_airport={"BNE": 7})
        self.assertEqual([o["price"] for o in out], [1000])
        late_bne = {**self.b("2027-07-25 21:00"), "from": "BNE", "price": 800}  # 7h gap
        out = stitch(first, [late_bne], 3, 72, min_gap_by_airport={"BNE": 7})
        self.assertEqual([o["price"] for o in out], [1100])

    def test_maximum_nights_between_tickets(self):
        first = [self.a()]  # lands 25 Jul 14:00
        two_nights = self.b("2027-07-27 20:00")
        three_nights = self.b("2027-07-28 08:00")
        out = stitch(first, [two_nights, three_nights], 3, 96, max_gap_nights=2)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["nights_extra"], 2)

    def test_gap_nights_can_be_ignored(self):
        out = stitch([self.a()], [self.b("2027-07-26 09:00")], 5, 72, count_gap_nights=False)[0]
        self.assertEqual(out["nights_extra"], 0)


def make_ctx(http, env=None):
    return Context(env={"SERPAPI_API_KEY": "SECRETKEY"} if env is None else env, now=NOW, http_get=http)


def outbound_response():
    good_long = raw(1200, [leg("DUD", "AKL", "2027-07-24 06:00", "2027-07-24 07:30"),
                           leg("AKL", "SIN", "2027-07-24 10:00", "2027-07-24 17:00"),
                           leg("SIN", "MAD", "2027-07-25 01:00", "2027-07-26 08:00")], total=2400)
    good_short = raw(1250, [leg("DUD", "SYD", "2027-07-24 06:00", "2027-07-24 07:30"),
                            leg("SYD", "MAD", "2027-07-24 12:00", "2027-07-26 07:00")], total=1800)
    middle_east = raw(1500, [leg("DUD", "DXB", "2027-07-24 06:00", "2027-07-25 07:30"),
                             leg("DXB", "MAD", "2027-07-25 10:00", "2027-07-26 07:00")], total=1500)
    wrong_day = raw(900, [leg("DUD", "SIN", "2027-07-28 06:00", "2027-07-28 17:00"),
                          leg("SIN", "MAD", "2027-07-29 01:00", "2027-07-31 08:00")], total=1500)
    bad_overnight = raw(
        900,
        [leg("DUD", "LHR", "2027-07-24 06:00", "2027-07-25 07:30"), leg("LHR", "MAD", "2027-07-26 10:00", "2027-07-26 13:00")],
        layovers=[{"id": "LHR", "duration": 1500, "overnight": True}], total=2000,
    )
    return {
        "search_metadata": {"google_flights_url": "https://www.google.com/travel/flights?x=1"},
        "best_flights": [good_long, good_short],
        "other_flights": [middle_east, wrong_day, bad_overnight, {"flights": []}],
    }


SETTINGS = {
    "currency": "NZD",
    "drop_alert_percent": 10,
    "airport_sets": {"spain": ["MAD", "AGP"], "ok": ["SIN", "CHC"], "middle_east": ["DXB"]},
    "searches": [
        {
            "name": "Out",
            "from": "DUD",
            "to": "@spain",
            "depart": {"from": "2027-07-24", "to": "2027-07-25"},
            "arrive_between": ["2027-07-26", "2027-07-30"],
            "overnight_ok": "@ok",
            "rules": {**RULES, "prefer": "shortest"},
        }
    ],
}


def agent(settings=None, state=None, budget=None, http=None, env=None):
    return FlightsAgent(settings or SETTINGS, state or {}, make_ctx(http or (lambda u, t: outbound_response()), env), budget)


class AgentRun(unittest.TestCase):
    def test_picks_shortest_qualifying_and_alerts(self):
        result = agent().run()
        self.assertEqual(result.calls_used, 2)
        card = result.items[0]
        self.assertEqual(card["value"], "NZD 1,250")
        self.assertEqual(card["badge"], "within limits")
        self.assertIn("DUD-SYD-MAD", card["subtitle"])
        self.assertEqual(len(result.alerts), 1)
        self.assertEqual(card["link"], "https://www.google.com/travel/flights?x=1")

    def test_second_run_same_day_makes_no_calls(self):
        first = agent().run()
        seen = []
        second = agent(state=first.state, http=lambda u, t: seen.append(u) or outbound_response()).run()
        self.assertEqual(seen, [])
        self.assertEqual(second.calls_used, 0)
        self.assertEqual(second.alerts, [])
        self.assertEqual(second.items[0]["value"], "NZD 1,250")

    def test_sweep_repeats_after_interval_and_stays_quiet(self):
        first = agent().run()
        later = FlightsAgent(SETTINGS, first.state,
                             Context(env={"SERPAPI_API_KEY": "k"}, now=datetime(2026, 11, 20, 3, tzinfo=timezone.utc),
                                     http_get=lambda u, t: outbound_response()), None).run()
        self.assertEqual(later.calls_used, 2)
        self.assertEqual(later.alerts, [])

    def test_budget_guard_skips_whole_sweep(self):
        seen = []
        result = agent(budget=1, http=lambda u, t: seen.append(u) or outbound_response()).run()
        self.assertEqual(seen, [])
        self.assertEqual(result.items[0]["badge"], "budget reached")

    def test_over_limit_shows_cheapest_valid_without_alert(self):
        resp = {"best_flights": [raw(1550, [leg("DUD", "DXB", "2027-07-24 06:00", "2027-07-25 07:30"),
                                            leg("DXB", "MAD", "2027-07-25 10:00", "2027-07-26 07:00")], total=1500)]}
        result = agent(http=lambda u, t: resp).run()
        self.assertEqual(result.alerts, [])
        self.assertEqual(result.items[0]["badge"], "NZD 250 over")

    def test_no_valid_flights(self):
        result = agent(http=lambda u, t: {"error": "Google Flights hasn't returned any results."}).run()
        self.assertEqual(result.calls_used, 0)
        self.assertEqual(result.items[0]["badge"], "no matching flights")

    def test_http_error_is_shown_not_raised(self):
        def boom(url, t):
            raise HttpError("HTTP 401: Invalid API key")

        result = agent(http=boom).run()
        self.assertEqual(result.items[0]["badge"], "error")
        self.assertNotIn("SECRETKEY", json.dumps(result.items))

    def test_failed_sweep_is_retried_next_run(self):
        def boom(url, t):
            raise HttpError("HTTP 500: down")

        failed = agent(http=boom).run()
        self.assertNotIn("last_sweep", failed.state["Out"])

    def test_missing_key_raises(self):
        with self.assertRaises(AgentError):
            agent(env={}).run()

    def test_request_parameters(self):
        seen = []
        agent(http=lambda u, t: seen.append(u) or outbound_response()).run()
        q = parse_qs(urlparse(seen[0]).query)
        self.assertEqual(q["departure_id"], ["DUD"])
        self.assertEqual(q["arrival_id"], ["MAD,AGP"])
        self.assertEqual(q["type"], ["2"])
        self.assertEqual(q["sort_by"], ["2"])
        self.assertNotIn("return_date", q)

    def test_round_trip_time_windows_are_sent(self):
        settings = {
            "currency": "NZD",
            "gl": "nz",
            "searches": [{
                "name": "WLG", "from": "DUD", "to": "WLG",
                "queries": [{"depart": "2026-12-17", "return": "2026-12-21", "outbound_times": "16,23", "return_times": "12,23"}],
                "rules": {"base_cap": 150},
            }],
        }
        seen = []
        resp = {"best_flights": [raw(140, [leg("DUD", "WLG", "2026-12-17 18:00", "2026-12-17 19:30")], total=90)]}
        result = agent(settings, http=lambda u, t: seen.append(u) or resp).run()
        q = parse_qs(urlparse(seen[0]).query)
        self.assertEqual((q["type"], q["return_date"], q["outbound_times"], q["return_times"], q["gl"]),
                         (["1"], ["2026-12-21"], ["16,23"], ["12,23"], ["nz"]))
        self.assertEqual(len(result.alerts), 1)

    def test_disabled_search_is_ignored(self):
        settings = {**SETTINGS, "searches": [{**SETTINGS["searches"][0], "enabled": False}]}
        seen = []
        agent(settings, http=lambda u, t: seen.append(u) or outbound_response()).run()
        self.assertEqual(seen, [])

    def test_stitched_search_end_to_end(self):
        first = {"search_metadata": {"google_flights_url": "https://www.google.com/travel/flights?first"},
                 "best_flights": [raw(300, [leg("DUD", "OOL", "2027-07-25 08:00", "2027-07-25 11:00")], total=240)]}
        second = {"search_metadata": {"google_flights_url": "https://www.google.com/travel/flights?second"},
                  "best_flights": [raw(700, [leg("BNE", "SIN", "2027-07-26 09:00", "2027-07-26 16:00"),
                                             leg("SIN", "MAD", "2027-07-26 23:00", "2027-07-27 08:00")], total=1100)]}
        settings = {
            "currency": "NZD",
            "airport_sets": {"spain": ["MAD"]},
            "searches": [{
                "name": "Stitch",
                "stitch": {"first": {"from": "DUD", "to": "OOL", "depart": "2027-07-25"},
                           "second": {"from": "BNE", "to": "@spain", "depart": "2027-07-26"},
                           "min_gap_hours": 5, "max_gap_hours": 72},
                "arrive_between": ["2027-07-26", "2027-07-30"],
                "rules": RULES,
            }],
        }
        result = agent(settings, http=lambda u, t: first if "departure_id=DUD" in u else second).run()
        card = result.items[0]
        self.assertEqual(card["value"], "NZD 1,000")
        self.assertIn("two tickets", card["subtitle"])
        self.assertEqual(card["link"], "https://www.google.com/travel/flights?first")
        self.assertEqual(result.alerts[0].click, "https://www.google.com/travel/flights?first")
        self.assertEqual(result.alerts[0].actions, [("Ticket 2", "https://www.google.com/travel/flights?second")])
        # one night between tickets lowers the cap from 1600 to 1400, still within it
        self.assertEqual(card["badge"], "within limits")
        self.assertEqual(result.calls_used, 2)

    def test_searches_asking_the_same_query_share_one_call(self):
        reply = {"search_metadata": {"google_flights_url": "https://www.google.com/travel/flights?x=1"},
                 "best_flights": [raw(300, [leg("OOL", "DUD", "2026-12-27 12:00", "2026-12-27 18:00")], total=360),
                                  raw(250, [leg("BNE", "DUD", "2026-12-27 12:00", "2026-12-27 19:00")], total=420)]}
        both = {"from": ["OOL", "BNE"], "to": "DUD", "depart": {"from": "2026-12-26", "to": "2026-12-27"},
                "rules": {"prefer": "cheapest"}}
        settings = {"currency": "NZD", "airport_sets": {},
                    "searches": [{"name": "Gold Coast", "only_from": ["OOL"], **both},
                                 {"name": "Brisbane", "only_from": ["BNE"], **both}]}
        seen = []
        result = agent(settings, budget=2, http=lambda u, t: seen.append(u) or reply).run()
        self.assertEqual(len(seen), 2)
        self.assertEqual(result.calls_used, 2)
        self.assertEqual([c["value"] for c in result.items], ["NZD 300", "NZD 250"])
        self.assertTrue(all(c["badge"] == "" for c in result.items))

    def test_force_check_runs_a_search_that_is_not_due(self):
        st = {"S": {"checked": NOW.isoformat(timespec="seconds"), "last": 100}}
        search = {"name": "S", "from": "DUD", "to": "AKL", "depart": "2027-03-04", "rules": {"prefer": "cheapest"}}
        settings = {"searches": [search], "check_every_days": 5}
        calls = []

        def http(url, timeout):
            calls.append(url)
            return {"best_flights": []}

        FlightsAgent(settings, st, make_ctx(http), None).run()
        self.assertEqual(len(calls), 0)
        env = {"SERPAPI_API_KEY": "K", "FORCE_CHECK": "1"}
        FlightsAgent(settings, st, make_ctx(http, env), None).run()
        self.assertEqual(len(calls), 1)

    def test_no_secret_in_output(self):
        result = agent().run()
        self.assertNotIn("SECRETKEY", json.dumps([result.items, result.state]))

    def test_registry(self):
        self.assertIn("flights", discover())


class AlertRules(unittest.TestCase):
    def test_capped_first_qualify(self):
        self.assertTrue(decide_reasons({}, 1200, 1200, 10, True))

    def test_capped_quiet_until_further_drop(self):
        st = {"last_alert_price": 1200}
        self.assertEqual(decide_reasons(st, 1200, 1200, 10, True), [])
        self.assertEqual(decide_reasons(st, 1150, 1150, 10, True), [])
        self.assertTrue(decide_reasons(st, 1080, 1080, 10, True))

    def test_capped_nothing_qualifies(self):
        self.assertEqual(decide_reasons({}, None, 1500, 10, True), [])

    def test_uncapped_drop(self):
        self.assertTrue(decide_reasons({"last": 300}, None, 270, 10, False))
        self.assertEqual(decide_reasons({"last": 300}, None, 280, 10, False), [])


class RealConfig(unittest.TestCase):
    def setUp(self):
        self.settings = json.loads((ROOT / "config.json").read_text())["agents"]["flights"]

    def test_every_enabled_search_parses_and_budget_holds(self):
        sets = self.settings["airport_sets"]
        for s in self.settings["searches"]:
            self.assertTrue(search_plan(s, sets))
        rows = FlightsAgent.plan(self.settings, date(2026, 12, 21))
        self.assertLessEqual(sum(r["per_month"] for r in rows), self.settings["monthly_call_budget"])

    def test_only_the_wanted_searches_remain(self):
        names = [x["name"] for x in self.settings["searches"]]
        self.assertEqual(len(names), 5)
        self.assertFalse([n for n in names if n.startswith(("CMB", "Home", "Out:", "Back:"))])
        self.assertEqual({x["group"] for x in self.settings["searches"]},
                         {"Wellington in February", "Auckland in March", "Queensland trip"})

    def test_wellington_is_enabled_with_february_dates(self):
        wlg = next(s for s in self.settings["searches"] if s["name"].startswith("Dunedin to Wellington"))
        self.assertTrue(wlg.get("enabled", True))
        qs = search_plan(wlg, self.settings["airport_sets"])["main"]
        self.assertEqual(sorted({(q["depart"], q["return"]) for q in qs}),
                         [("2027-02-17", "2027-02-21"), ("2027-02-17", "2027-02-22"),
                          ("2027-02-18", "2027-02-21"), ("2027-02-18", "2027-02-22")])

    def test_auckland_march_search(self):
        a = next(x for x in self.settings["searches"] if x["group"] == "Auckland in March")
        plan = search_plan(a, self.settings["airport_sets"])
        self.assertEqual([q["depart"] for q in plan["first"]], ["2027-03-04", "2027-03-05", "2027-03-06", "2027-03-07"])
        self.assertEqual([q["depart"] for q in plan["second"]][0::5], ["2027-03-25", "2027-03-30"])
        self.assertTrue(all(q["from"] == "DUD" and q["to"] == "AKL" for q in plan["first"]))
        self.assertTrue(all(q["from"] == "AKL" and q["to"] == "DUD" for q in plan["second"]))
        # the arrival window is for the first ticket, so it must not sit on the whole trip
        self.assertNotIn("arrive_between", a)
        self.assertEqual(a["stitch"]["first_arrive_between"], ["2027-03-04", "2027-03-07"])

    def test_queensland_one_way_searches(self):
        sets = self.settings["airport_sets"]
        qs = [x for x in self.settings["searches"] if x["group"] == "Queensland trip"]
        self.assertEqual(len(qs), 3)
        a, b, c = (search_plan(x, sets)["main"] for x in qs)
        self.assertEqual([q["depart"] for q in a], ["2027-07-10", "2027-07-11"])
        self.assertEqual([q["depart"] for q in b], ["2027-07-24", "2027-07-25", "2027-07-26", "2027-07-27", "2027-07-28"])
        self.assertEqual([q["depart"] for q in c], ["2027-08-13", "2027-08-14", "2027-08-15"])
        self.assertTrue(all(q["from"] == "DUD" and q["to"] == "BNE,OOL,MCY" and q["return"] is None for q in a + b))
        self.assertTrue(all(q["from"] == "BNE,OOL,MCY" and q["to"] == "DUD" for q in c))
        self.assertTrue(all(x["rules"] == {"prefer": "cheapest"} for x in qs))

    def test_auckland_search_returns_a_result_with_two_tickets(self):
        a = next(x for x in self.settings["searches"] if x["group"] == "Auckland in March")
        settings = {**self.settings, "searches": [a]}

        def http(url, timeout):
            q = parse_qs(urlparse(url).query)
            day, frm, to = q["outbound_date"][0], q["departure_id"][0], q["arrival_id"][0]
            price = 200 if frm == "DUD" else 150
            return {
                "search_metadata": {"google_flights_url": f"https://example.com/{frm}{day}"},
                "best_flights": [{"price": price, "total_duration": 120, "flights": [{
                    "departure_airport": {"id": frm, "time": f"{day} 08:00"},
                    "arrival_airport": {"id": to, "time": f"{day} 10:00"}, "airline": "X"}]}],
            }

        res = FlightsAgent(settings, {}, make_ctx(http), None).run()
        card = res.items[0]
        self.assertNotIn(card["badge"], ("no matching flights", "error"))
        self.assertEqual(card["value"], "NZD 350")
        self.assertTrue(card["link"].startswith("https://") and card["link2"].startswith("https://"))
        self.assertIn("Tickets NZD 200 + NZD 150", card["subtitle"])

    def test_brisbane_sydney_hong_kong_allowed_for_overnights(self):
        self.assertTrue({"BNE", "SYD", "HKG"} <= set(self.settings["airport_sets"]["overnight_ok"]))

    def test_middle_east_set_in_config_matches_default_codes(self):
        self.assertIn("DXB", self.settings["airport_sets"]["middle_east"])


class GapRules(unittest.TestCase):
    def _it(self, frm, to, dep, arr, price):
        return {"price": price, "duration": 100, "departs": dep, "arrives": arr, "from": frm, "to": to,
                "path": [frm, to], "stops": 0, "airlines": ["X"], "overnights": [], "nights_extra": 0,
                "airports": [frm, to], "stitched": False}

    def test_min_and_max_gap_nights_with_prices(self):
        first = [self._it("DUD", "OOL", "2027-07-18 08:00", "2027-07-18 12:00", 300)]
        second = [self._it("BNE", "AGP", f"2027-07-{d} 10:00", f"2027-07-{d} 20:00", 900) for d in (20, 22, 24, 25)]
        out = stitch(first, second, 72, 168, False, min_gap_nights=4, max_gap_nights=6)
        self.assertEqual([o["departs"] for o in out], ["2027-07-18 08:00"] * 2)
        self.assertEqual({o["arrives"][:10] for o in out}, {"2027-07-22", "2027-07-24"})
        self.assertEqual((out[0]["price1"], out[0]["price2"], out[0]["price"]), (300, 900, 1200))

    def test_only_to(self):
        it = self._it("AGP", "OOL", "2027-08-04 08:00", "2027-08-05 12:00", 1000)
        self.assertFalse(is_valid(it, {"only_to": ["BNE"]}, None))
        self.assertTrue(is_valid({**it, "to": "BNE"}, {"only_to": ["bne"]}, None))


if __name__ == "__main__":
    unittest.main()
