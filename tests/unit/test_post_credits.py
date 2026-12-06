"""Post limit: 15 posts in any 30 days across all categories, nothing to buy (2.5). Extra
posts (invites, packs bought with older app builds: $0.99 consumable via Apple in-app
purchase) are still spent past the limit, never expire and work in every category.
Apple's signatures are stubbed as in test_paid_ads."""
import json

import pytest
from moto import mock_aws

from test_lifestyle import make_tables, LOCATION, ZIP
from test_security import load, post
from my_utils import apple_iap, helpers

PRODUCT = "net.eabu.app.posts15"


def as_user(event, user):
    return {**event, "requestContext": {"authorizer": {"claims": {"sub": user}}}}


def body(res):
    return json.loads(res["body"])


@pytest.fixture(autouse=True)
def enforce(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "enforce")
    monkeypatch.setenv("AUTH_USER_ID_CLAIM", "sub")
    monkeypatch.setattr(helpers, "_credits_table", None)
    monkeypatch.setattr(helpers, "_provider_tables", {})


def tx(user, tid="5000", product=PRODUCT, revoked=False, token=None):
    return {"originalTransactionId": tid, "transactionId": tid, "bundleId": "net.eabu.app",
            "productId": product, "appAccountToken": token or apple_iap.account_token(user),
            "expiresAt": 0, "revoked": revoked, "environment": "Sandbox"}


def stub(monkeypatch, decoded):
    def verify(signed):
        if signed not in decoded:
            raise apple_iap.PurchaseError("bad signature")
        return decoded[signed]
    monkeypatch.setattr(apple_iap, "verify_transaction", verify)


def buy(user, signed):
    return load("eabu-post-credits").lambda_handler(as_user(post({"signedTransaction": signed}), user), None)


def balance(user):
    return body(load("eabu-post-credits").lambda_handler(
        as_user({"httpMethod": "GET", "headers": {}, "pathParameters": {"userId": user}}, user), None))


def seller_post(category, user="seller"):
    return load(f"provider-post-{category}").lambda_handler(as_user(post(
        {"zipcode": ZIP, "title": "T", "description": "D", "phone": "6105550100", "userId": user, **LOCATION}), user), None)


@mock_aws
def test_buying_a_pack_adds_15_posts_once(monkeypatch):
    make_tables()
    stub(monkeypatch, {"good": tx("seller")})
    assert balance("seller")["balance"] == 0
    res = buy("seller", "good")
    assert res["statusCode"] == 200 and body(res)["balance"] == 15 and body(res)["added"] is True
    again = buy("seller", "good")   # StoreKit replays an unfinished transaction
    assert again["statusCode"] == 200 and body(again)["balance"] == 15 and body(again)["added"] is False
    info = balance("seller")
    assert info["balance"] == 15 and info["productId"] == PRODUCT
    assert info["appAccountToken"] == apple_iap.account_token("seller")


@mock_aws
@pytest.mark.parametrize("decoded,user", [
    (tx("seller", product="net.eabu.app.ad.quarterly"), "seller"),   # wrong product
    (tx("seller"), "mallory"),                                       # someone else's purchase
    (tx("seller", revoked=True), "seller"),                          # refunded
])
def test_bad_purchases_add_nothing(monkeypatch, decoded, user):
    make_tables()
    stub(monkeypatch, {"signed": decoded})
    assert buy(user, "signed")["statusCode"] == 403
    assert buy(user, "forged")["statusCode"] == 403
    assert balance(user)["balance"] == 0


@mock_aws
def test_purchase_needs_sign_in_and_balance_is_private(monkeypatch):
    make_tables()
    stub(monkeypatch, {"good": tx("seller")})
    res = load("eabu-post-credits").lambda_handler(post({"signedTransaction": "good"}), None)
    assert res["statusCode"] == 401
    peek = load("eabu-post-credits").lambda_handler(
        as_user({"httpMethod": "GET", "headers": {}, "pathParameters": {"userId": "seller"}}, "mallory"), None)
    assert peek["statusCode"] in (401, 403)


