#!/usr/bin/env python3
"""From our community: add Facebook-group members' business posts to eabu, with their consent.

Only for members who said yes (the group's membership question, or answering the announcement):
--consent records how and when, and is never shown in the app. Copy the post by hand from the
group; don't use a tool to read Facebook (its terms forbid it). Nothing changes until you add --yes.

    python3 scripts/community.py            # asks what to do, then for each detail (easiest)
    python3 scripts/community.py new        # straight to adding a post, one question at a time

    python3 scripts/community.py template   # makes community/cards.xlsx and community/photos/ to fill in
    python3 scripts/community.py bulk community/cards.xlsx
                                            # many posts from a spreadsheet (.xlsx or .csv): checks every
                                            # row, shows a preview, asks y/n (--yes skips the question).
                                            # The Photos column holds file names from the photos folder
                                            # next to the spreadsheet (or a folder's name inside it).
                                            # Rows already added are skipped, so it's safe to run again;
                                            # cards.posted.csv keeps each card's ID and share link.

    python3 scripts/community.py add --zip 19060 --category eat --business "Asha's Kitchen" \\
        --title "Home-cooked Indian meals" --description "Fresh tiffin..." \\
        --consent "commented YES on the announcement 2026-12-20" \\
        [--facebook-url https://www.facebook.com/groups/.../posts/...] [--website https://...] \\
        [--contact-email asha@example.com]   # shown to signed-in users: only if they agreed to it
        [--claim-email asha@example.com]     # only its SHA-256 is kept: signing up with it lets
                                             # them claim the card at once
        [--pictures a.jpg b.jpg]             # up to 4 JPEGs, checked by Rekognition like app uploads
        --yes
                                         # --zip "19060, 29063" adds a card in each area (also in
                                         # the spreadsheet's ZIP column); ones close together become one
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

Every detail is optional: no ZIP means 19060, no category means other, no title uses the
description's first line (else the business name). Only a card with nothing to show is refused.
category is eat, live (Household), move (Transport), lifestyle or other (Something else).
Runs with your local AWS credentials (needs a Python with boto3).
"""
import argparse
import csv
import hashlib
import os
import re
import shlex
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from urllib.parse import urlparse

import boto3
from botocore.exceptions import BotoCoreError, ClientError

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "eabu-dish", "python"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import community_sheet  # noqa: E402
from my_utils import content_filter, helpers, share_links  # noqa: E402

REGION = "us-east-1"
TABLE = os.environ.get("COMMUNITY_TABLE_NAME", "eabu-community")
BUCKET = os.environ.get("IDENTITY_BUCKET_NAME", "eabu-identity-pictures")
CATEGORIES = ("eat", "live", "move", "lifestyle", "other")
KEEP_DAYS = 60
MAX_PICTURE_BYTES = 5 * 1024 * 1024  # Rekognition's limit for image bytes
DEFAULT_ZIP = "19060"  # used when no ZIP is given: a card needs one to be shown near anyone
NO_CONSENT_NOTE = "not recorded"
NOT_ASKED = "not asked yet"  # posted before asking the member: `list` marks these
MAX_ZIPS = 10  # areas one post can be added to at once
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


def area_zips(value):
    """The ZIPs/PINs a post goes to, from "19060, 29063" (blank = DEFAULT_ZIP): one card is made for each.
    One that's near an earlier one is left out, since the first card already shows there."""
    kept = []
    for part in [p.strip() for p in re.split(r"[,;\n]", str(value or "")) if p.strip()] or [DEFAULT_ZIP]:
        zip_code = helpers._norm_zip(part)
        if not zip_code or not helpers.is_known_zip(zip_code):
            raise SystemExit(f"Unknown ZIP or PIN code: {part}")
        if zip_code in kept:
            continue
        near = helpers.within_miles(zip_code, [{"zipcode": z} for z in kept])
        if near:
            print(f"  Note: {zip_code} left out, the card in {near[0]['zipcode']} already shows there "
                  f"({near[0]['distanceMiles']:g} miles away)")
            continue
        kept.append(zip_code)
    if len(kept) > MAX_ZIPS:
        raise SystemExit(f"{len(kept)} ZIP codes; the most is {MAX_ZIPS}")
    return kept


def build_items(args):
    """build_item for each of args.zip's areas."""
    return [build_item(argparse.Namespace(**{**vars(args), "zip": z}), 0) for z in area_zips(args.zip)]


