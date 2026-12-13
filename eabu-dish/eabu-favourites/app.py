"""Favourite sellers (saved by buyers) and favourite buyers (saved by sellers).

GET    /favourites/{userId}/{kind}                 the user's favourites of that kind
POST   /favourites                                 body {"userId", "kind", "favUserId"}
DELETE /favourites/{userId}/{kind}/{favUserId}
GET    /favourites-feed/{userId}/{kind}?zip=12345  current posts (last 30 days) by those favourites
                                                   within 25 miles of ?zip (all of them without ?zip)
GET    /favourites-feed/{userId}/{kind}?zip=12345&nearby=1
                                                   everyone's current posts of that kind within 25 miles
                                                   of ?zip (not the user's own), favourites flagged with
                                                   isFavourite

Something else (2.7.2): seller feeds also read eabu-other-provider (category "other") when the app
sends ?other=1 (2.7.2+); older builds don't get those posts.

Search on Home: the nearby and guest feeds take ?q= (e.g. "indian food", "dog walker") and then
return only the posts that match, best match first (my_utils/search.py), paged and capped as usual.
A search isn't counted as an app open.

The first page of the nearby and guest feeds (not ?map=1, no ?cursor) counts an app open for
that ZIP/PIN (helpers.count_open; read with scripts/opens.py).

Both feeds page when given ?limit=N (1-50): the response then carries nextCursor, which is
passed back as ?cursor= for the next N posts (null once there are no more). The cursor is the
sort key of the last post sent, so posts added meanwhile don't shift or repeat later pages.
Without ?limit the whole list comes back as before.

Either feed with ?map=1 returns only posts whose poster added an address with a map pin
(addressLat/addressLng), unpaged (limit/cursor are ignored), up to MAP_MAX_POSTS: the Home
screen's Map view shows them all at once.

GET    /guest/demand?zip=   PUBLIC: number of buyer requests within 25 miles in the last 7 days,
                             total and per category (counts only), for the guest Home card, and
                             of new seller listings (listings, listingsByCategory; Explore's
                             "Happening near you" line, build 120+).
GET    /guest/zip?lat=&lng=   PUBLIC: the ZIP or India PIN code at a position (Use my location before
                               sign-up), from the bundled Census centroids; nothing stored.
GET    /guest/nearby-places?zip=   PUBLIC: towns within the nearby radius, nearest first, each with a ZIP
                                   to switch to (app "Nearby towns" sheet, 2.7.5); bundled data only.
GET    /guest/feed?zip=12345[&kind=seller|buyer]   PUBLIC (no sign-in): what a guest sees before
                                                   creating an account. Everyone's current posts of that
                                                   kind (default seller) within 25 miles, paged and ?map=1
                                                   like the nearby feed, but without phone, email or
                                                   street address (sign-up unlocks contact) and with the
                                                   map pin rounded to about half a mile. Rate limited per
                                                   IP address (helpers.rate_limited).

kind is "seller" (a buyer's favourite sellers: their service listings) or "buyer" (a seller's
favourite buyers: their requests). The list routes also take kind "blocked" (users the caller
has blocked, up to 500); blocked users' posts never appear in the caller's feeds. Favourites are
private: only the user can read or change their own. Feed posts are newest first, each with distanceMiles from ?zip.

My lifestyle (2.7.2): the list routes also take kind "place", places the user saved from Search (Apple
Maps results) or from Discovered cards, up to 50 in all. POST /favourites {"userId", "kind": "place",
"place": {...}} saves one (no favUserId: the server derives its placeId, "s-<hash>" for a Search place
from name + position, "d-<areaZip>-<ID>" for a Discovered card, so saving again is harmless); GET
returns each with placeId (also as favUserId) and the saved place; DELETE .../place/{placeId} removes
it. Only a short whitelist of fields is kept (PLACE_FIELDS), each length-capped; a Discovered card is
kept as it was, since finds expire after 8 days.
"""
import hashlib
import base64
import binascii
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import BotoCoreError, ClientError

from my_utils import helpers, search

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

region = os.environ.get("REGION_NAME", "us-east-1")
dynamodb = boto3.resource("dynamodb", region_name=region)
favourites = dynamodb.Table(os.environ.get("FAVOURITES_TABLE_NAME", "eabu-favourites"))

