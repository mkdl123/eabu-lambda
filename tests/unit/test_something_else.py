"""Something else (category "other", 2.7.2): seller posts only, items as well as services."""
import json

import pytest
from moto import mock_aws

from test_lifestyle import LOCATION, ZIP, body, make_tables
from test_security import load, post


@pytest.fixture(autouse=True)
def enforce(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "enforce")
    monkeypatch.setenv("CONTACT_VERIFY_MODE", "off")


def as_user(event, user):
    return {**event, "requestContext": {"authorizer": {"claims": {"sub": user}}}}


def post_other(user="seller", **extra):
    fields = {"zipcode": ZIP, "title": "Handmade wooden toys", "description": "Toys made to order",
              "userId": user, "phone": "6105550100", **LOCATION, **extra}
    return load("provider-post-other").lambda_handler(as_user(post(fields), user), None)


@mock_aws
def test_seller_posts_something_else_and_it_counts_toward_the_post_limit():
    tables = make_tables()
    res = post_other()
    assert res["statusCode"] == 200
    item_id = body(res)["ID"]
    assert item_id == 1  # moto starts the counter at 0; production is seeded at 100
    row = tables["other-provider"].get_item(Key={"zipcode": ZIP, "ID": item_id})["Item"]
    assert row["title"] == "Handmade wooden toys" and row["userId"] == "seller" and int(row["expiresAt"]) > 0
    from my_utils import helpers
    assert helpers.monthly_post_counts("seller")["other"] == 1
    assert post_other(user="mallory", userId="seller")["statusCode"] == 403


@mock_aws
@pytest.mark.parametrize("text", ["Selling a 9mm handgun", "Vapes and cigarettes", "Fresh m3th", "Cannabis edibles"])
def test_weapons_drugs_and_tobacco_cannot_be_listed(text):
    make_tables()
    res = post_other(title=text)
    assert res["statusCode"] == 400 and body(res)["code"] == "ITEM_NOT_ALLOWED"
    assert "can't be listed" in body(res)["msg"]


@mock_aws
@pytest.mark.parametrize("text", ["Glue gun crafts class", "Lawn weed removal", "Wine glass painting", "Nail gun rental"])
def test_everyday_words_still_pass(text):
    make_tables()
    assert post_other(title=text)["statusCode"] == 200


@mock_aws
def test_my_services_lists_something_else_posts():
    make_tables()
    post_other()
    fn = load("provider-my-other-services")
    res = fn.lambda_handler(as_user({"pathParameters": {"userId": "seller"}}, "seller"), None)
    assert res["statusCode"] == 200
    assert [i["title"] for i in body(res)["Items"]] == ["Handmade wooden toys"]


@mock_aws
def test_home_feed_sends_something_else_only_to_apps_that_ask():
    import boto3
    make_tables()
    ddb = boto3.resource("dynamodb", region_name="us-east-1")
    ddb.create_table(TableName="eabu-favourites", BillingMode="PAY_PER_REQUEST",
                     KeySchema=[{"AttributeName": "userId", "KeyType": "HASH"}, {"AttributeName": "favKey", "KeyType": "RANGE"}],
                     AttributeDefinitions=[{"AttributeName": "userId", "AttributeType": "S"},
                                           {"AttributeName": "favKey", "AttributeType": "S"}])
    boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="eabu-identity-pictures")
    post_other()
    fn = load("eabu-favourites")

    def feed(query):
        event = {"httpMethod": "GET", "resource": "/favourites-feed/{userId}/{kind}",
                 "pathParameters": {"userId": "buyer", "kind": "seller"},
                 "queryStringParameters": {"zip": ZIP, "nearby": "1", **query}}
        return [(i["category"], i["title"]) for i in body(fn.lambda_handler(as_user(event, "buyer"), None))["Items"]]

    assert feed({}) == [], "older app builds don't get Something else posts"
    assert feed({"other": "1"}) == [("other", "Handmade wooden toys")]
    assert feed({"other": "1", "q": "wooden toys"}) == [("other", "Handmade wooden toys")]

    # The Buy screen's chips (?category=) show one category; an unknown one shows nothing.
    from datetime import datetime
    ddb.Table("eabu-eat-provider").put_item(Item={
        "zipcode": ZIP, "ID": 101, "userId": "cook", "title": "Sunday biryani", "description": "x",
        "createdAt": datetime.now().isoformat(), "phone": ""})
    fn._scan_cache.clear()  # a warm container reuses table scans for 60 s
    assert sorted(feed({"other": "1"})) == [("eat", "Sunday biryani"), ("other", "Handmade wooden toys")]
    assert feed({"other": "1", "category": "eat"}) == [("eat", "Sunday biryani")]
    assert feed({"other": "1", "category": "other"}) == [("other", "Handmade wooden toys")]
    assert feed({"category": "other"}) == [], "Something else still needs other=1"
    assert feed({"other": "1", "category": "bogus"}) == []


@mock_aws
def test_ratings_count_something_else_listings():
    tables = make_tables()
    tables["other-provider"].put_item(Item={"zipcode": ZIP, "ID": 5, "userId": "seller", "totalstars": 9, "ratingscount": 2})
    tables["eat-provider"].put_item(Item={"zipcode": ZIP, "ID": 5, "userId": "seller", "totalstars": 3, "ratingscount": 1})
    fn = load("eabu-get-user-ratings")
    res = fn.lambda_handler(as_user({"pathParameters": {"pUserId": "seller"}, "queryStringParameters": {"pUserId": "seller"}}, "buyer"), None)
    assert res["statusCode"] == 200
    assert json.loads(res["body"])["averageRating"] == 4.0  # (9 + 3) stars / (2 + 1) ratings


def test_reports_and_share_links_know_the_category():
    report = load("eabu-report")
    assert "other" in report.CATEGORIES
    share = load("eabu-public-post")
    assert share.CATEGORY_LABEL["other"] == "Other" and share.TOKEN_RE.match("s-other-19060-12-" + "a" * 20)
