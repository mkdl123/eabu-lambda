import os
import json
import base64
import functools
import hashlib
import math
import re
import logging
from datetime import datetime, timedelta, timezone
import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError, ClientError

from my_utils import content_filter

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Longest value accepted for each client-supplied field.
FIELD_LIMITS = {
    "zipcode": 10, "zip": 10, "userId": 128, "pUserId": 128, "cUserId": 128,
    "title": 200, "description": 5000, "offerDescription": 5000, "message": 5000,
    "phone": 32, "phoneNumber": 32, "email": 254, "price": 32, "unit": 40, "serviceType": 100,
    "latitude": 32, "longitude": 32, "address": 200, "addressLat": 32, "addressLng": 32,
}
COORDINATE_FIELDS = ("latitude", "longitude")
# Where the poster's optional address is (looked up by the app). Unlike latitude/longitude
# (the poster's phone), these are never rounded: the poster chose to publish the address.
ADDRESS_COORDINATE_FIELDS = ("addressLat", "addressLng")
MAX_NUMBER_LENGTH = 32  # DynamoDB numbers hold 38 digits at most

def _parse_body(event) -> dict:
    body = event.get("body")
    if body is None:
        raise ValueError("Missing request body")

    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8")

    if isinstance(body, str):
        try:
            body = json.loads(body)
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid JSON body: {e}") from e

    if isinstance(body, dict):
        return body

    raise ValueError("Request body must be a JSON object")

def _validate_payload(payload: dict, REQUIRED_FIELDS):
    missing = [k for k in REQUIRED_FIELDS if k not in payload]
    if missing:
        raise ValueError(f"Missing required field(s): {', '.join(missing)}")
    _validate_fields(payload)
    _validate_content(payload)


EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")


def seller_contact(payload: dict, phone_key: str = "phone", email_key: str = "email"):
    """A seller's (phone, email): either may be left out, but not both (stripped strings)."""
    phone = str(payload.get(phone_key) or "").strip()
    email = str(payload.get(email_key) or "").strip()
    if not phone and not email:
        raise ValueError("Enter a phone number or an email address, so buyers can reach you")
    if email and not EMAIL_RE.match(email):
        raise ValueError("Enter a valid email address")
    return phone, email


# Verified seller email (2026-12-01). Sellers and advertisers give one email, verified, and no
# phone: an unchecked phone or email could be someone else's. CONTACT_VERIFY_MODE "off" keeps the
# old rule (a phone or an email, unchecked) while older app builds are in use; "enforce" requires a
# verified email and drops any phone. Verified means the caller's account email (confirmed with a
# code at sign-up), or one confirmed with a code through POST /verify-email, whose SHA-256 (never
# the address) is kept in VERIFIED_EMAILS_FIELD on the caller's eabu-post-credits row.
VERIFIED_EMAILS_FIELD = "verifiedEmails"
EMAIL_NOT_VERIFIED_MESSAGE = ("Please verify your email address first. If you don't see a Verify step, "
                              "update eabu to the latest version.")


def contact_verify_enforced() -> bool:
    return os.environ.get("CONTACT_VERIFY_MODE", "off").strip().lower() == "enforce"


def _claims(event) -> dict:
    authorizer = ((event or {}).get("requestContext") or {}).get("authorizer") or {}
    return authorizer.get("claims") or (authorizer.get("jwt") or {}).get("claims") or {}


def is_account_email(event, email) -> bool:
    """True if email is the caller's own account email (verified at sign-up)."""
    claims = _claims(event)
    account = str(claims.get("email") or "").strip().lower()
    if str(claims.get("email_verified", "true")).lower() == "false":
        return False
    return bool(account) and account == str(email or "").strip().lower()


def email_verified_for(event, user_id, email) -> bool:
    """True if the caller may use email as their contact: their account email or one they verified."""
    if is_account_email(event, email):
        return True
    if not user_id:
        return False
    try:
        row = post_credits_table().get_item(
            Key={"userId": str(user_id)}, ProjectionExpression=VERIFIED_EMAILS_FIELD).get("Item") or {}
    except (BotoCoreError, ClientError):
        logger.exception("Could not read verified emails")
        return False
    return email_hash(email) in (row.get(VERIFIED_EMAILS_FIELD) or set())


def checked_seller_contact(event, payload: dict, user_id, phone_key: str = "phone", email_key: str = "email"):
    """(phone, email, None) for a seller post, offer or ad, or (None, None, 400 response).

    Call it after the caller is authorized as user_id. Enforced: the email is required and must be
    verified for user_id, and the phone is dropped (""). Off: the old phone-or-email rule.
    """
    if not contact_verify_enforced():
        try:
            phone, email = seller_contact(payload, phone_key, email_key)
        except ValueError as ve:
            return None, None, _response(400, {"msg": str(ve)})
        return phone, email, None
    email = str(payload.get(email_key) or "").strip()
    if not email:
        return None, None, _response(400, {"msg": "Enter your email address, so buyers can reach you",
                                           "code": "EMAIL_REQUIRED"})
    if not EMAIL_RE.match(email):
        return None, None, _response(400, {"msg": "Enter a valid email address"})
    if not email_verified_for(event, user_id, email):
        return None, None, _response(400, {"msg": EMAIL_NOT_VERIFIED_MESSAGE, "code": "EMAIL_NOT_VERIFIED"})
    return "", email, None


def _validate_content(payload: dict):
    """Reject sexual or adult words in any user-visible text (see content_filter)."""
    field = content_filter.blocked_text_field(payload)
    if field:
        # The message names the field, never the matched word, so it's safe to log.
        raise ValueError(content_filter.blocked_text_message(field))


def _validate_fields(payload: dict):
    """Reject values that are too long, or of a type DynamoDB can't store (floats, lists...)."""
    for field, limit in FIELD_LIMITS.items():
        value = payload.get(field)
        if value is None:
            continue
        numeric = field in COORDINATE_FIELDS or field in ADDRESS_COORDINATE_FIELDS
        allowed = (str, int, float) if numeric else (str, int)
        if isinstance(value, bool) or not isinstance(value, allowed):
            raise ValueError(f"{field} has an invalid type")
        if len(str(value)) > (limit if isinstance(value, str) else MAX_NUMBER_LENGTH):
            raise ValueError(f"{field} is too long (max {limit} characters)")


