"""Delete Account: removes the user's sign-in and data everywhere, and nobody else's."""
import boto3
import pytest
from moto import mock_aws

from test_security import as_user, load, post

REGION = "us-east-1"
BUCKET = "eabu-identity-pictures"
CATS = ("eat", "live", "move", "lifestyle")


@pytest.fixture(autouse=True)
def enforce(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "enforce")


def make_table(ddb, name, keys, attrs, indexes=()):
    kwargs = {"GlobalSecondaryIndexes": [
        {"IndexName": n, "KeySchema": [{"AttributeName": a, "KeyType": t} for a, t in k],
         "Projection": {"ProjectionType": "ALL"}} for n, k in indexes]} if indexes else {}
    return ddb.create_table(
        TableName=name, BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": a, "KeyType": t} for a, t in keys],
        AttributeDefinitions=[{"AttributeName": a, "AttributeType": t} for a, t in attrs], **kwargs)


def setup(monkeypatch):
    ddb = boto3.resource("dynamodb", region_name=REGION)
    post_keys, user_idx = [("zipcode", "HASH"), ("ID", "RANGE")], ("userId-index", [("userId", "HASH")])
    post_attrs = [("zipcode", "S"), ("ID", "N"), ("userId", "S")]
    t = {}
    for c in CATS:
        t[f"{c}-consumer"] = make_table(ddb, f"eabu-{c}-consumer", post_keys, post_attrs, [user_idx])
        t[f"{c}-provider"] = make_table(ddb, f"eabu-{c}-provider", post_keys, post_attrs, [user_idx])
        t[f"{c}-offer"] = make_table(ddb, f"eabu-{c}-offer", post_keys, post_attrs, [user_idx])
        for kind in ("interested", "rated"):
            t[f"{c}-{kind}"] = make_table(ddb, f"eabu-{c}-{kind}", [("ID", "HASH"), ("cUserId", "RANGE")],
                                          [("ID", "N"), ("cUserId", "S")])
    # Something else: seller posts, interest and ratings only.
    t["other-provider"] = make_table(ddb, "eabu-other-provider", post_keys, post_attrs, [user_idx])
    for kind in ("interested", "rated"):
        t[f"other-{kind}"] = make_table(ddb, f"eabu-other-{kind}", [("ID", "HASH"), ("cUserId", "RANGE")],
                                        [("ID", "N"), ("cUserId", "S")])
    t["favourites"] = make_table(ddb, "eabu-favourites", [("userId", "HASH"), ("favKey", "RANGE")],
                                 [("userId", "S"), ("favKey", "S")])
    t["ads"] = make_table(ddb, "eabu-advertisement", post_keys, post_attrs[:2])
    t["credits"] = make_table(ddb, "eabu-post-credits", [("userId", "HASH")], [("userId", "S")])
    t["identity"] = make_table(ddb, "eabu-identity", [("userId", "HASH")], [("userId", "S")])
    t["service"] = make_table(ddb, "eabu-service-request", [("userId", "HASH"), ("serviceType", "RANGE")],
                              [("userId", "S"), ("serviceType", "S")])
    t["feedback"] = make_table(ddb, "eabu-feedback", [("createdAt", "HASH"), ("ID", "RANGE")],
                               [("createdAt", "S"), ("ID", "N")])
    t["delete"] = make_table(ddb, "eabu-delete", [("userId", "HASH")], [("userId", "S")])
    t["blocked"] = make_table(ddb, "eabu-blocked-emails", [("emailHash", "HASH")], [("emailHash", "S")])

    s3 = boto3.client("s3", region_name=REGION)
    s3.create_bucket(Bucket=BUCKET)
    cognito = boto3.client("cognito-idp", region_name=REGION)
    pool = cognito.create_user_pool(PoolName="eabu")["UserPool"]["Id"]
    monkeypatch.setenv("USER_POOL_ID", pool)
    for user, email in (("alice", "Alice@Example.com"), ("bob", "bob@example.com")):
        cognito.admin_create_user(UserPoolId=pool, Username=user,
                                  UserAttributes=[{"Name": "email", "Value": email}])

    # Alice (being deleted) and Bob (must be untouched) each have data everywhere.
    for n, user in enumerate(("alice", "bob")):
        base = 10 * (n + 1)
        for c in CATS:
            t[f"{c}-consumer"].put_item(Item={"zipcode": "19060", "ID": base, "userId": user})
            t[f"{c}-provider"].put_item(Item={"zipcode": "19060", "ID": base + 1, "userId": user, "picture1": "t"})
            s3.put_object(Bucket=BUCKET, Key=f"listings/{c}/{base + 1}/1.jpg", Body=b"x")
        t["other-provider"].put_item(Item={"zipcode": "19060", "ID": base + 2, "userId": user, "picture1": "t"})
        s3.put_object(Bucket=BUCKET, Key=f"listings/other/{base + 2}/1.jpg", Body=b"x")
        s3.put_object(Bucket=BUCKET, Key=f"{user}/profile.jpg", Body=b"x")
        t["credits"].put_item(Item={"userId": user, "balance": 3})
        t["credits"].put_item(Item={"userId": f"tx#{user}", "ownerUserId": user, "posts": 15})
        t["identity"].put_item(Item={"userId": user})
        t["service"].put_item(Item={"userId": user, "serviceType": "x"})
        t["ads"].put_item(Item={"zipcode": "19060", "ID": base, "ownerUserId": user})
    other = {"alice": "bob", "bob": "alice"}
    for user in ("alice", "bob"):
        mine, theirs = (10, 21) if user == "alice" else (20, 11)
        for c in CATS:
            # An offer this user made on the other's request, and interest/rating on the other's service.
            t[f"{c}-offer"].put_item(Item={"zipcode": "19060", "ID": mine, "userId": other[user], "pUserId": user,
                                           "itemId": 10 if user == "bob" else 20})
            t[f"{c}-interested"].put_item(Item={"ID": theirs, "cUserId": user})
            t[f"{c}-rated"].put_item(Item={"ID": theirs, "cUserId": user})
        t["other-interested"].put_item(Item={"ID": 22 if user == "alice" else 12, "cUserId": user})
        t["other-rated"].put_item(Item={"ID": 22 if user == "alice" else 12, "cUserId": user})
        t["favourites"].put_item(Item={"userId": user, "favKey": f"seller#{other[user]}", "favUserId": other[user]})
    t["feedback"].put_item(Item={"createdAt": "2026-11-01", "ID": 1, "email": "alice@example.com "})
    t["feedback"].put_item(Item={"createdAt": "2026-11-02", "ID": 2, "email": "bob@example.com"})
    t["eat-consumer"].put_item(Item={"zipcode": "11111", "ID": 100, "total_count": 30})
    return t, s3, cognito, pool


