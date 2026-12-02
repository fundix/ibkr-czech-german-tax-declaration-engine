# tests/test_audit_2026_11_group_d.py
"""
Audit 2026-11, group D: the sale simulator, the sell targets and the
portfolio snapshots.

* W14 — the simulator taxed 15 % of the sale's gain and ignored what the
  year had already realised: a loss this year did not absorb the gain, and
  a base above the 23 % threshold was still taxed at 15 %.
* W16 — it always sold the oldest lots, whatever the run's pairing method.
* W17 — on a run of a closed year it added that year's proceeds and gains
  to a sale dated today.
* W11 — an unreadable sell-target (or filed-years) store was replaced by
  the next save with that one change; every other entry was lost.
* W18 — the daily snapshot was deduplicated per day, not per year.

Synthetic figures: the stub converter values USD at 20 CZK, EUR at 25 CZK.
"""
import json
import sqlite3
from datetime import date
from decimal import Decimal

from src.countries.cz.config import CzTaxConfig
from src.webapp.services import VALUATION_FORMULA_VERSION
from tests.test_webapp_services import _sim_position, stub_service  # noqa: F401 — fixture

THIS_YEAR = date.today().year


def _result(*, existing="700000.00", sec_gains="0", sec_losses="0", base="0",
            limit_applied="0"):
    return {"sections": {
        "cz_10_summary": {"line_items": {
            "annual_limit_applied": limit_applied,
            "annual_limit_eligible_proceeds_czk": existing,
            "annual_limit_threshold_czk": "100000.00",
            "sec_taxable_gains_czk": sec_gains,
            "sec_taxable_losses_czk": sec_losses,
        }},
        "cz_tax_liability": {"line_items": {"combined_taxable_base_czk": base}},
    }}


def _simulate(svc, quantity, result, *, run_year=THIS_YEAR, method="fifo"):
    # 20 USD a share = 400 CZK. Lot A: 10 at 8 EUR (200 CZK), past its time
    # test; lot B: 20 at 10 EUR (250 CZK), still running.
    return svc._compute_simulation(_sim_position(), Decimal(quantity), Decimal("20"),
                                   result, Decimal(0), run_year, method)


# ---------------------------------------------------------------------------
# W14 — the tax a sale adds to the year
# ---------------------------------------------------------------------------

class TestW14MarginalTax:
    def test_a_loss_realised_this_year_absorbs_the_gain(self, stub_service):
        # Sale of 30: lot A +2000 exempt, lot B 20 × 150 = +3000 taxable.
        # The year already lost 2000 on securities: the kind goes from
        # −2000 to +1000, and only 1000 enters the base.
        sim = _simulate(stub_service, "30", _result(sec_losses="2000"))

        assert sim["taxable_gain_czk"] == Decimal("3000")
        assert sim["estimated_tax_czk"] == Decimal("150.00")
        assert sim["year_net_before_czk"] == Decimal("-2000")

    def test_without_anything_realised_it_is_15_percent(self, stub_service):
        sim = _simulate(stub_service, "30", _result())

        assert sim["estimated_tax_czk"] == Decimal("450.00")

    def test_above_the_threshold_the_rate_is_23_percent(self, stub_service):
        threshold = CzTaxConfig().elevated_rate_threshold_for_year(THIS_YEAR)
        base = threshold + Decimal("100000")

        sim = _simulate(stub_service, "30", _result(sec_gains=str(base), base=str(base)))

        assert sim["estimated_tax_czk"] == Decimal("690.00")   # 3000 × 23 %

    def test_crossing_the_annual_limit_is_flagged(self, stub_service):
        # 90 000 realised so far and exempt by the limit, + 30 × 400 = 12 000:
        # over 100 000.
        sim = _simulate(stub_service, "30", _result(existing="90000", limit_applied="1"))

        assert sim["annual_limit"]["under_limit"] is False
        assert sim["limit_crossed"] is True

    def test_crossing_it_when_the_limit_exempted_nothing_is_no_news(self, stub_service):
        # The 90 000 were exempt by the time test: nothing becomes taxable.
        sim = _simulate(stub_service, "30", _result(existing="90000", limit_applied="0"))

        assert sim["limit_crossed"] is False

    def test_staying_under_the_limit_is_tax_free(self, stub_service):
        sim = _simulate(stub_service, "10", _result(existing="50000"))

        assert sim["annual_limit"]["under_limit"] is True
        assert sim["estimated_tax_czk"] == Decimal("0.00")
        assert sim["limit_crossed"] is False


# ---------------------------------------------------------------------------
# W16 — the run's pairing method
# ---------------------------------------------------------------------------

