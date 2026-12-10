"""Ask eabu (POST /ask): Claude Haiku answers from nearby posts and Discovered cards, with daily limits."""
import json
import time
from types import SimpleNamespace

import boto3
import pytest
from moto import mock_aws

from test_discover import make_discovered
from test_favourites import as_user
from test_lifestyle import make_tables
from test_rate_limit import make_rate_table
from test_security import load

REGION = "us-east-1"


@pytest.fixture(autouse=True)
def enforce(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "enforce")


class FakeClaude:
    """Answers with the given JSON; records each request."""

    def __init__(self, answer=None, stop_reason="end_turn", fail=False):
        self.answer = answer if answer is not None else {"answer": "Try p1.", "post_ids": ["p1"], "place_ids": []}
        self.stop_reason, self.fail, self.calls = stop_reason, fail, []
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("API down")
        text = SimpleNamespace(type="text", text=json.dumps(self.answer))
        return SimpleNamespace(content=[text], stop_reason=self.stop_reason)


def setup(answer=None, **kw):
    tables = make_tables()
    make_rate_table()
    make_discovered()
    boto3.resource("dynamodb", region_name=REGION).create_table(
        TableName="eabu-favourites", BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "userId", "KeyType": "HASH"}, {"AttributeName": "favKey", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "userId", "AttributeType": "S"},
                              {"AttributeName": "favKey", "AttributeType": "S"}])
    boto3.client("s3", region_name=REGION).create_bucket(Bucket="eabu-identity-pictures")
    fn = load("eabu-ask")
    fn._client = FakeClaude(answer, **kw)
    return tables, fn


def seller_post(tables, category, ID, title, user="cook1", zip_code="19060", description="Fresh and local"):
    from my_utils import helpers
    tables[f"{category}-provider"].put_item(Item={
        "zipcode": zip_code, "ID": ID, "userId": user, "title": title, "description": description,
        "phone": "", "email": "cook@example.com", "createdAt": helpers.days_ago_cutoff(1)})


def ask(fn, question="Where can I get biryani?", user="alice", zip_code="19060"):
    event = as_user({"httpMethod": "POST", "body": json.dumps({"question": question, "zip": zip_code})}, user)
    res = fn.lambda_handler(event, None)
    return res["statusCode"], json.loads(res["body"])


@mock_aws
def test_answer_comes_from_nearby_posts_and_returns_the_chosen_ones():
    tables, fn = setup({"answer": "Spice Pot on eabu makes biryani.", "post_ids": ["p1", "p9", "x"], "place_ids": []})
    seller_post(tables, "eat", 1, "Chicken biryani trays")
    seller_post(tables, "live", 2, "House cleaning")
    seller_post(tables, "eat", 3, "Far away biryani", zip_code="90210")      # not nearby
    seller_post(tables, "eat", 4, "My own biryani", user="alice")             # the caller's own
    status, body = ask(fn)
    assert status == 200
    assert body["answer"] == "Spice Pot on eabu makes biryani."
    assert [p["title"] for p in body["posts"]] == ["Chicken biryani trays"]   # p9 and x ignored
    assert body["posts"][0]["category"] == "eat" and body["posts"][0]["email"] == "cook@example.com"
    assert body["remainingToday"] == 19
    sent = fn._client.calls[0]
    assert sent["model"] == "claude-haiku-5-5"
    text = sent["messages"][0]["content"]
    assert text.index("Chicken biryani") < text.index("House cleaning")     # the match comes first
    assert "Far away" not in text and "My own" not in text
    assert "cook@example.com" not in text and "cook1" not in text and "alice" not in text   # no contact or User Id


@mock_aws
def test_blocked_users_posts_are_left_out():
    tables, fn = setup()
    seller_post(tables, "eat", 1, "Biryani by a blocked cook", user="bad")
    boto3.resource("dynamodb", region_name=REGION).Table("eabu-favourites").put_item(
        Item={"userId": "alice", "favKey": "blocked#bad", "favUserId": "bad"})
    status, body = ask(fn)
    assert status == 200 and body["posts"] == []
    assert "blocked cook" not in fn._client.calls[0]["messages"][0]["content"]


