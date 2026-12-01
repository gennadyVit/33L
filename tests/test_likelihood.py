"""Boundary tests for the runway 33L likelihood rule."""
from function_app import likelihood_of_33l


def test_high_likelihood_core():
    assert likelihood_of_33l(330) == ("High", 100)
    assert likelihood_of_33l(290) == ("High", 100)
    assert likelihood_of_33l(360) == ("High", 100)
    assert likelihood_of_33l(0) == ("High", 100)


def test_possible_near_boundary():
    # Within 10 degrees of 290 -> 80%
    assert likelihood_of_33l(285) == ("Possible", 80)
    assert likelihood_of_33l(280) == ("Possible", 80)


def test_possible_mid_range():
    # 10-20 degrees away -> 65%
    assert likelihood_of_33l(275) == ("Possible", 65)


def test_possible_far_edge():
    # 20-25 degrees away -> 50%
    assert likelihood_of_33l(265) == ("Possible", 50)


def test_unlikely_south():
    cat, pct = likelihood_of_33l(180)
    assert cat == "Unlikely"
    assert pct is None


def test_unlikely_east():
    cat, pct = likelihood_of_33l(90)
    assert cat == "Unlikely"
    assert pct is None

# Wind aware rule (speed in meters per second; 1 knot = 0.514 m/s)
KT = 0.5144


def test_nov17_westerly_light_wind_is_possible():
    # KBOS 1754Z Nov 17 2026: 240 true at 6 kt, ATIS showed DEP RWY 33L
    cat, pct = likelihood_of_33l(240, 6 * KT)
    assert cat == "Possible"


def test_calm_wind_any_direction_is_possible():
    assert likelihood_of_33l(150, 3 * KT)[0] == "Possible"


def test_tailwind_over_5_knots_is_unlikely():
    # 135 true is a direct tailwind on 33L
    assert likelihood_of_33l(135, 8 * KT) == ("Unlikely", None)


def test_wet_runway_allows_no_tailwind():
    assert likelihood_of_33l(135, 4.5 * KT, wet=True) == ("Unlikely", None)
    assert likelihood_of_33l(135, 4.5 * KT, wet=False)[0] == "Possible"


def test_strong_crosswind_gust_is_unlikely():
    # 225 true is a pure crosswind; 22 kt gust exceeds the 20 kt dry limit
    assert likelihood_of_33l(225, 12 * KT, gust_ms=22 * KT) == ("Unlikely", None)


def test_strong_northwest_stays_high():
    assert likelihood_of_33l(315, 15 * KT) == ("High", 100)


def test_westerly_departure_tailwind_up_to_10kt_is_possible():
    # Nov 30 2026: 262 true at ~6 kt - planes departed on 33L all day
    # Tailwind on 33L is ~6 kt * cos(262-315) ≈ 3.6 kt, within 10 kt departure limit
    cat, pct = likelihood_of_33l(262, 6 * KT)
    assert cat == "Possible"