# "blocked" = users the caller has blocked (App Store guideline 1.2). Their posts are left out
# of the caller's feeds; the app also hides them from every other list.
KINDS = ("seller", "buyer", "blocked", "place", "topics")
# Top rated picks (2.7.2): the Discovered topics a signed-in user wants on Buy and Explore's Top rated, in
# their order. One row (favKey "topics#mine", no favUserId, so account deletion's scan of favUserId never
# matches it). No row = the default (all of them).
TOP_RATED_TOPICS = ("eat", "fitness", "yoga", "beauty", "pets", "dogparks", "household", "transport")
TOPICS_KEY = "topics#mine"
# Chips copied from Explore's categories (2.7.2, build 115+): "chip:<group>|<label>", e.g. "chip:food|☕ Coffee";
# the app looks the search up by group and label. Kept in one ordered list with the topics ("items").
CHIP_GROUPS = ("food", "home", "move", "lifestyle")
MAX_TOP_ITEMS = 30
MAX_CHIP_LABEL = 40
# Top rated stars (2.7.2, build 120+): 4 = 4.0 and up (the default), 3 = 3.0 and up (Discovered keeps places
# from 3.0). Kept on the same row; a save without it (older builds) keeps the saved value.
TOP_STARS = (3, 4)
DEFAULT_TOP_STARS = 4


def _stars(row):
    try:
        value = int(row.get("minStars"))
    except (TypeError, ValueError):
        return DEFAULT_TOP_STARS
    return value if value in TOP_STARS else DEFAULT_TOP_STARS


def _top_item(value):
    """A known topic or a well-formed copied chip, else None."""
    if not isinstance(value, str):
        return None
    if value in TOP_RATED_TOPICS:
        return value
    if not value.startswith("chip:"):
        return None
    group, sep, label = value[5:].partition("|")
    label = label.strip()
    if not sep or group not in CHIP_GROUPS or not label or len(label) > MAX_CHIP_LABEL:
        return None
    if any(ord(ch) < 32 or ch in "<>" for ch in label):
        return None
    return f"chip:{group}|{label}"
FEED_KINDS = ("seller", "buyer")
MAX_FAVOURITES = 50
MAX_BLOCKED = 500
# My lifestyle places: field -> longest kept text. Search sends the first group; a Discovered card
# also sends areaZip, ID and the card's own fields.
PLACE_FIELDS = {"name": 120, "address": 200, "category": 40, "phone": 40, "url": 500,
                "areaZip": 10, "ID": 20, "topic": 20, "kind": 10, "headline": 200, "place": 120,
                "addressOrArea": 200, "what": 600, "when": 120, "placeType": 80, "rating": 10,
                "ratingCount": 12, "ratingSite": 60, "mapsUrl": 500, "sourceUrl": 500, "sourceSite": 60,
                "sourceDate": 10, "eventDate": 10, "eventTime": 10, "ticketUrl": 500, "imageUrl": 500,
                "photo": 30}
PLACE_URL_FIELDS = ("url", "mapsUrl", "sourceUrl", "ticketUrl", "imageUrl")
PLACE_SOURCES = ("search", "discovered")
USER_ID_PATTERN = re.compile(r"^[A-Za-z0-9_@.+:-]{1,128}$")
CATEGORIES = ("eat", "live", "move", "lifestyle")
# "Something else" (2.7.2): seller posts only (no buyer requests). Sent only to app builds that know it
# (?other=1), since older builds would show these posts with no category.
SELLER_ONLY_CATEGORIES = ("other",)


def _categories(event, kind):
    """The post tables a feed reads: the four, plus Something else for sellers' posts when the app asks.
    ?category=eat|live|move|lifestyle|other (the Buy screen's chips, 2.7.2) narrows it to that one; an
    unknown or unavailable category means no posts rather than all of them."""
    query = event.get("queryStringParameters") or {}
    wants_other = str(query.get("other") or "").lower() in ("1", "true", "yes")
    tables = CATEGORIES + SELLER_ONLY_CATEGORIES if kind == "seller" and wants_other else CATEGORIES
    only = str(query.get("category") or "").strip().lower()
    if only:
        return tuple(c for c in tables if c == only)
    return tables
