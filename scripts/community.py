#!/usr/bin/env python3
"""From our community: add Facebook-group members' business posts to eabu, with their consent.

Only for members who said yes (the group's membership question, or answering the announcement):
--consent records how and when, and is never shown in the app. Copy the post by hand from the
group; don't use a tool to read Facebook (its terms forbid it). Nothing changes until you add --yes.

    python3 scripts/community.py add --zip 19060 --category eat --business "Asha's Kitchen" \\
        --title "Home-cooked Indian meals" --description "Fresh tiffin..." \\
        --consent "commented YES on the announcement 2026-12-20" \\
        [--facebook-url https://www.facebook.com/groups/.../posts/...] [--website https://...] \\
        [--contact-email asha@example.com]   # shown to signed-in users: only if they agreed to it
        [--claim-email asha@example.com]     # only its SHA-256 is kept: signing up with it lets
                                             # them claim the card at once
        [--pictures a.jpg b.jpg]             # up to 4 JPEGs, checked by Rekognition like app uploads
        --yes
    python3 scripts/community.py list [--all]          # cards (active only unless --all)
    python3 scripts/community.py claims                # claims waiting for you
    python3 scripts/community.py approve <zip> <ID> --yes
                                                       # the claim is theirs: the card leaves the app
                                                       # (they post it as their own eabu listing)
    python3 scripts/community.py reject <zip> <ID> --yes
                                                       # not theirs: clears the claim, card stays
    python3 scripts/community.py refresh <zip> <ID> --yes
                                                       # keep it another 60 days (cards expire)
    python3 scripts/community.py remove <zip> <ID> --yes
                                                       # the member asked to take it down (within 24 h):
                                                       # deletes the card and its pictures

category is eat, live (Household), move (Transport), lifestyle or other (Something else).
Runs with your local AWS credentials (needs a Python with boto3).
"""
import argparse
import os
import sys
from datetime import datetime, timezone
from urllib.parse import urlparse

import boto3
from boto3.dynamodb.conditions import Attr

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "eabu-dish", "python"))
from my_utils import content_filter, helpers  # noqa: E402

REGION = "us-east-1"
TABLE = os.environ.get("COMMUNITY_TABLE_NAME", "eabu-community")
BUCKET = os.environ.get("IDENTITY_BUCKET_NAME", "eabu-identity-pictures")
CATEGORIES = ("eat", "live", "move", "lifestyle", "other")
KEEP_DAYS = 60
MAX_PICTURE_BYTES = 5 * 1024 * 1024  # Rekognition's limit for image bytes
LIMITS = {"business": 80, "title": 100, "description": 2000, "consent": 300}


def _table():
    return boto3.resource("dynamodb", region_name=REGION).Table(TABLE)


def _s3():
    return boto3.client("s3", region_name=REGION)


def _expires(now=None):
    return int((now or datetime.now(timezone.utc)).timestamp()) + KEEP_DAYS * 86400


def _https(url, what):
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise SystemExit(f"{what} must be an https:// link")
    return url


