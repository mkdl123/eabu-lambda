"""From our community: Facebook-group business posts added with consent (scripts/community.py),
shown near their ZIP, masked for guests, and claimable by the business."""
import json
from argparse import Namespace
from datetime import datetime, timedelta, timezone

import boto3
import pytest
from moto import mock_aws

from test_rate_limit import make_rate_table
from test_security import load

from my_utils import helpers

ZIP = "19060"


@pytest.fixture(autouse=True)
def enforce(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "enforce")


def make_table():
    ddb = boto3.resource("dynamodb", region_name="us-east-1")
    table = ddb.create_table(
        TableName="eabu-community", BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "zipcode", "KeyType": "HASH"}, {"AttributeName": "ID", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "zipcode", "AttributeType": "S"},
                              {"AttributeName": "ID", "AttributeType": "N"}])
    table.put_item(Item={"zipcode": "11111", "ID": 100, "total_count": 100})
    make_rate_table()
    boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="eabu-identity-pictures")
    return table


def card(table, item_id, zip_code=ZIP, **extra):
    now = datetime.now(timezone.utc)
    item = {"zipcode": zip_code, "ID": item_id, "category": "eat", "businessName": "Asha's Kitchen",
            "title": "Home-cooked meals", "description": "Tiffin daily. Call 610-555-1234 or asha@x.com",
            "contactEmail": "asha@x.com", "consent": "said YES 2026-12-20", "status": "active",
            "createdAt": (now - timedelta(minutes=item_id)).isoformat(),
            "expiresAt": int(now.timestamp()) + 86400, **extra}
    table.put_item(Item=item)
    return item


def fn():
    m = load("eabu-community")
    m._cache = None
    return m


def signed_in(resource, user="buyer1", method="GET", query=None, body=None, email=None, verified="true"):
    claims = {"sub": user}
    if email:
        claims.update({"email": email, "email_verified": verified})
    event = {"httpMethod": method, "resource": resource, "queryStringParameters": query,
             "requestContext": {"authorizer": {"claims": claims}}}
    if body is not None:
        event["body"] = json.dumps(body)
    return event


def guest(query):
    return {"httpMethod": "GET", "resource": "/guest/community", "queryStringParameters": query,
            "requestContext": {"identity": {"sourceIp": "203.0.113.7"}}}


def items(res):
    assert res["statusCode"] == 200, res
    return json.loads(res["body"])["Items"]


@mock_aws
def test_signed_in_sees_nearby_active_cards_newest_first_without_private_fields():
    t = make_table()
    card(t, 101)
    card(t, 102)
    card(t, 103, status="removed")
    card(t, 104, status="claimed")
    card(t, 105, expiresAt=1)                 # TTL hasn't deleted it yet
    card(t, 106, zip_code="90210")            # too far
    card(t, 107, claimEmailHash="abc")
    f = fn()
    got = items(f.lambda_handler(signed_in("/community", query={"zip": ZIP}), None))
    assert [int(c["ID"]) for c in got] == [101, 102, 107]
    first = got[0]
    assert first["contactEmail"] == "asha@x.com" and first["distanceMiles"] == 0
    assert not {"consent", "claimEmailHash", "status", "expiresAt", "claimUserId"} & set(first)
    assert "610-555-1234" in first["description"]


@mock_aws
def test_category_filter_and_zip_required():
    t = make_table()
    card(t, 101)
    card(t, 102, category="live")
    f = fn()
    assert [int(c["ID"]) for c in items(f.lambda_handler(signed_in("/community", query={"zip": ZIP, "category": "live"}), None))] == [102]
    assert items(f.lambda_handler(signed_in("/community", query={"zip": ZIP, "category": "nope"}), None)) == []
    assert f.lambda_handler(signed_in("/community", query={}), None)["statusCode"] == 400


@mock_aws
def test_guest_gets_no_contact_email_and_masked_text():
    t = make_table()
    card(t, 101)
    got = items(fn().lambda_handler(guest({"zip": ZIP}), None))
    assert len(got) == 1 and got[0]["contactHidden"] is True and "contactEmail" not in got[0]
    assert got[0]["description"] == "Tiffin daily. Call [sign up to see] or [sign up to see]"