# seller -> their service listings (provider tables); buyer -> their requests (consumer tables)
ROLE_TABLE = {"seller": "PROVIDER", "buyer": "CONSUMER"}
NEARBY_MAX_POSTS = 200  # only when not paging
FEED_DAYS = 30  # posts from the last 30 days (TTL removes them after 60)
MAP_MAX_POSTS = 500  # ?map=1: every pin within the radius, newest first
MAX_PAGE_SIZE = 50
# The nearby feed scans whole post tables. A warm container keeps each scan this long, so
# scrolling through pages (and other users nearby) don't repeat it. A new post can take this
# long to appear in other people's feeds.
SCAN_CACHE_SECONDS = 60
_scan_cache = {}  # table name -> (time scanned, cutoff used, items)
# Guests (not signed in) never get these: contacting a seller is what an account is for.
GUEST_HIDDEN_FIELDS = ("phone", "email", "address")
GUEST_PIN_PLACES = 2  # ~0.7 mile: shows the neighbourhood, not the door
# Contact details typed into a title or description are masked for guests too.
_EMAIL_IN_TEXT = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_IN_TEXT = re.compile(r"(?<!\w)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\w)")
GUEST_MASK = "[sign up to see]"
FEED_FIELDS = ("ID", "zipcode", "userId", "title", "description", "address", "addressLat", "addressLng", "phone", "email",
               "totalstars", "ratingscount", "createdAt", "picture1", "picture2", "picture3", "picture4",
               "coverSlot")


def _radius(zip_code):
    """radiusMiles for responses (31.07 for an India PIN = 50 km); the app shows it in km or miles."""
    return round(helpers.nearby_miles(zip_code), 2)


def _table_for(kind, category):
    role = ROLE_TABLE[kind]
    return dynamodb.Table(os.environ.get(f"{category.upper()}_{role}_TABLE_NAME",
                                         f"eabu-{category}-{role.lower()}"))


def _json(status, body):
    return helpers._response(status, json.loads(json.dumps(body, default=_decimal)))


def _decimal(obj):
    if isinstance(obj, Decimal):
        return int(obj) if obj == obj.to_integral_value() else float(obj)
    raise TypeError(type(obj).__name__)


def _check(event, user_id, kind, fav_user_id=None, kinds=KINDS):
    """Validate ids/kind and that the caller is user_id. Returns an error response or None."""
    if not isinstance(user_id, str) or not USER_ID_PATTERN.match(user_id):
        return helpers._response(400, {"msg": "Invalid userId"})
    if kind not in kinds:
        return helpers._response(400, {"msg": f"kind must be {' or '.join(kinds)}"})
    if fav_user_id is not None and (not isinstance(fav_user_id, str) or not USER_ID_PATTERN.match(fav_user_id)):
        return helpers._response(400, {"msg": "Invalid favUserId"})
    return helpers.authorize_user(event, user_id)


def _list(user_id, kind):
    items, kwargs = [], {"KeyConditionExpression": Key("userId").eq(user_id) & Key("favKey").begins_with(f"{kind}#")}
    while True:
        page = favourites.query(**kwargs)
        items += page.get("Items", [])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def list_favourites(event, user_id, kind):
    denied = _check(event, user_id, kind)
    if denied:
        return denied
    if kind == "topics":
        row = next(iter(_list(user_id, "topics")), {})  # Query (the function's policy has no GetItem)
        items = [i for i in (row.get("items") or row.get("topics") or []) if _top_item(i)]
        picks = [t for t in items if t in TOP_RATED_TOPICS]
        # topics: for builds 113-114, which know only topics (none kept = they show all).
        return _json(200, {"topics": picks or None, "items": items or None, "all": list(TOP_RATED_TOPICS),
                           "minStars": _stars(row)})
    rows = _list(user_id, kind)
    if kind == "place":  # newest first, with what was saved
        rows.sort(key=lambda i: i.get("createdAt") or "", reverse=True)
        items = [{"favUserId": i["favUserId"], "placeId": i["favUserId"], "createdAt": i.get("createdAt"),
                  "place": i.get("place") or {}} for i in rows]
    else:
        items = [{"favUserId": i["favUserId"], "createdAt": i.get("createdAt")} for i in rows]
    return _json(200, {"Items": items, "Count": len(items)})


