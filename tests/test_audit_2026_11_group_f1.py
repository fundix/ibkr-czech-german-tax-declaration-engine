# tests/test_audit_2026_11_group_f1.py
"""
Audit 2026-11, group F1: checks and blocks around the §10 result.

* W19 — a run blocked by the year-end positions check ("DO NOT FILE") was
  not counted anywhere: the dashboard card, the "Ke kontrole" tab, the JSON
  warnings and the MCP checklist all said nothing.
* X21 — on such a mismatch the JSON ``warnings`` and the form mapping's
  warnings carried no blocking note.
* V14 — the 100 000 CZK annual limit exempted sales left pending because
  their category is unclear (maybe not a security), overwrote their note and
  dropped them from the review count.
* X02 — with a failed conversion and known proceeds under the limit, every
  sale went pending; the base kept their gains but dropped their losses, so
  it was higher than either possible outcome.
* V16 — the exported ``combined_net_taxable`` added the unfloored securities
  and options results, so a loss in one kind lowered it below the base.
* V17 — the "Osvobozeno" supporting sums added absolute values of gains and
  losses, and the time-test label cited písm. u) for every year.
* D03 — the README cited the time test as §4/1/w.
* D04 — the ``czk`` filter printed "-0,00".
* D05 — an error of the targets import was redirected to the page as
  ``?error=…`` but never shown.

All figures are synthetic.
"""
import datetime
import json
import shutil
import uuid
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

import src.config as config
from src.classification.asset_classifier import AssetClassifier
from src.countries.cz.aggregation_service import run_cz_aggregation
from src.countries.cz.annual_limit import evaluate_annual_limit
from src.countries.cz.config import CzTaxConfig
from src.countries.cz.enums import CzTaxSection
from src.countries.cz.exporters.json_exporter import export_cz_to_json
from src.countries.cz.form_mapping import build_form_mapping
from src.countries.cz.loss_offsetting import CzLossOffsettingResult, compute_loss_offsetting
from src.countries.cz.tax_items import (
    CzExemptionReason,
    CzTaxItem,
    CzTaxItemType,
    CzTaxReviewStatus,
)
from src.countries.cz.time_test import evaluate_time_test
from src.identification.asset_resolver import AssetResolver
from src.webapp.serializers import format_czk
from src.webapp.services import RunService
from tests.support.golden_fx import GoldenCnbProvider, GoldenEcbProvider

ROOT = Path(__file__).resolve().parent.parent
SYNTHETIC = ROOT / "data" / "synthetic_2024"
SYNTHETIC_MAP = {
    "trades.csv": "trades.csv",
    "cash_transactions.csv": "cash_transactions.csv",
    "positions_start_of_year.csv": "positions_start.csv",
    "positions_end_of_year.csv": "positions_end.csv",
    "corporate_actions.csv": "corporate_actions.csv",
}
ZERO = Decimal(0)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _sale(proceeds_czk, gain_loss_czk, *, held_days=200, category="STOCK",
          needs_review=False, estimated=False):
    """A security sale on 2025-06-30 with CZK amounts already known."""
    sold = datetime.date(2025, 6, 30)
    return CzTaxItem(
        item_type=CzTaxItemType.SECURITY_DISPOSAL,
        section=CzTaxSection.CZ_10_SECURITIES,
        source_event_id=uuid.uuid4(),
        asset_symbol="SYN",
        asset_category=category,
        event_date=sold.isoformat(),
        acquisition_date=(sold - datetime.timedelta(days=held_days)).isoformat(),
        holding_period_days=held_days,
        proceeds_czk=None if proceeds_czk is None else Decimal(proceeds_czk),
        gain_loss_czk=None if gain_loss_czk is None else Decimal(gain_loss_czk),
        category_needs_review=needs_review,
        acquisition_date_estimated=estimated,
    )


def _classify(items, year=2025):
    cfg = CzTaxConfig()
    evaluate_time_test(items, cfg, year)
    evaluate_annual_limit(items, cfg, True, year)
    return items