@mock_aws
def test_pictures_are_presigned_from_community_folder():
    t = make_table()
    card(t, 101, picture1="2026-12-20", picture2="2026-12-20", coverSlot="2")
    got = items(fn().lambda_handler(signed_in("/community", query={"zip": ZIP}), None))[0]
    assert [p["slot"] for p in got["pictures"]] == ["2", "1"] and got["coverSlot"] == "2"
    assert "community/101/2.jpg" in got["pictures"][0]["url"]
    assert "picture1" not in got


@mock_aws
def test_claim_is_recorded_emailed_and_prefills_the_post_form(monkeypatch):
    t = make_table()
    card(t, 101, title="A very long title that goes past the form limit")
    f = fn()
    sent = []
    monkeypatch.setattr(f, "REPORT_EMAIL", "admin@eabu.net")
    monkeypatch.setattr(f.ses, "send_email", lambda **kw: sent.append(kw))
    res = f.lambda_handler(signed_in("/community/claim", "asha1", "POST", body={"zipcode": ZIP, "ID": 101}), None)
    assert res["statusCode"] == 200
    out = json.loads(res["body"])
    assert out["requested"] is True and "claimed" not in out
    assert out["prefill"] == {"category": "eat", "title": "A very long title that go",
                              "description": "Tiffin daily. Call 610-555-1234 or asha@x.com", "zipcode": ZIP}
    row = t.get_item(Key={"zipcode": ZIP, "ID": 101})["Item"]
    assert row["claimUserId"] == "asha1" and row["claimStatus"] == "requested" and row["status"] == "active"
    assert len(sent) == 1 and "community.py approve 19060 101" in sent[0]["Message"]["Body"]["Text"]["Data"]
    # Asking again doesn't email again; someone else is turned away.
    assert f.lambda_handler(signed_in("/community/claim", "asha1", "POST", body={"zipcode": ZIP, "ID": 101}), None)["statusCode"] == 200
    assert len(sent) == 1
    other = f.lambda_handler(signed_in("/community/claim", "other", "POST", body={"zipcode": ZIP, "ID": 101}), None)
    assert other["statusCode"] == 409 and json.loads(other["body"])["code"] == "CLAIM_TAKEN"
    # Still shown while the admin checks.
    assert len(items(f.lambda_handler(signed_in("/community", query={"zip": ZIP}), None))) == 1


@mock_aws
def test_matching_verified_account_email_claims_at_once(monkeypatch):
    t = make_table()
    card(t, 101, claimEmailHash=helpers.email_hash("Asha@X.com"))
    f = fn()
    monkeypatch.setattr(f.ses, "send_email", lambda **kw: pytest.fail("no email needed"))
    res = f.lambda_handler(signed_in("/community/claim", "asha1", "POST", body={"zipcode": ZIP, "ID": 101},
                                     email="asha@x.com"), None)
    assert json.loads(res["body"])["claimed"] is True
    row = t.get_item(Key={"zipcode": ZIP, "ID": 101})["Item"]
    assert row["status"] == "claimed" and row["claimStatus"] == "approved"
    assert items(f.lambda_handler(signed_in("/community", query={"zip": ZIP}), None)) == []


@mock_aws
def test_unverified_or_other_email_only_requests(monkeypatch):
    t = make_table()
    card(t, 101, claimEmailHash=helpers.email_hash("asha@x.com"))
    card(t, 102, claimEmailHash=helpers.email_hash("asha@x.com"))
    f = fn()
    monkeypatch.setattr(f.ses, "send_email", lambda **kw: None)
    a = f.lambda_handler(signed_in("/community/claim", "u1", "POST", body={"zipcode": ZIP, "ID": 101},
                                   email="asha@x.com", verified="false"), None)
    b = f.lambda_handler(signed_in("/community/claim", "u2", "POST", body={"zipcode": ZIP, "ID": 102},
                                   email="someone@else.com"), None)
    assert json.loads(a["body"])["requested"] is True and json.loads(b["body"])["requested"] is True