def add_favourite(event):
    try:
        body = helpers._parse_body(event)
    except ValueError:
        return helpers._response(400, {"msg": "Invalid JSON format"})
    user_id, kind, fav = body.get("userId"), body.get("kind"), body.get("favUserId")
    if kind == "place":
        return add_place(event, user_id, body.get("place"))
    if kind == "topics":
        return save_topics(event, user_id, body.get("items") if "items" in body else body.get("topics"),
                           body.get("minStars"))
    denied = _check(event, user_id, kind, fav)
    if denied:
        return denied
    if fav == user_id:
        return helpers._response(400, {"msg": "You can't add yourself"})
    current = _list(user_id, kind)
    if any(i["favUserId"] == fav for i in current):
        return _json(200, {"message": "Already saved", "favUserId": fav})
    limit = MAX_BLOCKED if kind == "blocked" else MAX_FAVOURITES
    if len(current) >= limit:
        what = "blocked users" if kind == "blocked" else "favourites"
        return helpers._response(400, {"msg": f"You can save up to {limit} {what}"})
    favourites.put_item(Item={"userId": user_id, "favKey": f"{kind}#{fav}", "kind": kind, "favUserId": fav,
                              "createdAt": datetime.now(timezone.utc).isoformat()})
    return _json(200, {"message": "Favourite saved", "favUserId": fav})


def _num(value, low, high):
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if low <= n <= high else None


def clean_place(raw):
    """The saved form of a place, or None when it isn't one: (placeId, place)."""
    if not isinstance(raw, dict) or raw.get("source") not in PLACE_SOURCES:
        return None
    place = {"source": raw["source"]}
    for field, longest in PLACE_FIELDS.items():
        value = raw.get(field)
        if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
            value = str(value)
        if not isinstance(value, str):
            continue
        value = " ".join(value.split())[:longest]
        if field in PLACE_URL_FIELDS and not value.lower().startswith(("https://", "http://")):
            continue
        if value:
            place[field] = value
    lat = _num(raw.get("latitude", raw.get("addressLat")), -90, 90)
    lng = _num(raw.get("longitude", raw.get("addressLng")), -180, 180)
    if lat is not None and lng is not None and (lat or lng):
        place["latitude"], place["longitude"] = Decimal(str(round(lat, 6))), Decimal(str(round(lng, 6)))
    if place["source"] == "discovered":
        area, find_id = place.get("areaZip", ""), place.get("ID", "")
        if not (re.fullmatch(r"\d{5,6}", area) and re.fullmatch(r"\d{1,15}", find_id)):
            return None
        if not (place.get("place") or place.get("headline")):
            return None
        return f"d-{area}-{find_id}", place
    if not place.get("name") or "latitude" not in place:
        return None
    key = f"{place['name'].lower()}|{place['latitude']:.4f}|{place['longitude']:.4f}"
    return "s-" + hashlib.sha256(key.encode()).hexdigest()[:20], place


def add_place(event, user_id, raw):
    denied = _check(event, user_id, "place")
    if denied:
        return denied
    cleaned = clean_place(raw)
    if not cleaned:
        return helpers._response(400, {"msg": "Invalid place"})
    place_id, place = cleaned
    current = _list(user_id, "place")
    if any(i["favUserId"] == place_id for i in current):
        return _json(200, {"message": "Already saved", "placeId": place_id, "favUserId": place_id})
    if len(current) >= MAX_FAVOURITES:
        return helpers._response(400, {"msg": f"You can save up to {MAX_FAVOURITES} places"})
    favourites.put_item(Item={"userId": user_id, "favKey": f"place#{place_id}", "kind": "place",
                              "favUserId": place_id, "place": place,
                              "createdAt": datetime.now(timezone.utc).isoformat()})
    return _json(200, {"message": "Place saved", "placeId": place_id, "favUserId": place_id})


