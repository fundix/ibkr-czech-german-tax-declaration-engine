# tests/test_audit_2026_11_group_f3.py
"""
Regression tests for audit 2026-11, group F3 - the open findings that are
tax law as much as code:

* V18 - the "cheapest" verdicts (pairing method x FX mode, and daily vs
  uniform rate) ranked each variant by the general-base tax only, although a
  variant may be cheaper still with the §16a separate base it recommends.
* X22 - the DAP mapping showed variant A only. When the §16a separate base
  is elected, the return is filled differently: ř. 38 without the foreign
  dividends and interest, Příloha č. 4 ř. 401a-414, ř. 74a and ř. 75. Both
  taxes are rounded up to whole crowns separately (ř. 60 and ř. 414), so
  the variant-B total is their sum, not one rounding of the two.
* V21 - the note on Příloha č. 3 ř. 329 offered the §24 odst. 2 písm. ch)
  expense without saying it only reduces a §7 or §9 base with actual
  expenses, and nothing pointed at the §38v notice of exempt income above
  5 000 000 CZK.
* X26 - Irish tax withheld on interest was credited up to 15 %, the Irish
  DIVIDEND rate. Art. 11(1) of the Czech-Irish treaty (163/1996 Sb.) leaves
  interest to the state of residence alone, so none of it is creditable.
  Interest tax of a state whose treaty interest rate is not verified keeps
  the dividend cap but goes to manual review (owner's choice, 2026-12-02).
* X05 - a negative withholding row nothing in the year can be linked to (a
  refund, typically of an earlier year's tax) was netted against the tax
  paid this year and carried the generic "unlinked" note. It now stays out
  of this year's figure and goes to manual review (owner's choice).
* V15 - the 100 000 CZK limit was tested on NET proceeds (after commission
  and transaction tax). §4 odst. 1 písm. t) ZDP speaks of income ("úhrn
  příjmů"), so the costs of the sale are added back; a premium received on
  an assigned call stays in, a premium paid on an exercised put is a cost
  and is added back too (owner's choice, 2026-12-02).

Everything here is synthetic: invented amounts, states and transaction ids.
Expected figures are worked out by hand in the docstrings.
"""
import uuid
from datetime import date
from decimal import Decimal

import pytest

import src.config as global_config
from src.countries.base import TaxResult, TaxResultSection
from src.countries.cz.annual_limit import evaluate_annual_limit
from src.countries.cz.config import CzTaxConfig
from src.countries.cz.enums import CzTaxSection
from src.countries.cz.foreign_tax_credit import evaluate_foreign_tax_credit
from src.countries.cz.form_mapping import build_form_mapping
from src.countries.cz.fx_mode_compare import CzFxModeComparison
from src.countries.cz.fx_policy import CzCurrencyConverter
from src.countries.cz.loss_offsetting import CzLossOffsettingResult
from src.countries.cz.pairing_compare import CzPairingComparison
from src.countries.cz.plugin import CzechTaxAggregator
from src.countries.cz.tax_items import (
    CzExemptionReason,
    CzTaxItem,
    CzTaxItemType,
    CzTaxReviewStatus,
    CzWhtRecord,
)
from src.countries.cz.tax_liability import compute_tax_liability
from src.domain.enums import AssetCategory, FinancialEventType
from src.domain.events import CashFlowEvent, TradeEvent, WithholdingTaxEvent
from src.engine.fifo_manager import FifoLedger
from src.engine.pairing import PairingMethod
from src.utils.currency_converter import CurrencyConverter
from tests.support.golden_fx import GoldenCnbProvider
from tests.support.mock_providers import MockECBExchangeRateProvider

ZERO = Decimal(0)

