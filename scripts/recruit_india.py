#!/usr/bin/env python3
"""Seller recruitment for India: find local businesses near a city or PIN code and save a CSV.

The India version of `recruit.py find` (same Overture Maps Places data, same filters: open or
high-confidence, no chains, within --km). It only builds the list; it sends nothing. India
invites are not set up yet (the email wording and footer follow US rules), so review the CSV and
decide separately how to contact anyone on it.

    python3 scripts/recruit_india.py cities
    python3 scripts/recruit_india.py find --city bengaluru --category catering
    python3 scripts/recruit_india.py find --city bengaluru --category all --km 15 --crawl
    python3 scripts/recruit_india.py find --pin 560034 --category beauty
    python3 scripts/recruit_india.py find --pin 560034 --lat 12.935 --lng 77.624 --category catering
    python3 scripts/recruit_india.py find --city mumbai --name "tiffin,dabba,mess,home food,meals" --km 25

--name keeps only businesses whose name contains one of the words (comma-separated, any case,
whole words; "Tiffins" and "Dabbawala" match too). With food words it also looks at restaurants, where many
tiffin services are listed; --category is then optional (catering by default).

India's map data marks no place "open", so places need confidence 0.8+ (as in the US) unless
--min-confidence is lower; the script says how many it left out. 0.5 is a fair middle ground.
    python3 scripts/recruit_india.py types --city bengaluru       # Overture types found there

Why a city or a lat/lng: the bundled PIN centroids (in_pin_centroids.csv) are district-level, so
99 of Bengaluru's 109 PINs share one point near the airport, about 28 km from the centre. --pin
alone warns when its point is shared like that; give --lat/--lng (or --city) to search the right place.

Output: recruit/in-<city or PIN>-<category>[-<first name word>]-<date>.csv (gitignored: other businesses' contact details).
"""
import argparse
import csv
import importlib.util
import os
import re
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("recruit", os.path.join(HERE, "recruit.py"))
recruit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(recruit)

PIN_CENTROIDS = os.path.join(recruit.ROOT, "eabu-dish", "python", "my_utils", "in_pin_centroids.csv")
KM_PER_MILE = 1.609344

# City centres (lat, lng, a central PIN for the file name).
CITIES = {
    "bengaluru": (12.9750, 77.6050, "560001"),
    "mumbai": (19.0760, 72.8777, "400001"),
    "delhi": (28.6315, 77.2167, "110001"),
    "hyderabad": (17.3850, 78.4867, "500001"),
    "chennai": (13.0827, 80.2707, "600001"),
    "kolkata": (22.5726, 88.3639, "700001"),
    "pune": (18.5204, 73.8567, "411001"),
    "ahmedabad": (23.0225, 72.5714, "380001"),
}
CITY_ALIASES = {"bangalore": "bengaluru", "bangaluru": "bengaluru", "bombay": "mumbai",
                "new delhi": "delhi", "madras": "chennai", "calcutta": "kolkata"}

# India extras on top of recruit.CATEGORIES: bakeries and sweet/cake shops are common small food sellers.
INDIA_EXTRA = {"catering": ["bakery", "dessert_shop", "patisserie_cake_shop"]}
CATEGORIES = {c: types + INDIA_EXTRA.get(c, []) for c, types in recruit.CATEGORIES.items()}
PIN_RE = re.compile(r"[1-9]\d{5}")
# With --name, catering also searches these: many tiffin services and messes are listed as restaurants.
NAME_FOOD_TYPES = {"restaurant", "indian_restaurant", "fast_food_restaurant", "vegetarian_restaurant",
                   "food_and_drink", "food_stand", "food_court", "cafe", "cafeteria", "diner",
                   "home_cooking", "food", "breakfast_and_brunch_restaurant"}


def name_matcher(value):
    """Regex for --name words, or None. "home food" matches "Home Food" and "home-food"."""
    words = [" ".join(w.split()) for w in (value or "").split(",") if w.strip()]
    if not words:
        return None
    parts = [r"[\s\-]+".join(map(re.escape, w.split())) for w in words]
    # whole words, plus plurals and -wala: "Tiffins", "Dabbawala", but "mess" never matches "Message"
    return re.compile(r"\b(?:" + "|".join(parts) + r")(?:s|es|wala|walla|wallah|wale)?\b", re.I)


