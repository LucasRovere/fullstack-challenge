import httpx

from app.stock_client import MAX_BATCH, HttpStockClient, get_stock_client, set_stock_client
from tests.fakes import FIXTURE, FixtureStockClient

BASE = "http://stock.test"


def make_client(handler, **kw):
    sleeps = []
    c = HttpStockClient(BASE, client=httpx.Client(transport=httpx.MockTransport(handler)), sleep=sleeps.append, **kw)
    return c, sleeps


def fixture_handler(requests=None):
    def handler(request):
        if requests is not None:
            requests.append(request)
        pns = request.url.params["part_numbers"].split(",")
        return httpx.Response(200, json={
            "items": [FIXTURE[p] for p in pns if p in FIXTURE],
            "not_found": [p for p in pns if p not in FIXTURE],
        })

    return handler


def test_batch_200_and_not_found():
    reqs = []
    c, sleeps = make_client(fixture_handler(reqs))
    r = c.get_stock(["RL171482", "RL120374"])
    assert len(reqs) == 1 and str(reqs[0].url).startswith(BASE + "/v1/stock?")
    ok = r["RL171482"]
    assert (ok.status, ok.warehouses) == ("ok", {"DAL": 101, "PHX": 91, "ATL": 66})
    assert ok.as_of.isoformat() == "2026-10-12T08:00:00-05:00"
    assert (r["RL120374"].status, r["RL120374"].warehouses, r["RL120374"].as_of) == ("not_found", None, None)
    assert sleeps == []


def test_503_then_success_honours_retry_after():
    n = {"i": 0}

    def handler(request):
        n["i"] += 1
        if n["i"] == 1:
            return httpx.Response(503, json={"error": "service_unavailable", "retry_after_seconds": 2})
        return fixture_handler()(request)

    c, sleeps = make_client(handler)
    assert c.get_stock(["RL171482"])["RL171482"].status == "ok"
    assert n["i"] == 2 and sleeps == [2.0]


def test_503_exhausted_returns_unavailable_after_3_attempts():
    n = {"i": 0}

    def handler(request):
        n["i"] += 1
        return httpx.Response(503, json={"error": "service_unavailable", "retry_after_seconds": 3})

    c, sleeps = make_client(handler)
    r = c.get_stock(["RL171482", "RL120374"])
    assert {v.status for v in r.values()} == {"unavailable"}
    assert n["i"] == 3 and sleeps == [3.0, 3.0]  # no sleep after the last attempt


def test_transport_error_is_retried():
    n = {"i": 0}

    def handler(request):
        n["i"] += 1
        if n["i"] < 3:
            raise httpx.ConnectError("boom")
        return fixture_handler()(request)

    c, sleeps = make_client(handler)
    assert c.get_stock(["RL171482"])["RL171482"].status == "ok"
    assert n["i"] == 3 and len(sleeps) == 2


def test_chunks_of_50_and_dedupe():
    reqs = []
    c, _ = make_client(fixture_handler(reqs))
    parts = ["P%03d" % i for i in range(120)] + ["P000"]
    r = c.get_stock(parts)
    sizes = [len(q.url.params["part_numbers"].split(",")) for q in reqs]
    assert sizes == [MAX_BATCH, MAX_BATCH, 20] and len(r) == 120
    assert {v.status for v in r.values()} == {"not_found"}


def test_failed_chunk_only_marks_its_parts_unavailable():
    def handler(request):
        pns = request.url.params["part_numbers"].split(",")
        if "P000" in pns:
            return httpx.Response(503, json={"retry_after_seconds": 0})
        return fixture_handler()(request)

    c, _ = make_client(handler)
    r = c.get_stock(["P%03d" % i for i in range(60)])
    assert r["P000"].status == "unavailable" and r["P049"].status == "unavailable"
    assert r["P050"].status == "not_found"


def test_empty_request_makes_no_call():
    c, _ = make_client(lambda r: (_ for _ in ()).throw(AssertionError("no call expected")))
    assert c.get_stock([]) == {}


def test_injection_hook():
    fake = FixtureStockClient()
    set_stock_client(fake)
    assert get_stock_client() is fake
    set_stock_client(None)
    assert isinstance(get_stock_client(), HttpStockClient)