def save_topics(event, user_id, raw, min_stars=None):
    """POST /favourites {"userId", "kind": "topics", "items": [...], "minStars": 3|4}: replaces the user's Top
    rated picks, topics and copied chips in the given order (at least one, up to MAX_TOP_ITEMS), and the
    stars (kept as saved when not sent); builds 113-114 send "topics" (topics only).
    DELETE /favourites/{userId}/topics/mine resets."""
    denied = _check(event, user_id, "topics")
    if denied:
        return denied
    if not isinstance(raw, list):
        return helpers._response(400, {"msg": "topics must be a list"})
    if min_stars is None:
        stars = _stars(next(iter(_list(user_id, "topics")), {}))
    elif isinstance(min_stars, bool) or not isinstance(min_stars, (int, float, str)) \
            or str(min_stars).strip() not in ("3", "4", "3.0", "4.0"):
        return helpers._response(400, {"msg": "minStars must be 3 or 4"})
    else:
        stars = int(float(min_stars))
    items = []
    for value in raw[:MAX_TOP_ITEMS * 2]:
        item = _top_item(value)
        if item and item not in items:
            items.append(item)
    items = items[:MAX_TOP_ITEMS]
    if not items:
        return helpers._response(400, {"msg": "Pick at least one"})
    topics = [i for i in items if i in TOP_RATED_TOPICS]
    favourites.put_item(Item={"userId": user_id, "favKey": TOPICS_KEY, "kind": "topics", "items": items,
                              "topics": topics, "minStars": stars,
                              "updatedAt": datetime.now(timezone.utc).isoformat()})
    return _json(200, {"message": "Saved", "topics": topics or None, "items": items, "minStars": stars})


def remove_favourite(event, user_id, kind, fav):
    denied = _check(event, user_id, kind, fav)
    if denied:
        return denied
    if kind == "topics":
        favourites.delete_item(Key={"userId": user_id, "favKey": TOPICS_KEY})
        return _json(200, {"message": "Reset", "topics": None, "minStars": DEFAULT_TOP_STARS})
    favourites.delete_item(Key={"userId": user_id, "favKey": f"{kind}#{fav}"})
    return _json(200, {"message": "Favourite removed", "favUserId": fav})


class BadPaging(ValueError):
    pass


def _sort_key(post):
    return (str(post.get("createdAt", "")), post.get("category", ""), int(post.get("ID", 0)))


def _paging(event):
    """(limit, cursor key) from ?limit/?cursor; (None, None) when not paging. Raises BadPaging."""
    query = event.get("queryStringParameters") or {}
    raw_limit, raw_cursor = query.get("limit"), query.get("cursor")
    if raw_limit in (None, ""):
        if raw_cursor:
            raise BadPaging("cursor needs limit")
        return None, None
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        raise BadPaging("Invalid limit")
    if not 1 <= limit <= MAX_PAGE_SIZE:
        raise BadPaging(f"limit must be 1-{MAX_PAGE_SIZE}")
    if not raw_cursor:
        return limit, None
    try:
        padded = raw_cursor + "=" * (-len(raw_cursor) % 4)
        created, category, item_id = json.loads(base64.urlsafe_b64decode(padded.encode()))
        return limit, (str(created), str(category), int(item_id))
    except (binascii.Error, UnicodeDecodeError, ValueError, TypeError):
        raise BadPaging("Invalid cursor")


