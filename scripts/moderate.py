#!/usr/bin/env python3
"""Act on content reports (App Store guideline 1.2: within 24 hours).

Reports arrive by email (to ReportEmail) and are kept in eabu-feedback. Every command that
changes something only shows what it would do until you add --yes.

    python3 scripts/moderate.py reports                 # open reports, newest first
    python3 scripts/moderate.py reports --all           # include resolved ones
    python3 scripts/moderate.py user <userId>           # their posts, offers, ads, reports, account
    python3 scripts/moderate.py remove-post <category> <listing|request> <zipcode> <ID> --yes
                                                        # delete one post (and its pictures)
    python3 scripts/moderate.py ban <userId> --yes      # disable the account, sign it out everywhere,
                                                        # delete its posts and offers, take its ads down
    python3 scripts/moderate.py unban <userId> --yes    # let the account sign in again (posts stay deleted)
    python3 scripts/moderate.py resolve <reportID> [--note "removed post"] --yes
    python3 scripts/moderate.py remove-discovered <areaZip> <ID> --yes
                                                        # delete a "Discovered near you" find (its report
                                                        # email shows the area ZIP and ID)
    python3 scripts/moderate.py unblock-email <email> --yes
                                                        # lift the 30-day sign-up block left by a
                                                        # deleted account, so the email can sign up now
    python3 scripts/moderate.py delete-account <userId or email> --yes
                                                        # an account deletion request that came by
                                                        # email (www.eabu.net/delete-account: within
                                                        # 7 days): deletes the account and all its data
                                                        # exactly like the app's Delete Account
    python3 scripts/moderate.py set-limit <userId> <posts> --yes
                                                        # let a seller who emailed contact@ post more:
                                                        # <posts> in any 30 days (normal is 15);
                                                        # `set-limit <userId> default --yes` undoes it

category is eat, live, move, lifestyle or other ("Something else": listings only). A listing is a seller's post, a request a buyer's.
The report email shows the category, ZIP and ID. delete-account runs the same code as
scripts/delete_user.py (which also processes the eabu-delete table with --pending).

Runs with your local AWS credentials (needs a Python with boto3).
"""
import argparse
import hashlib
import importlib.util
import os
import sys
from datetime import datetime, timezone

import boto3
from boto3.dynamodb.conditions import Attr, Key

REGION = "us-east-1"
POOL_ID = "us-east-1_G0VobzUMd"
PICTURE_BUCKET = "eabu-identity-pictures"
FEEDBACK_TABLE = "eabu-feedback"
BLOCKED_EMAILS_TABLE = "eabu-blocked-emails"
AD_TABLE = "eabu-advertisement"
DISCOVERED_TABLE = "eabu-discovered"
POST_CREDITS_TABLE = "eabu-post-credits"
POST_LIMIT = 15  # helpers.POST_LIMIT
CATEGORIES = ("eat", "live", "move", "lifestyle", "other")
BUYER_CATEGORIES = ("eat", "live", "move", "lifestyle")  # "other" has seller listings only
ROLES = {"listing": "provider", "request": "consumer"}
PICTURE_SLOTS = ("1", "2", "3", "4")
COUNTER_ID = 100  # the sentinel counter row in every post table

ddb = boto3.resource("dynamodb", region_name=REGION)
s3 = boto3.client("s3", region_name=REGION)
cognito = boto3.client("cognito-idp", region_name=REGION)


def post_table(category, kind):
    return ddb.Table(f"eabu-{category}-{ROLES[kind]}")


def offer_table(category):
    return ddb.Table(f"eabu-{category}-offer")