def is_food_type(tax):
    return tax in NAME_FOOD_TYPES or tax.endswith("_restaurant")


def norm_pin(value):
    pin = re.sub(r"\s", "", value or "")
    return pin if PIN_RE.fullmatch(pin) else ""


def pin_centroid(pin):
    """((lat, lng), how many PINs share that point) or (None, 0)."""
    points, mine = {}, None
    with open(PIN_CENTROIDS) as f:
        for line in f:
            if line.startswith("#") or "," not in line:
                continue
            code, lat, lng = line.strip().split(",")[:3]
            points[(lat, lng)] = points.get((lat, lng), 0) + 1
            if code == pin:
                mine = (lat, lng)
    if mine is None:
        return None, 0
    return (float(mine[0]), float(mine[1])), points[mine]


def centre(args):
    """(lat, lng, label) from --city, or --pin with optional --lat/--lng."""
    if args.city:
        name = CITY_ALIASES.get(args.city.strip().lower(), args.city.strip().lower())
        if name not in CITIES:
            sys.exit(f"unknown city {args.city!r}; known: {', '.join(CITIES)} (or use --pin with --lat/--lng)")
        lat, lng, _ = CITIES[name]
        if args.lat is not None and args.lng is not None:
            lat, lng = args.lat, args.lng
        return lat, lng, name
    pin = norm_pin(args.pin)
    if not pin:
        sys.exit("give --city, or --pin with a 6-digit India PIN code")
    if args.lat is not None and args.lng is not None:
        return args.lat, args.lng, pin
    point, shared = pin_centroid(pin)
    if point is None:
        sys.exit(f"unknown PIN {pin}; give --lat/--lng for it")
    if shared > 1:
        print(f"warning: PIN {pin}'s point is shared by {shared} PINs (district level), so the search "
              f"may be far from it; add --lat/--lng for the real place", file=sys.stderr)
    return point[0], point[1], pin


def places(args):
    lat, lng, label = centre(args)
    if args.lat is not None and args.lng is not None:
        label = f"{label}-{args.lat:.3f}_{args.lng:.3f}"
    radius_mi = max(1, round(args.km / KM_PER_MILE))
    rows, release = recruit.area_places(f"in-{label}", lat, lng, radius_mi)
    return lat, lng, label, rows, release


def find(args):
    lat, lng, label, rows, release = places(args)
    match = name_matcher(getattr(args, "name", None))
    category = args.category or "catering"
    cats = list(CATEGORIES) if category == "all" else [category]
    tax_to_cat = {t: c for c in cats for t in CATEGORIES[c]}

    seen, out, low_conf = set(), [], 0
    for (pid, name, tax, status, conf, phones, websites, emails, street, city, region, pzip,
         plat, plng, brand) in rows:
        if brand or not name:
            continue
        if match and not match.search(name):
            continue
        # with --name, a restaurant named "... Tiffin" counts too, as catering (Eat)
        restaurant = bool(match) and "catering" in cats and is_food_type(tax or "")
        if tax not in tax_to_cat and not restaurant:
            continue
        if status in ("permanently_closed", "temporarily_closed"):
            continue
        if status != "open" and (conf or 0) < args.min_confidence:
            low_conf += 1
            continue
        km = recruit.miles(lat, lng, plat, plng) * KM_PER_MILE
        if km > args.km:
            continue
        email = next((e for e in map(recruit.clean_email, emails or []) if e), "")
        phone = (phones or [""])[0]
        website = (websites or [""])[0]
        key = email or phone or (name or "").lower()
        if not name or key in seen:
            continue
        seen.add(key)
        cat = tax_to_cat.get(tax, "catering")
        out.append({"name": name, "category": cat, "eabu": recruit.EABU_CATEGORY[cat], "type": tax,
                    "email": email, "email_from": "overture" if email else "", "phone": phone,
                    "website": website, "street": street or "", "city": city or "",
                    "state": region or "", "pin": norm_pin(pzip), "km": round(km, 1),
                    "status": status or "unknown", "confidence": round(conf or 0, 2),
                    "site_ok": "", "overture_id": pid})

    if args.crawl:
        todo = [r for r in out if r["website"]]
        print(f"checking {len(todo)} websites ...", file=sys.stderr)
        with ThreadPoolExecutor(max_workers=8) as pool:
            for r, (email, ok) in zip(todo, pool.map(lambda r: recruit.crawl_email(r["website"]), todo)):
                r["site_ok"] = "yes" if ok else "no"
                if not r["email"] and email:
                    r["email"], r["email_from"] = email, "website"
        out = [r for r in out if r["site_ok"] != "no"]

    out.sort(key=lambda r: (r["email"] == "", r["category"], r["km"]))
    os.makedirs(recruit.OUT_DIR, exist_ok=True)
    suffix = ""
    if match:
        first = re.sub(r"[^a-z0-9]+", "", args.name.split(",")[0].lower())
        suffix = f"-{first}" if first else ""
    path = os.path.join(recruit.OUT_DIR, f"in-{label}-{category}{suffix}-{date.today()}.csv")
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(out[0].keys()) if out else ["name"])
        w.writeheader()
        w.writerows(out)

    with_email = sum(1 for r in out if r["email"])
    with_phone = sum(1 for r in out if r["phone"])
    print(f"Overture release {release}; {len(out)} businesses within {args.km} km of {label}, "
          f"{with_email} with an email, {with_phone} with a phone.")
    by_cat = Counter(r["category"] for r in out)
    for c in sorted(by_cat):
        e = sum(1 for r in out if r["category"] == c and r["email"])
        print(f"  {c:<10} {by_cat[c]:>4} businesses, {e:>4} with email")
    print(f"saved {path}")
    if low_conf:
        print(f"{low_conf} more matched but the map data is less sure they exist (confidence below "
              f"{args.min_confidence}); a lower --min-confidence includes them")