class _FlatCnb(GoldenCnbProvider):
    """25 CZK for one unit of any currency on every day."""

    def _lookup(self, date_of_conversion, ccy):
        return Decimal("1") / Decimal("25"), date_of_conversion


def _processing(**extra):
    base = dict(realized_gains_losses=[], processed_income_events=[],
                asset_resolver=AssetResolver(AssetClassifier()))
    base.update(extra)
    return SimpleNamespace(**base)


_MISMATCH = {"symbol": "SYNB", "description": "SYNTHETIC BETA INC",
             "calculated": Decimal("10"), "reported": Decimal("12")}


# ---------------------------------------------------------------------------
# V14 — the annual limit leaves a sale of unclear category alone
# ---------------------------------------------------------------------------

class TestV14UnclearCategoryIsNotExemptedByTheLimit:
    def test_the_unclear_sale_stays_pending_and_taxable(self):
        clear = _sale("40000", "4000")
        unclear = _sale("30000", "3000", category="PRIVATE_SALE_ASSET",
                        needs_review=True)

        _classify([clear, unclear])

        assert clear.is_exempt and clear.exempt_due_to_annual_limit
        assert not unclear.is_exempt
        assert not unclear.exempt_due_to_annual_limit
        assert unclear.is_taxable and unclear.included_in_tax_base
        assert unclear.tax_review_status is CzTaxReviewStatus.PENDING_MANUAL_REVIEW
        assert unclear.exemption_reason is None
        assert not unclear.qualifies_for_annual_limit

    def test_the_review_note_is_kept_and_states_the_limit_test(self):
        unclear = _sale("30000", "3000", category="PRIVATE_SALE_ASSET",
                        needs_review=True)

        _classify([_sale("40000", "4000"), unclear])

        note = unclear.tax_review_note
        assert "may not be a security" in note
        assert "not applied to this item" in note
        assert "70000" in note and "≤ 100000" in note

    def test_it_still_counts_as_pending_in_the_netting(self):
        unclear = _sale("30000", "3000", category="PRIVATE_SALE_ASSET",
                        needs_review=True)
        items = _classify([_sale("40000", "4000"), unclear])

        netting = compute_loss_offsetting(items, has_fx=True)

        assert netting.securities.item_count_pending == 1
        assert netting.securities.taxable_gains == Decimal("3000")
        assert netting.securities.exempt_annual_limit_total == Decimal("4000")

    def test_its_proceeds_still_count_toward_the_total(self):
        # Conservative: while its category is open, the sale may be a
        # security, so the other sales are not exempted on a total without it.
        clear = _sale("60000", "6000")
        unclear = _sale("50000", "5000", category="PRIVATE_SALE_ASSET",
                        needs_review=True)

        _classify([clear, unclear])

        assert not clear.is_exempt
        assert "110000" in clear.tax_review_note


# ---------------------------------------------------------------------------
# X02 — a failed conversion under the limit: losses are not lost
# ---------------------------------------------------------------------------