def users_in(cognito, pool):
    return sorted(u["Username"] for u in cognito.list_users(UserPoolId=pool)["Users"])


def owners(table, field="userId"):
    return sorted(str(i.get(field)) for i in table.scan()["Items"] if i.get(field) is not None)


@mock_aws
def test_delete_account_removes_only_the_callers_data(monkeypatch):
    t, s3, cognito, pool = setup(monkeypatch)
    fn = load("eabu-delete-user-info")

    res = fn.lambda_handler(as_user(post({"userId": "alice"}), "alice"), None)
    assert res["statusCode"] == 200

    assert users_in(cognito, pool) == ["bob"]
    for c in CATS:
        assert owners(t[f"{c}-consumer"]) == ["bob"]
        assert owners(t[f"{c}-provider"]) == ["bob"]
        assert t[f"{c}-offer"].scan()["Count"] == 0, "offers alice made and offers made on her requests are gone"
        assert owners(t[f"{c}-interested"], "cUserId") == [], "bob's interest was on alice's deleted service"
        assert owners(t[f"{c}-rated"], "cUserId") == []
    assert owners(t["other-provider"]) == ["bob"], "Something else posts go too"
    assert owners(t["other-interested"], "cUserId") == [] and owners(t["other-rated"], "cUserId") == []
    assert owners(t["favourites"]) == [], "alice's favourites and bob's favourite of alice are gone"
    assert owners(t["ads"], "ownerUserId") == ["bob"]
    assert owners(t["identity"]) == ["bob"]
    assert owners(t["service"]) == ["bob"]
    assert [i["email"] for i in t["feedback"].scan()["Items"]] == ["bob@example.com"]
    credits = {i["userId"]: i for i in t["credits"].scan()["Items"]}
    assert "alice" not in credits and "bob" in credits
    assert "ownerUserId" not in credits["tx#alice"], "purchase record kept but unlinked"
    assert credits["tx#bob"]["ownerUserId"] == "bob"
    keys = sorted(o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET).get("Contents", []))
    assert keys == ["bob/profile.jpg"] + sorted([f"listings/{c}/21/1.jpg" for c in CATS] + ["listings/other/22/1.jpg"])
    assert t["delete"].scan()["Count"] == 0
    assert t["eat-consumer"].get_item(Key={"zipcode": "11111", "ID": 100}).get("Item"), "counter row kept"

    blocked = t["blocked"].scan()["Items"]
    assert [b["emailHash"] for b in blocked] == [fn.helpers.email_hash("alice@example.com")]
    assert "alice" not in str(blocked).lower(), "only a hash of the email is stored"
    assert 29 * 86400 < int(blocked[0]["expiresAt"]) - int(blocked[0]["blockedAt"]) <= 30 * 86400

    again = fn.lambda_handler(as_user(post({"userId": "alice"}), "alice"), None)
    assert again["statusCode"] == 200, "deleting again is harmless"


