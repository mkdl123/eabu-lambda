"""Seller recruitment for India: scripts/recruit_india.py (list only, no sending)."""
import argparse
import csv
import importlib.util
import os

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def load():
    spec = importlib.util.spec_from_file_location("recruit_india", os.path.join(ROOT, "scripts", "recruit_india.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def args(**kw):
    base = dict(city=None, pin=None, lat=None, lng=None, km=15, category="catering", crawl=False)
    base.update(kw)
    return argparse.Namespace(**base)


def test_norm_pin():
    m = load()
    assert m.norm_pin("560 001") == "560001"
    assert m.norm_pin("060001") == ""
    assert m.norm_pin("19060") == ""


def test_city_aliases_and_override():
    m = load()
    lat, lng, label = m.centre(args(city="Bangalore"))
    assert label == "bengaluru" and abs(lat - 12.975) < 0.01
    assert m.centre(args(city="bengaluru", lat=12.9, lng=77.6))[:2] == (12.9, 77.6)


def test_shared_pin_point_warns(capsys):
    m = load()
    lat, lng, label = m.centre(args(pin="560034"))
    assert label == "560034" and lat and lng
    assert "shared by" in capsys.readouterr().err


def test_find_filters_and_writes_pin(tmp_path, monkeypatch):
    m = load()
    monkeypatch.setattr(m.recruit, "OUT_DIR", str(tmp_path))
    rows = [
        # id, name, tax, status, conf, phones, websites, emails, street, city, region, zip, lat, lng, brand
        ("a", "Amma Tiffins", "caterer", "open", 0.9, ["+91 98450 00000"], [], ["hi@amma.in"],
         "1 MG Rd", "Bengaluru", "KA", "560 001", 12.976, 77.606, None),
        ("b", "Big Chain Cakes", "bakery", "open", 0.9, [], [], [], "", "", "", "", 12.976, 77.606, "Chain"),
        ("c", "Closed Bakes", "bakery", "permanently_closed", 0.9, [], [], [], "", "", "", "", 12.976, 77.606, None),
        ("d", "Far Sweets", "dessert_shop", "open", 0.9, ["1"], [], [], "", "", "", "", 13.5, 77.6, None),
        ("e", "A Salon", "beauty_salon", "open", 0.9, ["2"], [], [], "", "", "", "", 12.976, 77.606, None),
    ]
    monkeypatch.setattr(m.recruit, "area_places", lambda *a: (rows, "test"))
    m.find(args(city="bengaluru"))
    out = list(csv.DictReader(open(next(tmp_path.glob("in-bengaluru-catering-*.csv")))))
    assert [r["name"] for r in out] == ["Amma Tiffins"]
    assert out[0]["pin"] == "560001" and out[0]["eabu"] == "Eat"