def _all(method, **kwargs):
    items = []
    while True:
        page = method(**kwargs)
        items += page.get("Items", [])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _num(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def _short(text, n=70):
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


# --- reading -----------------------------------------------------------------------------

def list_reports(include_resolved=False):
    rows = _all(ddb.Table(FEEDBACK_TABLE).scan, FilterExpression=Attr("type").eq("report"))
    if not include_resolved:
        rows = [r for r in rows if r.get("status", "open") == "open"]
    return sorted(rows, key=lambda r: r.get("createdAt", ""), reverse=True)


def posts_of(user_id):
    out = []
    for category in CATEGORIES:
        for kind in ROLES:
            if category not in BUYER_CATEGORIES and kind != "listing":
                continue
            for item in _all(post_table(category, kind).query, IndexName="userId-index",
                             KeyConditionExpression=Key("userId").eq(user_id)):
                if _num(item.get("ID")) != COUNTER_ID:
                    out.append({**item, "_category": category, "_kind": kind})
    return out


def offers_by(user_id):
    """Offers this user made as a seller (pUserId; the offer tables are small, so a scan is fine)."""
    out = []
    for category in BUYER_CATEGORIES:
        for item in _all(offer_table(category).scan, FilterExpression=Attr("pUserId").eq(user_id)):
            out.append({**item, "_category": category})
    return out


def ads_of(user_id):
    return _all(ddb.Table(AD_TABLE).scan, FilterExpression=Attr("ownerUserId").eq(user_id))


def account_status(user_id):
    try:
        user = cognito.admin_get_user(UserPoolId=POOL_ID, Username=user_id)
    except cognito.exceptions.UserNotFoundException:
        return "no account"
    return "enabled" if user.get("Enabled", True) else "DISABLED (banned)"


# --- changing ----------------------------------------------------------------------------

def delete_post(category, kind, item):
    post_table(category, kind).delete_item(Key={"zipcode": item["zipcode"], "ID": item["ID"]})
    if kind == "listing":
        for slot in PICTURE_SLOTS:
            if item.get(f"picture{slot}"):
                s3.delete_object(Bucket=PICTURE_BUCKET, Key=f"listings/{category}/{int(item['ID'])}/{slot}.jpg")


def ban(user_id):
    """Disable the account, end its sessions, delete its posts and offers, take its ads down."""
    counts = {"posts": 0, "offers": 0, "ads": 0}
    cognito.admin_disable_user(UserPoolId=POOL_ID, Username=user_id)
    cognito.admin_user_global_sign_out(UserPoolId=POOL_ID, Username=user_id)
    for post in posts_of(user_id):
        delete_post(post["_category"], post["_kind"], post)
        counts["posts"] += 1
    for offer in offers_by(user_id):
        offer_table(offer["_category"]).delete_item(Key={"zipcode": offer["zipcode"], "ID": offer["ID"]})
        counts["offers"] += 1
    for ad in ads_of(user_id):
        if ad.get("status") != "removed":
            ddb.Table(AD_TABLE).update_item(Key={"zipcode": ad["zipcode"], "ID": ad["ID"]},
                                            UpdateExpression="SET #s = :r",
                                            ExpressionAttributeNames={"#s": "status"},
                                            ExpressionAttributeValues={":r": "removed"})
            counts["ads"] += 1
    return counts


def _deletion_code():
    """The app's own Delete Account code (eabu-delete-user-info), so both delete exactly the same."""
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    sys.path.insert(0, os.path.join(root, "eabu-dish", "python"))
    spec = importlib.util.spec_from_file_location(
        "eabu_delete_user_info", os.path.join(root, "eabu-dish", "eabu-delete-user-info", "app.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def find_accounts(who):
    """User Ids for a User Id, or for an account email (sign-up keeps emails unique, so 0 or 1)."""
    who = who.strip()
    if "@" not in who:
        return [who] if account_status(who) != "no account" else []
    if '"' in who or "\\" in who:
        return []
    users = _all_users(Filter=f'email = "{who}"')
    if not users:  # the filter is exact in some setups; try the lower-case form too
        users = _all_users(Filter=f'email = "{who.lower()}"')
    return [u["Username"] for u in users]


def _all_users(**kwargs):
    users, token = [], None
    while True:
        page = cognito.list_users(UserPoolId=POOL_ID, **kwargs, **({"PaginationToken": token} if token else {}))
        users += page.get("Users", [])
        token = page.get("PaginationToken")
        if not token:
            return users


def account_email(user_id):
    try:
        user = cognito.admin_get_user(UserPoolId=POOL_ID, Username=user_id)
    except cognito.exceptions.UserNotFoundException:
        return None
    return {a["Name"]: a["Value"] for a in user.get("UserAttributes", [])}.get("email")


def delete_account(who, yes):
    """Delete an account and all its data, as the app's Delete Account does (email requests)."""
    found = find_accounts(who)
    if not found:
        print(f"No account for {who}.")
        return 1
    if len(found) > 1:
        print(f"{len(found)} accounts use {who}: {', '.join(found)}. Run it again with the User Id.")
        return 1
    uid = found[0]
    ads = [a for a in ads_of(uid) if a.get("status") != "removed"]
    print(f"{uid}: {account_status(uid)}, account email {account_email(uid) or '(none)'}")
    print(f"  {len(posts_of(uid))} post(s), {len(offers_by(uid))} offer(s) made, {len(ads)} ad(s), "
          f"plus favourites, interest, ratings, reports, pictures and post credits.")
    print("  Check the request came from the account email above before deleting.")
    if any(a.get("paid") is True and a.get("autoRenew") is not False for a in ads):
        print("  They have a paid ad: deleting doesn't cancel its Apple subscription; tell them to cancel it on their iPhone.")
    if not yes:
        print("Nothing deleted. Add --yes to delete the account and all its data for good.")
        return 0
    counts = _deletion_code().delete_user(uid)
    print(f"Deleted {uid}: {sum(counts.values())} row(s) removed; the email can't sign up again for 30 days.")
    print("Reply to them to confirm it's done.")
    return 0


def unban(user_id):
    cognito.admin_enable_user(UserPoolId=POOL_ID, Username=user_id)


def resolve(report_id, note=""):
    matches = [r for r in list_reports(include_resolved=True) if str(r["ID"]) == str(report_id)]
    if not matches:
        return None
    row = matches[0]
    names, values = {"#s": "status"}, {":s": "resolved"}
    expr = "SET #s = :s"
    if note:
        expr += ", resolution = :n"
        values[":n"] = note[:500]
    ddb.Table(FEEDBACK_TABLE).update_item(Key={"createdAt": row["createdAt"], "ID": row["ID"]},
                                          UpdateExpression=expr, ExpressionAttributeNames=names,
                                          ExpressionAttributeValues=values)
    return row


# --- command line ------------------------------------------------------------------------

def _print_report(r):
    where = " / ".join(str(r[k]) for k in ("category", "zipcode", "itemId") if r.get(k))
    print(f"#{r['ID']}  {str(r.get('createdAt', ''))[:16]}  [{r.get('status', 'open')}]  "
          f"{r.get('reason')} {r.get('contentType')}")
    print(f"    reported: {r.get('reportedUserId')}   by: {r.get('reporterUserId')}   where: {where or '-'}")
    if r.get("title"):
        print(f"    title: {_short(r['title'])}")
    if r.get("details"):
        print(f"    details: {_short(r['details'], 200)}")
    if r.get("resolution"):
        print(f"    resolution: {r['resolution']}")


def email_hash(email):
    """Same as helpers.email_hash: the block table only stores this hash, never the email."""
    return hashlib.sha256(str(email).strip().lower().encode("utf-8")).hexdigest()


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("reports")
    r.add_argument("--all", action="store_true")
    u = sub.add_parser("user")
    u.add_argument("user_id")
    rp = sub.add_parser("remove-post")
    rp.add_argument("category", choices=CATEGORIES)
    rp.add_argument("kind", choices=tuple(ROLES))
    rp.add_argument("zipcode")
    rp.add_argument("item_id", type=int)
    rp.add_argument("--yes", action="store_true")
    for name in ("ban", "unban"):
        b = sub.add_parser(name)
        b.add_argument("user_id")
        b.add_argument("--yes", action="store_true")
    rs = sub.add_parser("resolve")
    rs.add_argument("report_id")
    rs.add_argument("--note", default="")
    rs.add_argument("--yes", action="store_true")
    rd = sub.add_parser("remove-discovered")
    rd.add_argument("area_zip")
    rd.add_argument("item_id", type=int)
    rd.add_argument("--yes", action="store_true")
    ue = sub.add_parser("unblock-email")
    ue.add_argument("email")
    ue.add_argument("--yes", action="store_true")
    da = sub.add_parser("delete-account")
    da.add_argument("who", help="User Id or account email")
    da.add_argument("--yes", action="store_true")
    sl = sub.add_parser("set-limit")
    sl.add_argument("user_id")
    sl.add_argument("posts", help="posts in any 30 days, or 'default'")
    sl.add_argument("--yes", action="store_true")
    args = p.parse_args(argv)

    if args.cmd == "reports":
        rows = list_reports(args.all)
        print(f"{len(rows)} {'' if args.all else 'open '}report(s)\n")
        for row in rows:
            _print_report(row)
            print()
        return 0

    if args.cmd == "user":
        uid = args.user_id
        print(f"Account {uid}: {account_status(uid)}\n")
        posts = posts_of(uid)
        print(f"Posts ({len(posts)}):")
        for x in posts:
            print(f"  {x['_category']} {x['_kind']} {x['zipcode']} {x['ID']}  {_short(x.get('title'))}")
        offers = offers_by(uid)
        print(f"\nOffers made ({len(offers)}):")
        for x in offers:
            print(f"  {x['_category']} {x['zipcode']} {x['ID']} on request {x.get('itemId')}  {_short(x.get('offerDescription'))}")
        ads = ads_of(uid)
        print(f"\nAds ({len(ads)}):")
        for x in ads:
            print(f"  {x['zipcode']} {x['ID']} [{x.get('status')}]  {_short(x.get('title'))}")
        against = [x for x in list_reports(True) if x.get("reportedUserId") == uid]
        print(f"\nReports about them ({len(against)}):")
        for x in against:
            _print_report(x)
        return 0

    if args.cmd == "remove-post":
        table = post_table(args.category, args.kind)
        item = table.get_item(Key={"zipcode": args.zipcode, "ID": args.item_id}).get("Item")
        if not item or args.item_id == COUNTER_ID:
            print("No such post (check category, listing/request, ZIP and ID).")
            return 1
        print(f"{args.category} {args.kind} {args.zipcode} {args.item_id} by {item.get('userId')}: {_short(item.get('title'))}")
        if not args.yes:
            print("Not deleted. Add --yes to delete it.")
            return 0
        delete_post(args.category, args.kind, item)
        print("Deleted.")
        return 0

    if args.cmd == "ban":
        uid = args.user_id
        status = account_status(uid)
        if status == "no account":
            print(f"{uid}: no such account.")
            return 1
        print(f"{uid}: {status}; {len(posts_of(uid))} post(s), {len(offers_by(uid))} offer(s), "
              f"{len([a for a in ads_of(uid) if a.get('status') != 'removed'])} ad(s) to take down.")
        if not args.yes:
            print("Nothing changed. Add --yes to ban.")
            return 0
        counts = ban(uid)
        print(f"Banned {uid}: account disabled and signed out; deleted {counts['posts']} post(s) "
              f"and {counts['offers']} offer(s); took down {counts['ads']} ad(s).")
        print("A paid ad's Apple subscription keeps renewing until the advertiser cancels it or Apple refunds it.")
        return 0

    if args.cmd == "unban":
        uid = args.user_id
        print(f"{uid}: {account_status(uid)}")
        if not args.yes:
            print("Nothing changed. Add --yes to let them sign in again.")
            return 0
        unban(uid)
        print(f"{uid} can sign in again. Their deleted posts stay deleted.")
        return 0

    if args.cmd == "resolve":
        if not args.yes:
            print(f"Would mark report #{args.report_id} resolved. Add --yes.")
            return 0
        row = resolve(args.report_id, args.note)
        if not row:
            print(f"No report #{args.report_id}.")
            return 1
        print(f"Report #{args.report_id} marked resolved.")
        return 0
    if args.cmd == "remove-discovered":
        table = ddb.Table(DISCOVERED_TABLE)
        key = {"areaZip": args.area_zip, "ID": args.item_id}
        item = table.get_item(Key=key).get("Item") if args.item_id else None
        if not item:
            print("No such find (check the area ZIP and ID).")
            return 1
        print(f"{args.area_zip} {args.item_id}: {_short(item.get('headline'))} at {_short(item.get('place'), 40)}"
              f" ({item.get('sourceUrl')})")
        if not args.yes:
            print("Not deleted. Add --yes to delete it.")
            return 0
        table.delete_item(Key=key)
        print("Deleted. Phones may show it for up to 10 more minutes (the API caches finds).")
        return 0
    if args.cmd == "unblock-email":
        table = ddb.Table(BLOCKED_EMAILS_TABLE)
        key = {"emailHash": email_hash(args.email)}
        row = table.get_item(Key=key).get("Item")
        if not row:
            print("That email isn't blocked; it can sign up already.")
            return 0
        until = datetime.fromtimestamp(int(row.get("expiresAt", 0)), timezone.utc).strftime("%Y-%m-%d")
        print(f"Blocked from signing up until {until} (a deleted account used it).")
        if not args.yes:
            print("Nothing changed. Add --yes to let it sign up now.")
            return 0
        table.delete_item(Key=key)
        print("Unblocked: this email can create a new account now.")
        return 0
    if args.cmd == "delete-account":
        return delete_account(args.who, args.yes)
    if args.cmd == "set-limit":
        return set_limit(args.user_id, args.posts, args.yes)
    return 1


def set_limit(user_id, posts, yes):
    """Set (or with 'default', remove) the seller's own post limit (`freeLimit`)."""
    if posts != "default" and (not posts.isdigit() or not 1 <= int(posts) <= 1000):
        print("posts must be a number from 1 to 1000, or 'default'.")
        return 1
    status = account_status(user_id)
    if status == "no account":
        print(f"{user_id}: no such account.")
        return 1
    table = ddb.Table(POST_CREDITS_TABLE)
    current = (table.get_item(Key={"userId": user_id}).get("Item") or {}).get("freeLimit")
    now = f"{int(current)} (set by hand)" if current is not None else f"{POST_LIMIT} (default)"
    new = f"{POST_LIMIT} (default)" if posts == "default" else posts
    print(f"{user_id} ({status}): {now} posts in any 30 days -> {new}")
    if not yes:
        print("Nothing changed. Add --yes to change it.")
        return 0
    if posts == "default":
        table.update_item(Key={"userId": user_id}, UpdateExpression="REMOVE freeLimit")
    else:
        table.update_item(Key={"userId": user_id}, UpdateExpression="SET freeLimit = :n",
                          ExpressionAttributeValues={":n": int(posts)})
    print("Done. It applies to their next post.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
