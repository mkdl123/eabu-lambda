"""Place search for Android (GET /guest/places, GET /places/pin): Amazon Location in the iOS MapKit module's shape."""
import json

import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from test_favourites import as_user
from test_guest import guest
from test_rate_limit import make_rate_table
from test_security import load


@pytest.fixture(autouse=True)
def enforce(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "enforce")


PIZZA = {
    "Title": "Massimo's Pizza", "Position": [-75.48, 39.86],
    "Address": {"Label": "Massimo's Pizza, 1362 Naamans Creek Rd, Garnet Valley, PA 19060, United States",
                "AddressNumber": "1362", "Street": "Naamans Creek Rd", "Locality": "Garnet Valley",
                "Region": {"Code": "PA", "Name": "Pennsylvania"}, "PostalCode": "19060",
                "Country": {"Code2": "US", "Code3": "USA"}},
    "Categories": [{"Id": "restaurant", "Name": "Restaurant", "Primary": True}],
}
SUGGESTION = {
    "PlaceType": "PointAddress", "Title": "United States, PA, 19014-3415, Glen Mills, 123 Conchester Hwy",
    "Address": {"Label": "123 Conchester Hwy, Glen Mills, PA 19014-3415, United States", "AddressNumber": "123",
                "Street": "Conchester Hwy", "Locality": "Glen Mills", "Region": {"Code": "PA"},
                "PostalCode": "19014-3415", "Country": {"Code2": "US", "Code3": "USA"}},
}


class FakePlaces:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def _call(self, op, kwargs, items):
        self.calls.append((op, kwargs))
        if self.fail:
            raise ClientError({"Error": {"Code": "ThrottlingException"}}, op)
        return {"ResultItems": items}

    def search_text(self, **kw):
        return self._call("search", kw, [PIZZA, {"Title": "No position"}])

    def autocomplete(self, **kw):
        return self._call("suggest", kw, [SUGGESTION])

    def geocode(self, **kw):
        return self._call("geocode", kw, [{"Position": [-75.46, 39.89]}])


def setup(**kw):
    make_rate_table()
    fn = load("eabu-places")
    fn._places = FakePlaces(**kw)
    return fn


def body(res):
    return json.loads(res["body"])


@mock_aws
def test_search_returns_places_in_the_ios_shape():
    fn = setup()
    res = fn.lambda_handler(guest("/guest/places", {"op": "search", "q": "pizza", "lat": "39.8645", "lng": "-75.471"}), None)
    assert res["statusCode"] == 200
    assert body(res)["places"] == [{
        "name": "Massimo's Pizza", "address": "1362 Naamans Creek Rd, Garnet Valley, PA",
        "latitude": 39.86, "longitude": -75.48, "phone": "", "url": "", "category": "Restaurant",
        "postalCode": "19060", "town": "Garnet Valley"}]
    op, kw = fn._places.calls[0]
    assert kw["QueryText"] == "pizza" and kw["IntendedUse"] == "SingleUse"
    assert kw["Filter"]["Circle"]["Center"] == [-75.471, 39.8645]


@mock_aws
def test_near_zip_searches_around_the_zip_not_the_words():
    fn = setup()
    from my_utils import helpers
    lat, lng = helpers._zip_centroids()["19060"]
    fn.lambda_handler(guest("/guest/places", {"op": "search", "q": "pizza near 19060", "lat": "40.7", "lng": "-74"}), None)
    kw = fn._places.calls[0][1]
    assert kw["QueryText"] == "pizza" and kw["Filter"]["Circle"]["Center"] == [lng, lat]
    assert fn.split_near("biryani near 560 001") == ("biryani", "560001")


@mock_aws
def test_search_with_nowhere_to_search_costs_nothing():
    fn = setup()
    res = fn.lambda_handler(guest("/guest/places", {"op": "search", "q": "pizza", "lat": "0", "lng": "0"}), None)
    assert body(res) == {"places": []} and fn._places.calls == []


def test_categories_use_apple_names_or_camel_case():
    fn = load("eabu-places")
    assert fn.apple_category([{"Id": "rental_car_agency", "Name": "Rental Car Agency"}]) == "CarRental"
    assert fn.apple_category([{"Id": "coffee_shop", "Name": "Coffee Shop", "Primary": True}]) == "Cafe"
    assert fn.apple_category([{"Id": "maid_services", "Name": "Maid Services"}]) == "MaidServices"
    assert fn.apple_category([]) == ""


@mock_aws
def test_suggestions_carry_the_address_parts():
    fn = setup()
    res = fn.lambda_handler(guest("/guest/places", {"op": "suggest", "q": "123 Conchester"}), None)
    assert body(res)["suggestions"] == [{
        "title": "123 Conchester Hwy", "subtitle": "Glen Mills, PA 19014-3415",
        "formatted": "123 Conchester Hwy, Glen Mills, PA 19014-3415", "street": "123 Conchester Hwy",
        "city": "Glen Mills", "state": "PA", "postalCode": "19014-3415", "countryCode": "US"}]
    assert "BiasPosition" not in fn._places.calls[0][1]  # no point given
    short = fn.lambda_handler(guest("/guest/places", {"op": "suggest", "q": "12"}), None)
    assert body(short) == {"suggestions": []} and len(fn._places.calls) == 1


@mock_aws
def test_zip_point_is_bundled_and_free():
    fn = setup()
    res = fn.lambda_handler(guest("/guest/places", {"op": "zip", "zip": "19060"}), None)
    assert res["statusCode"] == 200 and set(body(res)) == {"latitude", "longitude"}
    assert fn.lambda_handler(guest("/guest/places", {"op": "zip", "zip": "00000"}), None)["statusCode"] == 404
    assert fn._places.calls == []


@mock_aws
def test_per_ip_and_daily_caps(monkeypatch):
    fn = setup()
    monkeypatch.setattr(fn, "PLACES_PER_IP", 2)
    q = {"op": "search", "q": "pizza", "lat": "39.86", "lng": "-75.47"}
    codes = [fn.lambda_handler(guest("/guest/places", q), None)["statusCode"] for _ in range(3)]
    assert codes == [200, 200, 429]
    assert fn.lambda_handler(guest("/guest/places", q, ip="198.51.100.9"), None)["statusCode"] == 200
    monkeypatch.setattr(fn, "PLACES_DAILY_TOTAL", 3)
    res = fn.lambda_handler(guest("/guest/places", q, ip="192.0.2.1"), None)
    assert res["statusCode"] == 503 and body(res)["code"] == "PLACES_BUSY"


@mock_aws
def test_amazon_failure_is_a_friendly_502():
    fn = setup(fail=True)
    res = fn.lambda_handler(guest("/guest/places", {"op": "search", "q": "pizza", "lat": "39.86", "lng": "-75.47"}), None)
    assert res["statusCode"] == 502 and "Throttling" not in res["body"]


@mock_aws
def test_pin_needs_sign_in_and_is_stored_use():
    fn = setup()
    event = {"httpMethod": "GET", "resource": "/places/pin",
             "queryStringParameters": {"address": "5 Wilson Ave, Garnet Valley, PA"}}
    assert fn.lambda_handler(event, None)["statusCode"] == 401
    res = fn.lambda_handler(as_user(event, "seller1"), None)
    assert body(res) == {"found": True, "latitude": 39.89, "longitude": -75.46}
    assert fn._places.calls[0][1]["IntendedUse"] == "Storage"
    empty = fn.lambda_handler(as_user({**event, "queryStringParameters": {}}, "seller1"), None)
    assert body(empty) == {"found": False}