def types(args):
    """The most common Overture types in the area, to tune CATEGORIES."""
    lat, lng, label, rows, release = places(args)
    counts = Counter(r[2] for r in rows if r[2] and recruit.miles(lat, lng, r[12], r[13]) * KM_PER_MILE <= args.km)
    used = {t for ts in CATEGORIES.values() for t in ts}
    print(f"Overture release {release}; {sum(counts.values())} places within {args.km} km of {label}")
    for t, n in counts.most_common(args.top):
        print(f"  {n:>6}  {t}{'  *' if t in used else ''}")
    print("(* = already in a category)")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("cities", help="list the city presets")
    sub.add_parser("categories", help="list the categories and the Overture types in each")

    def where(sp):
        sp.add_argument("--city", help=f"one of: {', '.join(CITIES)}")
        sp.add_argument("--pin", help="6-digit India PIN code")
        sp.add_argument("--lat", type=float, help="search centre (overrides the city/PIN point)")
        sp.add_argument("--lng", type=float)
        sp.add_argument("--km", type=int, default=15)

    f = sub.add_parser("find", help="find businesses and save a CSV to review")
    where(f)
    f.add_argument("--category", choices=list(CATEGORIES) + ["all"],
                   help="required unless --name is given (then catering)")
    f.add_argument("--min-confidence", type=float, default=recruit.MIN_CONFIDENCE_UNKNOWN_STATUS,
                   help="keep places down to this map-data confidence (default 0.8; India data is "
                        "often lower, try 0.5)")
    f.add_argument("--name", help='keep names containing one of these words, e.g. "tiffin,dabba,mess,home food"')
    f.add_argument("--crawl", action="store_true",
                   help="visit websites: find missing emails, drop dead sites (slower)")
    t = sub.add_parser("types", help="most common Overture types in the area")
    where(t)
    t.add_argument("--top", type=int, default=60)
    args = p.parse_args()
    if args.cmd == "find" and not args.category and not args.name:
        p.error("find needs --category (or --name)")
    if getattr(args, "lat", None) is not None and getattr(args, "lng", None) is None:
        p.error("--lat needs --lng")
    if args.cmd == "cities":
        for name, (lat, lng, pin) in CITIES.items():
            print(f"{name:<10} {lat:.4f}, {lng:.4f}  (PIN {pin})")
    elif args.cmd == "categories":
        for c, ts in CATEGORIES.items():
            print(f"{c:<10} ({recruit.EABU_CATEGORY[c]}): {', '.join(ts)}")
    elif args.cmd == "types":
        types(args)
    else:
        find(args)


if __name__ == "__main__":
    main()