def _response(status: int, body: dict):
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
        },
        "body": json.dumps(body),
    }

def cors(handler):
    """Add the CORS header to every response of a handler that builds its own responses."""
    @functools.wraps(handler)
    def wrapper(event, context):
        response = handler(event, context)
        response.setdefault("headers", {}).setdefault("Access-Control-Allow-Origin", "*")
        return response
    return wrapper


# ---------------------------------------------------------------------------
# Per-user read limit (anti-scraping)
#
# The read routes that show other people's posts and profiles (category lists, Home feed,
# Discovered, profiles, ratings, ads) count each signed-in caller's requests per UTC hour in
# the eabu-rate-limit table (key "<userId>#<yyyymmddhh>", TTL expiresAt). Past
# READ_LIMIT_PER_HOUR the caller gets 429 RATE_LIMITED until the next hour. Guests (the public
# /guest/... routes) are counted per IP address instead ("ip#<address>#<hour>"). A real user never
# gets near it; a script copying the feed is stopped quickly. If the counter can't be updated
# the request goes through (never break the app over the limiter).
# ---------------------------------------------------------------------------
_rate_table = None


def _rate_limit_table():
    global _rate_table
    if _rate_table is None:
        _rate_table = boto3.resource("dynamodb", region_name=os.environ.get("REGION_NAME", "us-east-1")).Table(
            os.environ.get("RATE_LIMIT_TABLE_NAME", "eabu-rate-limit"))
    return _rate_table


def _int_env(name, default) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


def read_limit_per_hour() -> int:
    return _int_env("READ_LIMIT_PER_HOUR", 600)


def guest_limit_per_hour() -> int:
    """Reads per IP address per hour on the guest routes (no account to count against). Higher
    than the per-user limit because phone carriers put many people behind one address."""
    return _int_env("GUEST_LIMIT_PER_HOUR", 1200)


def is_guest_route(event) -> bool:
    """True for the public /guest/... routes (browsing before sign-up; no Cognito authorizer)."""
    return str((event or {}).get("resource") or "").startswith("/guest/")


def source_ip(event):
    return (((event or {}).get("requestContext") or {}).get("identity") or {}).get("sourceIp") or ""


def over_read_limit(user_id, now=None, limit=None) -> bool:
    """Count one read for user_id this hour; True once they're past the hourly limit."""
    if not user_id:
        return False
    now = now or datetime.now(timezone.utc)
    hour = now.strftime("%Y%m%d%H")
    try:
        res = _rate_limit_table().update_item(
            Key={"key": f"{str(user_id).lower()}#{hour}"},
            UpdateExpression="ADD n :one SET expiresAt = if_not_exists(expiresAt, :exp)",
            ExpressionAttributeValues={":one": 1, ":exp": int(now.timestamp()) + 2 * 3600},
            ReturnValues="UPDATED_NEW",
        )
        return int(res["Attributes"]["n"]) > (limit or read_limit_per_hour())
    except Exception:  # noqa: BLE001 - fail open, never block real users over the limiter
        logger.warning("Read limit check failed")
        return False


def rate_limited(handler):
    """Answer 429 RATE_LIMITED when the signed-in caller (or, on a guest route, the caller's IP
    address) is past their hourly read limit."""
    @functools.wraps(handler)
    def wrapper(event, context):
        caller = get_caller_id(event)
        if caller:
            over = over_read_limit(caller)
        elif is_guest_route(event) and source_ip(event):
            over = over_read_limit(f"ip#{source_ip(event)}", limit=guest_limit_per_hour())
        else:
            over = False
        if over:
            logger.info("Read limit reached")
            return _response(429, {"error": "Too many requests. Please try again later.",
                                   "code": "RATE_LIMITED"})
        return handler(event, context)
    return wrapper


# ---------------------------------------------------------------------------
# App opens per ZIP / PIN (scripts/opens.py reads them). Counted when Home loads its first feed
# page. One row per UTC day and postal code in the eabu-rate-limit table:
#   key "opens#YYYY-MM-DD#<zip>": guestOpens/userOpens (loads) and guestPeople/userPeople
#   (different callers that day). Kept OPENS_KEEP_DAYS.
# "People" is counted with a marker row per caller, keyed by a hash of day + caller (the User Id,
# or the IP address for a guest) that deletes itself after 2 days. No User Id, IP address or
# position is stored, only the postal code the app was already sending. Never fails the request.
# ---------------------------------------------------------------------------
OPENS_KEEP_DAYS = 400


def count_open(event, zip_code, now=None):
    z = _norm_zip(zip_code)
    if not z:
        return
    now = now or datetime.now(timezone.utc)
    day, ts = now.strftime("%Y-%m-%d"), int(now.timestamp())
    caller = get_caller_id(event)
    who = "user" if caller else "guest"
    ident = str(caller).lower() if caller else source_ip(event)
    try:
        table = _rate_limit_table()
        new_person = False
        if ident:
            digest = hashlib.sha256(f"{day}|{who}|{ident}".encode()).hexdigest()[:24]
            try:
                table.update_item(
                    Key={"key": f"opener#{day}#{z}#{digest}"},
                    UpdateExpression="SET expiresAt = :exp",
                    ConditionExpression="attribute_not_exists(#k)",
                    ExpressionAttributeNames={"#k": "key"},
                    ExpressionAttributeValues={":exp": ts + 2 * 86400})
                new_person = True
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
        add = f"{who}Opens :one" + (f", {who}People :one" if new_person else "")
        table.update_item(
            Key={"key": f"opens#{day}#{z}"},
            UpdateExpression=f"ADD {add} SET #d = :day, zip = :zip, country = :c, "
                             "expiresAt = if_not_exists(expiresAt, :exp)",
            ExpressionAttributeNames={"#d": "day"},
            ExpressionAttributeValues={":one": 1, ":day": day, ":zip": z, ":c": country_of_zip(z),
                                       ":exp": ts + OPENS_KEEP_DAYS * 86400})
    except Exception:  # noqa: BLE001 - a counter must never break the feed
        logger.warning("Open count failed")


