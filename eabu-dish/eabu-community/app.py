"""From our community: business posts from the eabu Facebook group, shown in the app with the member's consent.

An admin copies a member's post by hand (scripts/community.py add, only for members who agreed in
the group's membership question or by answering the announcement) into eabu-community
({zipcode, ID}; counter row ID 100 in zipcode "11111"; TTL expiresAt). They aren't eabu posts:
no account owns them, so the app shows them as their own kind of card ("👥 From our community").

GET /community?zip=&category=        (signed in, read-limited) the active cards within
                                      helpers.nearby_miles(zip), newest first, at most MAX_CARDS.
GET /guest/community?zip=&category=  (public, limited per IP) the same without contactEmail, and with
                                      phone numbers and emails in the text masked (contactHidden: true).
Response: {"Items": [{ID, zipcode, category, businessName, title, description, facebookUrl, website,
           contactEmail, createdAt, distanceMiles, pictures, coverSlot,
           shareUrl}], "Count", "radiusMiles", "placeName"}

POST /community/claim {zipcode, ID}  (signed in) "Is this your business?". If the admin recorded the
member's email (only its SHA-256, claimEmailHash) and it is the caller's verified account email, the
card is theirs at once ({claimed: true}) and leaves the feed. Otherwise the claim is recorded
(claimUserId, claimStatus "requested") and emailed to REPORT_EMAIL, so the admin can check with the
member in the group and run `scripts/community.py approve` ({requested: true}). Either way the
response carries "prefill" {category, title, description, zipcode} for the app's seller post form,
so the member can post it as their own eabu listing at once. Someone else's pending claim: 409
CLAIM_TAKEN. At most CLAIMS_PER_DAY claims per user a UTC day (429 CLAIM_LIMIT).

The consent note and claimEmailHash are never returned. Nothing here logs request bodies or emails.
"""
import json
import logging
import os
import time
from datetime import datetime, timezone
from decimal import Decimal

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from my_utils import helpers, share_links

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

REGION = os.environ.get("REGION_NAME", "us-east-1")
dynamodb = boto3.resource("dynamodb", region_name=REGION)
community = dynamodb.Table(os.environ.get("COMMUNITY_TABLE_NAME", "eabu-community"))
ses = boto3.client("ses", region_name=REGION)

REPORT_EMAIL = os.environ.get("REPORT_EMAIL", "")
SENDER = f"Eabu <{os.environ.get('SENDER_EMAIL', 'eabu@eabu.net')}>"

COUNTER_ZIP, COUNTER_ID = "11111", 100
ACTIVE = "active"
CATEGORIES = ("eat", "live", "move", "lifestyle", "other")
MAX_CARDS = 50
CACHE_SECONDS = 60
CLAIMS_PER_DAY = 5
PUBLIC_FIELDS = ("ID", "zipcode", "category", "businessName", "title", "description", "facebookUrl", "website",
                 "contactEmail", "createdAt", "picture1", "picture2", "picture3", "picture4", "coverSlot")
GUEST_HIDDEN_FIELDS = ("contactEmail",)
# The seller post form's limits (title 25 characters, details 500).
PREFILL_TITLE, PREFILL_DESCRIPTION = 25, 500

_cache = None  # (time loaded, [active cards])


def _decimal(obj):
    if isinstance(obj, Decimal):
        return int(obj) if obj == obj.to_integral_value() else float(obj)
    raise TypeError(type(obj).__name__)


def _json(status, body):
    return helpers._response(status, json.loads(json.dumps(body, default=_decimal)))


def _is_active(item, now):
    if str(item.get("zipcode")) == COUNTER_ZIP or item.get("status") != ACTIVE:
        return False
    expires = item.get("expiresAt")
    return expires is None or int(expires) > now


def _active_cards(force=False):
    """Every active card (the table holds a few hundred rows at most), kept CACHE_SECONDS per container."""
    global _cache
    now = time.time()
    if not force and _cache and now - _cache[0] < CACHE_SECONDS:
        return _cache[1]
    items, kwargs = [], {}
    while True:
        page = community.scan(**kwargs)
        items += page.get("Items", [])
        if "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    cards = [i for i in items if _is_active(i, int(now))]
    _cache = (now, cards)
    return cards