@mock_aws
def test_deleting_an_account_that_had_an_ad_keeps_a_free_ad_marker(monkeypatch):
    from my_utils import apple_iap
    t, s3, cognito, pool = setup(monkeypatch)
    t["ads"].put_item(Item={"zipcode": "19060", "ID": 30, "ownerUserId": "alice", "paid": True, "freeAd": True})
    t["ads"].put_item(Item={"zipcode": "19060", "ID": 31, "ownerUserId": "bob", "paid": True, "freeAd": True})
    load("eabu-delete-user-info").lambda_handler(as_user(post({"userId": "alice"}), "alice"), None)

    assert owners(t["ads"], "ownerUserId") == ["bob", "bob"], "alice's ads are gone"
    markers = [i for i in t["ads"].scan()["Items"] if str(i["zipcode"]).startswith("freead#")]
    assert len(markers) == 2 and not any("alice" in str(m).lower() for m in markers), "hashes only"
    assert apple_iap.free_ad_used_before(t["ads"], "Alice")
    assert apple_iap.free_ad_used_before(t["ads"], "new-alice", " ALICE@example.com")
    assert not apple_iap.free_ad_used_before(t["ads"], "bob", "bob@example.com")

    # Bob never had a live ad: deleting him leaves no marker.
    t["ads"].delete_item(Key={"zipcode": "19060", "ID": 31})
    t["ads"].update_item(Key={"zipcode": "19060", "ID": 20}, UpdateExpression="SET paid = :t",
                         ExpressionAttributeValues={":t": True})
    load("eabu-delete-user-info").lambda_handler(as_user(post({"userId": "bob"}), "bob"), None)
    assert not apple_iap.free_ad_used_before(t["ads"], "bob", "bob@example.com")


@mock_aws
def test_cannot_delete_someone_else(monkeypatch):
    t, s3, cognito, pool = setup(monkeypatch)
    fn = load("eabu-delete-user-info")
    assert fn.lambda_handler(as_user(post({"userId": "bob"}), "alice"), None)["statusCode"] == 403
    assert fn.lambda_handler(post({"userId": "bob"}), None)["statusCode"] == 401
    assert users_in(cognito, pool) == ["alice", "bob"]
    assert owners(t["eat-provider"]) == ["alice", "bob"]


def signup_event(email, source="PreSignUp_SignUp"):
    return {"triggerSource": source, "request": {"userAttributes": {"email": email}}, "response": {}}