# A 23 % threshold of CZK 100 000 keeps the arithmetic checkable by hand.
_LOW_THRESHOLD = Decimal("100000")


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _income(item_type, country, amount_czk, wht_czk="0"):
    section = (CzTaxSection.CZ_8_INTEREST if item_type == CzTaxItemType.INTEREST
               else CzTaxSection.CZ_8_DIVIDENDS)
    item = CzTaxItem(
        item_type=item_type,
        section=section,
        source_event_id=uuid.uuid4(),
        event_date="2025-06-16",
        amount_czk=Decimal(amount_czk),
        source_country=country,
    )
    if Decimal(wht_czk) != ZERO:
        item.wht_records.append(CzWhtRecord(
            wht_event_id=uuid.uuid4(),
            event_date="2025-06-16",
            original_amount=Decimal(wht_czk),
            original_currency="CZK",
            amount_czk=Decimal(wht_czk),
            source_country=country,
        ))
    return item


def _dividend(country, amount_czk, wht_czk="0"):
    return _income(CzTaxItemType.DIVIDEND, country, amount_czk, wht_czk)


def _interest(country, amount_czk, wht_czk="0"):
    return _income(CzTaxItemType.INTEREST, country, amount_czk, wht_czk)


def _section_total(items, section):
    return sum((it.amount_czk for it in items if it.section == section), ZERO)


def _netting(securities_net="0"):
    netting = CzLossOffsettingResult()
    netting.securities.taxable_gains = Decimal(securities_net)
    netting.compute_combined()
    return netting


def _liability_and_mapping(items, securities_net="0", config=None):
    cfg = config or CzTaxConfig()
    ftc = evaluate_foreign_tax_credit(items, cfg, has_fx=True)
    dividends = _section_total(items, CzTaxSection.CZ_8_DIVIDENDS)
    interest = _section_total(items, CzTaxSection.CZ_8_INTEREST)
    netting = _netting(securities_net)
    liability = compute_tax_liability(
        dividends, interest, netting, ftc, cfg, tax_year=2025)
    mapping = build_form_mapping(
        liability=liability, netting=netting, ftc_summary=ftc,
        taxable_dividends=dividends, taxable_interest=interest,
        currency="CZK", items=items,
    )
    return liability, mapping


class _NoAssets:
    def get_asset_by_id(self, _id):
        return None


class _FlatEurCnb(GoldenCnbProvider):
    """ČNB stand-in: 25.000 CZK per EUR on every day, nothing else."""

    def _lookup(self, date_of_conversion, ccy):
        if ccy == "EUR":
            return Decimal("1") / Decimal("25"), date_of_conversion
        return None


def _aggregator():
    cfg = CzTaxConfig()
    return CzechTaxAggregator(
        config=cfg,
        fx_converter=CzCurrencyConverter(provider=_FlatEurCnb(), policy=cfg.fx_policy),
    )


# ---------------------------------------------------------------------------
# V18 - the cheapest cell is the cheapest RECOMMENDED tax
# ---------------------------------------------------------------------------

def _scored(final, sep_total=None, recommended=False):
    """A result with only the liability lines the verdicts read."""
    lines = {"final_czech_tax_after_credit_czk": Decimal(final)}
    if sep_total is not None:
        lines.update({
            "sep_available": Decimal(1),
            "sep_total_tax_czk": Decimal(sep_total),
            "sep_recommended_separate": Decimal(1 if recommended else 0),
        })
    return TaxResult(
        country_code="CZ", tax_year=2025,
        sections={"cz_tax_liability": TaxResultSection(
            section_key="cz_tax_liability", label="Daň", line_items=lines)},
    )