class TestX02UndeterminableLimitKeepsLosses:
    def _items(self):
        gain = _sale("40000", "5000")
        loss = _sale("30000", "-3000")
        unconverted = _sale(None, None)
        unconverted.fx_conversion_failed = True
        return gain, loss, unconverted

    def test_gains_and_losses_both_enter_the_base(self):
        gain, loss, unconverted = self._items()
        items = _classify([gain, loss, unconverted])

        netting = compute_loss_offsetting(items, has_fx=True)

        # The base of "the total is over the limit": both items taxable.
        assert netting.securities.taxable_gains == Decimal("5000")
        assert netting.securities.taxable_losses == Decimal("3000")
        assert netting.securities.net_taxable == Decimal("2000")

    def test_the_items_stay_pending_with_their_own_reason(self):
        gain, loss, unconverted = self._items()
        _classify([gain, loss, unconverted])

        for it in (gain, loss):
            assert it.tax_review_status is CzTaxReviewStatus.PENDING_MANUAL_REVIEW
            assert it.annual_limit_undeterminable
            assert "Annual limit undeterminable" in it.tax_review_note
            assert not it.is_exempt
        assert not unconverted.annual_limit_undeterminable

    def test_a_loss_already_pending_on_its_time_test_stays_out(self):
        # Its time test could not be evaluated: the loss may belong to exempt
        # income, which the existing conservative rule keeps out of the base.
        gain, _loss, unconverted = self._items()
        unsure = _sale("20000", "-2500", estimated=True)
        items = _classify([gain, unsure, unconverted])

        netting = compute_loss_offsetting(items, has_fx=True)

        assert not unsure.annual_limit_undeterminable
        assert netting.securities.taxable_losses == ZERO
        assert netting.securities.taxable_gains == Decimal("5000")

    def test_the_limit_is_not_reported_as_applied(self, service):
        meta = service._execute_run("2024-no-cnb", 2024, "daily",
                                    ecb_provider=GoldenEcbProvider(),
                                    cz_fx_provider=_CnbWithoutSeptember10())

        result = service.load_result(meta["run_id"], "daily")
        netting = result["cz_10_netting"]
        # Known proceeds (the OLDCO sale) are under the limit, but the ALPHA
        # sale has none: whether the limit holds is unknown.
        assert Decimal(netting["annual_limit_eligible_proceeds"]) <= Decimal("100000")
        assert netting["annual_limit_applied"] is False


# ---------------------------------------------------------------------------
# V16 — combined_net_taxable adds floored kinds
# ---------------------------------------------------------------------------

class TestV16CombinedNetIsFloored:
    def _netting(self):
        n = CzLossOffsettingResult()
        n.securities.taxable_gains = Decimal("1000")
        n.securities.taxable_losses = Decimal("6000")
        n.options.taxable_gains = Decimal("3000")
        n.compute_combined()
        return n

    def test_a_loss_in_one_kind_does_not_lower_another(self):
        n = self._netting()

        assert n.securities.net_taxable == Decimal("-5000")
        assert n.combined_net_taxable == Decimal("3000")

    def test_the_exported_figure_is_the_floored_one(self):
        n = self._netting()

        assert n.to_line_items("CZK")["combined_net_taxable_czk"] == Decimal("3000.00")

    def test_two_losses_give_zero_not_a_negative(self):
        n = CzLossOffsettingResult()
        n.securities.taxable_losses = Decimal("2000")
        n.options.taxable_losses = Decimal("500")
        n.compute_combined()

        assert n.combined_net_taxable == ZERO


# ---------------------------------------------------------------------------
# V17 — the "Osvobozeno" sums are signed, the label follows the year
# ---------------------------------------------------------------------------

class TestV17ExemptSums:
    def test_time_test_exempt_gain_and_loss_net(self):
        gain = _sale("500000", "5000", held_days=4 * 365)
        loss = _sale("400000", "-2000", held_days=4 * 365)
        items = _classify([gain, loss])
        assert gain.exemption_reason is CzExemptionReason.TIME_TEST_PASSED

        netting = compute_loss_offsetting(items, has_fx=True)

        assert netting.securities.exempt_time_test_total == Decimal("3000")

    def test_annual_limit_exempt_gain_and_loss_net(self):
        items = _classify([_sale("40000", "5000"), _sale("30000", "-2000")])

        netting = compute_loss_offsetting(items, has_fx=True)

        assert netting.securities.exempt_annual_limit_total == Decimal("3000")

    def _mapping(self, year):
        n = CzLossOffsettingResult()
        n.securities.exempt_time_test_total = Decimal("3000")
        n.securities.exempt_annual_limit_total = Decimal("-1000")
        n.compute_combined()
        return build_form_mapping(
            liability=None, netting=n, ftc_summary=None,
            taxable_dividends=ZERO, taxable_interest=ZERO, currency="CZK",
            tax_year=year, config=CzTaxConfig(),
        )

    def test_a_2025_label_cites_the_letters_of_2025(self):
        m = self._mapping(2025)

        assert "písm. u)" in m.get_line("CZ_DAP_10_EXEMPT_TIME_TEST").label
        assert "písm. t)" in m.get_line("CZ_DAP_10_EXEMPT_ANNUAL_LIMIT").label

    def test_an_earlier_year_cites_no_unverified_letter(self):
        m = self._mapping(2024)

        label = m.get_line("CZ_DAP_10_EXEMPT_TIME_TEST").label
        assert "§4 odst. 1 ZDP" in label
        assert "/u" not in label and "písm." not in label

    def test_the_line_keeps_the_sign(self):
        m = self._mapping(2025)

        assert m.get_line("CZ_DAP_10_EXEMPT_ANNUAL_LIMIT").value == Decimal("-1000.00")


