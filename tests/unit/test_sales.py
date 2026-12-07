"""Sales near you (2026-12-06): weekly sales cards in Discover, ?v=4 gating, the Sales search term."""
import json
from datetime import timedelta
from types import SimpleNamespace

from moto import mock_aws
from test_discover import NOW, TODAY, FakeClaude, enforce, make_discovered, place  # noqa: F401 - enforce is autouse
from test_security import load


def sale(**over):
    s = {"title": "Store closing sale: up to 70% off", "host": "Hendricks Furniture", "kind": "store_closing",
         "address_or_area": "200 MacDade Blvd, Folsom, PA", "what": "Everything in the showroom must go.",
         "starts": "", "ends": (TODAY + timedelta(days=6)).isoformat(),
         "source_url": "https://www.delcotimes.com/2026/11/20/hendricks-closing",
         "source_date": (TODAY - timedelta(days=3)).isoformat(), "confidence": "high"}
    s.update(over)
    return s


class SalesClaude(FakeClaude):
    """save_places for the places call, save_sales for the sales call (told apart by the tools)."""

    def __init__(self, places, sales):
        super().__init__(places)
        self.sales = sales

    def create(self, **kwargs):
        if any(t.get("name") == "save_sales" for t in kwargs["tools"]):
            self.calls.append(kwargs)
            block = SimpleNamespace(type="tool_use", name="save_sales", input={"sales": self.sales, "notes": ""})
            return SimpleNamespace(content=[block], stop_reason="tool_use", usage=None)
        return super().create(**kwargs)


def test_sale_checks_keep_only_recent_local_dated_sales():
    fn = load("eabu-discover")
    old = (TODAY - timedelta(days=20)).isoformat()
    cards = fn.check_sales([
        sale(),
        sale(host="Hendricks Furniture", title="Duplicate host"),                        # one per host
        sale(host="Old News", source_date=old),                                           # page too old
        sale(host="Over Already", ends=(TODAY - timedelta(days=1)).isoformat()),          # ended
        sale(host="Far Off", starts=(TODAY + timedelta(days=20)).isoformat(), ends=""),   # not this week
        sale(host="No Page", source_url="https://www.delcotimes.com/"),                   # homepage only
        sale(host="Maybe", confidence="low"),
        sale(host="Vape Barn", title="Vape clearance"),                                   # prohibited item
        sale(host="Main St Church", kind="community", ends="", starts=(TODAY + timedelta(days=5)).isoformat(),
             title="Church rummage sale"),
    ], TODAY)
    assert [c["place"] for c in cards] == ["Hendricks Furniture", "Main St Church"]
    first = cards[0]
    assert first["topic"] == "sales" and first["kind"] == "sale" and first["category"] == "lifestyle"
    assert first["when"].startswith("Ends ") and first["saleEnds"] == (TODAY + timedelta(days=6)).isoformat()
    assert first["sourceSite"] == "delcotimes.com" and first["mapsUrl"].startswith("https://www.google.com/maps/")
    assert cards[1]["when"].startswith("Starts ")


@mock_aws
def test_area_run_adds_sales_and_a_failed_sales_search_keeps_the_places(monkeypatch):
    table = make_discovered()
    fn = load("eabu-discover")
    monkeypatch.setattr(fn, "fetch_events", lambda z, now: [])
    monkeypatch.setattr(fn, "geocode", lambda a, z: {})
    fn._client = SalesClaude([place()], [sale()])
    assert fn.run_area({"areaZip": "19060"}, now=NOW) == {"saved": 2}
    cards = sorted((r for r in table.scan()["Items"] if r["ID"] != 0), key=lambda r: r["ID"])
    assert [(c["kind"], c["place"]) for c in cards] == [("place", "Taco Heart"), ("sale", "Hendricks Furniture")]
    area = table.get_item(Key={"areaZip": "19060", "ID": 0})["Item"]
    assert "sale hendricks furniture" not in area["shownPlaces"]   # an ongoing sale may show again next week
    sales_call = fn._client.calls[-1]
    assert "ZIP 19060" in sales_call["messages"][0]["content"] and sales_call["model"] == "claude-haiku-5-5"

    def broken(area_zip, today):
        raise RuntimeError("API down")
    monkeypatch.setattr(fn, "ask_sales", broken)
    fn._client = FakeClaude([place()])
    assert fn.run_area({"areaZip": "19060"}, now=NOW) == {"saved": 1}


@mock_aws
def test_get_discovered_sends_sales_only_to_v4_and_hides_ended_ones():
    table = make_discovered()
    table.put_item(Item={"areaZip": "19060", "ID": 0, "zips": ["19060"]})
    future = int(NOW.timestamp()) + 10**8
    table.put_item(Item={"areaZip": "19060", "ID": 2026112301, "headline": "Diner", "expiresAt": future,
                         "weekOf": "2026-11-23", "category": "eat", "kind": "place", "place": "Diner"})
    table.put_item(Item={"areaZip": "19060", "ID": 2026112302, "headline": "Closing sale", "expiresAt": future,
                         "weekOf": "2026-11-23", "category": "lifestyle", "topic": "sales", "kind": "sale",
                         "place": "Hendricks", "saleEnds": "2099-01-01"})
    table.put_item(Item={"areaZip": "19060", "ID": 2026112303, "headline": "Yard sale", "expiresAt": future,
                         "weekOf": "2026-11-23", "category": "lifestyle", "topic": "sales", "kind": "sale",
                         "place": "Elm St", "saleEnds": "2020-01-01"})
    fn = load("eabu-discovered")
    fn._cache = None
    fn.lambda_client = SimpleNamespace(invoke=lambda **kw: None)

    def get(v, q=None):
        params = {"zip": "19060", "v": v, **({"q": q} if q else {})}
        res = fn.lambda_handler({"httpMethod": "GET", "queryStringParameters": params,
                                 "requestContext": {"authorizer": {"claims": {"sub": "viewer"}}}}, None)
        return [i["headline"] for i in json.loads(res["body"])["Items"]]

    assert get("3") == ["Diner"]                       # 2.4 - 2.7.1 never see a sale card
    assert get("4") == ["Diner", "Closing sale"]       # the ended yard sale is hidden
    assert get("4", q="clearance sales") == ["Closing sale"]


def test_sales_term_matches_sale_posts_in_any_category():
    from my_utils import search
    parsed = search.parse_query("clearance sale")
    assert [t["key"] for t in parsed["terms"]] == ["sales"]
    posts = [{"category": "other", "title": "Moving sale: sofa, desk, lamps"},
             {"category": "lifestyle", "title": "Yoga mats on clearance"},
             {"category": "live", "title": "House cleaning"},
             {"category": "eat", "title": "Bakery closing sale, half price cakes"}]
    assert [p["title"] for p in search.rank(posts, parsed, search.post_score)] == [
        "Moving sale: sofa, desk, lamps", "Yoga mats on clearance", "Bakery closing sale, half price cakes"]
    assert search.card_score({"topic": "sales", "kind": "sale", "place": "Hendricks"}, parsed) == 1