class TestV18VerdictsRankTheRecommendedTax:
    """Two pairing methods, one FX mode:

        FIFO   general base 30 000, §16a 29 000 but NOT recommended -> 30 000
        LIFO   general base 27 000, §16a 20 000 recommended          -> 20 000

    The cheapest is LIFO at 20 000, 10 000 less than FIFO. Ranking the
    general-base tax picked LIFO too, but reported 27 000 and a saving of
    3 000. And with FIFO 30 000 / §16a 21 000 recommended against LIFO
    25 000, FIFO (21 000) is cheaper - ranking the general base picked LIFO.
    """

    def _matrix(self, fifo, lifo):
        return CzPairingComparison(
            grid={("daily", "fifo"): fifo, ("daily", "lifo"): lifo},
            fx_modes=["daily"],
            pairing_methods=[PairingMethod.FIFO, PairingMethod.LIFO],
        )

    def test_a_cell_cheaper_only_with_16a_wins(self):
        matrix = self._matrix(_scored("30000", "21000", recommended=True),
                              _scored("25000"))
        assert matrix.best_cell == ("daily", "fifo")

    def test_verdict_reports_the_recommended_tax_and_saving(self):
        matrix = self._matrix(_scored("30000", "29000", recommended=False),
                              _scored("27000", "20000", recommended=True))
        assert matrix.best_cell == ("daily", "lifo")
        verdict = next(l for l in matrix.render_lines() if l.startswith("Nejvýhodnější"))
        assert "20,000.00" in verdict
        assert "10,000.00" in verdict
        assert "§16a" in verdict

    def test_a_16a_total_that_is_not_recommended_is_not_used(self):
        # §16a 29 000 is lower than LIFO's 29 500 but not recommended (e.g. the
        # difference is rounding only), so FIFO counts at its 30 000.
        matrix = self._matrix(_scored("30000", "29000", recommended=False),
                              _scored("29500"))
        assert matrix.best_cell == ("daily", "lifo")

    def test_fx_mode_verdict_ranks_the_recommended_tax(self):
        """daily 30 000 (§16a 21 000 recommended) vs uniform 25 000:
        daily is cheaper by 4 000."""
        cmp = CzFxModeComparison(
            daily=_scored("30000", "21000", recommended=True),
            uniform=_scored("25000"),
        )
        assert cmp.cheaper_mode == "daily"
        assert any("DENNÍ" in line and "4,000.00" in line for line in cmp.render_lines())


# ---------------------------------------------------------------------------
# X22 - variant B lines of the return and of Příloha č. 4
# ---------------------------------------------------------------------------

