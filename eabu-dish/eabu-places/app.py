"""Place search for the Android app (2026-12-18): what iPhone gets free from Apple MapKit, from Amazon Location.

The iPhone app searches places (Search screen, Sales outlets), suggests addresses and pins a post's address with
MapKit on the phone. Android has no MapKit, so it asks this function, which uses Amazon Location's Places API
(geo-places, HERE data; no resource to create, IAM only). The answers have the same shape as the iOS native module
(modules/eabu-address-search), so the app's search code is shared.

GET /guest/places (public; Search works before sign-up):
  ?op=search&q=pizza&lat=&lng=  places within SEARCH_RADIUS_M of the point, nearest first, at most MAX_PLACES:
      {"places": [{name, address, latitude, longitude, phone, url, category, postalCode, town}]}
      A trailing "near <ZIP/PIN>" (the app adds it to find the area's own town) is taken off the text and the search
      is made around that code's centroid instead: Amazon reads "pizza near 19060" as a place name and answers from
      another state. No point and no code: {"places": []}. category uses Apple's names (Restaurant, Cafe, CarRental)
      where one exists, because the app's chips filter on them; phone and url are always "" (Amazon charges more for
      contact details).
  ?op=suggest&q=12 Main&lat=&lng=  address suggestions as the user types (Post forms):
      {"suggestions": [{title, subtitle, formatted, street, city, state, postalCode, countryCode}]}
      Amazon returns the address parts with each suggestion, so picking one needs no second call.
  ?op=zip&zip=19060  the code's centroid from the bundled files (no Amazon call, not counted):
      {"latitude", "longitude"} or 404.
GET /places/pin?address=&lat=&lng= (signed in): the post's map pin, {"found": true, "latitude", "longitude"} or
  {"found": false}. The pin is saved with the post, so this asks with IntendedUse=Storage (Amazon's terms forbid
  keeping single-use results; it costs more, but only posts with an address call it).

Cost: about $0.50 per 1,000 searches or suggestions after the free tier, more for a stored pin. Limits in
eabu-rate-limit: PLACES_PER_IP a UTC day per IP address (counted under a hash of day + IP, the address isn't
stored; 429 PLACES_LIMIT), PLACES_DAILY_TOTAL for everyone (503 PLACES_BUSY) and PIN_PER_USER a day. Searches,
addresses and positions are never logged or stored.
"""
import hashlib
import logging
import math
import os
import re
import time
from datetime import datetime, timezone

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from my_utils import helpers

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

REGION = os.environ.get("REGION_NAME", "us-east-1")
PLACES_PER_IP = helpers._int_env("PLACES_PER_IP", 600)              # a search can be several calls (chips, towns)
PLACES_DAILY_TOTAL = helpers._int_env("PLACES_DAILY_TOTAL", 20000)  # everyone a UTC day (~$10 at most)
PIN_PER_USER = helpers._int_env("PIN_PER_USER", 40)
QUERY_MAX = 100
ADDRESS_MAX = 200
SEARCH_RADIUS_M = 48280   # 30 miles: the app keeps results within AREA_MILES (30) of the area
MAX_PLACES = 25           # as the iOS module
MAX_SUGGESTIONS = 6
SUGGEST_MIN = 3

_NEAR_CODE = re.compile(r"\s+near\s+(\d{5}(?:-\d{4})?|[1-9]\d{2}\s?\d{3})\s*$", re.IGNORECASE)
_COUNTRY3 = {"US": "USA", "IN": "IND"}

# Amazon category id -> Apple MKPOICategory name (without the prefix), as the iOS module sends it.
_APPLE_CATEGORY = {
    "restaurant": "Restaurant", "casual_dining": "Restaurant", "fine_dining": "Restaurant",
    "fast_food": "Restaurant", "take_out_and_delivery_only": "Restaurant", "food_court": "Restaurant",
    "coffee_shop": "Cafe", "tea_house": "Cafe", "bakery_and_baked_goods_store": "Bakery",
    "brewery": "Brewery", "winery": "Winery", "distillery": "Distillery",
    "bar_or_pub": "Nightlife", "night_club": "Nightlife", "dancing": "Nightlife", "jazz_club": "Nightlife",
    "cocktail_lounge": "Nightlife", "grocery": "FoodMarket", "market": "FoodMarket",
    "cinema": "MovieTheater", "hotel": "Hotel", "motel": "Hotel", "bed_and_breakfast": "Hotel",
    "museum": "Museum", "art_museum": "Museum", "history_museum": "Museum", "children's_museum": "Museum",
    "science_museum": "Museum", "sports_complex-stadium": "Stadium", "amusement_park": "AmusementPark",
    "rental_car_agency": "CarRental", "pharmacy": "Pharmacy", "fitness-health_club": "FitnessCenter",
    "ev_charging_station": "EVCharger", "pet_care": "AnimalService", "veterinarian": "AnimalService",
    "hospital": "Hospital", "gas_station": "GasStation", "bank": "Bank", "atm": "ATM",
    "park-recreation_area": "Park", "library": "Library", "post_office": "PostOffice", "school": "School",
    "department_store": "Store", "discount_store": "Store", "specialty_store": "Store", "pet_supply": "Store",
    "furniture_store": "Store", "shopping_mall": "Store", "used-second_hand_merchandise_stores": "Store",
    "clothing_and_accessories": "Store", "consumer_electronics_store": "Store", "hardware_house_and_garden": "Store",
    "food-beverage_specialty_store": "Store", "wine_and_liquor": "Store",
}