# ---------------------------------------------------------------------------
# Authentication / authorization
#
# The caller's identity comes ONLY from the Cognito claims that API Gateway
# places in event["requestContext"] after its Cognito authorizer has verified
# the token. Clients cannot forge requestContext. Never trust a userId that
# arrives in the body, path or query string without comparing it to this.
#
# AUTH_MODE:
#   "off"     - allow requests as before, but log every request that
#               WOULD be rejected. Use this while rolling the authorizer out.
#   "enforce" - (default if unset) reject unauthenticated (401) and mismatched (403) requests.
# AUTH_USER_ID_CLAIM: which Cognito claim equals the app's userId ("sub" by
#   default; use "cognito:username" if the app stores the username).
# ---------------------------------------------------------------------------

def auth_enforced() -> bool:
    return os.environ.get("AUTH_MODE", "enforce").strip().lower() == "enforce"


def get_caller_id(event):
    """Return the authenticated caller's user id, or None if unauthenticated."""
    rc = (event or {}).get("requestContext") or {}
    authorizer = rc.get("authorizer") or {}
    # REST API Cognito authorizer -> authorizer.claims; HTTP API JWT authorizer -> authorizer.jwt.claims
    claims = authorizer.get("claims") or (authorizer.get("jwt") or {}).get("claims") or {}
    value = claims.get(os.environ.get("AUTH_USER_ID_CLAIM", "sub"))
    return str(value) if value else None


def get_caller_email(event):
    """The signed-in caller's account email from the verified Cognito ID token, or None."""
    authorizer = ((event or {}).get("requestContext") or {}).get("authorizer") or {}
    claims = authorizer.get("claims") or (authorizer.get("jwt") or {}).get("claims") or {}
    value = claims.get("email")
    return str(value) if value else None


def require_authenticated(event):
    """Return None if the caller is signed in (or auth is not enforced), else a 401 response."""
    if get_caller_id(event) is not None:
        return None
    if not auth_enforced():
        logger.warning("AUTH not enforced: would reject unauthenticated request to %s", (event or {}).get("resource"))
        return None
    return _response(401, {"msg": "Unauthorized"})


def authorize_user(event, claimed_user_id):
    """
    Ensure the user id the client claims to act as is the authenticated caller.
    Return None if allowed, otherwise a 401/403 response to return immediately.
    """
    caller = get_caller_id(event)
    if caller is not None and claimed_user_id is not None and str(claimed_user_id) == caller:
        return None
    if not auth_enforced():
        logger.warning(
            "AUTH not enforced: would reject request to %s (caller=%s, claimed=%s)",
            (event or {}).get("resource"), caller, claimed_user_id,
        )
        return None
    if caller is None:
        return _response(401, {"msg": "Unauthorized"})
    return _response(403, {"msg": "Forbidden"})


def is_owner(event, user_id) -> bool:
    """True if the caller owns user_id. Always True while auth is not enforced."""
    caller = get_caller_id(event)
    if caller is not None and user_id is not None and str(user_id) == caller:
        return True
    return not auth_enforced()


# Listing fields anyone signed in may see on a seller's profile. Everything else
# (phone, exact coordinates, interested_by, ...) is for the owner only.
PUBLIC_LISTING_FIELDS = ("ID", "zipcode", "userId", "title", "description",
                         "address", "addressLat", "addressLng", "picture1", "picture2", "picture3", "picture4", "pictures",
                         "coverSlot", "totalstars", "ratingscount", "createdAt")


# Sellers may add up to four pictures to each service listing. They live in the
# (private) picture bucket at listings/{category}/{ID}/{slot}.jpg, and the listing
# row records each one as picture1..picture4 = upload time.
LISTING_CATEGORIES = ("eat", "live", "move", "lifestyle", "other")
PICTURE_SLOTS = ("1", "2", "3", "4")
PICTURE_URL_SECONDS = 3600
_s3_client = None


# Ads (category "ad") may have up to four pictures too, at ads/{ID}/{slot}.jpg: outside listings/,
# whose pictures the bucket deletes after 60 days, because ads can run longer.
AD_PICTURE_CATEGORY = "ad"
# "From our community" cards (eabu-community, added by an admin from the Facebook group with the
# member's consent) keep theirs at community/{ID}/{slot}.jpg (scripts/community.py uploads them).
COMMUNITY_PICTURE_CATEGORY = "community"


def listing_picture_key(category: str, item_id, slot: str) -> str:
    if category == AD_PICTURE_CATEGORY:
        return f"ads/{int(item_id)}/{slot}.jpg"
    if category == COMMUNITY_PICTURE_CATEGORY:
        return f"community/{int(item_id)}/{slot}.jpg"
    return f"listings/{category}/{int(item_id)}/{slot}.jpg"


# The seller (or advertiser) may mark one picture as the cover: it is shown large when the post
# is opened, as the Home card thumbnail and in share previews. The row keeps coverSlot ("1"-"4");
# without one, or once that picture is deleted, the first remaining picture is the cover.
COVER_FIELD = "coverSlot"


def cover_slot(item):
    """The slot of the item's cover picture, or None when it has no pictures."""
    slots = [slot for slot in PICTURE_SLOTS if item.get(f"picture{slot}")]
    if not slots:
        return None
    chosen = str(item.get(COVER_FIELD) or "")
    return chosen if chosen in slots else slots[0]


def picture_slots_cover_first(item):
    """Slots that have a picture, the cover first, then the others in slot order."""
    cover = cover_slot(item)
    if cover is None:
        return []
    return [cover] + [slot for slot in PICTURE_SLOTS if slot != cover and item.get(f"picture{slot}")]


def attach_picture_urls(items, category: str):
    """Add "pictures": [{"slot", "url", "cover"}] (short-lived links) to listings that have pictures.

    The cover picture comes first (so app builds that show the first picture show the cover) and
    item["coverSlot"] is set to it.
    """
    global _s3_client
    bucket = os.environ.get("IDENTITY_BUCKET_NAME", "eabu-identity-pictures")
    for item in items:
        slots = picture_slots_cover_first(item)
        if not slots or "ID" not in item:
            item.pop(COVER_FIELD, None)
            continue
        item[COVER_FIELD] = slots[0]
        if _s3_client is None:
            _s3_client = boto3.client("s3", region_name=os.environ.get("REGION_NAME", "us-east-1"))
        try:
            item["pictures"] = [{
                "slot": slot,
                "cover": slot == slots[0],
                "url": _s3_client.generate_presigned_url(
                    "get_object",
                    Params={"Bucket": bucket, "Key": listing_picture_key(category, item["ID"], slot)},
                    ExpiresIn=PICTURE_URL_SECONDS),
            } for slot in slots]
        except (BotoCoreError, ClientError, TypeError, ValueError):
            logger.exception("Could not sign listing picture links")
    return items


