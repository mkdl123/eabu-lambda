"""Cover picture: the seller or advertiser marks one of the four pictures as the cover.

The cover is shown large when the post is opened, as the Home card thumbnail and in share
previews. Reads put it first in "pictures" (so older app builds show it) and return coverSlot.
"""
import json

import boto3
import pytest
from moto import mock_aws

from my_utils import helpers
from test_lifestyle import get, body, ZIP
from test_listing_pictures import setup, upload, delete, as_user
from test_security import load, post
import test_ad_pictures
import test_favourites
import test_public_post


@pytest.fixture(autouse=True)
def enforce(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "enforce")


def cover_only(item_id, slot, category="eat", user="seller"):
    return as_user(post({"category": category, "zipcode": ZIP, "itemId": item_id, "slot": slot,
                         "cover": True}), user)


def browse(category="eat"):
    return body(load(f"consumer-get-{category}").lambda_handler(as_user(get(zip=ZIP), "buyer"), None))["Items"][0]


def test_cover_slot_rules():
    assert helpers.cover_slot({}) is None
    assert helpers.cover_slot({"picture2": "t", "picture3": "t"}) == "2", "first picture by default"
    assert helpers.cover_slot({"picture2": "t", "picture3": "t", "coverSlot": "3"}) == "3"
    assert helpers.cover_slot({"picture2": "t", "coverSlot": "4"}) == "2", "cover picture gone: first one"
    assert helpers.picture_slots_cover_first({"picture1": "t", "picture2": "t", "picture4": "t",
                                              "coverSlot": "2"}) == ["2", "1", "4"]


@mock_aws
def test_no_cover_marked_first_picture_leads():
    _, _, item_id = setup()
    fn = load("eabu-listing-picture")
    fn.lambda_handler(upload(item_id, "2"), None)
    fn.lambda_handler(upload(item_id, "3"), None)
    item = browse()
    assert item["coverSlot"] == "2"
    assert [(p["slot"], p["cover"]) for p in item["pictures"]] == [("2", True), ("3", False)]


@mock_aws
def test_mark_cover_on_upload_and_later():
    tables, _, item_id = setup()
    fn = load("eabu-listing-picture")
    row = lambda: tables["eat-provider"].get_item(Key={"zipcode": ZIP, "ID": item_id})["Item"]

    fn.lambda_handler(upload(item_id, "1"), None)
    res = fn.lambda_handler(as_user(post({"category": "eat", "zipcode": ZIP, "itemId": item_id, "slot": "3",
                                          "picture": _jpeg(), "cover": True}), "seller"), None)
    assert res["statusCode"] == 200 and body(res)["coverSlot"] == "3" and row()["coverSlot"] == "3"
    assert [p["slot"] for p in browse()["pictures"]] == ["3", "1"], "cover first, then slot order"

    res = fn.lambda_handler(cover_only(item_id, "1"), None)
    assert res["statusCode"] == 200 and body(res)["coverSlot"] == "1" and row()["coverSlot"] == "1"
    assert browse()["coverSlot"] == "1"

    # A plain upload to another slot doesn't move the cover.
    assert body(fn.lambda_handler(upload(item_id, "4"), None))["coverSlot"] == "1"


@mock_aws
def test_cover_only_needs_a_picture_in_that_slot_and_the_owner():
    tables, _, item_id = setup()
    fn = load("eabu-listing-picture")
    fn.lambda_handler(upload(item_id, "1"), None)
    assert fn.lambda_handler(cover_only(item_id, "2"), None)["statusCode"] == 404
    assert fn.lambda_handler(cover_only(item_id, "1", user="intruder"), None)["statusCode"] == 403
    assert fn.lambda_handler(cover_only(item_id, "9"), None)["statusCode"] == 400
    no_cover = as_user(post({"category": "eat", "zipcode": ZIP, "itemId": item_id, "slot": "1"}), "seller")
    assert fn.lambda_handler(no_cover, None)["statusCode"] == 400, "still needs a picture without cover"
    assert "coverSlot" not in tables["eat-provider"].get_item(Key={"zipcode": ZIP, "ID": item_id})["Item"]


@mock_aws
def test_deleting_the_cover_falls_back_to_the_next_picture():
    tables, _, item_id = setup()
    fn = load("eabu-listing-picture")
    row = lambda: tables["eat-provider"].get_item(Key={"zipcode": ZIP, "ID": item_id})["Item"]
    for slot in ("1", "2", "3"):
        fn.lambda_handler(upload(item_id, slot), None)
    fn.lambda_handler(cover_only(item_id, "2"), None)

    res = fn.lambda_handler(delete(item_id, "3"), None)
    assert body(res)["coverSlot"] == "2" and row()["coverSlot"] == "2", "another picture: cover kept"

    res = fn.lambda_handler(delete(item_id, "2"), None)
    assert body(res)["coverSlot"] == "1" and "coverSlot" not in row()
    assert browse()["coverSlot"] == "1"

    assert body(fn.lambda_handler(delete(item_id, "1"), None))["coverSlot"] is None
    item = browse()
    assert "pictures" not in item and "coverSlot" not in item