@mock_aws
def test_claim_needs_sign_in_a_live_card_and_has_a_daily_limit(monkeypatch):
    t = make_table()
    for i in range(101, 108):
        card(t, i)
    card(t, 120, status="removed")
    f = fn()
    monkeypatch.setattr(f.ses, "send_email", lambda **kw: None)
    anon = {"httpMethod": "POST", "resource": "/community/claim", "body": json.dumps({"zipcode": ZIP, "ID": 101})}
    assert f.lambda_handler(anon, None)["statusCode"] == 401
    assert f.lambda_handler(signed_in("/community/claim", "u", "POST", body={"zipcode": ZIP, "ID": 120}), None)["statusCode"] == 404
    assert f.lambda_handler(signed_in("/community/claim", "u", "POST", body={"zipcode": "11111", "ID": 100}), None)["statusCode"] == 400
    assert f.lambda_handler(signed_in("/community/claim", "u", "POST", body={"zipcode": ZIP}), None)["statusCode"] == 400
    codes = [f.lambda_handler(signed_in("/community/claim", "u", "POST", body={"zipcode": ZIP, "ID": i}), None)["statusCode"]
             for i in range(101, 107)]
    assert codes == [200] * 5 + [429]


@mock_aws
def test_report_accepts_community_cards():
    from test_security import mk
    ddb = boto3.resource("dynamodb", region_name="us-east-1")
    mk(ddb, "eabu-feedback", "createdAt", "S", "ID", "N")
    report = load("eabu-report")
    event = {"httpMethod": "POST", "requestContext": {"authorizer": {"claims": {"sub": "u1"}}},
             "body": json.dumps({"userId": "u1", "reportedUserId": "eabu-community", "contentType": "community",
                                 "reason": "spam", "zipcode": ZIP, "itemId": "101"})}
    assert report.lambda_handler(event, None)["statusCode"] == 200


# scripts/community.py