class TestX22VariantBLines:
    """Synthetic year, the 23 % rate from 100 000 (same figures as the X04
    example of batch 2):

        foreign dividends, US   80 000   withheld 12 000 (15 %)
        foreign interest,  CA   40 000   withheld  4 000 (10 %)
        §10 securities, net     90 000

    Variant B, as Příloha č. 4 and the return are filled in:
        ř. 401a = ř. 406   80 000 + 40 000          = 120 000
        ř. 409             rounded down to hundreds = 120 000
        ř. 410             15 %                     =  18 000
        ř. 411             income with a credit     = 120 000
        ř. 412             tax within the treaty    =  16 000
        ř. 413             credit                   =  16 000
        ř. 414 -> ř. 74a   18 000 - 16 000          =   2 000
        ř. 38              0 (no other §8 income from IBKR)
        ř. 40 = ř. 42 = ř. 56                       =  90 000
        ř. 57 = ř. 58 = ř. 60 = ř. 74   15 %        =  13 500
        ř. 75              13 500 + 2 000           =  15 500
    """

    def _mapping(self):
        _, mapping = _liability_and_mapping(
            [_dividend("US", "80000", "12000"), _interest("CA", "40000", "4000")],
            securities_net="90000",
            config=CzTaxConfig(elevated_rate_threshold_czk=_LOW_THRESHOLD),
        )
        return mapping

    @pytest.mark.parametrize("code,value,ref", [
        ("CZ_16A_B_DAP_38", "0.00", "ř. 38"),
        ("CZ_16A_B_DAP_40", "90000.00", "ř. 40"),
        ("CZ_16A_B_DAP_42", "90000.00", "ř. 42"),
        ("CZ_16A_B_DAP_56", "90000.00", "ř. 56"),
        ("CZ_16A_B_DAP_57", "13500.00", "ř. 57"),
        ("CZ_16A_B_DAP_58", "13500.00", "ř. 58"),
        ("CZ_16A_B_DAP_60", "13500.00", "ř. 60"),
        ("CZ_16A_B_P4_401A", "120000.00", "ř. 401a"),
        ("CZ_16A_B_P4_406", "120000.00", "ř. 406"),
        ("CZ_16A_B_P4_409", "120000.00", "ř. 409"),
        ("CZ_16A_B_P4_410", "18000.00", "ř. 410"),
        ("CZ_16A_B_P4_411", "120000.00", "ř. 411"),
        ("CZ_16A_B_P4_412", "16000.00", "ř. 412"),
        ("CZ_16A_B_P4_413", "16000.00", "ř. 413"),
        ("CZ_16A_B_P4_414", "2000.00", "ř. 414"),
        ("CZ_16A_B_DAP_74A", "2000.00", "ř. 74a"),
        ("CZ_16A_B_DAP_75", "15500.00", "ř. 75"),
    ])
    def test_line(self, code, value, ref):
        line = self._mapping().get_line(code)
        assert line is not None, code
        assert line.value == Decimal(value)
        assert ref in line.official_line_ref

    def test_annex_lines_name_priloha_4(self):
        mapping = self._mapping()
        for code in ("CZ_16A_B_P4_401A", "CZ_16A_B_P4_409", "CZ_16A_B_P4_414"):
            assert "Příloha č. 4" in mapping.get_line(code).official_line_ref

    def test_separate_base_line_points_at_priloha_4(self):
        line = self._mapping().get_line("CZ_DAP_16A_SEPARATE_BASE")
        assert "Příloha č. 4" in line.official_line_ref
        assert "ř. 409" in line.official_line_ref
        assert "ověřit" not in line.official_line_ref

    def test_section_says_priloha_3_is_not_filed_for_this_income(self):
        section = self._mapping().get_section("CZ_FORM_16A_VARIANT_B")
        assert section is not None
        assert any("Příloha č. 3" in note for note in section.notes)

    def test_variant_b_lines_are_there_when_16a_is_not_recommended(self):
        """Below the threshold both variants tax at 15 %: §16a saves nothing
        and is not recommended, but the election is still the taxpayer's."""
        liability, mapping = _liability_and_mapping(
            [_dividend("US", "10000", "1500")])
        assert liability.dividend_separate_base.recommended_mode == "general"
        assert mapping.get_section("CZ_FORM_16A_VARIANT_B") is not None
        assert mapping.get_line("CZ_16A_B_P4_409").value == Decimal("10000.00")


class TestX22BothTaxesRoundedUpSeparately:
    """ř. 60 and ř. 414 are each rounded up to whole crowns, and ř. 75 adds
    them. With the 23 % rate from 100 001 CZK (so 15 % of it has hellers):

        dividend, US 20 000, withheld 2 999.95   §10 securities 200 000

        variant B, general base 200 000:
            100 001 x 15 % = 15 000.15, 99 999 x 23 % = 22 999.77
            ř. 57 = ř. 58 = 37 999.92  ->  ř. 60 = 38 000
        separate base 20 000: ř. 410 = 3 000, credit 2 999.95
            ř. 414 = 0.05 rounded up  ->  1
        ř. 75 = 38 000 + 1 = 38 001   (one rounding of the sum gave 38 000)

        variant A: base 220 000, tax 15 000.15 + 119 999 x 23 % = 42 599.92,
            credit 2 999.95 -> 39 599.97 -> 39 600; saving 1 599.
    """

    def _liability(self):
        liability, mapping = _liability_and_mapping(
            [_dividend("US", "20000", "2999.95")],
            securities_net="200000",
            config=CzTaxConfig(elevated_rate_threshold_czk=Decimal("100001")),
        )
        return liability, mapping

    def test_variant_b_total_is_the_sum_of_two_rounded_taxes(self):
        liability, _ = self._liability()
        cmp = liability.dividend_separate_base
        assert liability.final_czech_tax_after_credit == Decimal("39600")
        assert cmp.separate_base_total_tax == Decimal("38001")
        assert cmp.saving == Decimal("1599")

    def test_form_lines_round_each_tax(self):
        _, mapping = self._liability()
        assert mapping.get_line("CZ_16A_B_DAP_58").value == Decimal("37999.92")
        assert mapping.get_line("CZ_16A_B_DAP_60").value == Decimal("38000.00")
        assert mapping.get_line("CZ_16A_B_P4_414").value == Decimal("1.00")
        assert mapping.get_line("CZ_16A_B_DAP_75").value == Decimal("38001.00")