@mock_aws
def test_discovered_cards_for_the_area_are_offered_and_returned():
    _, fn = setup({"answer": "Try Taj Palace.", "post_ids": [], "place_ids": ["d1"]})
    table = boto3.resource("dynamodb", region_name=REGION).Table("eabu-discovered")
    exp = int(time.time()) + 86400
    table.put_item(Item={"areaZip": "19063", "ID": 0, "zips": ["19063", "19060"]})
    table.put_item(Item={"areaZip": "19063", "ID": 2026120701, "category": "eat", "topic": "eat", "kind": "place",
                         "place": "Taj Palace", "placeType": "Indian restaurant", "what": "Known for biryani",
                         "rating": "4.6", "expiresAt": exp})
    status, body = ask(fn)
    assert status == 200 and [f["place"] for f in body["finds"]] == ["Taj Palace"]
    assert "[d1] Taj Palace" in fn._client.calls[0]["messages"][0]["content"]


@mock_aws
def test_signed_in_only_and_question_checks():
    _, fn = setup()
    res = fn.lambda_handler({"httpMethod": "POST", "body": json.dumps({"question": "hi there", "zip": "19060"})}, None)
    assert res["statusCode"] in (401, 403)
    assert ask(fn, question="")[0] == 400
    assert ask(fn, question="x" * 301)[1]["code"] == "QUESTION_TOO_LONG"
    assert ask(fn, zip_code="abc")[0] == 400
    assert ask(fn, question="where to find porn")[1]["code"] == "QUESTION_NOT_ALLOWED"
    assert fn._client.calls == []   # none of these reached Claude


@mock_aws
def test_daily_limit_per_user_and_in_total(monkeypatch):
    _, fn = setup()
    monkeypatch.setattr(fn, "ASK_PER_DAY", 2)
    assert ask(fn)[0] == 200
    assert ask(fn)[1]["remainingToday"] == 0
    status, body = ask(fn)
    assert status == 429 and body["code"] == "ASK_LIMIT"
    assert ask(fn, user="bob")[0] == 200                     # someone else still can
    monkeypatch.setattr(fn, "ASK_DAILY_TOTAL", 3)
    status, body = ask(fn, user="carol")
    assert status == 503 and body["code"] == "ASK_BUSY"
    assert len(fn._client.calls) == 3


@mock_aws
def test_failures_and_refusals_get_a_friendly_answer():
    _, fn = setup(fail=True)
    status, body = ask(fn)
    assert status == 502 and body["code"] == "ASK_FAILED" and "API down" not in json.dumps(body)
    fn._client = FakeClaude(stop_reason="refusal")
    status, body = ask(fn)
    assert status == 200 and body["answer"] == fn.FALLBACK_ANSWER and body["posts"] == []
    fn._client = FakeClaude({"answer": "something about porn", "post_ids": [], "place_ids": []})
    assert ask(fn)[1]["answer"] == fn.FALLBACK_ANSWER       # the answer passes the content filter too


def guest_ask(fn, question="Where can I get biryani?", ip="203.0.113.7", zip_code="19060"):
    event = {"httpMethod": "POST", "resource": "/guest/ask",
             "requestContext": {"identity": {"sourceIp": ip}},
             "body": json.dumps({"question": question, "zip": zip_code})}
    res = fn.lambda_handler(event, None)
    return res["statusCode"], json.loads(res["body"])


@mock_aws
def test_guest_gets_an_answer_without_contact_details():
    tables, fn = setup({"answer": "Call 610-555-0100 or try p1.", "post_ids": ["p1"], "place_ids": []})
    seller_post(tables, "eat", 1, "Biryani trays", description="Text me at 610-555-0100 or a@b.com")
    status, body = guest_ask(fn)
    assert status == 200 and body["guest"] is True and body["remainingToday"] == 0
    post = body["posts"][0]
    assert "email" not in post and "phone" not in post and post["contactHidden"] is True
    assert "610-555-0100" not in post["description"] and "a@b.com" not in post["description"]
    assert "610-555-0100" not in body["answer"]
    assert "610-555-0100" not in fn._client.calls[0]["messages"][0]["content"]
    rows = boto3.resource("dynamodb", region_name=REGION).Table("eabu-rate-limit").scan()["Items"]
    assert not any("203.0.113.7" in r["key"] for r in rows)          # the IP address isn't stored