_places = None


def _client():
    global _places
    if _places is None:
        _places = boto3.client("geo-places", region_name=REGION)
    return _places


def _day(now):
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")


def _count(key, cap, now):
    """Add one to today's counter at key; False when it is already at cap. Fails open."""
    try:
        res = helpers._rate_limit_table().update_item(
            Key={"key": key},
            UpdateExpression="ADD n :one SET expiresAt = if_not_exists(expiresAt, :exp)",
            ConditionExpression="attribute_not_exists(n) OR n < :cap",
            ExpressionAttributeValues={":one": 1, ":cap": cap, ":exp": int(now) + 2 * 86400},
            ReturnValues="UPDATED_NEW",
        )
        return int(res["Attributes"]["n"])
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        logger.warning("Places limit check failed")
        return 0
    except BotoCoreError:
        logger.warning("Places limit check failed")
        return 0


def _point(params):
    """(lat, lng) from ?lat=&lng=, or None. (0, 0) is a phone with no fix, not a place."""
    try:
        lat, lng = float(params.get("lat")), float(params.get("lng"))
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lat) and math.isfinite(lng)) or abs(lat) > 90 or abs(lng) > 180 or (lat == 0 and lng == 0):
        return None
    return lat, lng


def zip_point(zip_code):
    """The bundled centroid (lat, lng) of a US ZIP or India PIN, or None."""
    z = helpers._norm_zip(zip_code)
    return helpers._zip_centroids().get(z) if z else None


def split_near(text):
    """('pizza', '19060') for 'pizza near 19060'; (text, None) without a trailing code."""
    m = _NEAR_CODE.search(text)
    if not m:
        return text, None
    return text[:m.start()].strip(), helpers._norm_zip(m.group(1))


def apple_category(categories):
    """The primary Amazon category as the app's Apple-style name: mapped when Apple has one, else the
    Amazon name in CamelCase ("Maid Services" -> "MaidServices", which the app shows as "Maid Services")."""
    cats = categories or []
    primary = next((c for c in cats if c.get("Primary")), cats[0] if cats else None)
    if not primary:
        return ""
    mapped = _APPLE_CATEGORY.get(str(primary.get("Id") or ""))
    if mapped:
        return mapped
    words = re.findall(r"[A-Za-z0-9]+", str(primary.get("Name") or ""))
    return "".join(w[:1].upper() + w[1:] for w in words)


def _street(addr):
    return " ".join(x for x in (addr.get("AddressNumber"), addr.get("Street")) if x)


def to_place(item):
    """A SearchText result in the iOS module's shape."""
    pos = item.get("Position") or []
    if len(pos) != 2:
        return None
    addr = item.get("Address") or {}
    region = addr.get("Region") or {}
    address = ", ".join(x for x in (_street(addr), addr.get("Locality"), region.get("Code") or region.get("Name")) if x)
    return {
        "name": item.get("Title") or "",
        "address": address,
        "latitude": float(pos[1]),
        "longitude": float(pos[0]),
        "phone": "",
        "url": "",
        "category": apple_category(item.get("Categories")),
        "postalCode": addr.get("PostalCode") or "",
        "town": addr.get("Locality") or "",
    }


def to_suggestion(item):
    """An Autocomplete result as {title, subtitle} (what the suggestion list shows) plus the parts the form keeps."""
    addr = item.get("Address") or {}
    region = addr.get("Region") or {}
    country = addr.get("Country") or {}
    street = _street(addr)
    label = addr.get("Label") or item.get("Title") or ""
    # The label without its country: "123 Conchester Hwy, Glen Mills, PA 19014-3415".
    formatted = re.sub(r",\s*(United States|India)$", "", label)
    title = street or formatted.split(",")[0].strip()
    subtitle = formatted[len(title):].lstrip(", ").strip() if formatted.startswith(title) else formatted
    return {
        "title": title,
        "subtitle": subtitle,
        "formatted": formatted,
        "street": street,
        "city": addr.get("Locality") or "",
        "state": region.get("Code") or region.get("Name") or "",
        "postalCode": addr.get("PostalCode") or "",
        "countryCode": country.get("Code2") or "",
    }


