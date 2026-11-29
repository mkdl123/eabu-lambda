"""eabu-signup-notify: the admin gets an email when a sign-up is confirmed; it never fails the sign-up."""
import boto3
import pytest
from moto import mock_aws

from test_security import load
from my_utils import helpers

REGION = "us-east-1"


@pytest.fixture
def fn(monkeypatch):
    monkeypatch.setenv("SIGNUP_EMAIL", "admin@eabu.net")
    with mock_aws():
        boto3.resource("dynamodb", region_name=REGION).create_table(
            TableName="eabu-post-credits", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "userId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "userId", "AttributeType": "S"}])
        boto3.client("ses", region_name=REGION).verify_domain_identity(Domain="eabu.net")
        m = load("eabu-signup-notify")
        m.sent = []
        real = m.ses.send_email
        monkeypatch.setattr(m.ses, "send_email", lambda **kw: (m.sent.append(kw), real(**kw))[1])
        yield m


def confirm(user, source="PostConfirmation_ConfirmSignUp"):
    return {"triggerSource": source, "userPoolId": "us-east-1_x", "userName": user,
            "request": {"userAttributes": {"email": f"{user}@example.com"}}, "response": {}}


def test_emails_admin_on_sign_up(fn):
    event = confirm("NewPerson")
    assert fn.lambda_handler(event, None) == event
    assert len(fn.sent) == 1
    msg = fn.sent[0]
    assert msg["Destination"]["ToAddresses"] == ["admin@eabu.net"]
    assert msg["Message"]["Subject"]["Data"] == "New eabu sign-up: NewPerson"
    body = msg["Message"]["Body"]["Text"]["Data"]
    assert "Invited by" not in body
    assert "example.com" not in body  # the new user's email isn't sent


def test_names_the_inviter(fn):
    fn.credits.put_item(Item={"userId": helpers.referral_key("NewPerson"), "invitedBy": "alice"})
    fn.lambda_handler(confirm("NewPerson"), None)
    assert "Invited by: alice" in fn.sent[0]["Message"]["Body"]["Text"]["Data"]


def test_password_reset_sends_nothing(fn):
    fn.lambda_handler(confirm("NewPerson", "PostConfirmation_ConfirmForgotPassword"), None)
    assert fn.sent == []


def test_email_failure_never_fails_sign_up(fn, monkeypatch):
    def boom(**kw):
        raise RuntimeError("SES down")
    monkeypatch.setattr(fn.ses, "send_email", boom)
    event = confirm("NewPerson")
    assert fn.lambda_handler(event, None) == event


def test_off_when_no_address(fn, monkeypatch):
    monkeypatch.setattr(fn, "SIGNUP_EMAIL", "")
    fn.lambda_handler(confirm("NewPerson"), None)
    assert fn.sent == []