def _public(item, guest):
    out = {k: item[k] for k in PUBLIC_FIELDS if k in item}
    if guest:
        for k in GUEST_HIDDEN_FIELDS:
            out.pop(k, None)
        for k in ("title", "description"):
            if isinstance(out.get(k), str):
                out[k] = share_links.mask_contacts(out[k])
        out["contactHidden"] = True
    return out


def _add_share_links(cards):
    """shareUrl (www.eabu.net/p/c-...) on each card: no sign-in needed to share one."""
    try:
        for card in cards:
            card["shareUrl"] = share_links.community_url(card)
    except (BotoCoreError, ClientError):
        logger.exception("Share links unavailable")  # the cards still show


def list_cards(event):
    query = event.get("queryStringParameters") or {}
    zip_code = helpers._norm_zip(str(query.get("zip") or "").strip()[:10])
    if not zip_code:
        return helpers._response(400, {"msg": "A ZIP or PIN code is required"})
    category = str(query.get("category") or "").strip().lower()
    if category and category not in CATEGORIES:
        return _json(200, {"Items": [], "Count": 0})
    guest = helpers.is_guest_route(event)
    cards = [_public(c, guest) for c in _active_cards() if not category or c.get("category") == category]
    cards = helpers.within_miles(zip_code, cards)
    cards.sort(key=lambda c: (str(c.get("createdAt", "")), int(c.get("ID", 0))), reverse=True)
    cards = cards[:MAX_CARDS]
    helpers.attach_picture_urls(cards, helpers.COMMUNITY_PICTURE_CATEGORY)
    for card in cards:
        for slot in helpers.PICTURE_SLOTS:
            card.pop(f"picture{slot}", None)
    _add_share_links(cards)
    return _json(200, {"Items": cards, "Count": len(cards),
                       "radiusMiles": round(helpers.nearby_miles(zip_code), 2),
                       "placeName": helpers.place_name(zip_code)})


def _prefill(item):
    return {
        "category": item.get("category", ""),
        "title": str(item.get("title") or item.get("businessName") or "")[:PREFILL_TITLE],
        "description": str(item.get("description") or "")[:PREFILL_DESCRIPTION],
        "zipcode": str(item.get("zipcode", "")),
    }


def _over_claim_limit(user_id, now):
    day = now.strftime("%Y-%m-%d")
    try:
        res = helpers._rate_limit_table().update_item(
            Key={"key": f"claim#{str(user_id).lower()}#{day}"},
            UpdateExpression="ADD n :one SET expiresAt = if_not_exists(expiresAt, :exp)",
            ExpressionAttributeValues={":one": 1, ":exp": int(now.timestamp()) + 2 * 86400},
            ReturnValues="UPDATED_NEW")
        return int(res["Attributes"]["n"]) > CLAIMS_PER_DAY
    except (BotoCoreError, ClientError):
        logger.warning("Claim limit check failed")
        return False  # fail open: the admin checks every claim anyway


def _email_admin(item, user_id):
    if not REPORT_EMAIL:
        return
    lines = [
        f"{user_id} says this community listing is their business:",
        f"  {item.get('businessName') or ''} - {item.get('title') or ''}",
        f"  ZIP {item['zipcode']}, ID {item['ID']}",
        "",
        "Check with the member in the Facebook group (or by email) that this account is theirs, then:",
        f"  python3 scripts/community.py approve {item['zipcode']} {item['ID']} --yes",
        "or, if it isn't theirs:",
        f"  python3 scripts/community.py reject {item['zipcode']} {item['ID']} --yes",
    ]
    try:
        ses.send_email(
            Source=SENDER,
            Destination={"ToAddresses": [REPORT_EMAIL]},
            Message={"Subject": {"Data": "eabu: community listing claim"},
                     "Body": {"Text": {"Data": "\n".join(lines)}}})
    except (BotoCoreError, ClientError):
        logger.exception("Claim saved but the email failed")


