#!/usr/bin/env python3
"""Sample posts, requests and offers in one ZIP for App Store screenshots, and their removal.

Every row this writes has `demo: true`, and `remove` deletes exactly those rows (and their
pictures). Real people within 25 miles see the demo posts in their Home feed while they
exist, so pick a quiet ZIP (`check`), take the screenshots, and remove them the same day.
Nothing changes without --yes.

    python3 scripts/demo_data.py check --zip 19103
        # real posts from the last 30 days within 25 miles (want few or none)
    python3 scripts/demo_data.py add --zip 19103 --buyer <your demo User Id> [--pictures DIR]
                                     [--area "Center City, Philadelphia, PA"] --yes
        # 12 seller listings, 6 buyer requests, and 3 offers on each of 2 requests by --buyer
    python3 scripts/demo_data.py pictures --pictures DIR --yes
        # add pictures to the demo listings already there (same file names as below)
    python3 scripts/demo_data.py list
    python3 scripts/demo_data.py remove --yes

--buyer is a real account you sign in with to screenshot "your request with offers": create
it in the app first (e.g. User Id `alex_r`). The demo sellers and other buyers have no
accounts, so don't tap their profiles while taking screenshots.

--pictures DIR: JPEGs named after a listing's key (below), e.g. `eat-biryani.jpg`, or
`eat-biryani-1.jpg` .. `-4.jpg` for several. Use your own or free-licence stock photos
(Unsplash, Pexels), about 1080 px wide; a listing without a file has no picture. They are
uploaded as-is (no Rekognition check), so only use pictures you've looked at.

Phone numbers are 555-01xx (reserved for fiction), emails are @example.com.
Runs with your local AWS credentials (needs a Python with boto3).
"""
import argparse
import os
import random
import sys
from datetime import datetime, timedelta, timezone

import boto3
from boto3.dynamodb.conditions import Attr

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "eabu-dish", "python"))
from my_utils import helpers  # noqa: E402

REGION = "us-east-1"
PICTURE_BUCKET = "eabu-identity-pictures"
CATEGORIES = ("eat", "live", "move", "lifestyle")
COUNTER_ID = 100
NEARBY_MILES = helpers.NEARBY_MILES

ddb = boto3.resource("dynamodb", region_name=REGION)
s3 = boto3.client("s3", region_name=REGION)

# (key, category, seller User Id, title, description, contact "phone" | "email" | "both", hours ago)
LISTINGS = [
    ("eat-biryani", "eat", "PriyasKitchen", "Homemade chicken biryani, family tray",
     "Slow-cooked dum biryani with basmati rice, saffron and fried onions. Serves 4-5. "
     "Order by Thursday for weekend pickup. Mild or spicy.", "phone", 3),
    ("eat-tamales", "eat", "AbuelaRosaTamales", "Fresh tamales by the dozen",
     "Pork in red chile, chicken verde, and cheese with jalapeño. Made fresh every Saturday "
     "morning. $28 a dozen, mix and match.", "both", 20),
    ("eat-cakes", "eat", "SweetCrumbBakes", "Custom birthday cakes and cupcakes",
     "Buttercream cakes from 6\" to 3-tier, cupcakes by the dozen. Gluten-free option. "
     "One week notice, please. Send me your theme!", "email", 46),
    ("eat-mealprep", "eat", "FitPlateMeals", "Weekly meal prep, 10 meals",
     "High-protein lunches and dinners, labelled with calories. Grilled chicken, salmon, "
     "turkey chili, veggie bowls. Delivered Sundays.", "phone", 70),
    ("live-cleaning", "live", "SparkleCleanJen", "Deep cleaning for homes and apartments",
     "Kitchens, bathrooms, floors, inside the fridge and oven. Move-in/move-out cleans too. "
     "I bring all supplies. 8 years' experience.", "both", 5),
    ("live-handyman", "live", "FixItMike", "Handyman: shelves, TV mounting, small repairs",
     "Furniture assembly, TV mounting, drywall patches, leaky faucets, door fixes. "
     "No job too small. Evenings and weekends.", "phone", 28),
    ("live-tutor", "live", "MathWithMs_Lee", "Math and SAT tutoring, grades 6-12",
     "Former high school teacher. Algebra, geometry, pre-calc and SAT math. "
     "In person at the library or online.", "email", 52),
    ("move-movers", "move", "TwoGuysAndAVan", "Small moves and furniture delivery",
     "Two movers and a cargo van. Apartments, storage units, single items from the store. "
     "Blankets and dollies included. Same-week availability.", "phone", 8),
    ("move-airport", "move", "SteveAirportRides", "Airport rides, clean SUV",
     "Early morning flights are no problem. Room for 4 passengers and luggage. "
     "Flat rate to the airport, book a day ahead.", "phone", 34),
    ("life-yoga", "lifestyle", "SunriseYogaNina", "Yoga in the park, all levels",
     "Gentle flow every Saturday 8 am, weather permitting. Bring a mat and water. "
     "Private sessions available on weekdays.", "email", 12),
    ("life-trainer", "lifestyle", "CoachDreFitness", "Personal training at your home or gym",
     "Strength, weight loss and mobility plans. First session free to see if we're a good "
     "fit. Certified trainer.", "both", 40),
    ("life-braids", "lifestyle", "BraidsByTasha", "Braids, twists and locs",
     "Box braids, knotless, Senegalese twists, loc retwists. Home studio, by appointment. "
     "Hair included on request.", "phone", 60),
]