# ---------------------------------------------------------------------------
# V21 - ř. 329 and the §24 expense; §38v notice of exempt income
# ---------------------------------------------------------------------------

def _exempt_sale(proceeds_czk, sale_date="2025-05-05", asset_id=None,
                 before_costs_czk=None):
    item = CzTaxItem(
        item_type=CzTaxItemType.SECURITY_DISPOSAL,
        section=CzTaxSection.CZ_10_SECURITIES,
        source_event_id=uuid.uuid4(),
        event_date=sale_date,
        proceeds_czk=Decimal(proceeds_czk),
        gain_loss_czk=Decimal("1000"),
        amount_czk=Decimal("1000"),
        asset_id=asset_id or uuid.UUID(int=42),
        asset_symbol="SYNA",
    )
    item.proceeds_before_costs_czk = (Decimal(before_costs_czk)
                                      if before_costs_czk is not None else None)
    item.is_taxable = False
    item.is_exempt = True
    item.included_in_tax_base = False
    item.exemption_reason = CzExemptionReason.TIME_TEST_PASSED
    return item


def _mapping_for(items):
    _, mapping = _liability_and_mapping([_dividend("US", "1000", "150")] + items)
    return mapping


class TestV21Row329Note:
    def test_note_says_the_expense_needs_a_section_7_or_9_base(self):
        note = _mapping_for([]).get_line("CZ_DAP_FTC_NON_CREDITABLE").note
        assert "§ 24 odst. 2 písm. ch)" in note
        assert "§ 7" in note and "§ 9" in note
        assert "paušál" in note


class TestV21Section38vNotice:
    """§38v odst. 1 ZDP: an exempt income above 5 000 000 CZK is to be
    notified to the tax office by the filing deadline."""

    def _notes(self, items):
        return " ".join(_mapping_for(items).get_section("CZ_FORM_WARNINGS").notes)

    def test_one_exempt_sale_above_five_million_is_flagged(self):
        notes = self._notes([_exempt_sale("5200000")])
        assert "§ 38v" in notes
        assert "5 000 000" in notes

    def test_lots_of_one_sale_count_together(self):
        """Two lots of one sale (same security, same day): 3.0 M + 2.5 M."""
        notes = self._notes([_exempt_sale("3000000"), _exempt_sale("2500000")])
        assert "§ 38v" in notes

    def test_proceeds_before_costs_decide(self):
        """Net 4 999 950, before the commission 5 000 050."""
        notes = self._notes([_exempt_sale("4999950", before_costs_czk="5000050")])
        assert "§ 38v" in notes

    def test_sales_below_the_threshold_are_not_flagged(self):
        notes = self._notes([
            _exempt_sale("4000000", sale_date="2025-05-05"),
            _exempt_sale("4000000", sale_date="2025-09-09"),
        ])
        assert "§ 38v" not in notes


# ---------------------------------------------------------------------------
# X26 - Irish tax on interest is not creditable
# ---------------------------------------------------------------------------