def refresh_listing_pictures(item, category: str):
    """Restart the expiry clock on a listing's pictures after a repost.

    The bucket deletes listings/ objects POST_TTL_DAYS after they were last written (S3
    lifecycle), matching the listing's own expiry. Copying a picture onto itself counts as a
    write, so a reposted listing keeps its pictures. Failures are logged, not raised: the
    repost itself has already succeeded."""
    global _s3_client
    bucket = os.environ.get("IDENTITY_BUCKET_NAME", "eabu-identity-pictures")
    for slot in PICTURE_SLOTS:
        if not item.get(f"picture{slot}") or "ID" not in item:
            continue
        if _s3_client is None:
            _s3_client = boto3.client("s3", region_name=os.environ.get("REGION_NAME", "us-east-1"))
        key = listing_picture_key(category, item["ID"], slot)
        try:
            _s3_client.copy_object(Bucket=bucket, Key=key, CopySource={"Bucket": bucket, "Key": key},
                                   MetadataDirective="REPLACE", ContentType="image/jpeg")
        except (BotoCoreError, ClientError, TypeError, ValueError):
            logger.exception("Could not refresh a listing picture")


# Posts in the 8 consumer/provider tables carry expiresAt (epoch seconds); DynamoDB TTL
# deletes them that long after they were created or last reposted, and the picture bucket's
# lifecycle rule deletes listings/ pictures on the same schedule.
POST_TTL_DAYS = 60

# After an account is deleted its email can't be used to sign up again for this long.
# The block stores only a SHA-256 of the normalised email, never the address itself.
EMAIL_BLOCK_DAYS = 30


def email_hash(email: str) -> str:
    return hashlib.sha256(str(email).strip().lower().encode("utf-8")).hexdigest()


def post_expires_at(now=None) -> int:
    now = now or datetime.now(timezone.utc)
    return int(now.timestamp()) + POST_TTL_DAYS * 86400


# A seller may post this many services in any 30 days, in total across all categories.
# Nothing is for sale: the app doesn't show the number until someone reaches it, and then
# says when they can post again and to email CONTACT_EMAIL for more (an admin can raise one
# account's limit with `scripts/moderate.py set-limit`). The server enforces it.
POST_LIMIT = 15
POST_LIMIT_DAYS = 30
POST_LIMIT_TIMEZONE = "America/New_York"  # also the day boundary eabu-discovered uses
# Shown to people; a Google Workspace alias of admin@eabu.net, so that address stays private.
CONTACT_EMAIL = os.environ.get("CONTACT_EMAIL", "contact@eabu.net")


def days_ago_cutoff(days: int, now=None) -> str:
    """createdAt values at or after this string are from the last `days` days.

    createdAt is UTC (ISO 8601, with or without "+00:00"), so the cutoff is given in UTC
    and the strings compare correctly."""
    return ((now or datetime.now(timezone.utc)) - timedelta(days=days)).isoformat()


def post_limit_cutoff(now=None) -> str:
    """Posts created at or after this count toward the limit (the last POST_LIMIT_DAYS days)."""
    return days_ago_cutoff(POST_LIMIT_DAYS, now)


def _parse_created(value):
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def next_post_at(created: list, limit: int, now=None):
    """When the user can post again: the moment enough of the posts in the window turn
    POST_LIMIT_DAYS old to bring them under `limit`. None if they can post now."""
    times = sorted(t for t in (_parse_created(c) for c in created) if t)
    over = len(times) - limit
    if over < 0:
        return None
    if over >= len(times):  # a limit of 0 (set by hand): no post ever frees a slot
        return (now or datetime.now(timezone.utc)) + timedelta(days=POST_LIMIT_DAYS)
    return times[over] + timedelta(days=POST_LIMIT_DAYS)