def _encode_cursor(post):
    raw = json.dumps(list(_sort_key(post)), separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _page(posts, limit, after):
    """Sort newest first; return (posts for this page, nextCursor or None)."""
    posts.sort(key=_sort_key, reverse=True)
    if limit is None:
        return posts, None
    if after is not None:
        posts = [p for p in posts if _sort_key(p) < after]
    page = posts[:limit]
    return page, (_encode_cursor(page[-1]) if len(posts) > limit else None)


def _map_only(event):
    return str((event.get("queryStringParameters") or {}).get("map") or "").lower() in ("1", "true", "yes")


def _paging_or_map(event):
    """(map_only, limit, cursor key). The map is never paged, so its limit/cursor are ignored."""
    if _map_only(event):
        return True, None, None
    return (False, *_paging(event))


def _search(event):
    """The parsed ?q= (Search on Home), or None when the request isn't a search."""
    q = (event.get("queryStringParameters") or {}).get("q")
    return None if q is None else search.parse_query(q)


def _finish(posts, map_only, limit, after, default_cap=None, query=None):
    """Keep only pinned posts for the map, then sort and page/cap. Returns (posts, nextCursor).
    A search keeps only matching posts, best match first (newest first among equals)."""
    if map_only:
        posts = [p for p in posts if helpers.has_address_pin(p)]
    if query is not None:
        posts.sort(key=_sort_key, reverse=True)
        posts = search.rank(posts, query, search.post_score)
        if limit is not None:  # ranked, so the cursor is a position rather than a sort key
            return posts[:limit], None
        return posts[:default_cap] if default_cap else posts, None
    posts, next_cursor = _page(posts, limit, after)
    if map_only:
        posts = posts[:MAP_MAX_POSTS]
    elif limit is None and default_cap:
        posts = posts[:default_cap]
    return posts, next_cursor


def _attach_pictures(posts):
    for category in CATEGORIES + SELLER_ONLY_CATEGORIES:
        helpers.attach_picture_urls([p for p in posts if p["category"] == category], category)


def _blocked_ids(user_id):
    return {b["favUserId"] for b in _list(user_id, "blocked")}


def feed(event, user_id, kind):
    denied = _check(event, user_id, kind, kinds=FEED_KINDS)
    if denied:
        return denied
    map_only, limit, after = _paging_or_map(event)
    zip_code = str(((event.get("queryStringParameters") or {}).get("zip") or "")).strip()[:10]
    cutoff = helpers.days_ago_cutoff(FEED_DAYS)
    posts = []
    blocked = _blocked_ids(user_id)
    for fav in _list(user_id, kind):
        if fav["favUserId"] in blocked:
            continue
        for category in _categories(event, kind):
            table = _table_for(kind, category)
            kwargs = {"IndexName": "userId-index",
                      "KeyConditionExpression": Key("userId").eq(fav["favUserId"]),
                      "FilterExpression": Attr("createdAt").gte(cutoff)}
            while True:
                page = table.query(**kwargs)
                found = [{k: i[k] for k in FEED_FIELDS if k in i} for i in page.get("Items", [])]
                posts += [{**p, "category": category} for p in found]
                if "LastEvaluatedKey" not in page:
                    break
                kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    if zip_code:
        posts = helpers.within_miles(zip_code, posts)
    posts, next_cursor = _finish(posts, map_only, limit, after)
    if kind == "seller":
        _attach_pictures(posts)  # only for the posts being sent
    result = {"Items": posts, "Count": len(posts), "radiusMiles": _radius(zip_code) if zip_code else None,
              "placeName": helpers.place_name(zip_code) if zip_code else None}
    if limit is not None:
        result["nextCursor"] = next_cursor
    return _json(200, result)


def _recent_posts(table, cutoff):
    """Every post in the table created since cutoff, reusing a scan made in the last
    SCAN_CACHE_SECONDS (its cutoff is at most that much older, so it is filtered again)."""
    cached = _scan_cache.get(table.name)
    if cached and time.time() - cached[0] < SCAN_CACHE_SECONDS and str(cached[1]) <= cutoff:
        return [i for i in cached[2] if str(i.get("createdAt", "")) >= cutoff]
    items = _recent_posts_uncached(table, cutoff)
    _scan_cache[table.name] = (time.time(), cutoff, items)
    return items


def _recent_posts_uncached(table, cutoff):
    """Scan the table for posts created since cutoff.
    A scan is fine while the post tables are small (DynamoDB TTL now deletes posts after
    60 days, which bounds them). If they grow large, add a geohash GSI and query the cells
    around the user instead (a 25-mile radius covers a few hundred ZIPs, so querying ZIP by
    ZIP isn't practical)."""
    items, kwargs = [], {"FilterExpression": Attr("createdAt").gte(cutoff)}  # skips the counter row too
    while True:
        page = table.scan(**kwargs)
        items += page.get("Items", [])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def nearby_feed(event, user_id, kind, zip_code):
    """Everyone's current posts within helpers.nearby_miles(zip_code), newest first, favourites flagged."""
    denied = _check(event, user_id, kind, kinds=FEED_KINDS)
    if denied:
        return denied
    if not zip_code:
        return helpers._response(400, {"msg": "zip is required"})
    map_only, limit, after = _paging_or_map(event)
    query = _search(event)
    if not map_only and after is None and query is None:
        helpers.count_open(event, zip_code)  # Home opened (first page), for scripts/opens.py
    fav_ids = {f["favUserId"] for f in _list(user_id, kind)}
    skip = _blocked_ids(user_id) | {user_id}
    cutoff = helpers.days_ago_cutoff(FEED_DAYS)
    posts = []
    for category in _categories(event, kind):
        found = [{k: i[k] for k in FEED_FIELDS if k in i}
                 for i in _recent_posts(_table_for(kind, category), cutoff) if i.get("userId") not in skip]
        found = helpers.within_miles(zip_code, found)
        posts += [{**p, "category": category, "isFavourite": p.get("userId") in fav_ids} for p in found]
    posts, next_cursor = _finish(posts, map_only, limit, after, default_cap=NEARBY_MAX_POSTS, query=query)
    if kind == "seller":
        _attach_pictures(posts)  # only for the posts being sent
    result = {"Items": posts, "Count": len(posts), "radiusMiles": _radius(zip_code),
              "placeName": helpers.place_name(zip_code)}
    if limit is not None:
        result["nextCursor"] = next_cursor
    return _json(200, result)


def _guest_post(post):
    out = {k: v for k, v in post.items() if k not in GUEST_HIDDEN_FIELDS}
    for k in ("title", "description"):
        if isinstance(out.get(k), str):
            out[k] = _PHONE_IN_TEXT.sub(GUEST_MASK, _EMAIL_IN_TEXT.sub(GUEST_MASK, out[k]))
    for k in ("addressLat", "addressLng"):
        if k in out:
            try:
                out[k] = round(Decimal(str(out[k])), GUEST_PIN_PLACES)
            except ArithmeticError:
                out.pop(k)
    out["contactHidden"] = True
    return out


def guest_feed(event):
    """Everyone's current posts near ?zip for someone who hasn't signed up: no contact details."""
    query = event.get("queryStringParameters") or {}
    kind = str(query.get("kind") or "seller")
    if kind not in FEED_KINDS:
        return helpers._response(400, {"msg": "kind must be seller or buyer"})
    zip_code = str(query.get("zip") or "").strip()[:10]
    if not helpers._norm_zip(zip_code):
        return helpers._response(400, {"msg": "A ZIP or PIN code is required"})
    map_only, limit, after = _paging_or_map(event)
    query = _search(event)
    if not map_only and after is None and query is None:
        helpers.count_open(event, zip_code)  # guest Home opened (first page)
    cutoff = helpers.days_ago_cutoff(FEED_DAYS)
    posts = []
    for category in _categories(event, kind):
        found = [{k: i[k] for k in FEED_FIELDS if k in i} for i in _recent_posts(_table_for(kind, category), cutoff)]
        found = helpers.within_miles(zip_code, found)
        posts += [{**p, "category": category} for p in found]
    # Contact details are masked first, so a search can't match on a hidden phone number or email.
    posts = [_guest_post(p) for p in posts]
    posts, next_cursor = _finish(posts, map_only, limit, after, default_cap=NEARBY_MAX_POSTS, query=query)
    if kind == "seller":
        _attach_pictures(posts)  # only for the posts being sent
    result = {"Items": posts, "Count": len(posts), "radiusMiles": _radius(zip_code),
              "placeName": helpers.place_name(zip_code)}
    if limit is not None:
        result["nextCursor"] = next_cursor
    return _json(200, result)


DEMAND_DAYS = 7


def guest_demand(event):
    """GET /guest/demand?zip= (public): how many buyer requests were posted within helpers.nearby_miles(zip)
    in the last DEMAND_DAYS days, in total and per category, for the "Earn money" card guests
    see on Home, and how many seller listings (all five categories, "other" included) were posted
    in the same days and miles, for Explore's "Happening near you" line. Counts only; nothing about
    the posts or who made them. App Store screenshot rows (demo) aren't counted."""
    query = event.get("queryStringParameters") or {}
    zip_code = str(query.get("zip") or "").strip()[:10]
    if not helpers._norm_zip(zip_code):
        return helpers._response(400, {"msg": "A ZIP or PIN code is required"})
    cutoff = (datetime.now(timezone.utc) - timedelta(days=DEMAND_DAYS)).isoformat()
    def nearby_count(kind, category):
        found = [{"zipcode": i.get("zipcode")} for i in _recent_posts(_table_for(kind, category), cutoff)
                 if not i.get("demo")]
        return len(helpers.within_miles(zip_code, found))

    by_category = {category: nearby_count("buyer", category) for category in CATEGORIES}
    listings = {category: nearby_count("seller", category) for category in CATEGORIES + SELLER_ONLY_CATEGORIES}
    return _json(200, {"zip": zip_code, "days": DEMAND_DAYS, "requests": sum(by_category.values()),
                       "byCategory": by_category, "listings": sum(listings.values()),
                       "listingsByCategory": listings, "radiusMiles": _radius(zip_code),
                       "placeName": helpers.place_name(zip_code)})


def guest_zip(event):
    """GET /guest/zip?lat=&lng= (public): the ZIP for the phone's position, for "Use my location"
    before sign-up. The position is never stored or logged."""
    query = event.get("queryStringParameters") or {}
    zip_code = helpers.postal_code_at(query.get("lat"), query.get("lng"))
    if not zip_code:
        return helpers._response(404, {"msg": "No ZIP or PIN code near this location"})
    return _json(200, {"zip": zip_code})


def guest_nearby_places(event):
    """GET /guest/nearby-places?zip= (public, used signed in too): the towns within the nearby radius
    (25 miles US, 50 km India), nearest first, each with one ZIP/PIN to switch to; tapping one in the
    app's "Nearby towns" sheet (opened from the area line) changes the app's ZIP. Bundled data only."""
    query = event.get("queryStringParameters") or {}
    zip_code = helpers._norm_zip(str(query.get("zip") or "").strip()[:10])
    if not zip_code:
        return helpers._response(400, {"msg": "A ZIP or PIN code is required"})
    return _json(200, {"zip": zip_code, "placeName": helpers.place_name(zip_code),
                       "radiusMiles": _radius(zip_code), "places": helpers.nearby_places(zip_code)})


@helpers.cors
@helpers.rate_limited
def lambda_handler(event, context):
    try:
        method = (event.get("httpMethod") or "").upper()
        resource = event.get("resource") or ""
        path = event.get("pathParameters") or {}
        if helpers.is_guest_route(event):  # public: only the guest feed, read-only
            if method == "GET" and resource == "/guest/feed":
                return guest_feed(event)
            if method == "GET" and resource == "/guest/zip":
                return guest_zip(event)
            if method == "GET" and resource == "/guest/demand":
                return guest_demand(event)
            if method == "GET" and resource == "/guest/nearby-places":
                return guest_nearby_places(event)
            return helpers._response(404, {"msg": "Not found"})
        if method == "POST":
            return add_favourite(event)
        if method == "DELETE":
            return remove_favourite(event, path.get("userId"), path.get("kind"), path.get("favUserId"))
        if method == "GET" and resource.startswith("/favourites-feed"):
            query = event.get("queryStringParameters") or {}
            if str(query.get("nearby") or "").lower() in ("1", "true", "yes"):
                zip_code = str(query.get("zip") or "").strip()[:10]
                return nearby_feed(event, path.get("userId"), path.get("kind"), zip_code)
            return feed(event, path.get("userId"), path.get("kind"))
        if method == "GET":
            return list_favourites(event, path.get("userId"), path.get("kind"))
        return helpers._response(405, {"msg": "Method not allowed"})
    except BadPaging as e:
        return helpers._response(400, {"msg": str(e)})
    except (BotoCoreError, ClientError):
        logger.exception("Favourites request failed")
        return helpers._response(500, {"msg": "Something went wrong. Please try again."})
    except Exception:
        logger.exception("Lambda execution failed")
        return helpers._response(500, {"msg": "Internal server error"})