def build_item(args, item_id, now=None):
    """The table row for `add` (checks everything; raises SystemExit with the reason)."""
    zip_code = helpers._norm_zip(args.zip)
    if not zip_code or not helpers.is_known_zip(zip_code):
        raise SystemExit(f"Unknown ZIP or PIN code: {args.zip}")
    if args.category not in CATEGORIES:
        raise SystemExit(f"category must be one of {', '.join(CATEGORIES)}")
    fields = {"business": args.business, "title": args.title, "description": args.description,
              "consent": args.consent}
    for name, value in fields.items():
        if not str(value or "").strip():
            raise SystemExit(f"--{name} is required")
        if len(value) > LIMITS[name]:
            raise SystemExit(f"--{name} is longer than {LIMITS[name]} characters")
    text = {"title": f"{args.business} {args.title}", "description": args.description}
    if content_filter.blocked_text_field(text, ("title", "description")):
        raise SystemExit("The text has words eabu doesn't allow (sexual or adult content)")
    bad = content_filter.prohibited_item_field(text)
    if bad:
        raise SystemExit(content_filter.prohibited_item_message(bad))
    for email in (args.contact_email, args.claim_email):
        if email and not helpers.EMAIL_RE.match(email):
            raise SystemExit(f"Not an email address: {email}")
    now = now or datetime.now(timezone.utc)
    item = {
        "zipcode": zip_code,
        "ID": int(item_id),
        "category": args.category,
        "businessName": args.business.strip(),
        "title": args.title.strip(),
        "description": args.description.strip(),
        "consent": args.consent.strip(),
        "status": "active",
        "createdAt": now.isoformat(),
        "expiresAt": _expires(now),
    }
    for key, value in (("facebookUrl", _https(args.facebook_url, "--facebook-url")),
                       ("website", _https(args.website, "--website")),
                       ("contactEmail", (args.contact_email or "").strip())):
        if value:
            item[key] = value
    if args.claim_email:
        item["claimEmailHash"] = helpers.email_hash(args.claim_email)
    return item


def check_pictures(paths):
    """The pictures' bytes, in slot order; refuses non-JPEGs, big files and pictures Rekognition blocks."""
    if len(paths) > len(helpers.PICTURE_SLOTS):
        raise SystemExit("At most 4 pictures")
    pictures = []
    for path in paths:
        if not path.lower().endswith((".jpg", ".jpeg")):
            raise SystemExit(f"{path}: pictures must be JPEGs")
        with open(path, "rb") as f:
            data = f.read()
        if len(data) > MAX_PICTURE_BYTES:
            raise SystemExit(f"{path}: larger than 5 MB, make it smaller first")
        reason = content_filter.picture_block_reason(data)
        if reason:
            raise SystemExit(f"{path}: not allowed ({reason})")
        pictures.append(data)
    return pictures


def cmd_add(args):
    item = build_item(args, 0)
    pictures = check_pictures(args.pictures or [])
    print(f"{item['businessName']} - {item['title']} ({item['category']}, {item['zipcode']}, "
          f"{helpers.place_name(item['zipcode']) or 'unknown place'})")
    print(f"  {item['description'][:200]}")
    print(f"  pictures: {len(pictures)}; consent: {item['consent']}")
    if not args.yes:
        print("Nothing added. Add --yes to add it.")
        return
    table = _table()
    item["ID"] = int(helpers.increment_counter(100, table))
    now = item["createdAt"]
    for slot, data in zip(helpers.PICTURE_SLOTS, pictures):
        _s3().put_object(Bucket=BUCKET, Key=helpers.listing_picture_key("community", item["ID"], slot),
                         Body=data, ContentType="image/jpeg")
        item[f"picture{slot}"] = now
    table.put_item(Item=item)
    print(f"Added: zip {item['zipcode']} ID {item['ID']}")


def _cards(include_all=False):
    table, items, kwargs = _table(), [], {}
    while True:
        page = table.scan(**kwargs)
        items += page.get("Items", [])
        if "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    items = [i for i in items if i.get("zipcode") != "11111"]
    if not include_all:
        items = [i for i in items if i.get("status") == "active"]
    return sorted(items, key=lambda i: str(i.get("createdAt", "")), reverse=True)


def _line(i):
    expires = datetime.fromtimestamp(int(i.get("expiresAt", 0)), timezone.utc).strftime("%Y-%m-%d")
    claim = f" claim={i['claimStatus']} by {i.get('claimUserId')}" if i.get("claimStatus") else ""
    return (f"{i['zipcode']:>7} {int(i['ID']):>5}  {i.get('status', ''):8} {i.get('category', ''):9} "
            f"{i.get('businessName', '')} - {i.get('title', '')}  (until {expires}){claim}")


def cmd_list(args):
    cards = _cards(args.all)
    for i in cards:
        print(_line(i))
    print(f"{len(cards)} card(s)")