def build_item(args, item_id, now=None):
    """The table row for `add` (checks everything; raises SystemExit with the reason)."""
    zip_code = helpers._norm_zip(args.zip or DEFAULT_ZIP)
    if not zip_code or not helpers.is_known_zip(zip_code):
        raise SystemExit(f"Unknown ZIP or PIN code: {args.zip}")
    category = args.category or "other"
    if category not in CATEGORIES:
        raise SystemExit(f"category must be one of {', '.join(CATEGORIES)}")
    business, title, description, consent = (
        str(v or "").strip() for v in (args.business, args.title, args.description, args.consent))
    if not (business or title or description or args.pictures):
        raise SystemExit("There's nothing to show: give a business name, title, description or picture")
    if not title:  # the app shows the title large, so it's never blank
        title = (description.splitlines() or [""])[0][:LIMITS["title"]] or business or "Local business"
    fields = {"business": business, "title": title, "description": description, "consent": consent}
    for name, value in fields.items():
        if len(value) > LIMITS[name]:
            raise SystemExit(f"--{name} is longer than {LIMITS[name]} characters")
    text = {"title": f"{business} {title}", "description": description}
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
        "category": category,
        "businessName": business,
        "title": title,
        "description": description,
        "consent": consent or NO_CONSENT_NOTE,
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
    items = build_items(args)
    pictures = check_pictures(args.pictures or [])
    for item in items:
        _preview(item, pictures)
    if not args.yes:
        print("Nothing added. Add --yes to add it.")
        return
    for item in items:
        _save(item, pictures)


def _preview(item, pictures):
    print(f"{item['businessName'] or '(no business name)'} - {item['title']} ({item['category']}, {item['zipcode']}, "
          f"{helpers.place_name(item['zipcode']) or 'unknown place'})")
    print(f"  {item['description'][:200]}")
    print(f"  pictures: {len(pictures)}; consent: {item['consent']}")


def _save(item, pictures):
    table = _table()
    item["ID"] = int(helpers.increment_counter(100, table))
    now = item["createdAt"]
    for slot, data in zip(helpers.PICTURE_SLOTS, pictures):
        _s3().put_object(Bucket=BUCKET, Key=helpers.listing_picture_key("community", item["ID"], slot),
                         Body=data, ContentType="image/jpeg")
        item[f"picture{slot}"] = now
    table.put_item(Item=item)
    print(f"Added: zip {item['zipcode']} ID {item['ID']}")
    if _share_url(item):
        print(f"Link to share: {_share_url(item)}")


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
            f"{i.get('businessName', '')} - {i.get('title', '')}  (until {expires}){claim}"
            f"{'  ** not asked yet' if i.get('consent') == NOT_ASKED else ''}")


def _share_url(card):
    """The card's web page, to send to the member or paste in the group ('' if it can't be made)."""
    try:
        return share_links.community_url(card)
    except (BotoCoreError, ClientError):
        return ""


def cmd_list(args):
    cards = _cards(args.all)
    for i in cards:
        print(_line(i))
        if i.get("status") == "active" and _share_url(i):
            print(f"{'':15}{_share_url(i)}")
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


def _note_copies(item):
    """Lists the same post's cards in other areas: each is its own card, so each needs the same done."""
    def text(c):
        return [str(c.get(k) or "") for k in ("businessName", "title", "description")]
    copies = [c for c in _cards() if text(c) == text(item) and (c["zipcode"], c["ID"]) != (item["zipcode"], item["ID"])]
    if copies:
        print("The same post is still in the app here too:")
        for c in copies:
            print(_line(c))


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
    _note_copies(item)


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
    _note_copies(item)


# Interactive: `new` asks for each detail, no command at all shows a menu.

CATEGORY_LABELS = (("eat", "Food"), ("live", "Household"), ("move", "Transport"),
                   ("lifestyle", "Lifestyle"), ("other", "Something else"))