class TestW16PairingMethod:
    def test_lifo_sells_the_newest_lot_first(self, stub_service):
        sim = _simulate(stub_service, "20", _result(), method="lifo")

        assert [(c["acquisition_date"], c["quantity"]) for c in sim["consumed"]] == [
            ("2025-06-01", Decimal("20"))]
        assert sim["taxable_gain_czk"] == Decimal("3000")
        assert sim["exempt_gain_czk"] == Decimal("0")

    def test_fifo_still_sells_the_oldest_first(self, stub_service):
        sim = _simulate(stub_service, "20", _result(), method="fifo")

        assert [c["acquisition_date"] for c in sim["consumed"]] == [
            "2020-01-10", "2025-06-01"]

    def test_weighted_average_prices_every_unit_at_the_average(self, stub_service):
        sim = _simulate(stub_service, "10", _result(), method="weighted_average")

        average = (10 * Decimal("8") + 20 * Decimal("10")) / 30
        (consumed,) = sim["consumed"]
        # The lot keeps its date (and its time test); only the cost averages.
        assert consumed["acquisition_date"] == "2020-01-10" and consumed["exempt"]
        assert consumed["unit_cost_eur"] == average

    def test_optimal_says_it_is_approximated(self, stub_service):
        sim = _simulate(stub_service, "10", _result(), method="optimal")

        assert "FIFO" in sim["pairing_note"]


# ---------------------------------------------------------------------------
# W17 — a run of a closed year
# ---------------------------------------------------------------------------

class TestW17ClosedYear:
    def test_the_closed_years_figures_stay_out(self, stub_service):
        # Last year's run: 90 000 of proceeds and a 2000 loss. Neither is
        # this year's; the estimate starts from nothing.
        sim = _simulate(stub_service, "30", _result(existing="90000", sec_losses="2000"),
                        run_year=THIS_YEAR - 1)

        assert sim["closed_year_run"] is True
        assert sim["annual_limit"]["existing_czk"] == Decimal("0")
        assert sim["estimated_tax_czk"] == Decimal("0.00")   # 12 000 is under the limit

    def test_this_years_run_is_used(self, stub_service):
        sim = _simulate(stub_service, "30", _result(existing="90000"))

        assert sim["closed_year_run"] is False
        assert sim["annual_limit"]["existing_czk"] == Decimal("90000")


# ---------------------------------------------------------------------------
# W11 — an unreadable store is set aside, not overwritten
# ---------------------------------------------------------------------------

class TestW11UnreadableStores:
    def test_sell_targets(self, stub_service):
        path = stub_service.sell_targets_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"targets": {"AAA": {"zones": [}', encoding="utf-8")  # broken

        stub_service._write_sell_targets(
            lambda store: store["targets"].update({"BBB": {"zones": []}}))

        (backup,) = list(path.parent.glob("sell_targets.unreadable-*.json"))
        assert backup.read_text(encoding="utf-8") == '{"targets": {"AAA": {"zones": [}'
        assert json.loads(path.read_text(encoding="utf-8"))["targets"] == {"BBB": {"zones": []}}

    def test_a_readable_store_is_kept_as_it_is(self, stub_service):
        stub_service._write_sell_targets(lambda s: s["targets"].update({"AAA": {}}))
        stub_service._write_sell_targets(lambda s: s["targets"].update({"BBB": {}}))

        path = stub_service.sell_targets_path
        assert not list(path.parent.glob("sell_targets.unreadable-*.json"))
        assert set(json.loads(path.read_text(encoding="utf-8"))["targets"]) == {"AAA", "BBB"}

    def test_filed_years(self, stub_service):
        path = stub_service.filed_years_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('["not", "a", "registry"]', encoding="utf-8")   # wrong shape

        stub_service._write_filed_years(
            lambda store: store["years"].update({"2025": {"pairing_method": "fifo"}}))

        (backup,) = list(path.parent.glob("filed_years.unreadable-*.json"))
        assert backup.read_text(encoding="utf-8") == '["not", "a", "registry"]'


# ---------------------------------------------------------------------------
# W18 — one automatic snapshot per day, per formula AND per year
# ---------------------------------------------------------------------------

class TestW18SnapshotPerYear:
    def test_two_years_opened_the_same_day_both_get_their_point(self, stub_service):
        live = {"total_value_czk": Decimal("1000"), "total_cost_czk": Decimal("900"),
                "quotes_ok": 1, "formula_version": VALUATION_FORMULA_VERSION}

        stub_service._maybe_save_snapshot(THIS_YEAR - 1, live)
        stub_service._maybe_save_snapshot(THIS_YEAR, live)
        stub_service._maybe_save_snapshot(THIS_YEAR, live)   # same year: deduplicated

        with sqlite3.connect(stub_service.data_dir / "portfolio.db") as conn:
            years = [r[0] for r in conn.execute(
                "SELECT tax_year FROM snapshots ORDER BY tax_year")]
        assert years == [THIS_YEAR - 1, THIS_YEAR]
