from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace

from app import pricing
from app.pricing import ContractRow

TODAY = date(2026, 10, 12)


def row(price, f, t):
    return ContractRow(D(price), date.fromisoformat(f), date.fromisoformat(t))


def test_valid_contract_wins():
    c = pricing.select_price(D("11.21"), [row("9.53", "2026-01-01", "2026-12-31")], TODAY)
    assert (c.unit_price, c.price_source, c.contract_price, c.expired) == (D("9.53"), "contract", D("9.53"), None)


def test_contract_bounds_inclusive():
    assert pricing.select_price(D(5), [row("4", "2026-10-12", "2026-10-12")], TODAY).price_source == "contract"


def test_no_contract_uses_list():
    c = pricing.select_price(D("9.30"), [], TODAY)
    assert (c.unit_price, c.price_source, c.contract_price, c.expired) == (D("9.30"), "list", None, None)


def test_expired_contract_uses_list_and_reports_expired():
    old = row("6.89", "2025-01-01", "2025-12-31")
    c = pricing.select_price(D("8.40"), [old], TODAY)
    assert (c.unit_price, c.price_source, c.expired) == (D("8.40"), "list", old)


def test_expired_ignored_when_valid_exists():
    c = pricing.select_price(D(10), [row("7", "2025-01-01", "2025-12-31"), row("8", "2026-01-01", "2026-12-31")], TODAY)
    assert (c.unit_price, c.expired) == (D(8), None)


def test_future_dated_contract_ignored_no_expired():
    c = pricing.select_price(D(10), [row("7", "2026-10-13", "2027-12-31")], TODAY)
    assert (c.unit_price, c.price_source, c.expired) == (D(10), "list", None)


def test_discount_applies_on_top_of_contract_price():
    a = pricing.price_line(12, D("11.21"), D("9.53"), D("22"))
    assert a.net_unit_price == D("7.4334")
    assert a.line_list_total == D("134.52")
    assert a.line_net_total == D("89.20")  # 12 * 7.4334 = 89.2008


def test_rounding_half_up_to_cents():
    # 3 * 0.835 = 2.505 -> 2.51 (half up; banker's would give 2.50)
    assert pricing.price_line(3, D("0.835"), D("0.835"), D(0)).line_net_total == D("2.51")
    # 1 * 10.00 * 0.9995 = 9.995 -> 10.00
    assert pricing.price_line(1, D(10), D(10), D("0.05")).line_net_total == D("10.00")
    assert pricing.price_line(1, D("0.004"), D("0.004"), D(0)).line_net_total == D("0.00")


def test_zero_discount_identity():
    a = pricing.price_line(7, D("12.76"), D("12.76"), D(0))
    assert a.line_net_total == a.line_list_total == D("89.32")


def L(lt, nt, removed=False):
    return SimpleNamespace(line_list_total=D(lt), line_net_total=D(nt), removed=removed)


def test_effective_discount_over_non_removed_lines():
    t = pricing.totals([L("100", "90"), L("100", "80"), L("900", "10", removed=True)])
    assert (t.list_total, t.net_total, t.effective_discount_pct) == (D(200), D(170), D("15.0000"))


def test_effective_discount_boundaries_and_empty():
    assert pricing.effective_discount_pct(D(100), D(75)) == D("25.0000")
    assert pricing.effective_discount_pct(D(100), D(100)) == D("0.0000")
    assert pricing.totals([L("5", "5", removed=True)]) == (D(0), D(0), D("0.0000"))


def test_effective_discount_rounds_to_4dp():
    assert pricing.effective_discount_pct(D("473.08"), D("435.23")) == D("8.0008")