CONTACT_RE = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]{2,}|\+?\(?\d(?:[\s().-]*\d){9,}")


def _ask(question, check=None, optional=False, blank="skip"):
    """Asks until the answer passes `check` (which returns the value or raises SystemExit)."""
    while True:
        print(f"\n{question}{f' (optional, Enter to {blank})' if optional else ''}")
        answer = input("> ").strip()
        if not answer:
            if optional:
                return ""
            print("  This one is needed.")
            continue
        try:
            return check(answer) if check else answer
        except SystemExit as e:
            print(f"  {e}. Try again.")


def _yes(question):
    print()
    while (answer := input(f"{question} (y/n) ").strip().lower()) not in ("y", "yes", "n", "no"):
        print("  Type y or n.")
    return answer in ("y", "yes")


def _check_zip(value):
    zip_code = helpers._norm_zip(value)
    if not zip_code or not helpers.is_known_zip(zip_code):
        raise SystemExit(f"Unknown ZIP or PIN code: {value}")
    print(f"  {helpers.place_name(zip_code) or zip_code}")
    return zip_code


def _check_zips(value):
    zips = area_zips(value)
    for z in zips:
        print(f"  {helpers.place_name(z) or z}")
    return ", ".join(zips)


def _check_category(value):
    value = value.lower()
    if value.isdigit() and 1 <= int(value) <= len(CATEGORY_LABELS):
        return CATEGORY_LABELS[int(value) - 1][0]
    for key, label in CATEGORY_LABELS:
        if value in (key, label.lower()):
            return key
    raise SystemExit(f"Type a number from 1 to {len(CATEGORY_LABELS)}")


def _check_text(name):
    def check(value):
        if len(value) > LIMITS[name]:
            raise SystemExit(f"That's {len(value)} characters; the most is {LIMITS[name]}")
        if name != "consent":
            text = {"title": value}
            if content_filter.blocked_text_field(text, ("title",)):
                raise SystemExit("The text has words eabu doesn't allow (sexual or adult content)")
            bad = content_filter.prohibited_item_field(text)
            if bad:
                raise SystemExit(content_filter.prohibited_item_message(bad))
        return value
    return check


def _check_email(value):
    if not helpers.EMAIL_RE.match(value):
        raise SystemExit(f"Not an email address: {value}")
    return value


def _ask_description():
    """Several lines (a pasted post keeps its blank lines), ended by a line with only a full stop."""
    check = _check_text("description")
    while True:
        print(f"\nDescription: paste the post's text (up to {LIMITS['description']} characters).\n"
              "When you're done (or to skip it), type a full stop (.) on a line of its own and press Enter.")
        lines = []
        while (line := input("> ")).strip() != ".":
            lines.append(line.rstrip())
        text = "\n".join(lines).strip()
        if not text:
            return ""
        try:
            check(text)
        except SystemExit as e:
            print(f"  {e}. Try again.")
            continue
        found = CONTACT_RE.findall(text)
        if found:
            print(f"  The text shows contact details: {', '.join(f.strip() for f in found)}")
            if not _yes("Did the member agree to show them on eabu?"):
                print("  Paste the text again without them.")
                continue
        return text


def _check_picture_answer(value):
    try:
        return check_pictures([os.path.expanduser(p) for p in shlex.split(value)])
    except (OSError, ValueError) as e:
        raise SystemExit(f"Can't read that: {e}")


def cmd_new(args):
    print("Add a post from the Facebook group. Nothing is added until you say yes at the end.\n"
          "Press Ctrl+C to stop at any time.")
    print("\nDid this member say yes to being shown on eabu? y, n, or Enter if you haven't asked yet")
    while (agreed := input("> ").strip().lower()) not in ("y", "yes", "n", "no", ""):
        print("  Type y or n, or just press Enter.")
    if agreed in ("n", "no"):
        print("They said no, so nothing was added.")
        return
    a = argparse.Namespace(consent=NOT_ASKED)
    if agreed:
        a.consent = _ask('How and when did they agree? e.g. commented YES on the announcement 2026-12-24',
                         _check_text("consent"), optional=True)
    a.zip = _ask("ZIP or PIN code of the business (more than one area: 19060, 29063)", _check_zips, optional=True, blank=f"use {DEFAULT_ZIP}")
    choices = "\n".join(f"  {n}. {label}" for n, (_, label) in enumerate(CATEGORY_LABELS, 1))
    a.category = _ask(f"Category (type the number)\n{choices}\n ", _check_category, optional=True,
                      blank="use Something else")
    a.business = _ask("Business name", _check_text("business"), optional=True)
    a.title = _ask("Title, e.g. Home-cooked Indian meals", _check_text("title"), optional=True,
                   blank="use the first line of the description")
    a.description = _ask_description()
    a.facebook_url = _ask("Link to the Facebook post", lambda v: _https(v, "The link"), optional=True)
    a.website = _ask("Their website", lambda v: _https(v, "The website"), optional=True)
    a.contact_email = _ask("Email to SHOW in the app, only if they agreed to it", _check_email, optional=True)
    a.claim_email = _ask("Email they'd sign up with, so they can claim the card at once (never shown)",
                         _check_email, optional=True)
    pictures = _ask("Pictures: drag up to 4 JPEG files into this window, then press Enter",
                    _check_picture_answer, optional=True) or []
    a.pictures = pictures
    items = build_items(a)
    item = items[0]
    print("\n--- Preview ---")
    for i in items:
        _preview(i, pictures)
    for key, label in (("facebookUrl", "Facebook"), ("website", "website"), ("contactEmail", "email shown")):
        if item.get(key):
            print(f"  {label}: {item[key]}")
    if not _yes("Add this card to eabu?" if len(items) == 1 else f"Add these {len(items)} cards to eabu?"):
        print("Nothing added.")
        return
    for i in items:
        _save(i, pictures)


# Bulk: one card per spreadsheet row.

BULK_DIR = os.path.join(ROOT, "community")  # gitignored: members' details
JPEG = (".jpg", ".jpeg")
CONVERTIBLE = (".heic", ".png", ".webp")  # made into JPEGs with macOS's sips
PICTURE_PX = 1600  # longest side of a converted or too-big picture
FEED_MAX_CARDS = 50  # MAX_CARDS in eabu-community: an area shows only its newest 50
POSTED_COLUMNS = ("key", "row", "zip", "id", "business", "title", "link")


def cmd_template(args):
    path = os.path.join(BULK_DIR, "cards.xlsx")
    os.makedirs(os.path.join(BULK_DIR, "photos"), exist_ok=True)
    try:
        community_sheet.write_template(path, [label for _, label in CATEGORY_LABELS])
    except FileExistsError:
        raise SystemExit(f"{path} is already there; rename or move it first")
    print(f"Fill in:         {path}\nPut photos in:   {os.path.join(BULK_DIR, 'photos')}\n"
          "Then run:        python3 scripts/community.py bulk community/cards.xlsx")


def _find_photos(cell, folder):
    """The picture files a Photos cell names: files, or a folder of them, in photos/ or next to the sheet."""
    paths = []
    for name in (n.strip() for n in re.split(r"[,;\n]", cell)):
        if not name:
            continue
        for place in (os.path.join(folder, "photos"), folder):
            found = os.path.join(place, os.path.expanduser(name))
            if not os.path.exists(found) and os.path.isdir(place):  # "asha1" or "Asha1.JPG" for asha1.jpg
                same = sorted(f for f in os.listdir(place)
                              if name.lower() in (f.lower(), os.path.splitext(f)[0].lower())
                              and f.lower().endswith(JPEG + CONVERTIBLE))
                if len(same) > 1:
                    raise SystemExit(f"photo \"{name}\" could be {' or '.join(same)}: type the full name")
                found = os.path.join(place, same[0]) if same else found
            if os.path.exists(found):
                break
        else:
            raise SystemExit(f"photo \"{name}\" isn't in the photos folder")
        if os.path.isdir(found):
            inside = sorted(f for f in os.listdir(found)
                            if f.lower().endswith(JPEG + CONVERTIBLE) and not f.startswith("."))
            if not inside:
                raise SystemExit(f"no photos in the folder \"{name}\"")
            paths += [os.path.join(found, f) for f in inside]
        else:
            paths.append(found)
    if len(paths) > len(helpers.PICTURE_SLOTS):
        raise SystemExit(f"{len(paths)} photos; the most is {len(helpers.PICTURE_SLOTS)}")
    return paths


def _as_jpeg(path, folder, n):
    """path itself if it's a JPEG under the size limit, else a smaller JPEG copy in folder."""
    if path.lower().endswith(JPEG) and os.path.getsize(path) <= MAX_PICTURE_BYTES:
        return path
    if not path.lower().endswith(JPEG + CONVERTIBLE):
        raise SystemExit(f"{os.path.basename(path)}: photos must be JPEG, HEIC, PNG or WebP")
    out = os.path.join(folder, f"{n}.jpg")
    try:
        done = subprocess.run(["sips", "-s", "format", "jpeg", "-Z", str(PICTURE_PX), path, "--out", out],
                              capture_output=True).returncode == 0
    except OSError:
        done = False
    if not done or not os.path.exists(out):
        raise SystemExit(f"{os.path.basename(path)}: couldn't make it a JPEG, save it as one first")
    return out


def _row_pictures(cell, folder):
    with tempfile.TemporaryDirectory() as tmp:
        try:
            return check_pictures([_as_jpeg(p, tmp, n) for n, p in enumerate(_find_photos(cell, folder))])
        except OSError as e:
            raise SystemExit(f"can't read a photo: {e}")
        except (BotoCoreError, ClientError) as e:
            raise SystemExit(f"couldn't check the photos: {e}")


def _row_args(row, sheet_name):
    """add's arguments from a spreadsheet row."""
    zips = []
    for zip_code in (z.strip() for z in re.split(r"[,;\n]", row["zip"])):
        if re.fullmatch(r"\d+\.0+", zip_code):
            zip_code = zip_code.split(".")[0]
        if re.fullmatch(r"\d{3,4}", zip_code):  # Excel drops a ZIP's leading zeros (08002)
            zip_code = zip_code.zfill(5)
        zips.append(zip_code)
    agreed = row["agreed"]
    if not agreed:
        agreed = NOT_ASKED
    elif agreed.lower() in ("y", "yes"):
        agreed = f"yes, in {sheet_name}"[:LIMITS["consent"]]
    return argparse.Namespace(
        zip=", ".join(zips), category=_check_category(row["category"]) if row["category"] else "", consent=agreed,
        pictures=row["photos"], **{k: row[k] for k in ("business", "title", "description", "facebook_url", "website",
                                                       "contact_email", "claim_email")})


def _card_key(item):
    """The same card again (whatever its photos): same ZIP, business, title and description."""
    text = "\n".join(" ".join(str(item.get(k) or "").lower().split())
                     for k in ("zipcode", "businessName", "title", "description"))
    return hashlib.sha256(text.encode()).hexdigest()


def cmd_bulk(args):
    path = os.path.abspath(os.path.expanduser(args.file))
    rows, pasted = community_sheet.read(path)
    if not rows:
        raise SystemExit("The spreadsheet has no rows under the headers")
    if pasted:
        print("Note: photos pasted into the spreadsheet aren't used; put the files in the photos folder.")
    log = os.path.splitext(path)[0] + ".posted.csv"
    seen = {}
    if os.path.exists(log):  # also remembers cards since removed, so a take-down isn't undone by a re-run
        with open(log, encoding="utf-8", newline="") as f:
            seen = {r["key"]: "already added from this spreadsheet" for r in csv.DictReader(f)}
    live = _cards(True)
    seen.update({_card_key(c): "already on eabu" for c in live})

    ready, wrong, skipped = [], 0, 0
    for number, row in rows:
        if row["agreed"].lower() in ("n", "no"):
            print(f"\nRow {number}: skipped, they said no")
            skipped += 1
            continue
        try:
            new = []
            for item in build_items(_row_args(row, os.path.basename(path))):
                key = _card_key(item)
                if key in seen:
                    print(f"\nRow {number}: skipped, {seen[key]} "
                          f"({item['businessName'] or item['title']}, {item['zipcode']})")
                    skipped += 1
                else:
                    new.append((key, item))
            if not new:
                continue
            pictures = _row_pictures(row["photos"], os.path.dirname(path))
        except SystemExit as e:
            print(f"\nRow {number}: NOT OK - {e}")
            wrong += 1
            continue
        for key, item in new:
            seen[key] = f"same as row {number}"
            ready.append((number, key, item, pictures))
            print(f"\nRow {number}: ", end="")
            _preview(item, pictures)
        if not row["zip"]:
            print(f"  Note: no ZIP, so it goes to {DEFAULT_ZIP}")
        found = CONTACT_RE.findall(f"{item['title']}\n{item['description']}")
        if found:
            print(f"  Note: the text shows contact details ({', '.join(f.strip() for f in found)}): "
                  "only if they agreed")

    print(f"\n{len(ready)} to add, {skipped} skipped, {wrong} not OK")
    if not ready:
        return
    on_feed = [{"zipcode": c["zipcode"]} for c in live if c.get("status") == "active"]
    on_feed += [{"zipcode": item["zipcode"]} for _, _, item, _ in ready]
    for zip_code in sorted({item["zipcode"] for _, _, item, _ in ready}):
        near = len(helpers.within_miles(zip_code, [dict(c) for c in on_feed]))
        if near > FEED_MAX_CARDS:
            print(f"Note: {near} cards would be near {zip_code}, but the app shows only the newest {FEED_MAX_CARDS}")
    if not args.yes and not _yes(f"Add {len(ready)} card(s) to eabu?" + (
            " (the rows that are not OK are left out; fix them and run this again)" if wrong else "")):
        print("Nothing added.")
        return
    new_log = not os.path.exists(log)
    with open(log, "a", encoding="utf-8", newline="") as f:
        out = csv.writer(f)
        if new_log:
            out.writerow(POSTED_COLUMNS)
        for number, key, item, pictures in ready:
            print(f"\nRow {number}: {item['businessName'] or item['title']}")
            try:
                _save(item, pictures)
            except (BotoCoreError, ClientError) as e:
                raise SystemExit(f"Stopped at row {number}: {e}\nRun it again to add the rest; "
                                 "the rows already added are skipped.")
            out.writerow((key, number, item["zipcode"], item["ID"], item["businessName"], item["title"],
                          _share_url(item)))
            f.flush()
    print(f"\nDone: {len(ready)} added. IDs and links to share: {log}")


def _menu_bulk(args):
    def check(value):
        parts = shlex.split(value)
        if len(parts) != 1 or not os.path.isfile(os.path.expanduser(parts[0])):
            raise SystemExit("Can't find that file")
        return parts[0]
    cmd_bulk(argparse.Namespace(file=_ask("Drag the spreadsheet into this window, then press Enter", check),
                                yes=False))


def cmd_menu(args):
    actions = (("Add a post", cmd_new), ("List the cards", cmd_list), ("See claims waiting", cmd_claims),
               ("Approve a claim", cmd_approve), ("Reject a claim", cmd_reject),
               ("Keep a card another 60 days", cmd_refresh), ("Remove a card", cmd_remove),
               ("Add many posts from a spreadsheet", _menu_bulk), ("Make a blank spreadsheet", cmd_template))
    print("From our community")
    for n, (label, _) in enumerate(actions, 1):
        print(f"  {n}. {label}")

    def check(value):
        if value.isdigit() and 1 <= int(value) <= len(actions):
            return actions[int(value) - 1]
        raise SystemExit(f"Type a number from 1 to {len(actions)}")

    label, fn = _ask("What do you want to do? (type the number)", check)
    if fn in (cmd_new, _menu_bulk, cmd_template):
        return fn(args)
    if fn in (cmd_list, cmd_claims):
        return fn(argparse.Namespace(all=False))
    cmd_list(argparse.Namespace(all=True))

    def number(value):
        if not value.isdigit():
            raise SystemExit("The ID is a number")
        return int(value)

    a = argparse.Namespace(zip=_ask("The card's ZIP or PIN code (first column)", _check_zip),
                           id=_ask("The card's ID (second column)", number), yes=True)
    _get(a.zip, a.id)
    if not _yes(f"{label}: are you sure?"):
        print("Nothing changed.")
        return
    fn(a)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd")
    p.set_defaults(fn=cmd_menu)
    sub.add_parser("new").set_defaults(fn=cmd_new)
    sub.add_parser("template").set_defaults(fn=cmd_template)
    b = sub.add_parser("bulk")
    b.add_argument("file", help="the .xlsx or .csv (photos in a photos folder next to it)")
    b.add_argument("--yes", action="store_true")
    b.set_defaults(fn=cmd_bulk)
    a = sub.add_parser("add")
    a.add_argument("--zip")
    a.add_argument("--category", choices=CATEGORIES)
    a.add_argument("--business")
    a.add_argument("--title")
    a.add_argument("--description")
    a.add_argument("--consent", help="how and when the member agreed")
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
    if args.fn in (cmd_menu, cmd_new, cmd_bulk):
        import readline  # noqa: F401  (long pasted lines: without it macOS cuts them at 1024 characters)
        try:
            args.fn(args)
        except (KeyboardInterrupt, EOFError):
            print("\nStopped.")
        return
    args.fn(args)


if __name__ == "__main__":
    main()