# (key, category, buyer User Id, title, description, hours ago). "BUYER" = the --buyer account.
REQUESTS = [
    ("req-cleaner", "live", "BUYER", "Need a cleaner this Saturday",
     "2-bedroom apartment, kitchen and two bathrooms. Around 3 hours. Supplies can be provided.", 4),
    ("req-cake", "eat", "BUYER", "Birthday cake for 20 people",
     "Chocolate with a dinosaur theme for my son's 6th birthday on the 14th. Pickup is fine.", 26),
    ("req-movers", "move", "Danielle_K", "Help moving a couch and bed",
     "From a 2nd floor apartment to a house about 3 miles away. Sunday morning if possible.", 9),
    ("req-tutor", "live", "RaviP", "Chemistry tutor for 10th grader",
     "Twice a week after school, about an hour each. Test coming up in 3 weeks.", 31),
    ("req-catering", "eat", "OfficeLunchSam", "Lunch for 15 at our office on Friday",
     "Something hearty, with 3 vegetarian options. Delivered by 12:15.", 48),
    ("req-dogwalker", "lifestyle", "LucyAndBiscuit", "Dog walker, weekday afternoons",
     "Friendly beagle, 30-minute walk around 1 pm, Monday to Friday.", 66),
]

# Offers on the --buyer's requests: (request key, seller User Id, offer text, price, unit, contact)
OFFERS = [
    ("req-cleaner", "SparkleCleanJen", "I can be there at 9 am with all supplies, done by noon.",
     "120", "Everything", "both"),
    ("req-cleaner", "HomeShineMaria", "Free Saturday afternoon. I've cleaned many 2-bedroom units nearby.",
     "35", "1 hr", "phone"),
    ("req-cleaner", "TidyNestCo", "Team of two, about 2 hours. Eco-friendly products.",
     "110", "Everything", "email"),
    ("req-cake", "SweetCrumbBakes", "Two-tier chocolate cake with a fondant T-rex and green buttercream.",
     "85", "Everything", "email"),
    ("req-cake", "PriyasKitchen", "Chocolate sheet cake for 24 with dinosaur toppers.",
     "60", "Everything", "phone"),
    ("req-cake", "CakesByLeo", "Dino volcano cake, chocolate inside. Pickup Saturday morning.",
     "95", "Everything", "both"),
]


def table(category, role):
    return ddb.Table(f"eabu-{category}-{role}")


def demo_tables():
    for c in CATEGORIES:
        for role in ("provider", "consumer", "offer"):
            yield c, role, table(c, role)


def _scan_all(tbl, **kwargs):
    items = []
    while True:
        page = tbl.scan(**kwargs)
        items += page.get("Items", [])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _created(hours_ago):
    # Same format the post functions write: naive UTC isoformat (Lambda's clock is UTC).
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).replace(tzinfo=None).isoformat()


def _phone(area, n):
    return f"({area}) 555-01{n:02d}"


def _email(user):
    return f"{user.lower().replace('_', '.')}@example.com"


def _pictures(pictures_dir, key):
    """[(slot, path)] for <key>.jpg or <key>-1.jpg .. -4.jpg in pictures_dir."""
    if not pictures_dir:
        return []
    found = []
    single = os.path.join(pictures_dir, f"{key}.jpg")
    if os.path.isfile(single):
        found.append(("1", single))
    for slot in helpers.PICTURE_SLOTS:
        path = os.path.join(pictures_dir, f"{key}-{slot}.jpg")
        if os.path.isfile(path) and slot not in {s for s, _ in found}:
            found.append((slot, path))
    return found[:4]


