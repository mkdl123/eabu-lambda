"""Verified seller email: sellers and advertisers give a verified email and no phone.

POST /verify-email sends a 6-digit code (or says the address is already verified); posts, offers
and ads check the email once CONTACT_VERIFY_MODE is enforce.
"""
import json
import re

import boto3
import pytest
from moto import mock_aws

from my_utils import helpers
from test_lifestyle import make_tables, table, ZIP, LOCATION
from test_paid_ads import make_ad_table
from test_security import load, post

ACCOUNT_EMAIL = "sam@example.com"


@pytest.fixture(autouse=True)
def enforce(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "enforce")
    monkeypatch.setenv("AUTH_USER_ID_CLAIM", "sub")
    monkeypatch.setenv("CONTACT_VERIFY_MODE", "enforce")


def as_user(event, user="seller", email=ACCOUNT_EMAIL, verified="true"):
    claims = {"sub": user, "email": email, "email_verified": verified}
    return {**event, "requestContext": {"authorizer": {"claims": claims}}}


def body(res):
    return json.loads(res["body"])


class FakeSes:
    def __init__(self):
        self.sent = []

    def send_email(self, **kwargs):
        self.sent.append(kwargs)

    def last_code(self):
        return re.search(r"\b(\d{6})\b", self.sent[-1]["Message"]["Subject"]["Data"]).group(1)


def setup(monkeypatch):
    tables = make_tables()
    ddb = boto3.resource("dynamodb", region_name="us-east-1")
    tables["rate"] = table(ddb, "eabu-rate-limit", [("key", "HASH")], [("key", "S")])
    helpers._rate_table = None
    helpers._credits_table = None
    fn = load("eabu-verify-email")
    ses = FakeSes()
    monkeypatch.setattr(fn, "ses", ses)
    return tables, fn, ses


def verify(fn, email, code=None, user="seller"):
    return fn.lambda_handler(as_user(post({"email": email, **({"code": code} if code else {})}), user), None)


def seller_post(email=None, phone="6105550100", user="seller", category="eat"):
    payload = {"zipcode": ZIP, "title": "Cakes", "description": "Fresh", "userId": user, **LOCATION}
    if email is not None:
        payload["email"] = email
    if phone is not None:
        payload["phone"] = phone
    return load(f"provider-post-{category}").lambda_handler(as_user(post(payload), user), None)


# --- POST /verify-email ---------------------------------------------------------------------

@mock_aws
def test_account_email_is_already_verified(monkeypatch):
    _, fn, ses = setup(monkeypatch)
    res = verify(fn, "Sam@Example.com ")
    assert res["statusCode"] == 200 and body(res) == {"verified": True}
    assert ses.sent == [], "no code for the account email"


@mock_aws
def test_other_email_gets_a_code_and_is_remembered(monkeypatch):
    tables, fn, ses = setup(monkeypatch)
    res = verify(fn, "shop@example.com")
    assert res["statusCode"] == 200 and body(res)["sent"] is True and body(res)["verified"] is False
    assert ses.sent[-1]["Destination"] == {"ToAddresses": ["shop@example.com"]}
    code = ses.last_code()
    pending = tables["rate"].scan()["Items"]
    assert not any(code in json.dumps(i, default=str) for i in pending), "code stored only as a hash"
    assert not any("shop@example.com" in json.dumps(i, default=str) for i in pending)

    wrong = "000000" if code != "000000" else "111111"
    assert body(verify(fn, "shop@example.com", wrong))["code"] == "BAD_CODE"
    res = verify(fn, "shop@example.com", code)
    assert res["statusCode"] == 200 and body(res) == {"verified": True}
    row = tables["post-credits"].get_item(Key={"userId": "seller"})["Item"]
    assert row["verifiedEmails"] == {helpers.email_hash("shop@example.com")}
    assert "shop@example.com" not in json.dumps(row, default=str)

    sent_before = len(ses.sent)
    assert body(verify(fn, "SHOP@example.com")) == {"verified": True}
    assert len(ses.sent) == sent_before, "already verified: no new code"
    assert body(verify(fn, "shop@example.com", user="other"))["verified"] is False, "verified per user"


@mock_aws
def test_too_many_wrong_codes_expires_the_code(monkeypatch):
    _, fn, ses = setup(monkeypatch)
    verify(fn, "shop@example.com")
    code = ses.last_code()
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        assert body(verify(fn, "shop@example.com", wrong))["code"] == "BAD_CODE"
    assert body(verify(fn, "shop@example.com", code))["code"] == "CODE_EXPIRED"


@mock_aws
def test_codes_are_limited_per_address_and_user(monkeypatch):
    _, fn, _ = setup(monkeypatch)
    for _ in range(3):
        assert verify(fn, "victim@example.com")["statusCode"] == 200
    res = verify(fn, "victim@example.com")
    assert res["statusCode"] == 429 and body(res)["code"] == "TOO_MANY_CODES"
    assert verify(fn, "a@example.com")["statusCode"] == 200
    assert verify(fn, "b@example.com")["statusCode"] == 429, "5 codes per user per hour (4 used + 1 refused)"


