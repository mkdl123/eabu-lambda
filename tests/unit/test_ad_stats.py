"""Ad views and taps (POST /ad-stats, POST /guest/ad-stats), shown to the owner under My Ad."""
import json

import boto3
import pytest
from moto import mock_aws

from test_paid_ads import NOW, DAY, as_user, body, make_ad_table, public_ads
from test_rate_limit import make_rate_table
from test_security import load


@pytest.fixture(autouse=True)
def enforce(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "enforce")
    monkeypatch.setenv("AUTH_USER_ID_CLAIM", "sub")


def ad_table(**extra):
    make_rate_table()
    table = make_ad_table()
    table.put_item(Item={"zipcode": "19060", "ID": 7, "ownerUserId": "Eve", "paid": True, "status": "active",
                         "paidThrough": NOW + 30 * DAY, "title": "Bakery", **extra})
    return table


def ev(kind="view", ad_id=7, zipcode="19060"):
    return {"type": kind, "zipcode": zipcode, "ID": ad_id}


def send(events, user=None, ip="203.0.113.7"):
    e = {"httpMethod": "POST", "body": json.dumps({"events": events})}
    if user:
        e = as_user({**e, "resource": "/ad-stats"}, user)
    else:
        e.update(resource="/guest/ad-stats", requestContext={"identity": {"sourceIp": ip}})
    return load("eabu-advertisement-get").lambda_handler(e, None)


def counts(table):
    row = table.get_item(Key={"zipcode": "19060", "ID": 7})["Item"]
    return int(row.get("viewCount", 0)), int(row.get("tapCount", 0))


@mock_aws
def test_each_person_counts_once_a_day_and_the_owner_never():
    table = ad_table()
    assert body(send([ev(), ev("tap")], "ann"))["counted"] == 2
    assert body(send([ev(), ev(), ev("tap")], "Ann"))["counted"] == 0, "same person, same day"
    assert body(send([ev()], "bob"))["counted"] == 1
    assert body(send([ev(), ev("tap")], "eve"))["counted"] == 0, "the advertiser"
    assert body(send([ev(ad_id="7")]))["counted"] == 1, "a guest; the lists send IDs as text"
    assert body(send([ev()]))["counted"] == 0
    assert body(send([ev()], ip="198.51.100.1"))["counted"] == 1
    assert counts(table) == (4, 1)
    rows = repr(boto3.resource("dynamodb", region_name="us-east-1").Table("eabu-rate-limit").scan(
        FilterExpression="begins_with(#k, :p)", ExpressionAttributeNames={"#k": "key"},
        ExpressionAttributeValues={":p": "adseen#"})["Items"])
    assert "adseen#" in rows and "ann" not in rows.lower() and "203.0.113.7" not in rows


@mock_aws
def test_counts_reach_the_owner_only():
    ad_table()
    mine = lambda: body(load("eabu-ad-purchase").lambda_handler(
        as_user({"httpMethod": "GET", "pathParameters": {"userId": "Eve"}}, "Eve"), None))["ad"]
    assert (mine()["viewCount"], mine()["tapCount"]) == (0, 0)
    send([ev(), ev("tap")], "ann")
    assert (mine()["viewCount"], mine()["tapCount"]) == (1, 1)
    listed = public_ads("19060")["Items"][0]
    assert not {"viewCount", "tapCount", "ownerUserId"} & set(listed)


@mock_aws
def test_hidden_missing_and_malformed_ads_are_ignored():
    table = ad_table(status="removed")
    bad = [ev(), ev(ad_id=999), ev("like"), ev(ad_id="x"), ev(ad_id="\u00b2"), {"type": ["view"]}, "junk", None, {}]
    res = send(bad, "ann")
    assert res["statusCode"] == 200 and body(res)["counted"] == 0
    assert counts(table) == (0, 0)
    assert "Item" not in table.get_item(Key={"zipcode": "19060", "ID": 999}), "never creates a row"
    assert send("nope", "ann")["statusCode"] == 400


@mock_aws
def test_needs_sign_in_and_is_limited(monkeypatch):
    table = ad_table()
    e = {"httpMethod": "POST", "resource": "/ad-stats", "body": json.dumps({"events": [ev()]})}
    fn = load("eabu-advertisement-get")
    assert fn.lambda_handler(e, None)["statusCode"] == 401
    monkeypatch.setenv("READ_LIMIT_PER_HOUR", "1")
    codes = [fn.lambda_handler(as_user(e, "ann"), None)["statusCode"] for _ in range(2)]
    assert codes == [200, 429]
    assert counts(table) == (1, 0)


def listed(user=None):
    e = {"httpMethod": "GET", "pathParameters": {"status": "active"}, "queryStringParameters": {"zip": "19060"},
         "resource": "/eabu-ad/{status}" if user else "/guest/ads", "headers": {},
         "requestContext": {"identity": {"sourceIp": "203.0.113.7"}}}
    return body(load("eabu-advertisement-get").lambda_handler(as_user(e, user) if user else e, None))["Items"][0]


@mock_aws
@pytest.mark.parametrize("extra, shown", [
    ({"showEmail": True}, True),
    ({"showEmail": True, "url": "https://bakery.example"}, False),  # its website is the contact
    ({}, False),                                                     # posted before the form said so
])
def test_email_shown_only_to_signed_in_users_when_the_advertiser_agreed(extra, shown):
    ad_table(email="eve@example.com", phone="1", **extra)
    member, visitor = listed("ann"), listed()
    assert member.get("email") == ("eve@example.com" if shown else None) and "contactHidden" not in member
    assert visitor.get("contactHidden") is (True if shown else None)
    assert "eve@example.com" not in json.dumps(visitor)
    assert not {"phone", "showEmail", "ownerUserId"} & (set(member) | set(visitor))


@mock_aws
def test_form_choice_is_saved():
    from test_paid_ads import create_paid_ad
    make_rate_table()
    table = make_ad_table()
    for user, extra, kept in (("ann", {"showEmail": True}, True), ("bob", {}, None), ("cy", {"showEmail": "yes"}, None)):
        ad = body(create_paid_ad(user, first=True, **extra))
        assert table.get_item(Key={"zipcode": "19060", "ID": ad["ID"]})["Item"].get("showEmail") is kept
