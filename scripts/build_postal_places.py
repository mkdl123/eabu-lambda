#!/usr/bin/env python3
"""Build eabu-dish/python/my_utils/postal_places.tsv: a place name for each US ZIP and India PIN,
shown in the app beside the code ("781005 (Dispur, Assam)", "19060 (Garnet Valley, PA)").

    python3 scripts/build_postal_places.py --india pincode.csv --us US.txt [--dry-run]

--india: India Post's All India Pincode Directory (data.gov.in, Government Open Data Licence - India),
  e.g. the copy at github.com/dropdevrahul/pincodes-india. Name = the PIN's main post office
  (head office, else a sub office, else a branch; a GPO wins, being the city's; else the shortest
  name) without its "S.O"/"H.O"/"B.O"/"GPO", then the state.
--us: GeoNames US postal codes (download.geonames.org/export/zip/US.zip, CC BY 4.0). Name = place, state code.
"""
import argparse
import csv
import os
import re
import sys

OUT = os.path.join(os.path.dirname(__file__), "..", "eabu-dish", "python", "my_utils", "postal_places.tsv")
HEADER = ("# Place names for postal codes: code<TAB>name. India: India Post, All India Pincode Directory "
          "(data.gov.in, Government Open Data Licence - India). US: GeoNames (CC BY 4.0, geonames.org).\n")
TYPE_RANK = {"HO": 0, "PO": 1, "BO": 2}  # PO = sub office in this file
_OFFICE_WORDS = re.compile(r"\b(?:G\.?P\.?O|[HSB]\.?\s?O)\b\.?", re.I)
_SMALL = {"and", "of", "the"}


def title(text):
    words = text.lower().split()
    return " ".join(w if (i and w in _SMALL) else w[:1].upper() + w[1:] for i, w in enumerate(words))


FIXES = {"Kolkatta": "Kolkata"}  # India Post's own spellings that look wrong to users


def office_name(raw):
    name = " ".join(_OFFICE_WORDS.sub(" ", raw).split()).strip(" .,-")
    name = title(name) if name.isupper() or name.islower() else name
    name = name.replace("( ", "(").replace(" )", ")")
    if name.count("(") > name.count(")"):  # "Bazarghat (Karimganj" in the source
        name += ")"
    return FIXES.get(name, name)


def india_places(rows):
    best = {}
    for row in rows:
        pin = str(row.get("Pincode", "")).strip()
        if len(pin) != 6 or not pin.isdigit() or pin[0] == "0":
            continue
        raw = str(row.get("OfficeName", "")).strip()
        name = office_name(raw)
        state = title(str(row.get("StateName", "")).strip())
        if not name or not state:
            continue
        is_gpo = bool(re.search(r"\bG\.?P\.?O\b", raw, re.I))
        key = (TYPE_RANK.get(row.get("OfficeType"), 3), not is_gpo, len(name), name)
        if pin not in best or key < best[pin][0]:
            best[pin] = (key, f"{name}, {state}")
    return {pin: v[1] for pin, v in best.items()}


def us_places(lines):
    out = {}
    for line in lines:
        parts = line.rstrip("\n").split("\t")
        if len(parts) < 5 or parts[0] != "US" or not re.fullmatch(r"\d{5}", parts[1]):
            continue
        place, state = parts[2].strip(), parts[4].strip()
        if place and state:
            out.setdefault(parts[1], f"{place}, {state}")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--india", required=True)
    ap.add_argument("--us", required=True)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    with open(args.india, encoding="utf-8", errors="replace") as f:
        places = india_places(csv.DictReader(f))
    india = len(places)
    with open(args.us, encoding="utf-8") as f:
        places.update(us_places(f))
    print(f"{india} India PINs, {len(places) - india} US ZIPs")
    for z in ("781005", "781301", "560034", "110001", "400001", "700001", "19060", "33101", "10001"):
        print(f"  {z}: {places.get(z)}")
    if args.dry_run:
        return
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(HEADER)
        for z in sorted(places):
            f.write(f"{z}\t{places[z]}\n")
    print(f"Wrote {OUT} ({os.path.getsize(OUT) // 1024} KB)")


if __name__ == "__main__":
    sys.exit(main())
