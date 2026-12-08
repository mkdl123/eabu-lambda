"""Favourite sellers/buyers, their feed, and ads within 25 miles of a ZIP."""
import json
from datetime import datetime, timedelta, timezone

import boto3
import pytest
from moto import mock_aws

from test_security import load, post, jpeg_b64
from test_lifestyle import make_tables, body, ZIP, LOCATION


def as_user(event, user):
    return {**event, "requestContext": {"authorizer": {"claims": {"sub": user}}}}


@pytest.fixture(autouse=True)
def enforce(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "enforce")


def setup():
    tables = make_tables()
    ddb = boto3.resource("dynamodb", region_name="us-east-1")
    ddb.create_table(TableName="eabu-favourites", BillingMode="PAY_PER_REQUEST",
                     KeySchema=[{"AttributeName": "userId", "KeyType": "HASH"},
                                {"AttributeName": "favKey", "KeyType": "RANGE"}],
                     AttributeDefinitions=[{"AttributeName": "userId", "AttributeType": "S"},
                                           {"AttributeName": "favKey", "AttributeType": "S"}])
    boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="eabu-identity-pictures")
    return tables, load("eabu-favourites")


def add(fn, user, kind, fav, caller=None):
    return fn.lambda_handler(as_user(post({"userId": user, "kind": kind, "favUserId": fav}), caller or user), None)


def get(fn, user, kind, caller=None, feed=False, zip_code=None):
    event = {"httpMethod": "GET", "pathParameters": {"userId": user, "kind": kind},
             "resource": "/favourites-feed/{userId}/{kind}" if feed else "/favourites/{userId}/{kind}"}
    if zip_code:
        event["queryStringParameters"] = {"zip": zip_code}
    return fn.lambda_handler(as_user(event, caller or user), None)


def remove(fn, user, kind, fav, caller=None):
    return fn.lambda_handler(as_user({"httpMethod": "DELETE", "pathParameters": {
        "userId": user, "kind": kind, "favUserId": fav}}, caller or user), None)


def listing(category, role, user, zip_code=ZIP, **extra):
    fields = {"zipcode": zip_code, "title": f"{category} by {user}", "description": "D", "userId": user, **LOCATION, **extra}
    if role == "provider":
        fields["phone"] = "6105550100"
    res = load(f"{role}-post-{category}").lambda_handler(as_user(post(fields), user), None)
    assert res["statusCode"] == 200
    return body(res)["ID"]


@mock_aws
def test_add_list_remove():
    _, fn = setup()
    assert add(fn, "buyer", "seller", "s1")["statusCode"] == 200
    assert add(fn, "buyer", "seller", "s1")["statusCode"] == 200, "saving twice is harmless"
    assert add(fn, "buyer", "seller", "s2")["statusCode"] == 200
    assert add(fn, "buyer", "buyer", "b1")["statusCode"] == 200
    favs = lambda kind: sorted(i["favUserId"] for i in body(get(fn, "buyer", kind))["Items"])
    assert favs("seller") == ["s1", "s2"] and favs("buyer") == ["b1"], "kinds are kept apart"

    assert remove(fn, "buyer", "seller", "s1")["statusCode"] == 200
    assert favs("seller") == ["s2"]
    assert remove(fn, "buyer", "seller", "s1")["statusCode"] == 200, "removing twice is harmless"


@mock_aws
def test_favourites_are_private_and_validated():
    _, fn = setup()
    add(fn, "buyer", "seller", "s1")
    assert get(fn, "buyer", "seller", caller="mallory")["statusCode"] == 403
    assert add(fn, "buyer", "seller", "s9", caller="mallory")["statusCode"] == 403
    assert remove(fn, "buyer", "seller", "s1", caller="mallory")["statusCode"] == 403
    assert get(fn, "buyer", "seller", feed=True, caller="mallory")["statusCode"] == 403
    unauth = {"httpMethod": "GET", "pathParameters": {"userId": "buyer", "kind": "seller"}, "resource": "/favourites/{userId}/{kind}"}
    assert fn.lambda_handler(unauth, None)["statusCode"] == 401
    assert add(fn, "buyer", "seller", "buyer")["statusCode"] == 400, "not yourself"
    assert add(fn, "buyer", "admin", "s1")["statusCode"] == 400
    assert add(fn, "buyer", "seller", "../x")["statusCode"] == 400
    assert [i["favUserId"] for i in body(get(fn, "buyer", "seller"))["Items"]] == ["s1"]