class TestX26InterestTreatyCaps:
    def test_irish_interest_tax_is_not_creditable(self):
        """Art. 11(1) of 163/1996 Sb.: interest is taxed only in the state of
        residence. IE interest 1 000, withheld 200 -> credit 0, all 200 is
        to be reclaimed in Ireland."""
        item = _interest("IE", "1000", "200")
        summary = evaluate_foreign_tax_credit([item], CzTaxConfig(), has_fx=True)
        record = summary.records[0]

        assert record.configured_cap_rate == ZERO
        assert record.actual_creditable_czk == ZERO
        assert record.non_creditable_czk == Decimal("200")
        assert item.tax_review_status == CzTaxReviewStatus.RESOLVED

    def test_irish_dividends_keep_the_dividend_rate(self):
        item = _dividend("IE", "1000", "250")
        summary = evaluate_foreign_tax_credit([item], CzTaxConfig(), has_fx=True)
        assert summary.records[0].actual_creditable_czk == Decimal("150.00")

    def test_irish_interest_tax_goes_to_the_treaty_excess_not_row_329(self):
        liability, _ = _liability_and_mapping([_interest("IE", "1000", "200")])
        assert liability.final_creditable_ftc == ZERO
        assert liability.treaty_excess_ftc == Decimal("200")
        assert liability.uncredited_ftc == ZERO

    def test_interest_of_a_state_without_a_verified_interest_rate_is_reviewed(self):
        """US interest 1 000, withheld 100: the dividend cap (15 %) still
        applies, but the item goes to manual review."""
        item = _interest("US", "1000", "100")
        summary = evaluate_foreign_tax_credit([item], CzTaxConfig(), has_fx=True)

        assert summary.records[0].actual_creditable_czk == Decimal("100")
        assert item.tax_review_status == CzTaxReviewStatus.PENDING_MANUAL_REVIEW
        assert "úrok" in item.tax_review_note

    def test_interest_with_nothing_withheld_is_not_reviewed(self):
        item = _interest("US", "1000")
        evaluate_foreign_tax_credit([item], CzTaxConfig(), has_fx=True)
        assert item.tax_review_status == CzTaxReviewStatus.RESOLVED


# ---------------------------------------------------------------------------
# X05 - an unlinkable refund of withholding tax
# ---------------------------------------------------------------------------

class TestX05UnlinkedWithholdingRefund:
    """In CZK, so no rate is looked up:

        dividend, asset B   1 000   withheld 150 (linked)
        refund,   asset A     -30   no income or charge to link it to

    The tax paid this year is 150, not 120.
    """

    def _result(self):
        dividend = CashFlowEvent(
            asset_internal_id=uuid.UUID(int=2), event_date="2025-04-10",
            event_type=FinancialEventType.DIVIDEND_CASH,
            gross_amount_foreign_currency=Decimal("1000"), local_currency="CZK",
            ibkr_transaction_id="9100", source_country_code="US",
        )
        charge = WithholdingTaxEvent(
            asset_internal_id=uuid.UUID(int=2), event_date="2025-04-10",
            gross_amount_foreign_currency=Decimal("150"), local_currency="CZK",
            ibkr_transaction_id="9101", taxed_income_event_id=dividend.event_id,
            source_country_code="US",
        )
        refund = WithholdingTaxEvent(
            asset_internal_id=uuid.UUID(int=1), event_date="2025-02-03",
            gross_amount_foreign_currency=Decimal("-30"), local_currency="CZK",
            ibkr_transaction_id="9102", source_country_code="US",
        )
        return _aggregator().aggregate([], [dividend, charge, refund], _NoAssets(), 2025), refund

    def test_refund_stays_out_of_this_years_tax_paid(self):
        result, _ = self._result()
        assert result.sections["cz_8_dividends"].line_items["wht_paid_czk"] == Decimal("150.00")

    def test_refund_goes_to_review_with_a_specific_note(self):
        result, refund = self._result()
        item = next(it for it in result.country_result["items"]
                    if it.source_event_id == refund.event_id)
        assert item.tax_review_status == CzTaxReviewStatus.PENDING_MANUAL_REVIEW
        assert "Vratka" in item.tax_review_note
        assert "dodatečné" in item.tax_review_note

    def test_an_unlinked_charge_still_counts(self):
        charge = WithholdingTaxEvent(
            asset_internal_id=uuid.UUID(int=3), event_date="2025-03-03",
            gross_amount_foreign_currency=Decimal("40"), local_currency="CZK",
            ibkr_transaction_id="9200", source_country_code="US",
        )
        result = _aggregator().aggregate([], [charge], _NoAssets(), 2025)
        assert result.sections["cz_8_dividends"].line_items["wht_paid_czk"] == Decimal("40.00")


# ---------------------------------------------------------------------------
# V15 - the 100 000 CZK limit is tested on income before the sale's costs
# ---------------------------------------------------------------------------