@mock_aws
def test_deleted_email_cannot_sign_up_for_30_days(monkeypatch):
    t, s3, cognito, pool = setup(monkeypatch)
    load("eabu-delete-user-info").lambda_handler(as_user(post({"userId": "alice"}), "alice"), None)
    trigger = load("eabu-pre-signup")

    with pytest.raises(trigger.EmailBlocked) as refused:
        trigger.lambda_handler(signup_event(" ALICE@example.com"), None)
    assert "can't create an account with this email for 30 days" in str(refused.value)
    assert "You can use it again from" in str(refused.value)
    assert trigger.lambda_handler(signup_event("bob2@example.com"), None)["triggerSource"] == "PreSignUp_SignUp"
    assert trigger.lambda_handler(signup_event("alice@example.com", "PreSignUp_AdminCreateUser"), None), \
        "support can still create the account"

    # Once the 30 days are over (TTL may not have removed the row yet) the email works again.
    row = t["blocked"].scan()["Items"][0]
    t["blocked"].put_item(Item={**row, "expiresAt": int(row["blockedAt"]) - 1})
    assert trigger.lambda_handler(signup_event("alice@example.com"), None)


def test_signup_allowed_if_the_check_breaks(monkeypatch):
    trigger = load("eabu-pre-signup")
    from botocore.exceptions import ClientError

    def broken(**kwargs):
        raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "x"}}, "GetItem")
    monkeypatch.setattr(trigger.blocked_emails, "get_item", broken)
    assert trigger.lambda_handler(signup_event("anyone@example.com"), None)


@mock_aws
def test_identity_pool_identity_is_deleted(monkeypatch):
    setup(monkeypatch)
    ci = boto3.client("cognito-identity", region_name=REGION)
    pool_id = ci.create_identity_pool(IdentityPoolName="eabu", AllowUnauthenticatedIdentities=False)["IdentityPoolId"]
    monkeypatch.setenv("IDENTITY_POOL_ID", pool_id)
    fn = load("eabu-delete-user-info")
    deleted = []
    monkeypatch.setattr(fn.cognito_identity, "delete_identities",
                        lambda IdentityIdsToDelete: deleted.extend(IdentityIdsToDelete))
    event = as_user(post({"userId": "alice"}), "alice")
    event["headers"] = {"Authorization": "Bearer alice-id-token"}
    assert fn.lambda_handler(event, None)["statusCode"] == 200
    assert len(deleted) == 1, "the caller's identity is looked up with their token and deleted"


@mock_aws
def test_identity_failure_does_not_stop_deletion(monkeypatch):
    t, s3, cognito, pool = setup(monkeypatch)
    monkeypatch.setenv("IDENTITY_POOL_ID", "us-east-1:missing")
    fn = load("eabu-delete-user-info")
    event = as_user(post({"userId": "alice"}), "alice")
    event["headers"] = {"authorization": "Bearer x"}
    assert fn.lambda_handler(event, None)["statusCode"] == 200
    assert users_in(cognito, pool) == ["bob"]


@mock_aws
@pytest.mark.parametrize("deleted_on, shown", [
    ("2026-11-12 15:00", "December 12, 2026"),
    ("2027-01-20 09:30", "February 19, 2027"),
    ("2028-02-10 23:00", "March 11, 2028"),  # leap year: Feb has 29 days
])
def test_message_date_is_30_days_after_that_users_deletion(monkeypatch, deleted_on, shown):
    from datetime import datetime, timezone
    t, s3, cognito, pool = setup(monkeypatch)
    when = datetime.strptime(deleted_on, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp()
    fn = load("eabu-delete-user-info")
    monkeypatch.setattr(fn.time, "time", lambda: when)
    fn.lambda_handler(as_user(post({"userId": "alice"}), "alice"), None)

    trigger = load("eabu-pre-signup")
    monkeypatch.setattr(trigger.time, "time", lambda: when + 86400)  # trying again the next day
    with pytest.raises(trigger.EmailBlocked) as refused:
        trigger.lambda_handler(signup_event("alice@example.com"), None)
    assert f"You can use it again from {shown}." in str(refused.value)