@mock_aws
def test_extra_posts_are_used_past_the_free_limit(monkeypatch):
    make_tables()
    stub(monkeypatch, {"pack": tx("seller")})
    for _ in range(15):
        assert seller_post("eat")["statusCode"] == 200
    res = seller_post("eat")
    assert res["statusCode"] == 429 and body(res)["code"] == "POST_LIMIT" and body(res)["canBuyMore"] is False
    assert balance("seller")["canPost"] is False

    buy("seller", "pack")
    for _ in range(15):
        assert seller_post("eat")["statusCode"] == 200
    assert balance("seller")["balance"] == 0
    assert seller_post("eat")["statusCode"] == 429, "pack used up"
    assert seller_post("move")["statusCode"] == 429, "free posts are shared, so other categories are full too"


@mock_aws
def test_free_posts_are_shared_and_a_pack_works_in_every_category(monkeypatch):
    tables = make_tables()
    stub(monkeypatch, {"pack": tx("seller")})
    buy("seller", "pack")
    for category in ["live"] * 6 + ["eat"] * 4 + ["move"] * 3 + ["lifestyle"] * 2:
        assert seller_post(category)["statusCode"] == 200
    assert balance("seller")["balance"] == 15, "the 15 posts (any mix of categories) come first"
    assert seller_post("move")["statusCode"] == 200
    assert balance("seller")["balance"] == 14, "the 16th post, in any category, uses an extra post"
    assert seller_post("eat")["statusCode"] == 200
    assert balance("seller")["balance"] == 13


@mock_aws
def test_failed_save_gives_the_extra_post_back(monkeypatch):
    tables = make_tables()
    tables["post-credits"].put_item(Item={"userId": "seller", "balance": 1})
    for _ in range(15):
        assert seller_post("eat")["statusCode"] == 200
    fn = load("provider-post-eat")
    from botocore.exceptions import ClientError

    def boom(**kwargs):
        raise ClientError({"Error": {"Code": "InternalServerError", "Message": "x"}}, "PutItem")
    monkeypatch.setattr(fn.table, "put_item", boom)
    res = fn.lambda_handler(as_user(post({"zipcode": ZIP, "title": "T", "description": "D", "phone": "1",
                                          "userId": "seller", **LOCATION}), "seller"), None)
    assert res["statusCode"] == 500
    assert helpers.post_credit_balance("seller") == 1


@mock_aws
def test_refund_takes_the_pack_back_once(monkeypatch):
    tables = make_tables()
    stub(monkeypatch, {"pack": tx("seller", tid="77")})
    buy("seller", "pack")
    tables["post-credits"].update_item(Key={"userId": "seller"}, UpdateExpression="ADD balance :m",
                                       ExpressionAttributeValues={":m": -5})   # 5 used
    notes = load("eabu-apple-notifications")
    note = {"type": "REFUND", "subtype": None, "uuid": "n1", "environment": "Sandbox",
            "transaction": tx("seller", tid="77"), "renewal": None}
    assert notes.apply_notification(note) == "posts taken back"
    assert helpers.post_credit_balance("seller") == 0, "never below zero"
    assert notes.apply_notification(note) == "already refunded"
    assert notes.apply_notification({**note, "transaction": tx("seller", tid="unknown")}) == "unknown"


@mock_aws
def test_free_limit_can_be_lowered_for_one_account(monkeypatch):
    tables = make_tables()
    tables["post-credits"].put_item(Item={"userId": "blocked", "freeLimit": 0})
    assert balance("blocked")["canPost"] is False and seller_post("eat", user="blocked")["statusCode"] == 429
    tables["post-credits"].put_item(Item={"userId": "tester", "freeLimit": 1})
    assert seller_post("eat", user="tester")["statusCode"] == 200
    res = seller_post("move", user="tester")
    assert res["statusCode"] == 429 and "submitted 1 posts" in body(res)["msg"]
    assert balance("tester")["freeLimit"] == 1
    assert balance("seller")["freeLimit"] == 15, "everyone else keeps the normal limit"
    assert seller_post("eat")["statusCode"] == 200