def check(args):
    zip_code = helpers._norm_zip(args.zip)
    if not zip_code or zip_code not in helpers._zip_centroids():
        sys.exit(f"Unknown ZIP {args.zip}")
    cutoff = _created(30 * 24)
    near = {}
    for c, role, tbl in demo_tables():
        if role == "offer":
            continue
        for item in _scan_all(tbl, FilterExpression=Attr("createdAt").gte(cutoff) & Attr("demo").not_exists(),
                              ProjectionExpression="zipcode, userId"):
            d = helpers.zip_distance_miles(zip_code, item.get("zipcode"))
            if d is not None and d <= NEARBY_MILES:
                near.setdefault(f"{c}-{role}", set()).add(item.get("userId"))
                near.setdefault("_count", [0])[0] += 1
    count = near.pop("_count", [0])[0]
    users = set().union(*near.values()) if near else set()
    print(f"Real posts in the last 30 days within {NEARBY_MILES} miles of {zip_code}: {count} "
          f"(from {len(users)} people)")
    for k, v in sorted(near.items()):
        print(f"  {k}: {len(v)} people")
    print("These people's Home feeds would show the demo posts while they exist."
          if count else "Nobody is posting nearby: a good ZIP for demo data.")


def add(args):
    zip_code = helpers._norm_zip(args.zip)
    centroids = helpers._zip_centroids()
    if not zip_code or zip_code not in centroids:
        sys.exit(f"Unknown ZIP {args.zip}")
    if args.pictures and not os.path.isdir(args.pictures):
        sys.exit(f"No folder {args.pictures}")
    lat0, lng0 = centroids[zip_code]
    rnd = random.Random(zip_code)  # same pins every run for a ZIP

    # The Home map shows only posts with an address and its pin (helpers.has_address_pin).
    address = f"{args.area} {zip_code}" if args.area else f"ZIP {zip_code}"

    def pin():  # a spot within about 2 miles of the ZIP's centre
        return {"address": address,
                "addressLat": f"{lat0 + rnd.uniform(-0.025, 0.025):.6f}",
                "addressLng": f"{lng0 + rnd.uniform(-0.03, 0.03):.6f}"}

    base = {"zipcode": zip_code, "latitude": f"{lat0:.3f}", "longitude": f"{lng0:.3f}",
            "expiresAt": helpers.post_expires_at(), "demo": True}
    plan = []
    for n, (key, cat, user, title, desc, how, hours) in enumerate(LISTINGS, start=1):
        item = dict(base, userId=user, title=title, description=desc, interested_by=0,
                    totalstars=0, ratingscount=0, createdAt=_created(hours),
                    phone=_phone(args.area_code, n) if how in ("phone", "both") else "", **pin())
        if how in ("email", "both"):
            item["email"] = _email(user)
        plan.append(("listing", key, cat, item, _pictures(args.pictures, key)))
    for key, cat, user, title, desc, hours in REQUESTS:
        if user == "BUYER":
            if not args.buyer:
                continue
            user = args.buyer
        item = dict(base, userId=user, title=title, description=desc, createdAt=_created(hours), **pin())
        plan.append(("request", key, cat, item, []))

    print(f"ZIP {zip_code}:")
    for kind, key, cat, item, pics in plan:
        extra = f", {len(pics)} picture(s)" if pics else ""
        print(f"  {kind:8} {cat:9} {item['userId']:18} {item['title']}{extra}")
    offers = [o for o in OFFERS if args.buyer]
    print(f"  + {len(offers)} offers on {args.buyer}'s requests" if offers else
          "  (no --buyer: skipping the buyer's own requests and their offers)")
    if not args.yes:
        print("\nNothing written. Add --yes to create these.")
        return

    request_ids = {}
    for kind, key, cat, item, pics in plan:
        tbl = table(cat, "provider" if kind == "listing" else "consumer")
        item["ID"] = int(helpers.increment_counter(COUNTER_ID, tbl))
        _upload_pictures(cat, item, pics)
        tbl.put_item(Item=item)
        if kind == "request":
            request_ids[key] = (cat, item)
        print(f"  created {kind} {cat} {zip_code}/{item['ID']}")

    for n, (req_key, seller, text, price, unit, how) in enumerate(offers, start=40):
        cat, req = request_ids[req_key]
        tbl = table(cat, "offer")
        offer = {"ID": int(helpers.increment_counter(COUNTER_ID, tbl)), "zipcode": zip_code,
                 "itemId": req["ID"], "userId": req["userId"], "pUserId": seller, "title": req["title"],
                 "itemDescription": req["description"], "offerDescription": text,
                 "offererPhoneNumber": _phone(args.area_code, n) if how in ("phone", "both") else "",
                 "offererEmail": _email(seller) if how in ("email", "both") else "",
                 "price": price, "unit": unit, "latitude": req["latitude"], "longitude": req["longitude"],
                 "createdAt": _created(max(0.5, float(n - 40) * 0.7)), "demo": True}
        tbl.put_item(Item=offer)
        print(f"  created offer {cat} {zip_code}/{offer['ID']} from {seller}")
    print("\nDone. Take the screenshots, then run: python3 scripts/demo_data.py remove --yes")


