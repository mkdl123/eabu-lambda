"""Renew for free (POST /eabu-ad-purchase {action: renew}) and the reminder 5 days before an ad ends."""
import json

import pytest
from moto import mock_aws

from my_utils import apple_iap
from test_paid_ads import NOW, DAY, as_user, body, make_ad_table, public_ads
from test_security import load, post


@pytest.fixture(autouse=True)
def enforce(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "enforce")
    monkeypatch.setenv("AUTH_USER_ID_CLAIM", "sub")


def put(table, ad_id=7, **extra):
    table.put_item(Item={"zipcode": "19060", "ID": ad_id, "ownerUserId": "eve", "paid": True, "freeAd": True,
                         "autoRenew": False, "status": "active", "paidThrough": NOW + 4 * DAY, "title": "Bakery",
                         "name": "Eve", "email": "eve@example.com", "viewCount": 1204, "tapCount": 1, **extra})


def row(table, ad_id=7):
    return table.get_item(Key={"zipcode": "19060", "ID": ad_id})["Item"]


def renew(user="eve"):
    e = post({"action": "renew"})
    return load("eabu-ad-purchase").lambda_handler(as_user(e, user) if user else e, None)


@mock_aws
def test_renews_a_running_and_an_ended_ad_without_adding_up():
    table = make_ad_table()
    put(table)
    for _ in range(2):
        assert renew()["statusCode"] == 200
        assert abs(int(row(table)["paidThrough"]) - (NOW + 90 * DAY)) < 60
    assert row(table)["viewCount"] == 1204, "the counts carry on"
    put(table, status="expired", paidThrough=NOW - 5 * DAY)
    assert public_ads("94103")["Count"] == 0
    assert body(renew())["status"] == "active"
    assert public_ads("94103")["Count"] == 1


@mock_aws
def test_prefers_the_running_ad_over_a_newer_ended_one():
    table = make_ad_table()
    put(table, 7)
    put(table, 9, status="expired", paidThrough=NOW - DAY)
    assert body(renew())["ID"] == 7 and row(table, 9)["status"] == "expired"


@mock_aws
def test_who_and_what_cannot_be_renewed(monkeypatch):
    table = make_ad_table()
    put(table, status="removed")
    assert renew()["statusCode"] == 403 and row(table)["status"] == "removed"
    assert renew("bob")["statusCode"] == 404, "someone else's ad is not theirs to renew"
    assert renew(None)["statusCode"] == 401
    put(table)
    monkeypatch.setattr(apple_iap, "ADS_FREE", False)
    assert renew()["statusCode"] == 403 and int(row(table)["paidThrough"]) == NOW + 4 * DAY


@mock_aws
def test_one_reminder_per_period_about_renewing_free(monkeypatch):
    table = make_ad_table()
    put(table)
    put(table, 8, ownerUserId="amy", email="amy@example.com", paidThrough=NOW + 30 * DAY)
    fn, sent = load("eabu-ad-reminder"), []
    monkeypatch.setattr(fn.ses, "send_email", lambda **k: sent.append(k))
    assert fn.lambda_handler({}, None, now=NOW)["reminded"] == 1
    assert fn.lambda_handler({}, None, now=NOW + DAY)["reminded"] == 0, "only once"
    mail = sent[0]
    text = mail["Message"]["Body"]["Text"]["Data"]
    assert mail["Destination"]["ToAddresses"] == ["eve@example.com"] and mail["ReplyToAddresses"] == ["contact@eabu.net"]
    assert "1,204 views and 1 tap." in text and "Renew for free" in text and "no charge" in text
    assert "$" not in json.dumps(mail) and "Apple" not in text
    # Renewed: a new period, so one more reminder when that one is about to end.
    renew()
    assert fn.lambda_handler({}, None, now=NOW + 86 * DAY)["reminded"] == 1  # amy's ended long before, so it's hidden
    assert sent[-1]["Destination"]["ToAddresses"] == ["eve@example.com"]


@mock_aws
def test_reminder_without_views_does_not_mention_them(monkeypatch):
    table = make_ad_table()
    put(table, viewCount=0, tapCount=0)
    fn, sent = load("eabu-ad-reminder"), []
    monkeypatch.setattr(fn.ses, "send_email", lambda **k: sent.append(k))
    fn.lambda_handler({}, None, now=NOW)
    assert "view" not in sent[0]["Message"]["Body"]["Text"]["Data"]