# ---------------------------------------------------------------------------
# X21 — a year-end mismatch reaches the JSON and form warnings
# ---------------------------------------------------------------------------

class TestX21MismatchInTheExports:
    def _result(self, **extra):
        return run_cz_aggregation(_processing(**extra), 2025, "daily",
                                  fx_provider=_FlatCnb())

    def test_the_json_warnings_carry_the_count_and_the_block(self):
        data = json.loads(export_cz_to_json(self._result(
            eoy_mismatch_details=[_MISMATCH])))

        w = data["warnings"]
        assert w["eoy_mismatch_count"] == 1
        assert w["do_not_file"] is True
        assert w["do_not_file_sections"] == ["eoy_reconciliation"]

    def test_a_clean_run_is_not_blocked(self):
        data = json.loads(export_cz_to_json(self._result()))

        w = data["warnings"]
        assert w["eoy_mismatch_count"] == 0
        assert w["do_not_file"] is False
        assert w["do_not_file_sections"] == []

    def test_other_blocking_sections_block_as_well(self):
        data = json.loads(export_cz_to_json(self._result(
            option_events_closed_at_zero=[{
                "symbol": "SYNA  250321P00050000", "event_date": "2025-03-21",
                "event": "assignment", "contracts": Decimal("1"),
                "transaction_id": "9001",
            }])))

        w = data["warnings"]
        assert w["do_not_file"] is True
        assert w["do_not_file_sections"] == ["option_events_closed_at_zero"]
        assert w["eoy_mismatch_count"] == 0

    def test_the_form_mapping_warns_with_a_line_and_the_note(self):
        result = self._result(eoy_mismatch_details=[_MISMATCH])
        mapping = result.country_result["form_mapping"]

        line = mapping.get_line("CZ_DAP_WARN_EOY_RECONCILIATION")
        assert line is not None and line.value == Decimal("1")
        assert "NEPODÁVAT" in line.label
        warnings = mapping.get_section("CZ_FORM_WARNINGS")
        assert any("DO NOT FILE" in n and "SYNB" in n for n in warnings.notes)
        # In the stored form too.
        assert "CZ_DAP_WARN_EOY_RECONCILIATION" in json.dumps(mapping.to_dict())

    def test_a_clean_run_has_no_such_form_warning(self):
        mapping = self._result().country_result["form_mapping"]

        assert mapping.get_line("CZ_DAP_WARN_EOY_RECONCILIATION") is None


# ---------------------------------------------------------------------------
# W19 — end to end through the web service
# ---------------------------------------------------------------------------

class _CnbWithoutSeptember10(GoldenCnbProvider):
    """No ČNB rate within a week of 2024-09-10: the ALPHA sale on that day
    gets no CZK proceeds."""
    CZK_PER_UNIT = {k: r for k, r in GoldenCnbProvider.CZK_PER_UNIT.items()
                    if k[1] != datetime.date(2024, 9, 10)}


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CLASSIFICATION_CACHE_FILE_PATH",
                        str(tmp_path / "classifications.json"))
    svc = RunService(data_dir=tmp_path / "data", runs_dir=tmp_path / "runs")
    year_dir = svc.data_dir / "2024"
    year_dir.mkdir(parents=True)
    for src_name, dst_name in SYNTHETIC_MAP.items():
        shutil.copyfile(SYNTHETIC / src_name, year_dir / dst_name)
    yield svc
    svc.runner.shutdown(wait=False)