def days_until(when, now=None) -> int:
    """Whole days until `when`, rounded up, at least 1."""
    seconds = (when - (now or datetime.now(timezone.utc))).total_seconds()
    return max(1, int(-(-seconds // 86400)))


# The seller post tables; together they hold everything that counts toward the free posts.
PROVIDER_TABLE_ENV = {
    "eat": ("EAT_PROVIDER_TABLE_NAME", "eabu-eat-provider"),
    "live": ("LIVE_PROVIDER_TABLE_NAME", "eabu-live-provider"),
    "move": ("MOVE_PROVIDER_TABLE_NAME", "eabu-move-provider"),
    "lifestyle": ("LIFESTYLE_PROVIDER_TABLE_NAME", "eabu-lifestyle-provider"),
    "other": ("OTHER_PROVIDER_TABLE_NAME", "eabu-other-provider"),  # Something else (2.7.2), sellers only
}
_provider_tables = {}


def provider_tables() -> dict:
    """{category: Table} for the five seller post tables (created once per container)."""
    if not _provider_tables:
        ddb = boto3.resource("dynamodb", region_name=os.environ.get("REGION_NAME", "us-east-1"))
        for category, (env, default) in PROVIDER_TABLE_ENV.items():
            _provider_tables[category] = ddb.Table(os.environ.get(env, default))
    return _provider_tables


def recent_posts_created(user_id: str) -> dict:
    """createdAt of each of the user's posts in the last POST_LIMIT_DAYS days, per category,
    e.g. {"eat": ["2026-11-20T...", ...], "live": [], ...}."""
    return {category: _recent_created(t, user_id) for category, t in provider_tables().items()}


def monthly_post_counts(user_id: str) -> dict:
    """Posts in the last POST_LIMIT_DAYS days per category, e.g. {"eat": 3, "live": 0, ...}."""
    return {category: len(c) for category, c in recent_posts_created(user_id).items()}


def _recent_created(table, user_id: str) -> list:
    """createdAt of the user's listings in this table from the last POST_LIMIT_DAYS days."""
    from boto3.dynamodb.conditions import Attr
    kwargs = {
        "IndexName": "userId-index",
        "KeyConditionExpression": Key("userId").eq(str(user_id)),
        "FilterExpression": Attr("createdAt").gte(post_limit_cutoff()),
        "ProjectionExpression": "createdAt",
    }
    created = []
    while True:
        page = table.query(**kwargs)
        created += [str(i.get("createdAt", "")) for i in page.get("Items", [])]
        if "LastEvaluatedKey" not in page:
            return created
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def recent_post_count(table, user_id: str) -> int:
    """How many listings this user created in the table in the last POST_LIMIT_DAYS days."""
    return len(_recent_created(table, user_id))


def post_limit_status(user_id: str, now=None) -> dict:
    """For GET /post-credits and the 429: {limit, used, used per category, canPost (counting
    leftover extra posts), nextPostOn / daysUntilNextPost when the free posts are used up}."""
    created = recent_posts_created(user_id)
    limit = free_post_limit(user_id)
    every = [c for cs in created.values() for c in cs]
    balance = post_credit_balance(user_id)
    status = {"freeLimit": limit, "used": {k: len(v) for k, v in created.items()},
              "usedTotal": len(every), "balance": balance, "contactEmail": CONTACT_EMAIL}
    when = next_post_at(every, limit, now)
    status["canPost"] = when is None or balance > 0
    if when is not None:
        status["nextPostOn"] = when.date().isoformat()
        status["daysUntilNextPost"] = days_until(when, now)
    return status


def post_limit_message(limit: int, days: int) -> str:
    return (f"You've already submitted {limit} posts in the last {POST_LIMIT_DAYS} days. "
            f"Please contact us at {CONTACT_EMAIL} if you need to post more; otherwise you can "
            f"post again in {days} day{'' if days == 1 else 's'}.")


def post_limit_reached(table, user_id: str):
    """None while the user may still post here, else a 429 response."""
    return post_allowance(table, user_id)[0]


# Extra posts: a seller past the limit spends one per post when they have any. They come
# from invites (until 2026-11-30) and from packs bought before 2.5 (the $0.99 consumable
# `net.eabu.app.posts15`, no longer offered; older app builds can still buy it, and Apple's
# rules say paid credits must not expire, so they keep working). One row per user
# {userId, balance}; each credited Apple transaction is also stored ({userId: "tx#<id>"})
# so it is never counted twice.
POSTS_PER_PACK = 15
_credits_table = None


def post_credits_table():
    global _credits_table
    if _credits_table is None:
        _credits_table = boto3.resource("dynamodb", region_name=os.environ.get("REGION_NAME", "us-east-1")).Table(
            os.environ.get("POST_CREDITS_TABLE_NAME", "eabu-post-credits"))
    return _credits_table


def _credits_row(user_id: str) -> dict:
    return post_credits_table().get_item(Key={"userId": str(user_id)}).get("Item") or {}


def post_credit_balance(user_id: str) -> int:
    return int(_credits_row(user_id).get("balance") or 0)


def free_post_limit(user_id: str) -> int:
    """The user's posts per POST_LIMIT_DAYS (all categories). A `freeLimit` on their credits
    row overrides POST_LIMIT (scripts/moderate.py set-limit, e.g. 30 for a busy seller)."""
    try:
        override = _credits_row(user_id).get("freeLimit")
    except (BotoCoreError, ClientError):
        logger.exception("Could not read the free post limit; using the default")
        return POST_LIMIT
    return int(override) if override is not None else POST_LIMIT


def spend_post_credit(user_id: str) -> bool:
    """Take one extra post from the user's balance; False when they have none."""
    try:
        post_credits_table().update_item(
            Key={"userId": str(user_id)},
            UpdateExpression="ADD balance :minus",
            ConditionExpression="balance >= :one",
            ExpressionAttributeValues={":minus": -1, ":one": 1})
        return True
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise


def refund_post_credit(user_id: str) -> None:
    """Give back an extra post spent on a post that then failed to save."""
    try:
        post_credits_table().update_item(Key={"userId": str(user_id)},
                                         UpdateExpression="ADD balance :one",
                                         ExpressionAttributeValues={":one": 1})
    except (BotoCoreError, ClientError):
        logger.exception("Could not refund an extra post")


# Invite friends: a new user may name who invited them at sign-up (eabu-pre-signup saves
# {userId: "ref#<new user, lower case>", invitedBy, emailHash} in the credits table). When
# the new user's first post or request is saved, the invite counts for the inviter: at most
# REFERRAL_MONTHLY_CAP a calendar month (UTC), each email once ever ({userId:
# "refemail#<hash>"}, kept after deletion). COMMUNITY_BUILDER_INVITES counted invites earn
# the Community Builder badge. Until 2026-11-30 both also got 5 extra posts; there is no
# post reward now (the post limit is hidden), so REFERRAL_POSTS is 0.
REFERRAL_POSTS = 0
REFERRAL_MONTHLY_CAP = 10
COMMUNITY_BUILDER_INVITES = 3


def referral_key(user_id) -> str:
    return f"ref#{str(user_id).strip().lower()}"


def _conditional_failed(e) -> bool:
    return isinstance(e, ClientError) and e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def _credit_inviter(inviter: str, month: str) -> bool:
    """Count the invite for the inviter unless they reached this month's cap."""
    table = post_credits_table()
    values = {":one": 1, ":m": month}
    try:
        table.update_item(
            Key={"userId": inviter},
            UpdateExpression="ADD invitesTotal :one, invitesThisMonth :one",
            ConditionExpression="invitesMonth = :m AND invitesThisMonth < :cap",
            ExpressionAttributeValues={**values, ":cap": REFERRAL_MONTHLY_CAP})
        return True
    except ClientError as e:
        if not _conditional_failed(e):
            raise
    try:
        # First reward this month (or ever): start the month's count.
        table.update_item(
            Key={"userId": inviter},
            UpdateExpression="ADD invitesTotal :one SET invitesMonth = :m, invitesThisMonth = :one",
            ConditionExpression="attribute_not_exists(invitesMonth) OR invitesMonth <> :m",
            ExpressionAttributeValues=values)
        return True
    except ClientError as e:
        if _conditional_failed(e):
            return False  # this month's cap is reached
        raise


def reward_referral(user_id: str) -> int:
    """Call after a user's post or request is saved: counts the invite that brought them,
    once. Returns REFERRAL_POSTS (0: no post reward any more; app 2.4 and older show a
    "Welcome bonus" only when it's above 0). Never raises: it must never fail the post."""
    table = post_credits_table()
    now = datetime.now(timezone.utc)
    try:
        ref = table.update_item(
            Key={"userId": referral_key(user_id)},
            UpdateExpression="SET rewardedAt = :now",
            ConditionExpression="attribute_exists(invitedBy) AND attribute_not_exists(rewardedAt)",
            ExpressionAttributeValues={":now": now.isoformat()},
            ReturnValues="ALL_NEW")["Attributes"]
    except ClientError as e:
        if not _conditional_failed(e):  # not invited, or already rewarded: the usual case
            logger.exception("Referral lookup failed")
        return 0
    except BotoCoreError:
        logger.exception("Referral lookup failed")
        return 0
    try:
        if ref.get("emailHash"):
            try:
                table.update_item(Key={"userId": f"refemail#{ref['emailHash']}"},
                                  UpdateExpression="SET usedAt = :now",
                                  ConditionExpression="attribute_not_exists(usedAt)",
                                  ExpressionAttributeValues={":now": now.isoformat()})
            except ClientError as e:
                if _conditional_failed(e):
                    logger.info("Referral skipped: this email was already rewarded")
                    return 0
                raise
        inviter_paid = _credit_inviter(str(ref["invitedBy"]), now.strftime("%Y-%m"))
        table.update_item(Key={"userId": referral_key(user_id)},
                          UpdateExpression="SET inviterRewarded = :b",
                          ExpressionAttributeValues={":b": inviter_paid})
        logger.info("Invite counted (for the inviter: %s)", inviter_paid)
        return REFERRAL_POSTS
    except (BotoCoreError, ClientError):
        logger.exception("Referral reward failed part way")
        return 0


def invite_stats(user_id: str) -> dict:
    """For GET /post-credits: the user's invite progress."""
    row = _credits_row(user_id)
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    total = int(row.get("invitesTotal") or 0)
    return {"invitesTotal": total,
            "invitesThisMonth": int(row.get("invitesThisMonth") or 0) if row.get("invitesMonth") == month else 0,
            "inviteMonthlyCap": REFERRAL_MONTHLY_CAP, "referralPosts": REFERRAL_POSTS,
            "communityBuilderAt": COMMUNITY_BUILDER_INVITES,
            "communityBuilder": total >= COMMUNITY_BUILDER_INVITES}


def is_community_builder(user_id: str) -> bool:
    try:
        return int(_credits_row(user_id).get("invitesTotal") or 0) >= COMMUNITY_BUILDER_INVITES
    except (BotoCoreError, ClientError):
        logger.exception("Could not read invite count")
        return False


def post_allowance(table, user_id: str):
    """(None, spent) while the user may post here, else (429 or 500 response, False).

    The posts are counted across all categories, so `table` (the category being posted
    to) doesn't change the answer. `spent` is True when the post uses an extra post; if
    saving the post then fails, call refund_post_credit so the user doesn't lose it."""
    try:
        created = [c for cs in recent_posts_created(user_id).values() for c in cs]
        limit = free_post_limit(user_id)
        when = next_post_at(created, limit)
        if when is None:
            return None, False
        if spend_post_credit(user_id):
            return None, True
    except (BotoCoreError, ClientError):
        logger.exception("Could not check the post limit")
        return _response(500, {"msg": "Could not create the post. Please try again."}), False
    days = days_until(when)
    return _response(429, {
        "msg": post_limit_message(limit, days),
        "code": "POST_LIMIT",
        "canBuyMore": False,
        "contactEmail": CONTACT_EMAIL,
        "nextPostOn": when.date().isoformat(),
        "daysUntilNextPost": days,
        "resetsOn": when.date().isoformat(),  # app 2.4 and older say "They reset on <date>"
    }), False


def optional_address(payload: dict):
    """The poster's optional pickup/service address, trimmed; None when not given."""
    value = payload.get("address")
    if not isinstance(value, str):
        return None
    value = " ".join(value.split())
    return value or None


def address_location(payload: dict) -> dict:
    """{"addressLat", "addressLng"} (strings, 6 places) for the post's address pin on the map;
    {} unless both are valid coordinates. Bad values are dropped, not fatal: the post still saves."""
    try:
        lat = float(payload.get("addressLat"))
        lng = float(payload.get("addressLng"))
    except (TypeError, ValueError):
        return {}
    if not (math.isfinite(lat) and math.isfinite(lng) and -90 <= lat <= 90 and -180 <= lng <= 180):
        return {}
    if lat == 0 and lng == 0:  # what a failed lookup tends to send
        return {}
    return {"addressLat": f"{lat:.6f}", "addressLng": f"{lng:.6f}"}


def has_address_pin(item: dict) -> bool:
    return bool(item.get("address")) and all(item.get(f) not in (None, "") for f in ADDRESS_COORDINATE_FIELDS)


def public_listings(items):
    """Copies of provider listings reduced to PUBLIC_LISTING_FIELDS."""
    return [{k: item[k] for k in PUBLIC_LISTING_FIELDS if k in item} for item in items]


def query_result(response: dict) -> dict:
    """A DynamoDB query response without the AWS metadata, safe to return to clients."""
    return {k: v for k, v in response.items() if k != "ResponseMetadata"}


def query_all(table, **kwargs) -> dict:
    """Run a DynamoDB query and follow LastEvaluatedKey until every page is read.

    A single query call stops at 1 MB, so without this a busy ZIP or user would silently lose
    results. Returns {"Items", "Count", "ScannedCount"} like query_result, for all pages."""
    items, scanned = [], 0
    while True:
        page = table.query(**kwargs)
        items += page.get("Items", [])
        scanned += page.get("ScannedCount", 0)
        if "LastEvaluatedKey" not in page:
            return {"Items": items, "Count": len(items), "ScannedCount": scanned}
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def coarsen_location(items, places=2):
    """Round coordinates in place (2 places is about 1 km) so a listing can't pinpoint a home."""
    for item in items:
        for field in COORDINATE_FIELDS:
            if field in item:
                try:
                    item[field] = str(round(float(item[field]), places))
                except (TypeError, ValueError):
                    del item[field]


def user_has_item(table, user_id: str, item_id: int) -> bool:
    """True if item_id is one of user_id's items, found through the table's userId-index."""
    kwargs = {"IndexName": "userId-index", "KeyConditionExpression": Key("userId").eq(user_id)}
    while True:
        response = table.query(**kwargs)
        if any(int(i["ID"]) == item_id for i in response.get("Items", [])):
            return True
        if "LastEvaluatedKey" not in response:
            return False
        kwargs["ExclusiveStartKey"] = response["LastEvaluatedKey"]


def already_offered(offer_table, buyer_id: str, item_id: int, seller_id: str) -> bool:
    """True if seller_id has already made an offer on buyer_id's request item_id.

    Sellers may offer once per request; offers are found through the offer table's
    userId-itemId-index (userId is the buyer).
    """
    result = query_all(
        offer_table,
        IndexName="userId-itemId-index",
        KeyConditionExpression="userId = :u AND itemId = :i",
        ExpressionAttributeValues={":u": str(buyer_id), ":i": int(item_id)},
    )
    return any(str(o.get("pUserId")) == str(seller_id) for o in result.get("Items", []))


def increment_counter(partition_key, table, counter_attribute='total_count'):

        response = table.update_item(
            Key={'ID': partition_key, 'zipcode': '11111'},
            UpdateExpression=f'SET {counter_attribute} = if_not_exists({counter_attribute}, :start) + :inc',
            ExpressionAttributeValues={':inc': 1, ':start': 0},
            ReturnValues='UPDATED_NEW'
        )
        return response['Attributes'][counter_attribute]


def increment_counter_with(sort_key_initial_value, table, partitionkey,counter_attribute='total_count', ):
    """
    Increments a counter attribute in a DynamoDB table.

    Args:
        partition_key: The partition key of the item containing the counter.
        counter_attribute: The name of the counter attribute. Defaults to 'counter'.

    Returns:
        The new counter value.
    """
    response = table.update_item(
        Key={'ID': sort_key_initial_value, partitionkey: '11111'},
        UpdateExpression=f'SET {counter_attribute} = if_not_exists({counter_attribute}, :start) + :inc',
        ExpressionAttributeValues={':inc': 1, ':start': 0},
        ReturnValues='UPDATED_NEW'
    )
    return response['Attributes'][counter_attribute]



# ---------------------------------------------------------------------------
# Distance between ZIP codes (Home feed and ads "near me")
# ---------------------------------------------------------------------------
NEARBY_MILES = 25       # US ZIPs: "near" = within 25 miles (straight line between centroids; was 50 until 2026-12-04)
NEARBY_KM_INDIA = 50    # India PINs: within 50 km (since 2026-12-03; was 50 miles = 80 km)
KM_PER_MILE = 1.609344
_ZIP_CENTROIDS = None


def nearby_miles(zip_code):
    """The Home feed / free ads radius for zip_code, in miles: 50 km for an India PIN, else NEARBY_MILES (25)."""
    return NEARBY_KM_INDIA / KM_PER_MILE if country_of_zip(zip_code) == "IN" else NEARBY_MILES


# Centroid files bundled in the layer: US Census ZCTAs (5 digits) and India PIN codes (6 digits,
# median of each PIN's post offices from India Post's directory, rebuilt with
# scripts/build_in_pin_centroids.py; a few km off typically, sometimes more, so /guest/zip still asks
# Amazon Location for a position in India).
CENTROID_FILES = ("zip_centroids.csv", "in_pin_centroids.csv")


def _zip_centroids():
    """{postal code: (lat, lon)} from the bundled centroid files, loaded once per container."""
    global _ZIP_CENTROIDS
    if _ZIP_CENTROIDS is None:
        table = {}
        for name in CENTROID_FILES:
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name)
            try:
                with open(path, encoding="utf-8") as f:
                    for line in f:
                        if line.startswith("#"):
                            continue
                        z, lat, lon = line.rstrip("\n").split(",")
                        table[z] = (float(lat), float(lon))
            except OSError:
                logger.exception("Postal centroid file %s missing; distance filtering falls back to exact codes", name)
        _ZIP_CENTROIDS = table
    return _ZIP_CENTROIDS


_US_ZIP = re.compile(r"^(\d{5})(?:-\d{4})?$")
_IN_PIN = re.compile(r"^([1-9]\d{2})\s?(\d{3})$")   # India: 6 digits, never starting with 0 ("560 001" ok)


def _norm_zip(zip_code):
    """The postal code eabu keys on: a US ZIP's 5 digits ('12345', '12345-6789') or an India PIN's
    6 digits ('560001', '560 001'); None for anything else. The two never collide (5 vs 6 digits)."""
    raw = str(zip_code or "").strip()
    m = _US_ZIP.match(raw)
    if m:
        return m.group(1)
    m = _IN_PIN.match(raw)
    return m.group(1) + m.group(2) if m else None


def country_of_zip(zip_code):
    """'US' for a ZIP, 'IN' for a PIN code, None otherwise."""
    z = _norm_zip(zip_code)
    return None if not z else ("US" if len(z) == 5 else "IN")


def zip_distance_miles(zip_a, zip_b):
    """Straight-line miles between two postal code centroids (US ZIP or India PIN), or None if either is unknown.
    The same code is always 0, even if it isn't in the centroid file (PO-box ZIPs, non-US codes)."""
    raw_a, raw_b = str(zip_a or "").strip(), str(zip_b or "").strip()
    if raw_a and raw_a == raw_b:
        return 0.0
    a, b = _norm_zip(raw_a), _norm_zip(raw_b)
    if not a or not b:
        return None
    if a == b:
        return 0.0
    table = _zip_centroids()
    if a not in table or b not in table:
        return None
    (lat1, lon1), (lat2, lon2) = table[a], table[b]
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 3958.8 * 2 * math.asin(min(1.0, math.sqrt(h)))


NEAREST_ZIP_MAX_MILES = 30


def nearest_zip(lat, lon, max_miles=NEAREST_ZIP_MAX_MILES):
    """The postal code (US ZIP or India PIN) whose centroid is closest to (lat, lon), or None if none is within
    max_miles (outside the US, at sea). Turns a phone's position into a ZIP without any
    outside service. Nearest centroid, so near a boundary it can pick the neighbouring ZIP,
    which doesn't matter for a 25-mile feed."""
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    # Cheap equirectangular distance for the scan; exact enough at these ranges.
    cos_lat = math.cos(math.radians(lat))
    best, best_d2 = None, None
    for z, (zlat, zlon) in _zip_centroids().items():
        dy = zlat - lat
        dx = (zlon - lon) * cos_lat
        d2 = dx * dx + dy * dy
        if best_d2 is None or d2 < best_d2:
            best, best_d2 = z, d2
    if best is None or math.sqrt(best_d2) * 69.05 > max_miles:
        return None
    return best


PLACE_INDEX = os.environ.get("PLACE_INDEX_NAME", "placeIndex43161903-dev")
_geo = None


def in_india(lat, lon):
    """Rough bounding box of India (the PIN code lookup's area)."""
    return 6.0 <= lat <= 37.5 and 68.0 <= lon <= 97.5


def india_pin_at(lat, lon):
    """The India PIN code at a position from Amazon Location (street-level, unlike the bundled
    district-level centroids), or None. The result is used once and never stored (the place index
    is single-use)."""
    global _geo
    try:
        if _geo is None:
            _geo = boto3.client("location", region_name=os.environ.get("REGION_NAME", "us-east-1"))
        res = _geo.search_place_index_for_position(IndexName=PLACE_INDEX, Position=[float(lon), float(lat)],
                                                   MaxResults=3, Language="en")
    except Exception:
        logger.warning("PIN lookup failed", exc_info=True)
        return None
    for r in res.get("Results") or []:
        place = r.get("Place") or {}
        if place.get("Country") == "IND":
            pin = _norm_zip(place.get("PostalCode"))
            if pin and len(pin) == 6:
                return pin
    return None


def postal_code_at(lat, lon):
    """The postal code for a phone's position: India asks Amazon Location first (falling back to the
    nearest PIN centroid), everywhere else the nearest bundled centroid (US ZIPs)."""
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    if in_india(lat, lon):
        return india_pin_at(lat, lon) or nearest_zip(lat, lon)
    return nearest_zip(lat, lon)


_PLACES = None
PLACES_FILE = "postal_places.tsv"  # scripts/build_postal_places.py


def place_name(zip_code):
    """'Dispur, Assam' / 'Garnet Valley, PA' for a PIN or ZIP, or None. Shown beside the code in the app."""
    global _PLACES
    z = _norm_zip(zip_code)
    if not z:
        return None
    if _PLACES is None:
        table = {}
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), PLACES_FILE), encoding="utf-8") as f:
                for line in f:
                    if not line.startswith("#"):
                        code, _, name = line.rstrip("\n").partition("\t")
                        if name:
                            table[code] = name
        except OSError:
            logger.warning("No %s in the layer", PLACES_FILE)
        _PLACES = table
    return _PLACES.get(z)