@mock_aws
def test_seller_profile_and_my_services_have_the_cover():
    _, _, item_id = setup("lifestyle")
    fn = load("eabu-listing-picture")
    fn.lambda_handler(upload(item_id, "1", "lifestyle"), None)
    fn.lambda_handler(upload(item_id, "2", "lifestyle"), None)
    fn.lambda_handler(cover_only(item_id, "2", "lifestyle"), None)
    for viewer in ("buyer", "seller"):
        item = body(load("provider-my-lifestyle-services").lambda_handler(
            get(viewer, userId="seller"), None))["Items"][0]
        assert item["coverSlot"] == "2" and item["pictures"][0]["slot"] == "2"


@mock_aws
def test_home_feed_and_guest_feed_put_the_cover_first():
    _, fn = test_favourites.setup()
    near = test_favourites.listing("lifestyle", "provider", "s1")
    pictures = load("eabu-listing-picture")
    for slot in ("1", "2"):
        pictures.lambda_handler(upload(near, slot, "lifestyle", user="s1"), None)
    pictures.lambda_handler(cover_only(near, "2", "lifestyle", user="s1"), None)

    test_favourites.add(fn, "buyer", "seller", "s1")
    item = body(test_favourites.get(fn, "buyer", "seller", feed=True, zip_code=ZIP))["Items"][0]
    assert item["coverSlot"] == "2" and [p["slot"] for p in item["pictures"]] == ["2", "1"]

    guest = fn.lambda_handler({"httpMethod": "GET", "resource": "/guest/feed",
                               "queryStringParameters": {"zip": ZIP, "kind": "seller"},
                               "requestContext": {"identity": {"sourceIp": "203.0.113.9"}}}, None)
    item = json.loads(guest["body"])["Items"][0]
    assert item["coverSlot"] == "2" and item["pictures"][0]["slot"] == "2"


@mock_aws
def test_ads_have_a_cover_too():
    ads, _ = test_ad_pictures.setup()
    fn = load("eabu-listing-picture")
    fn.lambda_handler(test_ad_pictures.upload("1"), None)
    fn.lambda_handler(test_ad_pictures.upload("2"), None)
    res = fn.lambda_handler(as_user(post({"category": "ad", "zipcode": ZIP, "itemId": 7, "slot": "2",
                                          "cover": True}), "owner"), None)
    assert res["statusCode"] == 200 and ads.get_item(Key={"zipcode": ZIP, "ID": 7})["Item"]["coverSlot"] == "2"

    public = load("eabu-advertisement-get").lambda_handler(
        {"httpMethod": "GET", "resource": "/guest/ads", "queryStringParameters": {"zip": ZIP},
         "requestContext": {"identity": {"sourceIp": "203.0.113.9"}}}, None)
    ad = {int(a["ID"]): a for a in json.loads(public["body"])["Items"]}[7]
    assert ad["coverSlot"] == "2" and "ads/7/2.jpg" in ad["pictures"][0]["url"]

    mine = json.loads(load("eabu-ad-purchase").lambda_handler(as_user(
        {"httpMethod": "GET", "pathParameters": {"userId": "owner"}}, "owner"), None)["body"])["ad"]
    assert mine["coverSlot"] == "2" and "ads/7/2.jpg" in mine["pictures"][0]["url"]


@mock_aws
def test_share_preview_uses_the_cover():
    fn = test_public_post.setup()
    seller = boto3.resource("dynamodb", region_name="us-east-1").Table("eabu-eat-provider")
    seller.update_item(Key={"zipcode": ZIP, "ID": 7}, UpdateExpression="SET picture3 = :t, coverSlot = :c",
                       ExpressionAttributeValues={":t": "t", ":c": "3"})
    url = json.loads(test_public_post.link(fn, kind="seller", category="eat", zipcode=ZIP, ID=7)["body"])["url"]
    shown = json.loads(test_public_post.page(fn, url.rsplit("/", 1)[1])["body"])
    assert "listings/eat/7/3.jpg" in shown["picture"]


def _jpeg():
    from test_security import jpeg_b64
    return jpeg_b64()


@mock_aws
def test_india_pin_posts_get_the_cover_too():
    from test_lifestyle import make_tables, LOCATION
    pin = "560001"  # Bengaluru
    tables = make_tables()
    boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="eabu-identity-pictures")
    res = load("provider-post-eat").lambda_handler(as_user(post(
        {"zipcode": pin, "title": "Dosa", "description": "Fresh", "phone": "9876543210", "userId": "seller",
         **LOCATION}), "seller"), None)
    item_id = body(res)["ID"]
    fn = load("eabu-listing-picture")
    for slot in ("1", "2"):
        assert fn.lambda_handler(upload(item_id, slot, zipcode=pin), None)["statusCode"] == 200
    res = fn.lambda_handler(as_user(post({"category": "eat", "zipcode": pin, "itemId": item_id, "slot": "2",
                                          "cover": True}), "seller"), None)
    assert res["statusCode"] == 200 and body(res)["coverSlot"] == "2"
    item = body(load("consumer-get-eat").lambda_handler(as_user(get(zip=pin), "buyer"), None))["Items"][0]
    assert item["coverSlot"] == "2" and [p["slot"] for p in item["pictures"]] == ["2", "1"]