def claim(event):
    denied = helpers.require_authenticated(event)
    if denied:
        return denied
    caller = helpers.get_caller_id(event)
    if not caller:
        return helpers._response(401, {"msg": "Unauthorized"})
    try:
        body = helpers._parse_body(event)
        zip_code = str(body.get("zipcode") or "").strip()[:10]
        item_id = int(body.get("ID"))
    except (ValueError, TypeError):
        return helpers._response(400, {"msg": "zipcode and ID are required"})
    if not zip_code or zip_code == COUNTER_ZIP:
        return helpers._response(400, {"msg": "zipcode and ID are required"})

    now = datetime.now(timezone.utc)
    try:
        item = community.get_item(Key={"zipcode": zip_code, "ID": item_id}).get("Item")
    except (BotoCoreError, ClientError):
        logger.exception("Could not read the community card")
        return helpers._response(500, {"msg": "Something went wrong. Please try again."})
    if not item or not _is_active(item, int(now.timestamp())):
        return helpers._response(404, {"msg": "This listing is no longer on eabu.", "code": "NOT_FOUND"})
    holder = item.get("claimUserId")
    if holder and str(holder) != caller:
        return helpers._response(409, {
            "msg": f"Someone has already asked to claim this listing. If it's your business, email us at "
                   f"{helpers.CONTACT_EMAIL}.",
            "code": "CLAIM_TAKEN", "contactEmail": helpers.CONTACT_EMAIL})
    if not holder and _over_claim_limit(caller, now):
        return helpers._response(429, {"msg": "You've sent a lot of claims today. Please try again tomorrow.",
                                       "code": "CLAIM_LIMIT"})

    account_email = helpers.get_caller_email(event)
    matches = bool(item.get("claimEmailHash")) and bool(account_email) \
        and helpers.is_account_email(event, account_email) \
        and helpers.email_hash(account_email) == item["claimEmailHash"]
    values = {":u": caller, ":at": now.isoformat(), ":s": "approved" if matches else "requested"}
    kwargs = {
        "Key": {"zipcode": zip_code, "ID": item_id},
        "UpdateExpression": "SET claimUserId = :u, claimedAt = :at, claimStatus = :s",
        "ConditionExpression": "attribute_not_exists(claimUserId) OR claimUserId = :u",
        "ExpressionAttributeValues": values,
    }
    if matches:  # their own email: the card is theirs now and leaves the feed
        kwargs["UpdateExpression"] += ", #st = :claimed"
        kwargs["ExpressionAttributeNames"] = {"#st": "status"}
        values[":claimed"] = "claimed"
    try:
        community.update_item(**kwargs)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return helpers._response(409, {"msg": "Someone has already asked to claim this listing.",
                                           "code": "CLAIM_TAKEN", "contactEmail": helpers.CONTACT_EMAIL})
        logger.exception("Could not save the claim")
        return helpers._response(500, {"msg": "Something went wrong. Please try again."})
    except BotoCoreError:
        logger.exception("Could not save the claim")
        return helpers._response(500, {"msg": "Something went wrong. Please try again."})

    global _cache
    _cache = None
    logger.info("Community claim %s for %s/%s", values[":s"], zip_code, item_id)
    if matches:
        return _json(200, {"claimed": True, "prefill": _prefill(item)})
    if not holder:
        _email_admin(item, caller)
    return _json(200, {"requested": True, "prefill": _prefill(item)})


@helpers.cors
def lambda_handler(event, context):
    method = (event.get("httpMethod") or "").upper()
    resource = str(event.get("resource") or "")
    if method == "POST" and resource == "/community/claim":
        return claim(event)
    if method == "GET" and resource in ("/community", "/guest/community"):
        return _read(event, context)
    return helpers._response(404, {"msg": "Not found"})


@helpers.rate_limited
def _read(event, context):
    return list_cards(event)
