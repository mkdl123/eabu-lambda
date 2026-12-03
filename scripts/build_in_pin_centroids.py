#!/usr/bin/env python3
"""Rebuild eabu-dish/python/my_utils/in_pin_centroids.csv from India Post's post office list.

    python3 scripts/build_in_pin_centroids.py pincode.csv [--dry-run] [--compare 781005:781301 ...]

pincode.csv is India Post's "All India Pincode Directory" (data.gov.in, Government Open Data
Licence - India), e.g. the copy at github.com/dropdevrahul/pincodes-india. It has a latitude and
longitude per post office, so each PIN gets the median of its own offices instead of the old
GeoNames file's district-level point (8,600 PINs shared a point; Barpeta-Guwahati came out 31 km
instead of 75).

Cleaning: latitude/longitude swapped is fixed and points outside India or unparsable are dropped.
Many offices typed degrees.minutes into the decimal field (22 deg 34 min as 22.34, ~30 km off), so each
office is read both ways and the PIN takes the point most of its offices agree on (ties: nearest the
district's point); offices more than OUTLIER_KM from it are dropped and the median taken. A PIN with
no usable office keeps its old point, so no PIN disappears. Checked against Amazon Location on 200
random PINs (2026-12-03): median error 13.5 km before, 3.6 km after.
"""
import argparse
import csv
import math
import os
import statistics
import sys

OUT = os.path.join(os.path.dirname(__file__), "..", "eabu-dish", "python", "my_utils", "in_pin_centroids.csv")
OUTLIER_KM = 40
LAT, LON = (6.0, 37.5), (68.0, 97.5)  # India's bounding box
HEADER = ("# India PIN code centroids: zip,lat,lon (median of the PIN's post offices). Source: India Post, "
          "All India Pincode Directory (data.gov.in, Government Open Data Licence - India); "
          "GeoNames (CC BY 4.0, geonames.org) for PINs without coordinates there.\n")


def km(a, b):
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(b[1] - a[1]) / 2) ** 2
    return 6371 * 2 * math.asin(min(1.0, math.sqrt(h)))


def in_india(lat, lon):
    return LAT[0] <= lat <= LAT[1] and LON[0] <= lon <= LON[1]


def office_point(row):
    try:
        lat, lon = float(row["Latitude"]), float(row["Longitude"])
    except (TypeError, ValueError):
        return None
    if in_india(lat, lon):
        return lat, lon
    if in_india(lon, lat):
        return lon, lat
    return None


def median_point(points):
    return statistics.median(p[0] for p in points), statistics.median(p[1] for p in points)


def _dms(value):
    """22.3434 typed as degrees.minutes(seconds) means 22 deg 34.34 min = 22.5723. None if it can't be."""
    deg = int(value)
    minutes = (value - deg) * 100
    return deg + minutes / 60 if minutes < 60 else None


def readings(point):
    """The office's point as given, then as degrees.minutes if that reading is possible and in India.
    Many offices typed degrees and minutes into a decimal field, which moves them ~30 km."""
    out = [point]
    lat, lon = _dms(point[0]), _dms(point[1])
    if lat is not None and lon is not None and in_india(lat, lon):
        out.append((lat, lon))
    return out


AGREE_KM = 8


def _consensus(offices, reference=None):
    """The point most of the PIN's offices agree on, reading each office either way. Ties go to
    the reading nearest reference (the district's point), else to the office's own reading."""
    candidates = [(r, i == 0) for o in offices for i, r in enumerate(o)]

    def score(c):
        point, as_given = c
        votes = sum(any(km(point, r) <= AGREE_KM for r in o) for o in offices)
        near = -km(point, reference) if reference else 0
        return votes, near, as_given

    best_c = max(candidates, key=score)
    best, votes = best_c[0], score(best_c)[0]
    chosen = [min(o, key=lambda r: km(r, best)) for o in offices]
    kept = [p for p in chosen if km(p, best) <= OUTLIER_KM] or chosen
    return median_point(kept), votes


def pin_centroids(rows):
    offices, district_of = {}, {}
    for row in rows:
        pin = str(row.get("Pincode", "")).strip()
        if len(pin) != 6 or not pin.isdigit() or pin[0] == "0":
            continue
        point = office_point(row)
        if point:
            offices.setdefault(pin, []).append(readings(point))
            district_of.setdefault(pin, (row.get("StateName", ""), row.get("District", "")))
    # Pass 1: each PIN on its own. Pass 2: ties settled toward the district's median PIN point.
    first = {pin: _consensus(o)[0] for pin, o in offices.items()}
    by_district = {}
    for pin, point in first.items():
        by_district.setdefault(district_of[pin], []).append(point)
    district_point = {d: median_point(p) for d, p in by_district.items()}
    return {pin: _consensus(o, district_point[district_of[pin]]) for pin, o in offices.items()}


def choose(new, old):
    """Every PIN India Post has a point for takes it; the rest keep the old point. (Keeping the old
    point when only one office backs the new one was tried and checked against Amazon Location on
    400 PINs: it made things worse, as lone offices are right more often than the district point.)"""
    out = dict(old)
    out.update({pin: point for pin, (point, _votes) in new.items()})
    return out


def load_old(path):
    old = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.startswith("#"):
                continue
            pin, lat, lon = line.rstrip("\n").split(",")
            old[pin] = (float(lat), float(lon))
    return old


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("source")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--compare", nargs="*", default=[], help="PIN pairs a:b to print old and new distances for")
    args = ap.parse_args()

    with open(args.source, encoding="utf-8", errors="replace") as f:
        new = pin_centroids(csv.DictReader(f))
    old = load_old(OUT)
    merged = choose(new, old)
    moved = sorted((km(old[p], merged[p]) for p in old if p in merged), reverse=True)
    print(f"PINs: {len(merged)} ({len(new)} from India Post, {len(set(old) - set(new))} kept from GeoNames, "
          f"{len(set(new) - set(old))} new)")
    if moved:
        print(f"Moved: median {statistics.median(moved):.1f} km, "
              f"over 20 km: {sum(m > 20 for m in moved)}, over 50 km: {sum(m > 50 for m in moved)}")
    print(f"Distinct points: {len(set(old.values()))} before, {len(set(merged.values()))} after")
    for pair in args.compare:
        a, b = pair.split(":")
        line = f"{a}-{b}: "
        if a in old and b in old:
            line += f"old {km(old[a], old[b]):.0f} km, "
        line += f"new {km(merged[a], merged[b]):.0f} km" if a in merged and b in merged else "unknown"
        print(line)
    if args.dry_run:
        return
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(HEADER)
        for pin in sorted(merged):
            lat, lon = merged[pin]
            f.write(f"{pin},{lat:.4f},{lon:.4f}\n")
    print(f"Wrote {OUT}")


if __name__ == "__main__":
    sys.exit(main())