def test_window_is_the_last_30_days():
    from datetime import datetime, timezone
    now = datetime(2026, 12, 1, 3, 30, tzinfo=timezone.utc)
    assert helpers.post_limit_cutoff(now) == "2026-11-01T03:30:00+00:00"
    # Both createdAt styles in the tables compare correctly against the cutoff.
    cutoff = helpers.post_limit_cutoff(now)
    assert "2026-11-01T03:30:01.123456" >= cutoff and "2026-11-01T03:30:01+00:00" >= cutoff
    assert "2026-11-01T03:29:59.999999" < cutoff


def test_next_post_is_when_the_oldest_post_turns_30_days_old():
    from datetime import datetime, timezone
    now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    created = [f"2026-11-{d:02d}T10:00:00" for d in range(6, 21)]   # 15 posts, Nov 6-20
    assert helpers.next_post_at(created[1:], 15, now) is None, "14 posts: can post now"
    when = helpers.next_post_at(created, 15, now)
    assert when.isoformat() == "2026-12-06T10:00:00+00:00"   # Nov 6 + 30 days
    assert helpers.days_until(when, now) == 5                 # 4 days 22 hours, rounded up
    # Over the limit (an admin lowered it): two posts have to age out, Nov 7 is the second.
    assert helpers.next_post_at(created, 14, now).date().isoformat() == "2026-12-07"
    assert helpers.days_until(now, now) == 1, "never says 0 days"
    assert helpers.days_until(helpers.next_post_at([], 0, now), now) == 30, "limit 0 (set by hand) doesn't crash"
    msg = helpers.post_limit_message(15, 5)
    assert msg == ("You've already submitted 15 posts in the last 30 days. Please contact us at "
                   "contact@eabu.net if you need to post more; otherwise you can post again in 5 days.")
    assert helpers.post_limit_message(15, 1).endswith("in 1 day.")


@mock_aws
def test_balance_reports_the_last_30_days_per_category(monkeypatch):
    from datetime import datetime, timedelta, timezone
    tables = make_tables()
    old = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()
    tables["eat-provider"].put_item(Item={"zipcode": ZIP, "ID": 1, "userId": "seller", "createdAt": old})
    seller_post("eat")
    seller_post("eat")
    seller_post("move")
    info = balance("seller")
    assert info["used"] == {"eat": 2, "live": 0, "move": 1, "lifestyle": 0, "other": 0}
    assert info["usedTotal"] == 3 and info["freeLimit"] == 15
    assert info["canPost"] is True and "nextPostOn" not in info and info["canBuyMore"] is False
    assert info["contactEmail"] == "contact@eabu.net"


@mock_aws
def test_at_the_limit_balance_says_when_they_can_post_again(monkeypatch):
    from datetime import datetime, timedelta, timezone
    tables = make_tables()
    now = datetime.now(timezone.utc)
    for i in range(15):   # one post a day, the oldest 20 days ago
        tables["live-provider"].put_item(Item={"zipcode": ZIP, "ID": 200 + i, "userId": "seller",
                                               "createdAt": (now - timedelta(days=20 - i)).isoformat()})
    info = balance("seller")
    assert info["canPost"] is False and info["daysUntilNextPost"] == 10
    assert info["nextPostOn"] == info["resetsOn"] == (now + timedelta(days=10)).date().isoformat()
    res = seller_post("eat")
    assert res["statusCode"] == 429 and body(res)["daysUntilNextPost"] == 10
    assert "post again in 10 days" in body(res)["msg"]
    tables["post-credits"].put_item(Item={"userId": "seller", "balance": 1})
    assert balance("seller")["canPost"] is True, "a leftover extra post lets them post"
    assert seller_post("eat")["statusCode"] == 200


@mock_aws
def test_unused_extra_posts_are_kept(monkeypatch):
    from datetime import datetime, timedelta, timezone
    tables = make_tables()
    tables["post-credits"].put_item(Item={"userId": "seller", "balance": 7})
    last_month = (datetime.now(timezone.utc) - timedelta(days=32)).isoformat()
    for i in range(10):   # last month's free posts are used up but don't count now
        tables["eat-provider"].put_item(Item={"zipcode": ZIP, "ID": 100 + i, "userId": "seller", "createdAt": last_month})
    assert seller_post("eat")["statusCode"] == 200
    assert helpers.post_credit_balance("seller") == 7, "a new month's free posts come before extra posts"