def _ledger():
    provider = MockECBExchangeRateProvider(foreign_to_eur_init_value=Decimal("1.0"))
    return FifoLedger(
        asset_internal_id=uuid.UUID(int=77),
        asset_category=AssetCategory.STOCK,
        asset_multiplier_from_asset=None,
        currency_converter=CurrencyConverter(rate_provider=provider),
        exchange_rate_provider=provider,
        internal_working_precision=global_config.INTERNAL_CALCULATION_PRECISION,
        decimal_rounding_mode=global_config.DECIMAL_ROUNDING_MODE,
        tax_classifier=None,
    )


def _trade(ledger, event_type, when, qty, gross, commission="0", net=None, tx="1"):
    ev = TradeEvent(
        asset_internal_id=ledger.asset_internal_id,
        event_date=when,
        quantity=Decimal(qty),
        price_foreign_currency=Decimal(gross) / Decimal(qty).copy_abs(),
        event_type=event_type,
        commission_foreign_currency=Decimal(commission),
        commission_currency="EUR",
        commission_eur=Decimal(commission),
        transaction_tax_eur=ZERO,
        ibkr_transaction_id=tx,
        gross_amount_foreign_currency=Decimal(gross),
        gross_amount_eur=Decimal(gross),
        local_currency="EUR",
    )
    if net is None:
        sign = 1 if event_type in (FinancialEventType.TRADE_BUY_LONG,
                                   FinancialEventType.TRADE_BUY_SHORT_COVER) else -1
        net = Decimal(gross) + sign * Decimal(commission)
    ev.net_proceeds_or_cost_basis_eur = Decimal(net)
    return ev


def proceeds_before_sale_costs_eur(event):
    # Imported here so that the rest of this file still runs (and fails
    # test by test) against code that predates the helper.
    from src.engine.fifo_manager import proceeds_before_sale_costs_eur as helper
    return helper(event)