def cmd_claims(args):
    cards = [i for i in _cards(True) if i.get("claimStatus") == "requested"]
    for i in cards:
        print(_line(i) + f"  asked {i.get('claimedAt', '')[:16]}")
    print(f"{len(cards)} claim(s) waiting")


def _get(zip_code, item_id):
    item = _table().get_item(Key={"zipcode": str(zip_code), "ID": int(item_id)}).get("Item")
    if not item:
        raise SystemExit("No such card")
    print(_line(item))
    return item


def _delete_pictures(item):
    keys = [{"Key": helpers.listing_picture_key("community", item["ID"], s)} for s in helpers.PICTURE_SLOTS]
    _s3().delete_objects(Bucket=BUCKET, Delete={"Objects": keys, "Quiet": True})


def cmd_approve(args):
    item = _get(args.zip, args.id)
    if item.get("claimStatus") not in ("requested", "approved"):
        raise SystemExit("Nobody has claimed this card")
    if not args.yes:
        print(f"Would give it to {item['claimUserId']} and take the card out of the app. Add --yes.")
        return
    _table().update_item(Key={"zipcode": item["zipcode"], "ID": item["ID"]},
                         UpdateExpression="SET #s = :c, claimStatus = :a",
                         ExpressionAttributeNames={"#s": "status"},
                         ExpressionAttributeValues={":c": "claimed", ":a": "approved"})
    _delete_pictures(item)
    print(f"Approved: the card is {item['claimUserId']}'s; it's out of the app.")


def cmd_reject(args):
    item = _get(args.zip, args.id)
    if not item.get("claimStatus"):
        raise SystemExit("Nobody has claimed this card")
    if not args.yes:
        print("Would clear the claim (the card stays). Add --yes.")
        return
    _table().update_item(Key={"zipcode": item["zipcode"], "ID": item["ID"]},
                         UpdateExpression="SET #s = :a REMOVE claimUserId, claimedAt, claimStatus",
                         ExpressionAttributeNames={"#s": "status"},
                         ExpressionAttributeValues={":a": "active"})
    print("Claim cleared.")


def cmd_refresh(args):
    item = _get(args.zip, args.id)
    if not args.yes:
        print(f"Would keep it {KEEP_DAYS} more days from today. Add --yes.")
        return
    _table().update_item(Key={"zipcode": item["zipcode"], "ID": item["ID"]},
                         UpdateExpression="SET expiresAt = :e", ExpressionAttributeValues={":e": _expires()})
    print("Refreshed.")


def cmd_remove(args):
    item = _get(args.zip, args.id)
    if not args.yes:
        print("Would delete the card and its pictures. Add --yes.")
        return
    _delete_pictures(item)
    _table().delete_item(Key={"zipcode": item["zipcode"], "ID": item["ID"]})
    print("Removed.")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("--zip", required=True)
    a.add_argument("--category", required=True, choices=CATEGORIES)
    a.add_argument("--business", required=True)
    a.add_argument("--title", required=True)
    a.add_argument("--description", required=True)
    a.add_argument("--consent", required=True, help="how and when the member agreed")
    a.add_argument("--facebook-url")
    a.add_argument("--website")
    a.add_argument("--contact-email")
    a.add_argument("--claim-email")
    a.add_argument("--pictures", nargs="*")
    a.add_argument("--yes", action="store_true")
    a.set_defaults(fn=cmd_add)
    ls = sub.add_parser("list")
    ls.add_argument("--all", action="store_true")
    ls.set_defaults(fn=cmd_list)
    sub.add_parser("claims").set_defaults(fn=cmd_claims)
    for name, fn in (("approve", cmd_approve), ("reject", cmd_reject), ("refresh", cmd_refresh),
                     ("remove", cmd_remove)):
        c = sub.add_parser(name)
        c.add_argument("zip")
        c.add_argument("id", type=int)
        c.add_argument("--yes", action="store_true")
        c.set_defaults(fn=fn)
    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