def _break_year_end_positions(svc):
    """The broker reports 90 DIVCO at year end; the ledger holds 100."""
    path = svc.data_dir / "2024" / "positions_end.csv"
    text = path.read_text(encoding="utf-8")
    assert ",DIVCO,DIVCO COMMON STOCK,US4444444444,100," in text
    path.write_text(text.replace(",US4444444444,100,", ",US4444444444,90,"),
                    encoding="utf-8")


class TestW19MismatchIsCountedByTheWebService:
    def _run(self, svc, run_id="2024-eoy"):
        return svc._execute_run(run_id, 2024, "daily",
                                ecb_provider=GoldenEcbProvider(),
                                cz_fx_provider=GoldenCnbProvider())

    def test_the_run_summary_counts_the_mismatch(self, service):
        _break_year_end_positions(service)

        meta = self._run(service)

        daily = meta["summary"]["daily"]
        assert daily["eoy_mismatch_count"] == 1
        assert daily["do_not_file"] is True
        assert any("NEPODÁVAT" in n and "konci roku" in n for n in meta["notes"])

    def test_a_clean_run_has_none_of_it(self, service):
        meta = self._run(service)

        daily = meta["summary"]["daily"]
        assert "eoy_mismatch_count" not in daily
        assert "do_not_file" not in daily
        assert not any("konci roku" in n for n in meta["notes"])

    def test_the_dashboard_card_and_the_review_tab_say_so(self, service):
        from fastapi.testclient import TestClient
        from src.webapp.app import create_app

        _break_year_end_positions(service)
        meta = self._run(service)

        with TestClient(create_app(services=service),
                        base_url="http://127.0.0.1:8321") as client:
            dashboard = client.get("/").text
            results = client.get(f"/results/{meta['run_id']}?mode=daily").text

        assert "nesoulad pozic — nepodávat" in dashboard
        review_tab = results.split("Ke kontrole", 1)[1].split("</a>", 1)[0]
        assert "nepodávat" in review_tab


# ---------------------------------------------------------------------------
# D03 — README
# ---------------------------------------------------------------------------

def test_d03_readme_cites_letter_u_for_the_time_test():
    text = (ROOT / "README.md").read_text(encoding="utf-8")

    assert "§4/1/w" not in text
    assert "§4/1/u" in text


# ---------------------------------------------------------------------------
# D04 — no negative zero
# ---------------------------------------------------------------------------

class TestD04NoNegativeZero:
    @pytest.mark.parametrize("value", ["-0.001", "-0.004", "-0.0049", "-0", "-0.00"])
    def test_a_tiny_negative_prints_as_zero(self, value):
        assert format_czk(value) == "0,00"

    @pytest.mark.parametrize("value,expected", [
        ("-0.01", "-0,01"),
        ("-0.006", "-0,01"),
        ("-1234.5", "-1 234,50"),     # non-breaking thousands space
        ("0.004", "0,00"),
        ("1234567.891", "1 234 567,89"),
    ])
    def test_real_amounts_keep_their_sign(self, value, expected):
        assert format_czk(value) == expected


# ---------------------------------------------------------------------------
# D05 — the targets import shows its error
# ---------------------------------------------------------------------------

def test_d05_the_import_page_shows_the_error(tmp_path):
    from fastapi.testclient import TestClient
    from src.webapp.app import create_app

    svc = RunService(data_dir=tmp_path / "data", runs_dir=tmp_path / "runs")
    try:
        with TestClient(create_app(services=svc),
                        base_url="http://127.0.0.1:8321") as client:
            page = client.get("/targets/import",
                              params={"error": "Synthetic import failure"}).text
    finally:
        svc.runner.shutdown(wait=False)

    assert "Synthetic import failure" in page