@mock_aws
def test_rejects_bad_input_and_signed_out(monkeypatch):
    _, fn, _ = setup(monkeypatch)
    assert verify(fn, "not-an-email")["statusCode"] == 400
    assert verify(fn, "shop@example.com", "12ab")["statusCode"] == 400
    assert fn.lambda_handler(post({"email": "shop@example.com"}), None)["statusCode"] == 401


# --- posts, offers, ads -----------------------------------------------------------------------

@mock_aws
def test_post_needs_a_verified_email_and_drops_the_phone(monkeypatch):
    tables, fn, ses = setup(monkeypatch)
    res = seller_post(email=None)
    assert res["statusCode"] == 400 and body(res)["code"] == "EMAIL_REQUIRED", "phone alone isn't enough"
    res = seller_post(email="someone-else@example.com")
    assert res["statusCode"] == 400 and body(res)["code"] == "EMAIL_NOT_VERIFIED"
    assert tables["eat-provider"].scan()["Count"] <= 1, "nothing posted (only the ID counter row)"

    res = seller_post(email=ACCOUNT_EMAIL)
    assert res["statusCode"] == 200
    item = tables["eat-provider"].get_item(Key={"zipcode": ZIP, "ID": body(res)["ID"]})["Item"]
    assert item["phone"] == "" and item["email"] == ACCOUNT_EMAIL

    verify(fn, "shop@example.com")
    verify(fn, "shop@example.com", ses.last_code())
    assert seller_post(email="shop@example.com", category="lifestyle")["statusCode"] == 200


@mock_aws
def test_unverified_account_email_claim_does_not_count(monkeypatch):
    setup(monkeypatch)
    payload = {"zipcode": ZIP, "title": "Cakes", "description": "Fresh", "userId": "seller",
               "email": ACCOUNT_EMAIL, **LOCATION}
    res = load("provider-post-eat").lambda_handler(as_user(post(payload), verified="false"), None)
    assert body(res)["code"] == "EMAIL_NOT_VERIFIED"


@mock_aws
def test_offer_needs_a_verified_email(monkeypatch):
    tables, _, _ = setup(monkeypatch)
    req = load("consumer-post-lifestyle").lambda_handler(as_user(post(
        {"zipcode": ZIP, "title": "Yoga", "description": "Twice a week", "userId": "buyer", **LOCATION}), "buyer"), None)
    item_id = body(req)["ID"]
    offer = {"itemId": item_id, "userId": "buyer", "pUserId": "seller", "title": "Yoga", "description": "x",
             "offerDescription": "I teach yoga", "phoneNumber": "6105550100", "email": "nope@example.com",
             "price": "20", "zip": ZIP, **LOCATION}
    fn = load("provider-offer-lifestyle")
    assert body(fn.lambda_handler(as_user(post(offer)), None))["code"] == "EMAIL_NOT_VERIFIED"
    res = fn.lambda_handler(as_user(post({**offer, "email": ACCOUNT_EMAIL})), None)
    assert res["statusCode"] == 200
    saved = [i for i in tables["lifestyle-offer"].scan()["Items"] if i.get("pUserId") == "seller"][0]
    assert saved["offererPhoneNumber"] == "" and saved["offererEmail"] == ACCOUNT_EMAIL


@mock_aws
def test_ad_needs_a_verified_email_and_no_phone(monkeypatch):
    setup(monkeypatch)
    ads = make_ad_table()
    ad = {"address": "1 Main", "name": "Eve", "email": "eve@example.com", "zipcode": ZIP,
          "title": "Eve's Bakery", "subtitle": "Fresh bread", "description": "Open daily"}
    fn = load("eabu-advertisement-post")
    assert body(fn.lambda_handler(as_user(post(ad), "eve"), None))["code"] == "EMAIL_NOT_VERIFIED"
    res = fn.lambda_handler(as_user(post(ad), "eve", email="eve@example.com"), None)
    assert res["statusCode"] == 200
    saved = [i for i in ads.scan()["Items"] if i.get("title") == "Eve's Bakery"][0]
    assert saved["phone"] == "" and saved["email"] == "eve@example.com"


@mock_aws
def test_off_mode_keeps_the_old_rule_for_older_apps(monkeypatch):
    monkeypatch.setenv("CONTACT_VERIFY_MODE", "off")
    tables, _, _ = setup(monkeypatch)
    res = seller_post(email=None, phone="6105550100")
    assert res["statusCode"] == 200
    assert tables["eat-provider"].get_item(Key={"zipcode": ZIP, "ID": body(res)["ID"]})["Item"]["phone"] == "6105550100"
    assert seller_post(email="anyone@example.com", phone=None)["statusCode"] == 200