_PLACE_CENTRES = None   # {place name: (lat, lon)}: the mean of its ZIPs' centroids, built once per container
_NEARBY_PLACES_CACHE = {}
NEARBY_PLACES_MAX = 300


def _place_centres():
    global _PLACE_CENTRES
    if _PLACE_CENTRES is None:
        place_name("00000")   # loads _PLACES
        sums = {}
        for code, (lat, lon) in _zip_centroids().items():
            name = _PLACES.get(code)
            if name:
                s = sums.setdefault(name, [0.0, 0.0, 0])
                s[0] += lat
                s[1] += lon
                s[2] += 1
        _PLACE_CENTRES = {name: (s[0] / s[2], s[1] / s[2]) for name, s in sums.items()}
    return _PLACE_CENTRES


def _miles_between(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 3958.8 * 2 * math.asin(min(1.0, math.sqrt(h)))


def nearby_places(zip_code, miles=None):
    """The towns around a ZIP/PIN for the app's "Nearby towns" list: [{name, zip, distanceMiles}], nearest
    first, each place name once, within `miles` (default nearby_miles(zip)), leaving out the code's own
    place. A place with several codes in range (a city) is given the in-range code nearest the middle of
    all its codes, so tapping "Philadelphia, PA" lands in Philadelphia rather than on its edge. Distance
    is to that code. [] for an unknown code. Built from the bundled files only; cached per container."""
    z = _norm_zip(zip_code)
    table = _zip_centroids()
    if not z or z not in table:
        return []
    if miles is None:
        miles = nearby_miles(z)
    key = (z, round(float(miles), 2))
    if key in _NEARBY_PLACES_CACHE:
        return _NEARBY_PLACES_CACHE[key]
    lat0, lon0 = table[z]
    own = place_name(z)
    centres = _place_centres()
    country = country_of_zip(z)
    dlat = miles / 69.0
    dlon = miles / max(1.0, 69.17 * math.cos(math.radians(lat0)))
    best = {}   # name -> (distance from the place's centre, code, distance from z)
    for code, (lat, lon) in table.items():
        if abs(lat - lat0) > dlat or abs(lon - lon0) > dlon or code == z or len(code) != len(z):
            continue
        name = _PLACES.get(code)
        if not name or name == own or country_of_zip(code) != country:
            continue
        d = _miles_between(lat0, lon0, lat, lon)
        if d > miles:
            continue
        clat, clon = centres[name]
        off = _miles_between(clat, clon, lat, lon)
        if name not in best or (off, code) < best[name][:2]:
            best[name] = (off, code, d)
    places = sorted(({"name": name, "zip": code, "distanceMiles": round(d, 1)}
                     for name, (_, code, d) in best.items()),
                    key=lambda p: (p["distanceMiles"], p["name"]))[:NEARBY_PLACES_MAX]
    if len(_NEARBY_PLACES_CACHE) > 500:
        _NEARBY_PLACES_CACHE.clear()
    _NEARBY_PLACES_CACHE[key] = places
    return places


def is_known_zip(zip_code):
    z = _norm_zip(zip_code)
    return bool(z) and z in _zip_centroids()


def within_miles(origin_zip, items, miles=None, zip_field="zipcode"):
    """Items whose ZIP is within `miles` (default: nearby_miles(origin_zip)) of origin_zip, each with
    a `distanceMiles` (1 decimal). If origin_zip isn't in the centroid file, only items in that exact
    ZIP are kept."""
    if miles is None:
        miles = nearby_miles(origin_zip)
    kept = []
    for item in items:
        d = zip_distance_miles(origin_zip, item.get(zip_field))
        if d is not None and d <= miles:
            kept.append({**item, "distanceMiles": round(d, 1)})
    return kept