def _upload_pictures(cat, item, pics):
    for slot, path in pics:
        with open(path, "rb") as f:
            s3.put_object(Bucket=PICTURE_BUCKET, Key=helpers.listing_picture_key(cat, item["ID"], slot),
                          Body=f.read(), ContentType="image/jpeg")
        item[f"picture{slot}"] = datetime.now(timezone.utc).isoformat()


def add_pictures(args):
    """Upload pictures onto the demo listings that already exist (matched by title)."""
    if not os.path.isdir(args.pictures):
        sys.exit(f"No folder {args.pictures}")
    by_title = {title: (key, cat) for key, cat, _u, title, *_ in LISTINGS}
    done = 0
    for c, role, tbl, item in _demo_rows():
        if role != "provider" or item.get("title") not in by_title:
            continue
        key, cat = by_title[item["title"]]
        pics = _pictures(args.pictures, key)
        print(f"  {key:14} {item['zipcode']}/{item['ID']}: {len(pics)} picture(s)"
              + ("" if pics else f" (no {key}.jpg)"))
        if pics and args.yes:
            _upload_pictures(cat, item, pics)
            tbl.update_item(Key={"zipcode": item["zipcode"], "ID": item["ID"]},
                            UpdateExpression="SET " + ", ".join(f"picture{s} = :p{s}" for s, _ in pics),
                            ExpressionAttributeValues={f":p{s}": item[f"picture{s}"] for s, _ in pics})
            done += len(pics)
    print(f"Uploaded {done} pictures." if args.yes else "Nothing uploaded. Add --yes to upload these.")


def _demo_rows():
    rows = []
    for c, role, tbl in demo_tables():
        for item in _scan_all(tbl, FilterExpression=Attr("demo").eq(True)):
            rows.append((c, role, tbl, item))
    return rows


def list_rows(_args):
    rows = _demo_rows()
    for c, role, _tbl, item in rows:
        print(f"  {c:9} {role:8} {item['zipcode']}/{item['ID']:<6} {item.get('userId', ''):18} "
              f"{item.get('title', '')}")
    print(f"{len(rows)} demo rows.")


def remove(args):
    rows = _demo_rows()
    list_rows(args) if rows else print("No demo rows.")
    if not rows or not args.yes:
        if rows:
            print("Nothing deleted. Add --yes to delete these and their pictures.")
        return
    for c, role, tbl, item in rows:
        if role == "provider":
            for slot in helpers.PICTURE_SLOTS:
                if item.get(f"picture{slot}"):
                    s3.delete_object(Bucket=PICTURE_BUCKET, Key=helpers.listing_picture_key(c, item["ID"], slot))
        tbl.delete_item(Key={"zipcode": item["zipcode"], "ID": item["ID"]})
    print(f"Deleted {len(rows)} demo rows. Favourites you tapped on demo sellers stay in your "
          "demo account's list; remove them in the app or delete that account.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("check")
    p.add_argument("--zip", required=True)
    p = sub.add_parser("add")
    p.add_argument("--zip", required=True)
    p.add_argument("--buyer", help="your demo account's User Id (gets 2 requests with offers)")
    p.add_argument("--pictures", help="folder of <key>.jpg / <key>-N.jpg files")
    p.add_argument("--area", help='shown as the address with the ZIP, e.g. "Center City, Philadelphia, PA"')
    p.add_argument("--area-code", default="215", help="for the 555-01xx phone numbers (default 215)")
    p.add_argument("--yes", action="store_true")
    p = sub.add_parser("pictures", help="add pictures to the demo listings already there")
    p.add_argument("--pictures", required=True)
    p.add_argument("--yes", action="store_true")
    sub.add_parser("list")
    p = sub.add_parser("remove")
    p.add_argument("--yes", action="store_true")
    args = parser.parse_args()
    {"check": check, "add": add, "pictures": add_pictures, "list": list_rows, "remove": remove}[args.cmd](args)


if __name__ == "__main__":
    main()