class TestV15ProceedsBeforeCosts:
    def test_commission_and_transaction_tax_are_added_back(self):
        ledger = _ledger()
        ev = _trade(ledger, FinancialEventType.TRADE_SELL_LONG, "2025-06-02",
                    "-100", "4010", commission="12")
        ev.transaction_tax_eur = Decimal("3")
        ev.net_proceeds_or_cost_basis_eur = Decimal("3995")
        assert proceeds_before_sale_costs_eur(ev) == Decimal("4010")

    def test_a_premium_received_on_an_assigned_call_stays_in(self):
        """Strike 39 x 100 = 3 900, commission 10, premium received 150:
        net 3 900 - 10 + 150 = 4 040; income before costs 4 050."""
        ledger = _ledger()
        ev = _trade(ledger, FinancialEventType.TRADE_SELL_LONG, "2025-06-02",
                    "-100", "3900", commission="10", net="4040")
        assert proceeds_before_sale_costs_eur(ev) == Decimal("4050")

    def test_a_premium_paid_on_an_exercised_put_is_added_back(self):
        """Strike 41 x 100 = 4 100, commission 10, premium paid 150:
        net 4 100 - 10 - 150 = 3 940; income before costs 4 100."""
        ledger = _ledger()
        ev = _trade(ledger, FinancialEventType.TRADE_SELL_LONG, "2025-06-02",
                    "-100", "4100", commission="10", net="3940")
        assert proceeds_before_sale_costs_eur(ev) == Decimal("4100")

    def test_long_sale_realisations_carry_it_per_lot(self):
        """Two lots of 60 and 40, sold together: 100 x 40.10 = 4 010,
        commission 12. Per lot 2 406 / 1 604 before costs."""
        ledger = _ledger()
        ledger.add_long_lot(_trade(ledger, FinancialEventType.TRADE_BUY_LONG,
                                   "2025-01-10", "60", "1800", tx="1"))
        ledger.add_long_lot(_trade(ledger, FinancialEventType.TRADE_BUY_LONG,
                                   "2025-02-10", "40", "1200", tx="2"))
        rgls = ledger.consume_long_lots_for_sale(
            _trade(ledger, FinancialEventType.TRADE_SELL_LONG, "2025-06-02",
                   "-100", "4010", commission="12", tx="3"))

        assert [r.total_realization_value_eur for r in rgls] == [
            Decimal("2398.8"), Decimal("1599.2")]
        assert [r.total_realization_value_before_costs_eur for r in rgls] == [
            Decimal("2406"), Decimal("1604")]

    def test_short_cover_carries_the_opening_sale_income(self):
        """Short 50 for 2 000 with commission 5 (net 1 995), covered later."""
        ledger = _ledger()
        ledger.add_short_lot(_trade(ledger, FinancialEventType.TRADE_SELL_SHORT_OPEN,
                                    "2025-03-03", "-50", "2000", commission="5", tx="4"))
        rgls = ledger.consume_short_lots_for_cover(
            _trade(ledger, FinancialEventType.TRADE_BUY_SHORT_COVER, "2025-04-04",
                   "50", "1800", commission="5", tx="5"))

        assert rgls[0].total_realization_value_eur == Decimal("1995")
        assert rgls[0].total_realization_value_before_costs_eur == Decimal("2000")

    def test_year_just_over_the_limit_before_costs_is_not_exempt(self):
        """At 25 CZK/EUR: 100 shares bought for 3 000 EUR and sold for 4 010
        with 12 EUR commission. Net 3 998 EUR = 99 950 CZK, under the limit;
        income 4 010 EUR = 100 250 CZK, over it. The gain stays taxable."""
        ledger = _ledger()
        ledger.add_long_lot(_trade(ledger, FinancialEventType.TRADE_BUY_LONG,
                                   "2025-01-10", "100", "3000", tx="1"))
        rgls = ledger.consume_long_lots_for_sale(
            _trade(ledger, FinancialEventType.TRADE_SELL_LONG, "2025-06-02",
                   "-100", "4010", commission="12", tx="2"))

        result = _aggregator().aggregate(rgls, [], _NoAssets(), 2025)
        summary = result.sections["cz_10_summary"].line_items
        item = result.country_result["items"][0]

        assert item.proceeds_czk == Decimal("99950.00")
        assert item.proceeds_before_costs_czk == Decimal("100250.00")
        assert summary["annual_limit_eligible_proceeds_czk"] == Decimal("100250.00")
        assert summary["annual_limit_applied"] == ZERO
        assert item.is_exempt is False
        assert item.included_in_tax_base is True

    def test_limit_falls_back_to_net_proceeds_when_nothing_else_is_known(self):
        item = CzTaxItem(
            item_type=CzTaxItemType.SECURITY_DISPOSAL,
            section=CzTaxSection.CZ_10_SECURITIES,
            source_event_id=uuid.uuid4(), event_date="2025-06-02",
            proceeds_czk=Decimal("99950"), gain_loss_czk=Decimal("1000"),
            amount_czk=Decimal("1000"),
        )
        total = evaluate_annual_limit([item], CzTaxConfig(), has_fx=True, tax_year=2025)
        assert total == Decimal("99950")
        assert item.exempt_due_to_annual_limit is True


# ---------------------------------------------------------------------------
# Runs computed before this group count as older
# ---------------------------------------------------------------------------

class TestRunsFromBeforeThisGroupCountAsOlder:
    def test_a_run_stamped_v14_is_flagged(self, tmp_path, monkeypatch):
        services = pytest.importorskip("src.webapp.services")
        from tests.test_audit_2026_11_fixes import _seed_run_meta

        service = services.RunService(
            data_dir=tmp_path / "data", runs_dir=tmp_path / "runs")
        try:
            _seed_run_meta(service, "2025-before-f3", 2025,
                           "2026-11-30T10:00:00+00:00", fingerprint_version="v14")
            monkeypatch.setattr(service, "_today", lambda: date(2026, 12, 2))

            meta = service.get_run("2025-before-f3")
            assert meta.get("computed_by_older_version") is True
        finally:
            service.runner.shutdown(wait=False)