def search_places(text, at):
    q, code = split_near(text)
    if code:
        at = zip_point(code) or at
    if not q or not at:
        return []
    res = _client().search_text(
        QueryText=q[:QUERY_MAX],
        Filter={"Circle": {"Center": [at[1], at[0]], "Radius": SEARCH_RADIUS_M}},
        MaxResults=MAX_PLACES,
        IntendedUse="SingleUse",
    )
    return [p for p in (to_place(i) for i in res.get("ResultItems") or []) if p]


def suggest(text, at):
    kwargs = {"QueryText": text[:ADDRESS_MAX], "MaxResults": MAX_SUGGESTIONS, "AdditionalFeatures": ["Core"],
              "Filter": {"IncludeCountries": ["USA", "IND"]}}
    if at:
        kwargs["BiasPosition"] = [at[1], at[0]]
    res = _client().autocomplete(**kwargs)
    return [to_suggestion(i) for i in res.get("ResultItems") or []]


def pin(address, at):
    kwargs = {"QueryText": address[:ADDRESS_MAX], "MaxResults": 1, "IntendedUse": "Storage",
              "Filter": {"IncludeCountries": ["USA", "IND"]}}
    if at:
        kwargs["BiasPosition"] = [at[1], at[0]]
    items = _client().geocode(**kwargs).get("ResultItems") or []
    pos = (items[0].get("Position") or []) if items else []
    if len(pos) != 2:
        return {"found": False}
    return {"found": True, "latitude": float(pos[1]), "longitude": float(pos[0])}


def _guest(event, params):
    op = str(params.get("op") or "").lower()
    if op == "zip":
        p = zip_point(params.get("zip"))
        if not p:
            return helpers._response(404, {"msg": "Unknown ZIP or PIN code"})
        return helpers._response(200, {"latitude": p[0], "longitude": p[1]})
    if op not in ("search", "suggest"):
        return helpers._response(400, {"msg": "Unknown request"})
    text = " ".join(str(params.get("q") or "").split())
    if op == "suggest" and len(text) < SUGGEST_MIN:
        return helpers._response(200, {"suggestions": []})
    if not text:
        return helpers._response(200, {"places": []})
    if len(text) > ADDRESS_MAX:
        return helpers._response(400, {"msg": "That's too long"})
    at = _point(params)
    if op == "search" and not at and not split_near(text)[1]:
        return helpers._response(200, {"places": []})  # nowhere to search around

    now = int(time.time())
    day = _day(now)
    ip = hashlib.sha256(f"{day}#{helpers.source_ip(event)}".encode()).hexdigest()[:24]
    if _count(f"places#ip#{ip}", PLACES_PER_IP, now) is False:
        return helpers._response(429, {"msg": "Too many searches today. Please try again tomorrow.",
                                       "code": "PLACES_LIMIT"})
    if _count(f"places#all#{day}", PLACES_DAILY_TOTAL, now) is False:
        return helpers._response(503, {"msg": "Search is busy right now. Please try again later.",
                                       "code": "PLACES_BUSY"})
    try:
        if op == "search":
            return helpers._response(200, {"places": search_places(text, at)})
        return helpers._response(200, {"suggestions": suggest(text, at)})
    except (BotoCoreError, ClientError):
        logger.warning("Amazon Location %s failed", op)
        return helpers._response(502, {"msg": "Search isn't working just now. Please try again.",
                                       "code": "PLACES_FAILED"})


def _pin(event, params):
    denied = helpers.require_authenticated(event)
    if denied:
        return denied
    user_id = helpers.get_caller_id(event)
    if not user_id:
        return helpers._response(401, {"msg": "Please sign in"})
    address = " ".join(str(params.get("address") or "").split())
    if not address or len(address) > ADDRESS_MAX:
        return helpers._response(200, {"found": False})
    now = int(time.time())
    day = _day(now)
    if _count(f"pin#{str(user_id).lower()}#{day}", PIN_PER_USER, now) is False:
        return helpers._response(429, {"msg": "Too many address lookups today.", "code": "PLACES_LIMIT",
                                       "found": False})
    if _count(f"places#all#{day}", PLACES_DAILY_TOTAL, now) is False:
        return helpers._response(503, {"msg": "Busy right now.", "code": "PLACES_BUSY", "found": False})
    try:
        return helpers._response(200, pin(address, _point(params)))
    except (BotoCoreError, ClientError):
        logger.warning("Amazon Location pin failed")
        return helpers._response(502, {"found": False, "code": "PLACES_FAILED"})


def lambda_handler(event, context):
    if (event.get("httpMethod") or "GET").upper() != "GET":
        return helpers._response(405, {"msg": "Method not allowed"})
    params = event.get("queryStringParameters") or {}
    if helpers.is_guest_route(event):
        return _guest(event, params)
    return _pin(event, params)
