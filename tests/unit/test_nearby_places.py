"""Nearby towns (2.7.5): GET /guest/nearby-places?zip= lists the towns within the nearby radius,
each once with a ZIP to switch to."""
import json
import time

from moto import mock_aws

from test_favourites import setup
from test_guest import guest

from my_utils import helpers


def test_garnet_valley_lists_king_of_prussia():
    places = helpers.nearby_places("19060")
    names = [p["name"] for p in places]
    assert "Garnet Valley, PA" not in names            # own town left out
    assert len(names) == len(set(names)) > 100         # each town once
    kop = next(p for p in places if p["name"] == "King Of Prussia, PA")
    assert kop["zip"] in ("19406",) and 10 < kop["distanceMiles"] < 25
    dists = [p["distanceMiles"] for p in places]
    assert dists == sorted(dists) and max(dists) <= 25


def test_city_with_many_zips_gets_a_central_zip():
    places = helpers.nearby_places("19060")
    philly = next(p for p in places if p["name"] == "Philadelphia, PA")
    # The ZIP chosen is near the middle of Philadelphia, not just the one nearest Garnet Valley.
    assert helpers.zip_distance_miles(philly["zip"], "19107") < 8


def test_india_pin_stays_in_india_within_50_km():
    places = helpers.nearby_places("560001")
    assert places and all(len(p["zip"]) == 6 for p in places)
    assert max(p["distanceMiles"] for p in places) <= 31.1


def test_unknown_code_is_empty_and_fast_when_cached():
    assert helpers.nearby_places("00000") == []
    assert helpers.nearby_places("abc") == []
    helpers.nearby_places("19060")
    t = time.time()
    helpers.nearby_places("19060")
    assert time.time() - t < 0.01


@mock_aws
def test_route():
    _, fn = setup()
    res = fn.lambda_handler(guest("/guest/nearby-places", {"zip": "19060-1234"}), None)
    assert res["statusCode"] == 200
    body = json.loads(res["body"])
    assert body["zip"] == "19060" and body["placeName"] == "Garnet Valley, PA" and body["radiusMiles"] == 25
    assert any(p["name"] == "King Of Prussia, PA" for p in body["places"])
    assert fn.lambda_handler(guest("/guest/nearby-places", {}), None)["statusCode"] == 400