@mock_aws
def test_limit_of_50():
    _, fn = setup()
    for i in range(50):
        assert add(fn, "buyer", "seller", f"s{i}")["statusCode"] == 200
    assert add(fn, "buyer", "seller", "one-more")["statusCode"] == 400


@mock_aws
def test_feed_shows_favourites_current_posts_within_50_miles():
    tables, fn = setup()
    listing("eat", "provider", "s1", zip_code="19103")      # Philadelphia, ~18 miles from 19060
    listing("live", "provider", "s1", zip_code="08820")     # ~78 miles: too far
    near = listing("lifestyle", "provider", "s1")
    listing("move", "provider", "s2")                       # not a favourite
    listing("eat", "consumer", "s1")                        # s1's buyer request: not in the seller feed
    tables["live-provider"].put_item(Item={"zipcode": ZIP, "ID": 777, "userId": "s1", "title": "old",
                                           "createdAt": (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()})
    load("eabu-listing-picture").lambda_handler(as_user(post(
        {"category": "lifestyle", "zipcode": ZIP, "itemId": near, "slot": "1", "picture": jpeg_b64()}), "s1"), None)
    add(fn, "buyer", "seller", "s1")

    res = body(get(fn, "buyer", "seller", feed=True, zip_code=ZIP))
    items = res["Items"]
    assert [(i["category"], i["zipcode"], i["distanceMiles"]) for i in items] == [
        ("lifestyle", ZIP, 0.0), ("eat", "19103", 18.3)], "newest first, far post left out"
    assert res["radiusMiles"] == 25
    assert len(body(get(fn, "buyer", "seller", feed=True))["Items"]) == 3, "no ZIP: no distance filter"
    assert items[0]["pictures"][0]["slot"] == "1"
    assert "latitude" not in items[0] and "interested_by" not in items[0]


@mock_aws
def test_seller_feed_of_favourite_buyers():
    _, fn = setup()
    listing("move", "consumer", "b1", address="1 Main St")
    listing("move", "provider", "b1")                       # b1 selling something: not a buyer request
    add(fn, "seller", "buyer", "b1")
    items = body(get(fn, "seller", "buyer", feed=True))["Items"]
    assert [(i["category"], i["userId"], i.get("address")) for i in items] == [("move", "b1", "1 Main St")]
    assert body(get(fn, "seller", "seller", feed=True))["Items"] == [], "no favourite sellers"


@mock_aws
def test_nearby_feed_shows_everyones_posts_within_25_miles_and_flags_favourites():
    tables, fn = setup()
    listing("eat", "provider", "s1", zip_code="19103")       # favourite, ~18 miles
    listing("live", "provider", "s2", zip_code="19401")      # not a favourite, ~21 miles
    listing("move", "provider", "s3", zip_code="19030")      # ~42 miles: too far since 2026-12-04 (was 50)
    listing("lifestyle", "provider", "buyer")                # the user's own post: left out
    listing("eat", "consumer", "s2")                         # a buyer request: not in the seller feed
    tables["live-provider"].put_item(Item={"zipcode": ZIP, "ID": 777, "userId": "s2", "title": "old",
                                           "createdAt": (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()})
    add(fn, "buyer", "seller", "s1")

    def nearby(user, kind, query):
        event = {"httpMethod": "GET", "pathParameters": {"userId": user, "kind": kind},
                 "resource": "/favourites-feed/{userId}/{kind}", "queryStringParameters": query}
        return fn.lambda_handler(as_user(event, user), None)

    res = body(nearby("buyer", "seller", {"zip": ZIP, "nearby": "1"}))
    assert [(i["userId"], i["category"], i["isFavourite"], i["distanceMiles"]) for i in res["Items"]] == [
        ("s2", "live", False, 21.1), ("s1", "eat", True, 18.3)], "newest first"
    assert res["radiusMiles"] == 25
    assert [i["userId"] for i in body(nearby("seller", "buyer", {"zip": ZIP, "nearby": "1"}))["Items"]] == ["s2"]
    assert nearby("buyer", "seller", {"nearby": "1"})["statusCode"] == 400, "zip required"
    other = {**{"httpMethod": "GET", "pathParameters": {"userId": "buyer", "kind": "seller"},
                "resource": "/favourites-feed/{userId}/{kind}", "queryStringParameters": {"zip": ZIP, "nearby": "1"}}}
    assert fn.lambda_handler(as_user(other, "intruder"), None)["statusCode"] == 403


def feed_call(fn, user, kind, query):
    event = {"httpMethod": "GET", "pathParameters": {"userId": user, "kind": kind},
             "resource": "/favourites-feed/{userId}/{kind}", "queryStringParameters": query}
    return fn.lambda_handler(as_user(event, user), None)


def put_posts(table, user, count, start_minutes_ago=1000, zip_code=ZIP, id_from=1):
    now = datetime.now(timezone.utc)
    for n in range(count):
        table.put_item(Item={"zipcode": zip_code, "ID": id_from + n, "userId": user, "title": f"{user}-{n}",
                             "createdAt": (now - timedelta(minutes=start_minutes_ago - n)).isoformat()})


@mock_aws
def test_nearby_feed_pages_with_a_cursor():
    tables, fn = setup()
    put_posts(tables["eat-provider"], "s1", 4)
    put_posts(tables["live-provider"], "s2", 3, start_minutes_ago=500)
    full = [(i["category"], i["ID"]) for i in body(feed_call(fn, "buyer", "seller", {"zip": ZIP, "nearby": "1"}))["Items"]]
    assert len(full) == 7
    assert "nextCursor" not in body(feed_call(fn, "buyer", "seller", {"zip": ZIP, "nearby": "1"})), "unchanged without limit"

    seen, cursor, pages = [], None, 0
    while True:
        query = {"zip": ZIP, "nearby": "1", "limit": "3", **({"cursor": cursor} if cursor else {})}
        res = body(feed_call(fn, "buyer", "seller", query))
        seen += [(i["category"], i["ID"]) for i in res["Items"]]
        pages += 1
        if pages == 1:  # a new post arriving mid-scroll must not shift or repeat later pages
            put_posts(tables["move-provider"], "s3", 1, start_minutes_ago=0)
        cursor = res["nextCursor"]
        if not cursor:
            break
    assert pages == 3 and seen == full, "every post once, newest first"

    for bad in ({"limit": "0"}, {"limit": "51"}, {"limit": "x"}, {"limit": "3", "cursor": "%%%"},
                {"cursor": "abc"}, {"limit": "3", "cursor": "WzFd"}):
        assert feed_call(fn, "buyer", "seller", {"zip": ZIP, "nearby": "1", **bad})["statusCode"] == 400, bad


@mock_aws
def test_favourites_only_feed_pages_too():
    tables, fn = setup()
    put_posts(tables["eat-provider"], "s1", 5)
    add(fn, "buyer", "seller", "s1")
    first = body(feed_call(fn, "buyer", "seller", {"limit": "2"}))
    assert [i["ID"] for i in first["Items"]] == [5, 4] and first["nextCursor"]
    rest = body(feed_call(fn, "buyer", "seller", {"limit": "10", "cursor": first["nextCursor"]}))
    assert [i["ID"] for i in rest["Items"]] == [3, 2, 1] and rest["nextCursor"] is None


@mock_aws
def test_ads_can_be_limited_to_25_miles_of_a_zip():
    ddb = boto3.resource("dynamodb", region_name="us-east-1")
    ads = ddb.create_table(TableName="eabu-advertisement", BillingMode="PAY_PER_REQUEST",
                           KeySchema=[{"AttributeName": "zipcode", "KeyType": "HASH"}, {"AttributeName": "ID", "KeyType": "RANGE"}],
                           AttributeDefinitions=[{"AttributeName": "zipcode", "AttributeType": "S"},
                                                 {"AttributeName": "ID", "AttributeType": "N"},
                                                 {"AttributeName": "status", "AttributeType": "S"}],
                           GlobalSecondaryIndexes=[{"IndexName": "status-index", "Projection": {"ProjectionType": "ALL"},
                                                    "KeySchema": [{"AttributeName": "status", "KeyType": "HASH"}]}])
    ads.put_item(Item={"zipcode": "19060", "ID": 1, "status": "active", "title": "Here", "phone": "1"})
    ads.put_item(Item={"zipcode": "19060", "ID": 2, "status": "pending", "title": "Not yet"})
    ads.put_item(Item={"zipcode": "08820", "ID": 3, "status": "active", "title": "Elsewhere"})   # ~78 miles
    ads.put_item(Item={"zipcode": "19103", "ID": 4, "status": "active", "title": "Philly"})      # ~18 miles
    ads.put_item(Item={"zipcode": "781301", "ID": 5, "status": "active", "title": "India"})      # not "78130" (Texas)
    fn = load("eabu-advertisement-get")
    get_ads = lambda q=None: json.loads(fn.lambda_handler(
        {"httpMethod": "GET", "pathParameters": {"status": "active"}, "queryStringParameters": q}, None)["body"])
    assert sorted(a["title"] for a in get_ads()["Items"]) == ["Elsewhere", "Here", "India", "Philly"]
    near = {a["title"]: a for a in get_ads({"zip": "19060"})["Items"]}
    assert sorted(near) == ["Here", "Philly"] and "phone" not in near["Here"]
    assert near["Here"]["distanceMiles"] == 0.0 and near["Philly"]["distanceMiles"] == 18.3
    assert get_ads({"zip": "99999"})["Items"] == [], "unknown ZIP: only exact matches"
    assert [a["title"] for a in get_ads({"zip": "08820"})["Items"]] == ["Elsewhere"]
    assert get_ads({"zip": "78130"})["Items"] == []
    assert [a["title"] for a in get_ads({"zip": "781301"})["Items"]] == ["India"], "same non-US code still matches"


# My lifestyle: places saved from Search and Discovered (kind "place").
SEARCH_PLACE = {"source": "search", "name": "Sunrise Yoga", "address": "1 Main St, Media, PA", "category": "FitnessCenter",
                "latitude": 39.9187, "longitude": -75.3877, "phone": "+1 610 555 0100", "url": "https://sunrise.example"}
FOUND_PLACE = {"source": "discovered", "areaZip": "19060", "ID": 2026113001, "kind": "place", "topic": "yoga",
               "place": "Lotus Studio", "placeType": "Yoga studio", "addressOrArea": "Glen Mills, PA", "rating": "4.8",
               "mapsUrl": "https://www.google.com/maps/search/?api=1&query=Lotus", "addressLat": "39.88", "addressLng": "-75.5"}


def add_place(fn, user, place, caller=None):
    return fn.lambda_handler(as_user(post({"userId": user, "kind": "place", "place": place}), caller or user), None)


@mock_aws
def test_my_lifestyle_places_save_list_remove():
    _, fn = setup()
    first = add_place(fn, "buyer", SEARCH_PLACE)
    assert first["statusCode"] == 200
    search_id = body(first)["placeId"]
    assert search_id.startswith("s-")
    assert body(add_place(fn, "buyer", {**SEARCH_PLACE, "phone": "x"}))["placeId"] == search_id, "same place twice is one"
    found = body(add_place(fn, "buyer", FOUND_PLACE))
    assert found["placeId"] == "d-19060-2026113001"

    items = body(get(fn, "buyer", "place"))["Items"]
    assert [i["placeId"] for i in items] == ["d-19060-2026113001", search_id], "newest first"
    assert items[0]["place"]["place"] == "Lotus Studio" and items[0]["place"]["latitude"] == 39.88
    assert items[1]["place"]["name"] == "Sunrise Yoga" and items[1]["place"]["url"] == "https://sunrise.example"
    assert body(get(fn, "buyer", "seller"))["Items"] == [], "places are kept apart from favourite sellers"

    assert remove(fn, "buyer", "place", search_id)["statusCode"] == 200
    assert [i["placeId"] for i in body(get(fn, "buyer", "place"))["Items"]] == ["d-19060-2026113001"]


@mock_aws
def test_my_lifestyle_places_are_private_validated_and_capped():
    _, fn = setup()
    assert add_place(fn, "buyer", SEARCH_PLACE, caller="mallory")["statusCode"] == 403
    assert get(fn, "buyer", "place", caller="mallory")["statusCode"] == 403
    for bad in (None, "x", {"source": "web", "name": "A", "latitude": 1, "longitude": 1},
                {"source": "search", "name": "No position"},
                {"source": "search", "name": "Far", "latitude": 95, "longitude": 1},
                {"source": "discovered", "areaZip": "../x", "ID": 1, "place": "A"},
                {"source": "discovered", "areaZip": "19060", "ID": 1}):
        assert add_place(fn, "buyer", bad)["statusCode"] == 400, bad
    saved = add_place(fn, "buyer", {**SEARCH_PLACE, "url": "javascript:alert(1)", "name": "N" * 500, "extra": "dropped"})
    place = body(get(fn, "buyer", "place"))["Items"][0]["place"]
    assert "url" not in place and "extra" not in place and len(place["name"]) == 120
    assert body(saved)["placeId"]
    for i in range(49):
        assert add_place(fn, "buyer", {**SEARCH_PLACE, "name": f"Place {i}"})["statusCode"] == 200
    assert add_place(fn, "buyer", {**SEARCH_PLACE, "name": "One more"})["statusCode"] == 400


# My lifestyle: places saved from Search and Discovered (kind "place").
SEARCH_PLACE = {"source": "search", "name": "Sunrise Yoga", "address": "1 Main St, Media, PA", "category": "FitnessCenter",
                "latitude": 39.9187, "longitude": -75.3877, "phone": "+1 610 555 0100", "url": "https://sunrise.example"}
FOUND_PLACE = {"source": "discovered", "areaZip": "19060", "ID": 2026113001, "kind": "place", "topic": "yoga",
               "place": "Lotus Studio", "placeType": "Yoga studio", "addressOrArea": "Glen Mills, PA", "rating": "4.8",
               "mapsUrl": "https://www.google.com/maps/search/?api=1&query=Lotus", "addressLat": "39.88", "addressLng": "-75.5"}


def add_place(fn, user, place, caller=None):
    return fn.lambda_handler(as_user(post({"userId": user, "kind": "place", "place": place}), caller or user), None)


@mock_aws
def test_my_lifestyle_places_save_list_remove():
    _, fn = setup()
    first = add_place(fn, "buyer", SEARCH_PLACE)
    assert first["statusCode"] == 200
    search_id = body(first)["placeId"]
    assert search_id.startswith("s-")
    assert body(add_place(fn, "buyer", {**SEARCH_PLACE, "phone": "x"}))["placeId"] == search_id, "same place twice is one"
    found = body(add_place(fn, "buyer", FOUND_PLACE))
    assert found["placeId"] == "d-19060-2026113001"

    items = body(get(fn, "buyer", "place"))["Items"]
    assert [i["placeId"] for i in items] == ["d-19060-2026113001", search_id], "newest first"
    assert items[0]["place"]["place"] == "Lotus Studio" and items[0]["place"]["latitude"] == 39.88
    assert items[1]["place"]["name"] == "Sunrise Yoga" and items[1]["place"]["url"] == "https://sunrise.example"
    assert body(get(fn, "buyer", "seller"))["Items"] == [], "places are kept apart from favourite sellers"

    assert remove(fn, "buyer", "place", search_id)["statusCode"] == 200
    assert [i["placeId"] for i in body(get(fn, "buyer", "place"))["Items"]] == ["d-19060-2026113001"]


@mock_aws
def test_my_lifestyle_places_are_private_validated_and_capped():
    _, fn = setup()
    assert add_place(fn, "buyer", SEARCH_PLACE, caller="mallory")["statusCode"] == 403
    assert get(fn, "buyer", "place", caller="mallory")["statusCode"] == 403
    for bad in (None, "x", {"source": "web", "name": "A", "latitude": 1, "longitude": 1},
                {"source": "search", "name": "No position"},
                {"source": "search", "name": "Far", "latitude": 95, "longitude": 1},
                {"source": "discovered", "areaZip": "../x", "ID": 1, "place": "A"},
                {"source": "discovered", "areaZip": "19060", "ID": 1}):
        assert add_place(fn, "buyer", bad)["statusCode"] == 400, bad
    saved = add_place(fn, "buyer", {**SEARCH_PLACE, "url": "javascript:alert(1)", "name": "N" * 500, "extra": "dropped"})
    place = body(get(fn, "buyer", "place"))["Items"][0]["place"]
    assert "url" not in place and "extra" not in place and len(place["name"]) == 120
    assert body(saved)["placeId"]
    for i in range(49):
        assert add_place(fn, "buyer", {**SEARCH_PLACE, "name": f"Place {i}"})["statusCode"] == 200
    assert add_place(fn, "buyer", {**SEARCH_PLACE, "name": "One more"})["statusCode"] == 400


@mock_aws
def test_top_rated_topics_save_read_reset():
    _, fn = setup()
    first = body(get(fn, "buyer", "topics"))
    assert first["topics"] is None and "eat" in first["all"], "no row = the default (all topics)"
    saved = fn.lambda_handler(as_user(post({"userId": "buyer", "kind": "topics",
                                            "topics": ["yoga", "eat", "yoga", "nonsense", 5]}), "buyer"), None)
    assert saved["statusCode"] == 200 and body(saved)["topics"] == ["yoga", "eat"], "known, unique, in order"
    assert body(get(fn, "buyer", "topics"))["topics"] == ["yoga", "eat"]
    assert body(get(fn, "buyer", "seller"))["Items"] == [] and body(get(fn, "buyer", "place"))["Items"] == []
    for bad in ([], ["nonsense"], "eat", None):
        r = fn.lambda_handler(as_user(post({"userId": "buyer", "kind": "topics", "topics": bad}), "buyer"), None)
        assert r["statusCode"] == 400, bad
    other = fn.lambda_handler(as_user(post({"userId": "buyer", "kind": "topics", "topics": ["eat"]}), "mallory"), None)
    assert other["statusCode"] == 403
    assert get(fn, "buyer", "topics", caller="mallory")["statusCode"] == 403
    assert remove(fn, "buyer", "topics", "mine")["statusCode"] == 200
    assert body(get(fn, "buyer", "topics"))["topics"] is None


@mock_aws
def test_top_rated_copied_chips():
    _, fn = setup()
    save = lambda items: fn.lambda_handler(as_user(post({"userId": "buyer", "kind": "topics", "items": items}), "buyer"), None)
    r = save(["chip:food|☕ Coffee", "yoga", "chip:food|☕ Coffee", "chip:bogus|X", "chip:home|", "chip:move|<b>",
              "chip:home|" + "x" * 41, "nonsense", "chip:home|🔧 Plumber"])
    assert r["statusCode"] == 200
    assert body(r)["items"] == ["chip:food|☕ Coffee", "yoga", "chip:home|🔧 Plumber"]
    got = body(get(fn, "buyer", "topics"))
    assert got["items"] == ["chip:food|☕ Coffee", "yoga", "chip:home|🔧 Plumber"]
    assert got["topics"] == ["yoga"], "older builds see only the topics"
    only_chips = save(["chip:food|🍕 Pizza"])
    assert only_chips["statusCode"] == 200 and body(get(fn, "buyer", "topics"))["topics"] is None
    assert save(["chip:food|%d" % i for i in range(40)]).get("statusCode") == 200
    assert len(body(get(fn, "buyer", "topics"))["items"]) == 30
    assert save(["chip:nope|A"])["statusCode"] == 400


@mock_aws
def test_top_rated_stars():
    _, fn = setup()
    save = lambda **b: fn.lambda_handler(as_user(post({"userId": "buyer", "kind": "topics", **b}), "buyer"), None)
    assert body(get(fn, "buyer", "topics"))["minStars"] == 4, "default 4.0 and up"
    r = save(items=["eat", "yoga"], minStars=3)
    assert r["statusCode"] == 200 and body(r)["minStars"] == 3
    assert body(get(fn, "buyer", "topics"))["minStars"] == 3
    r = save(topics=["eat"])  # an older build saves without stars: the choice stays
    assert body(r)["minStars"] == 3 and body(get(fn, "buyer", "topics"))["minStars"] == 3
    assert body(save(items=["eat"], minStars="4"))["minStars"] == 4
    for bad in (5, 2, "x", True, [3], 3.5):
        assert save(items=["eat"], minStars=bad)["statusCode"] == 400, bad
    assert body(get(fn, "buyer", "topics"))["minStars"] == 4, "a refused save changes nothing"
    assert remove(fn, "buyer", "topics", "mine")["statusCode"] == 200
    assert body(get(fn, "buyer", "topics"))["minStars"] == 4
