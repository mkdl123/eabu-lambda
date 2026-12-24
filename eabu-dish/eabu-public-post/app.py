"""Shareable web pages for posts (www.eabu.net/p/<token>).

POST /share-link                 (signed in)  {"kind": "seller"|"buyer", "category", "zipcode", "ID"}
    Returns {"url": "https://www.eabu.net/p/<token>"} for a post that exists. The token is
    signed (HMAC, secret in SSM), so only posts someone chose to share get a web page;
    post IDs are sequential and could otherwise be stepped through.
GET  /public-post/{token}        (no sign-in: the website's preview function calls it)
    The post's safe fields only: kind, category, title, a short description, ZIP, date and
    a short-lived link to the first listing picture. Never the phone, email, address,
    location or User Id. A community card (kind "community") has its whole text, phone numbers
    and emails masked, and the business name; its link comes with the card (shareUrl), so guests
    can share it without signing in. 404 once the post is gone (deleted, removed or expired).
"""
import hmac
import logging
import os
import re
import time

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from my_utils import helpers, share_links

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

REGION = os.environ.get("REGION_NAME", "us-east-1")
DESC_MAX = 300
KINDS = {"seller": ("s", "PROVIDER"), "buyer": ("b", "CONSUMER")}
COMMUNITY = "community"  # "From our community" cards: eabu-community puts the link on each card
KIND_BY_CODE = {"c": COMMUNITY, **{code: kind for kind, (code, _) in KINDS.items()}}
CATEGORY_LABEL = {"eat": "Food", "live": "Household", "move": "Transport", "lifestyle": "Lifestyle", "other": "Other"}
ZIP_RE = re.compile(r"^[A-Za-z0-9]{1,10}$")
TOKEN_RE = re.compile(r"^([sbc])-(eat|live|move|lifestyle|other)-([A-Za-z0-9]{1,10})-([0-9]{1,12})-([0-9a-f]{20})$")

dynamodb = boto3.resource("dynamodb", region_name=REGION)
s3 = boto3.client("s3", region_name=REGION)


def _table(kind, category):
    if kind == COMMUNITY:
        return dynamodb.Table(os.environ.get("COMMUNITY_TABLE_NAME", "eabu-community"))
    role = KINDS[kind][1]
    return dynamodb.Table(os.environ.get(f"{category.upper()}_{role}_TABLE_NAME", f"eabu-{category}-{role.lower()}"))


def _live_post(kind, category, zipcode, item_id):
    """The post row, or None when it doesn't exist or has expired (TTL can lag a day or two)."""
    item = _table(kind, category).get_item(Key={"zipcode": zipcode, "ID": item_id}).get("Item")
    if not item or int(item.get("expiresAt") or 0) and int(item["expiresAt"]) < time.time():
        return None
    if kind == COMMUNITY and item.get("status") != "active":  # claimed or taken down
        return None
    return item


def _short(text):
    t = " ".join(str(text or "").split())
    return t if len(t) <= DESC_MAX else t[:DESC_MAX - 1].rstrip() + "…"


def _share_link(event):
    denied = helpers.require_authenticated(event)
    if denied:
        return denied
    try:
        payload = helpers._parse_body(event)
    except ValueError:
        return helpers._response(400, {"msg": "Invalid JSON"})
    kind, category = payload.get("kind"), payload.get("category")
    zipcode = str(payload.get("zipcode") or "").strip()
    try:
        item_id = int(payload.get("ID"))
    except (TypeError, ValueError):
        item_id = None
    if kind == "buyer" and category == "other":  # Something else has seller posts only
        category = None
    if kind not in KINDS or category not in CATEGORY_LABEL or not ZIP_RE.match(zipcode) or not item_id or item_id <= 0:
        return helpers._response(400, {"msg": "kind, category, zipcode and ID are required"})
    if item_id == 100:  # the counter row, not a post
        return helpers._response(404, {"msg": "Post not found"})
    if _live_post(kind, category, zipcode, item_id) is None:
        return helpers._response(404, {"msg": "Post not found"})
    return helpers._response(200, {"url": share_links.url(KINDS[kind][0], category, zipcode, item_id)})


def _public_post(event):
    token = str((event.get("pathParameters") or {}).get("token") or "")
    m = TOKEN_RE.match(token)
    if not m:
        return helpers._response(404, {"msg": "Post not found"})
    code, category, zipcode, item_id, sig = m.groups()
    if not hmac.compare_digest(sig, share_links.sign(code, category, zipcode, int(item_id))):
        return helpers._response(404, {"msg": "Post not found"})
    kind = KIND_BY_CODE[code]
    item = _live_post(kind, category, zipcode, int(item_id))
    if item is None or int(item_id) == 100:
        return helpers._response(404, {"msg": "Post not found"})
    body = {"kind": kind, "category": category, "categoryLabel": CATEGORY_LABEL[category],
            "title": _short(item.get("title"))[:120], "description": _short(item.get("description")),
            "zipcode": zipcode, "createdAt": str(item.get("createdAt") or "")[:10], "picture": None}
    if kind == COMMUNITY:  # the whole post, so the member it belongs to can check it
        body["title"] = share_links.mask_contacts(body["title"])
        body["businessName"] = share_links.mask_contacts(_short(item.get("businessName")))
        body["description"] = share_links.mask_contacts(str(item.get("description") or ""))
    if kind != "buyer":
        slot = helpers.cover_slot(item)  # the cover picture (first picture if none is marked)
        if slot:
            body["picture"] = s3.generate_presigned_url(
                "get_object", ExpiresIn=600,
                Params={"Bucket": os.environ.get("IDENTITY_BUCKET_NAME", "eabu-identity-pictures"),
                        "Key": helpers.listing_picture_key(
                            helpers.COMMUNITY_PICTURE_CATEGORY if kind == COMMUNITY else category, item_id, slot)})
    return helpers._response(200, body)


@helpers.cors
def lambda_handler(event, context):
    method = (event.get("httpMethod") or "").upper()
    try:
        if method == "POST":
            return _share_link(event)
        if method == "GET":
            return _public_post(event)
    except (BotoCoreError, ClientError):
        logger.exception("Share link / public post failed")
        return helpers._response(500, {"msg": "Something went wrong, please try again"})
    return helpers._response(405, {"msg": "Method Not Allowed"})