@mock_aws
def test_guest_questions_are_limited_per_ip_and_in_total(monkeypatch):
    _, fn = setup()
    monkeypatch.setattr(fn, "GUEST_ASK_PER_IP", 1)
    assert guest_ask(fn)[0] == 200
    status, body = guest_ask(fn)
    assert status == 429 and body["code"] == "GUEST_ASK_USED" and "sign in" in body["msg"]
    monkeypatch.setattr(fn, "GUEST_ASK_DAILY_TOTAL", 1)
    assert guest_ask(fn, ip="198.51.100.9")[1]["code"] == "ASK_BUSY"
    assert ask(fn)[0] == 200                                           # signed-in users aren't affected


@mock_aws
def test_no_match_tells_claude_to_answer_without_saying_so():
    tables, fn = setup()
    seller_post(tables, "live", 1, "Lawn mowing")
    ask(fn, question="Any good Indian food near me?")
    assert fn.NO_MATCH_NOTE in fn._client.calls[0]["messages"][0]["content"]
    ask(fn, question="Who can mow my lawn?")
    assert fn.NO_MATCH_NOTE not in fn._client.calls[1]["messages"][0]["content"]


@mock_aws
def test_matching_posts_always_show_even_if_claude_leaves_them_out():
    tables, fn = setup({"answer": "Try Taj Palace.", "post_ids": [], "place_ids": []})
    seller_post(tables, "eat", 1, "Homemade chicken biryani")
    seller_post(tables, "eat", 2, "Vegan cupcakes")
    status, body = ask(fn)
    assert status == 200 and [p["title"] for p in body["posts"]] == ["Homemade chicken biryani"]
    assert "matching this question: p1." in fn._client.calls[0]["messages"][0]["content"]


@mock_aws
def test_matching_posts_show_when_claude_fails_or_refuses():
    tables, fn = setup(fail=True)
    seller_post(tables, "eat", 1, "Homemade chicken biryani")
    status, body = ask(fn)
    assert status == 200 and body["answer"] == fn.POSTS_ANSWER
    assert [p["title"] for p in body["posts"]] == ["Homemade chicken biryani"]
    fn._client = FakeClaude(stop_reason="refusal")
    assert ask(fn)[1]["answer"] == fn.POSTS_ANSWER


@mock_aws
def test_long_questions_are_matched_on_all_their_words():
    tables, fn = setup({"answer": "See p1.", "post_ids": [], "place_ids": []})
    seller_post(tables, "eat", 1, "Homemade chicken biryani")
    q = "Hi, we are hosting a family dinner this Saturday for about twenty people and want some biryani"
    status, body = ask(fn, question=q)
    assert [p["title"] for p in body["posts"]] == ["Homemade chicken biryani"]


@mock_aws
def test_ordinary_words_in_a_question_dont_match_unrelated_posts():
    tables, fn = setup({"answer": "Deep house cleaning (p1) is close by.", "post_ids": [], "place_ids": []})
    seller_post(tables, "live", 1, "Deep house cleaning")
    seller_post(tables, "move", 2, "Airport rides PHL", description="Clean sedan, flat rate before 6 am")
    status, body = ask(fn, question="Who can clean my house before guests arrive?")
    assert [p["title"] for p in body["posts"]] == ["Deep house cleaning"]
    assert body["answer"] == "Deep house cleaning is close by."           # the (p1) id is taken out
    status, body = ask(fn, question="I need a ride to the airport on Friday")
    assert [p["title"] for p in body["posts"]] == ["Airport rides PHL"]