def _script():
    import importlib.util
    import os
    path = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "community.py")
    spec = importlib.util.spec_from_file_location("community_script", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _args(**kw):
    base = dict(zip=ZIP, category="eat", business="Asha's Kitchen", title="Meals", description="Fresh tiffin",
                consent="YES on announcement 2026-12-20", facebook_url=None, website=None, contact_email=None,
                claim_email=None, pictures=None, yes=False)
    return Namespace(**{**base, **kw})


def test_script_checks_what_it_adds():
    s = _script()
    item = s.build_item(_args(claim_email="Asha@X.com", facebook_url="https://www.facebook.com/groups/1/posts/2"), 101)
    assert item["claimEmailHash"] == helpers.email_hash("asha@x.com") and "claimEmail" not in item
    assert item["status"] == "active" and item["expiresAt"] > item["ID"]
    for bad in (dict(zip="00000"), dict(facebook_url="http://x.com"), dict(contact_email="nope"),
                dict(description="selling a handgun")):
        with pytest.raises(SystemExit):
            s.build_item(_args(**bad), 101)


@mock_aws
def test_script_add_approve_reject_remove(capsys):
    t = make_table()
    s = _script()
    s.cmd_add(_args())                       # dry run
    assert "Nothing added" in capsys.readouterr().out
    s.cmd_add(_args(yes=True))
    row = t.get_item(Key={"zipcode": ZIP, "ID": 101})["Item"]
    assert row["businessName"] == "Asha's Kitchen"
    with pytest.raises(SystemExit):
        s.cmd_approve(Namespace(zip=ZIP, id=101, yes=True))  # nobody claimed it
    t.update_item(Key={"zipcode": ZIP, "ID": 101}, UpdateExpression="SET claimUserId = :u, claimStatus = :r",
                  ExpressionAttributeValues={":u": "asha1", ":r": "requested"})
    s.cmd_reject(Namespace(zip=ZIP, id=101, yes=True))
    assert "claimUserId" not in t.get_item(Key={"zipcode": ZIP, "ID": 101})["Item"]
    t.update_item(Key={"zipcode": ZIP, "ID": 101}, UpdateExpression="SET claimUserId = :u, claimStatus = :r",
                  ExpressionAttributeValues={":u": "asha1", ":r": "requested"})
    s.cmd_approve(Namespace(zip=ZIP, id=101, yes=True))
    assert t.get_item(Key={"zipcode": ZIP, "ID": 101})["Item"]["status"] == "claimed"
    s.cmd_remove(Namespace(zip=ZIP, id=101, yes=True))
    assert "Item" not in t.get_item(Key={"zipcode": ZIP, "ID": 101})


def _answers(monkeypatch, *answers):
    left = iter(answers)
    monkeypatch.setattr("builtins.input", lambda prompt="": next(left))
    return left


NEW_ANSWERS = ("y", "commented YES 2026-12-24", "00000", ZIP, "9", "1", "Asha's Kitchen", "Meals",
               "Fresh tiffin. Call 610-555-1234", ".", "n",          # contact details not agreed: asked again
               "Fresh tiffin", "", "Order a day ahead", ".",
               "http://x.com", "https://www.facebook.com/groups/1/posts/2", "", "", "asha@x.com", "")


@mock_aws
def test_interactive_new_asks_again_and_adds(monkeypatch, capsys):
    t = make_table()
    s = _script()
    left = _answers(monkeypatch, *NEW_ANSWERS, "y")
    s.main(["new"])
    assert next(left, None) is None
    row = t.get_item(Key={"zipcode": ZIP, "ID": 101})["Item"]
    assert row["description"] == "Fresh tiffin\n\nOrder a day ahead" and row["category"] == "eat"
    assert row["facebookUrl"].startswith("https://") and "contactEmail" not in row and "website" not in row
    assert row["claimEmailHash"] == helpers.email_hash("asha@x.com")
    out = capsys.readouterr().out
    assert "Unknown ZIP" in out and "610-555-1234" in out


@mock_aws
def test_interactive_no_adds_nothing_and_menu_removes(monkeypatch):
    t = make_table()
    s = _script()
    _answers(monkeypatch, *NEW_ANSWERS, "n")
    s.main(["new"])
    _answers(monkeypatch, "n")               # the member hasn't agreed
    s.main(["new"])
    assert "Item" not in t.get_item(Key={"zipcode": ZIP, "ID": 101})
    card(t, 101)
    _answers(monkeypatch, "7", ZIP, "101", "n")
    s.main([])
    assert "Item" in t.get_item(Key={"zipcode": ZIP, "ID": 101})
    _answers(monkeypatch, "7", ZIP, "101", "y")
    s.main([])
    assert "Item" not in t.get_item(Key={"zipcode": ZIP, "ID": 101})


def test_every_detail_is_optional_but_not_all_at_once():
    s = _script()
    none = dict(zip=None, category=None, business=None, title=None, description=None, consent=None)
    item = s.build_item(_args(**{**none, "description": "Fresh tiffin\nDaily"}), 101)
    assert (item["zipcode"], item["category"], item["title"]) == (s.DEFAULT_ZIP, "other", "Fresh tiffin")
    assert item["businessName"] == "" and item["consent"] == s.NO_CONSENT_NOTE
    assert s.build_item(_args(**{**none, "business": "Asha's"}), 101)["title"] == "Asha's"
    assert s.build_item(_args(**{**none, "pictures": ["a.jpg"]}), 101)["title"] == "Local business"
    with pytest.raises(SystemExit):
        s.build_item(_args(**none), 101)


@mock_aws
def test_interactive_enter_skips_everything_but_the_business(monkeypatch):
    t = make_table()
    s = _script()
    _answers(monkeypatch, "y", "", "", "", "Asha's Kitchen", "", ".", "", "", "", "", "", "y")
    s.main(["new"])
    row = t.get_item(Key={"zipcode": s.DEFAULT_ZIP, "ID": 101})["Item"]
    assert row["title"] == "Asha's Kitchen" and row["category"] == "other"


@mock_aws
def test_not_asked_yet_is_posted_and_marked_in_the_list(monkeypatch, capsys):
    t = make_table()
    s = _script()
    _answers(monkeypatch, "", ZIP, "1", "Asha's Kitchen", "Meals", ".", "", "", "", "", "", "y")
    s.main(["new"])
    row = t.get_item(Key={"zipcode": ZIP, "ID": 101})["Item"]
    assert row["status"] == "active" and row["consent"] == s.NOT_ASKED
    s.main(["list"])
    assert "** not asked yet" in capsys.readouterr().out
