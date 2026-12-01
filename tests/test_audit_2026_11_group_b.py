# tests/test_audit_2026_11_group_b.py
"""
Audit 2026-11, group B: the §10 currency book.

* X11 — a conversion leg was ordered by the earliest row of the whole
  conversion, which sits in another currency's block, so it could jump ahead
  of same-day rows of its own currency and consume a layer they were owed.
* V11 — a conversion the ledger never saw (no TransactionID, or one the
  Statement of Funds does not carry) was reported as a determinate nil from
  "borrowed currency", resolved.
* V12 — a ledger that does not replay to IBKR's own balances still put its
  FX results into the base, resolved, with nothing blocking filing.
* V13 — a conversion traded in December and settled in January was realised
  in January but taxed in December's year; January's year never saw it.
* V01 — the currency kind entered the base and the tax, but not the §10
  lines of the form mapping, so ř. 40 fell short of the base.

All figures are synthetic.
"""
import uuid
from datetime import date
from decimal import Decimal

import pytest

from src.classification.asset_classifier import AssetClassifier
from src.countries.cz.config import CzTaxConfig
from src.countries.cz.currency_gains import (
    CzCurrencyRecognition,
    compute_currency_gains,
)
from src.countries.cz.foreign_tax_credit import CzForeignTaxCreditSummary
from src.countries.cz.form_mapping import build_form_mapping
from src.countries.cz.item_builder import _build_currency_items
from src.countries.cz.loss_offsetting import CzLossOffsettingResult
from src.countries.cz.plugin import CzechTaxAggregator
from src.countries.cz.tax_items import CzTaxReviewStatus
from src.countries.cz.tax_liability import compute_tax_liability
from src.domain.events import CurrencyConversionEvent
from src.engine.currency_ledger import plan_movements
from src.identification.asset_resolver import AssetResolver
from src.parsers.statement_of_funds_parser import parse_statement_of_funds_csv

HEADER = ('"ClientAccountID","CurrencyPrimary","AssetClass","Symbol","Description",'
          '"Conid","ISIN","UnderlyingSymbol","ReportDate","Date","SettleDate",'
          '"ActivityCode","ActivityDescription","TradeID","TradeQuantity","TradeGross",'
          '"TradeCommission","TradeTax","Debit","Credit","Amount","Balance",'
          '"LevelOfDetail","TransactionID"')


def _row(cur, date_, settle, activity, desc, trade_id, amount, balance, tid,
         asset_class="", symbol="", qty="0", gross="0"):
    debit = amount if amount.startswith("-") else ""
    credit = "" if amount.startswith("-") else amount
    return (f'"U1","{cur}","{asset_class}","{symbol}","{symbol}","","","",'
            f'"{date_}","{date_}","{settle}","{activity}","{desc}","{trade_id}",'
            f'"{qty}","{gross}","0","0","{debit}","{credit}","{amount}","{balance}",'
            f'"Currency","{tid}"')


def _balance(cur, date_, label, balance):
    return (f'"U1","{cur}","","","","","","","{date_}","{date_}","","","{label}",'
            f'"","0","0","0","0","","","0","{balance}","Currency",""')


def _write(tmp_path, rows):
    path = tmp_path / "sof.csv"
    path.write_text("\n".join([HEADER] + rows) + "\n", encoding="utf-8")
    return path


def _conversion_leg(cur, date_, settle, amount, balance, trade_id, tid):
    """The leg carrying the pair symbol (that is how the parser pairs legs)."""
    return _row(cur, date_, settle, "FOREX",
                f"Trading Currency Leg from Forex Trade: {amount} USD.CZK",
                trade_id, amount, balance, tid, asset_class="CASH",
                symbol="USD.CZK", qty=amount, gross="0")


def _other_leg(cur, date_, settle, amount, balance, trade_id, tid):
    return _row(cur, date_, settle, "FOREX", "Traded Currency Leg from Forex Trade",
                trade_id, amount, balance, tid)


def _conversion(tid, on, usd="-1000", czk="22000"):
    return CurrencyConversionEvent(
        asset_internal_id=uuid.uuid4(), event_date=on,
        from_currency="USD", from_amount=Decimal(usd),
        to_currency="CZK", to_amount=Decimal(czk),
        exchange_rate=Decimal("22"), ibkr_transaction_id=tid,
    )


def _items(events, gains, tax_year=None):
    return _build_currency_items(
        events, AssetResolver(AssetClassifier()), None, [],
        currency_gains=gains, config=CzTaxConfig(), today=date(2027, 6, 1),
        tax_year=tax_year,
    )


# ---------------------------------------------------------------------------
# X11 — each row keeps its own place within a day
# ---------------------------------------------------------------------------

def _x11_rows(skip_tid=None):
    """The CZK block comes first in the file. In the USD block, on 10 March,
    a share purchase (8002) PRECEDES the conversion leg (8003); 100 USD are
    held, so only the first of the two outflows is covered."""
    rows = [
        _balance("CZK", "2026-01-01", "Starting Balance", "0"),
        _other_leg("CZK", "2026-03-10", "2026-03-10", "2200", "2200", "7003", "8003"),
        _balance("CZK", "2026-12-31", "Ending Balance", "2200"),
        _balance("USD", "2026-01-01", "Starting Balance", "0"),
        _row("USD", "2026-02-10", "2026-02-10", "SELL", "Sell 1 ALFA", "7001",
             "100", "100", "8001", asset_class="STK", symbol="AAA"),
        _row("USD", "2026-03-10", "2026-03-10", "BUY", "Buy 1 BETA", "7002",
             "-100", "0", "8002", asset_class="STK", symbol="BBB"),
        _conversion_leg("USD", "2026-03-10", "2026-03-10", "-100", "-100", "7003", "8003"),
        _balance("USD", "2026-12-31", "Ending Balance", "-100"),
    ]
    return [r for r in rows if not (skip_tid and f'"{skip_tid}"' in r)]


def _x11_book(tmp_path, skip_tid=None):
    return list(parse_statement_of_funds_csv(str(_write(tmp_path, _x11_rows(skip_tid)))))


def _rates(on, cur):
    if cur == "CZK":
        return Decimal("1")
    return {2: Decimal("20"), 3: Decimal("22")}.get(on.month)


class TestX11OwnOrderWithinADay:
    def test_the_conversion_leg_does_not_jump_ahead_of_its_own_currency(self, tmp_path):
        from src.parsers.statement_of_funds_parser import conversions

        records = _x11_book(tmp_path)
        # Grouped the way compute_currency_gains groups a conversion's rows.
        legs, dates = {}, {}
        for conv in conversions(records):
            for rec in list(conv.legs) + list(conv.charges):
                legs[id(rec)] = f"conv:{conv.trade_id}"
            dates[f"conv:{conv.trade_id}"] = date(2026, 3, 10)

        planned = [p.record.transaction_id
                   for p in plan_movements(records, conversion_legs=legs,
                                           conversion_dates=dates)
                   if p.record.currency_primary == "USD"]

        assert planned == ["8001", "8002", "8003"]

    def test_so_the_purchase_takes_the_layer_and_the_conversion_draws_on_debt(
            self, tmp_path):
        gains = compute_currency_gains(_x11_book(tmp_path), rate_lookup=_rates)

        assert gains.ledger_problems == []
        # Under the old order the conversion consumed the February layer and
        # realised 100 × (22 − 20) = +200 CZK.
        assert gains.for_transaction("8003") == []
        assert gains.drew_on_debt("8003")
        assert gains.total(CzCurrencyRecognition.NARROW) == Decimal("0")

    def test_the_draw_is_still_a_determinate_nil(self, tmp_path):
        gains = compute_currency_gains(_x11_book(tmp_path), rate_lookup=_rates)

        (item,) = _items([_conversion("8003", "2026-03-10", "-100", "2200")], gains)

        assert item.gain_loss_czk == Decimal("0")
        assert "z úvěru u brokera" in item.tax_review_note


# ---------------------------------------------------------------------------
# V11 — a conversion the ledger never saw
# ---------------------------------------------------------------------------

class _FlatCnb:
    """22 CZK per foreign unit, every day."""

    def get_rate_info(self, on, cur):
        if cur == "CZK":
            return Decimal("1"), on
        return Decimal("1") / Decimal("22"), on

    def get_rate(self, on, cur):
        return self.get_rate_info(on, cur)[0]

    def get_currency_code_mapping(self):
        return {}

    def get_max_fallback_days(self):
        return 7

    def prefetch_rates(self, *args, **kwargs):
        pass


def _currency_note(sof_path, events, tax_year=2026):
    from src.countries.cz.fx_policy import CzCurrencyConverter, CzFxPolicyConfig

    aggregator = CzechTaxAggregator(
        fx_converter=CzCurrencyConverter(_FlatCnb(), CzFxPolicyConfig()))
    result = aggregator.aggregate([], events, AssetResolver(AssetClassifier()),
                                  tax_year, statement_of_funds_path=str(sof_path))
    notes = result.sections["cz_10_summary"].notes
    return next(n for n in notes if "conversion(s)" in n)


class TestV11ConversionNotInTheLedger:
    @pytest.mark.parametrize("tid", ["9999", ""])
    def test_is_unknown_not_a_nil(self, tmp_path, tid):
        gains = compute_currency_gains(_x11_book(tmp_path), rate_lookup=_rates)

        (item,) = _items([_conversion(tid, "2026-03-10")], gains)

        assert item.gain_loss_czk is None
        assert not item.included_in_tax_base
        assert item.tax_review_status is CzTaxReviewStatus.PENDING_MANUAL_REVIEW
        assert "NELZE URČIT" in item.tax_review_note
        assert "nenašel" in item.tax_review_note
        assert "úvěru" not in item.tax_review_note

    def test_the_section_note_lists_it(self, tmp_path):
        path = _write(tmp_path, _x11_rows())

        note = _currency_note(path, [_conversion("9999", "2026-03-10"),
                                     _conversion("8003", "2026-03-10", "-100", "2200")])

        assert ("1 conversion(s) are not in the cash ledger at all — "
                "2026-03-10 (transaction 9999)") in note


# ---------------------------------------------------------------------------
# V12 — a ledger that does not replay to IBKR's balances
# ---------------------------------------------------------------------------

class TestV12UntrustedLedger:
    def test_no_fx_result_enters_the_base(self, tmp_path):
        # The February sale is missing: every later balance is off by 100.
        gains = compute_currency_gains(_x11_book(tmp_path, skip_tid="8001"),
                                       rate_lookup=_rates)
        assert gains.ledger_problems

        (item,) = _items([_conversion("8003", "2026-03-10", "-100", "2200")], gains)

        assert item.gain_loss_czk is None
        assert not item.included_in_tax_base
        assert item.tax_review_status is CzTaxReviewStatus.PENDING_MANUAL_REVIEW
        assert "nesouhlasí" in item.tax_review_note
        assert "NEPODÁVAT" in item.tax_review_note

    def test_the_section_note_blocks_filing(self, tmp_path):
        path = _write(tmp_path, _x11_rows(skip_tid="8001"))

        note = _currency_note(path, [_conversion("8003", "2026-03-10", "-100", "2200")])

        assert note.startswith("REVIEW REQUIRED — DO NOT FILE")
        assert "none of them is in the §10 base" in note


# ---------------------------------------------------------------------------
# V13 — traded in December, settled in January
# ---------------------------------------------------------------------------

def _year_end_book(tmp_path):
    path = _write(tmp_path, [
        _balance("CZK", "2025-01-01", "Starting Balance", "0"),
        _other_leg("CZK", "2025-12-30", "2026-01-02", "22000", "22000", "7102", "8102"),
        _balance("CZK", "2026-12-31", "Ending Balance", "22000"),
        _balance("USD", "2025-01-01", "Starting Balance", "0"),
        _row("USD", "2025-12-01", "2025-12-03", "SELL", "Sell 10 ALFA", "7101",
             "1000", "1000", "8101", asset_class="STK", symbol="AAA"),
        _conversion_leg("USD", "2025-12-30", "2026-01-02", "-1000", "0", "7102", "8102"),
        _balance("USD", "2026-12-31", "Ending Balance", "0"),
    ])
    return list(parse_statement_of_funds_csv(str(path)))


def _year_rates(on, cur):
    if cur == "CZK":
        return Decimal("1")
    return Decimal("20") if on.year == 2025 else Decimal("22")


class TestV13SettledInTheNextYear:
    def test_the_trade_year_lists_it_but_does_not_tax_it(self, tmp_path):
        gains = compute_currency_gains(_year_end_book(tmp_path), rate_lookup=_year_rates)

        (item,) = _items([_conversion("8102", "2025-12-30")], gains, tax_year=2025)

        assert item.gain_loss_czk is None
        assert not item.included_in_tax_base
        assert item.tax_review_status is CzTaxReviewStatus.RESOLVED
        assert "Vypořádáno až 2026-01-02" in item.tax_review_note
        assert "v roce 2026" in item.tax_review_note

    def test_the_settlement_year_taxes_it(self, tmp_path):
        gains = compute_currency_gains(_year_end_book(tmp_path), rate_lookup=_year_rates)

        # No event of 2026 brings the conversion in: its trade is in 2025.
        (item,) = _items([], gains, tax_year=2026)

        assert item.event_date == "2026-01-02"
        assert item.original_amount == Decimal("1000")
        assert item.original_currency == "USD"
        # 1000 USD acquired at 20, disposed of at 22.
        assert item.gain_loss_czk == Decimal("2000")
        assert item.included_in_tax_base
        assert "TransactionID 8102" in item.tax_review_note

    def test_it_is_taxed_once(self, tmp_path):
        gains = compute_currency_gains(_year_end_book(tmp_path), rate_lookup=_year_rates)

        taxed_2025 = [i for i in _items([_conversion("8102", "2025-12-30")], gains,
                                        tax_year=2025) if i.included_in_tax_base]
        taxed_2026 = [i for i in _items([], gains, tax_year=2026)
                      if i.included_in_tax_base]

        assert len(taxed_2025) + len(taxed_2026) == 1

    def test_a_conversion_in_the_years_own_events_is_not_added_twice(self, tmp_path):
        gains = compute_currency_gains(_year_end_book(tmp_path), rate_lookup=_year_rates)

        items = _items([_conversion("8102", "2026-01-02")], gains, tax_year=2026)

        assert len(items) == 1


# ---------------------------------------------------------------------------
# V01 — the currency kind on the form
# ---------------------------------------------------------------------------

def _form(currency_gains: str):
    netting = CzLossOffsettingResult()
    netting.securities.taxable_gains = Decimal("10000")
    netting.currency.gains = Decimal(currency_gains)
    netting.currency.item_count_total = 1
    netting.currency_exemption_enabled = True
    netting.currency_exemption_threshold = Decimal("50000")
    netting.compute_combined()
    liability = compute_tax_liability(
        taxable_dividends=Decimal("0"), taxable_interest=Decimal("0"),
        netting=netting, ftc_summary=CzForeignTaxCreditSummary(),
        config=CzTaxConfig(), tax_year=2026, has_fx=True,
    )
    form = build_form_mapping(liability, netting, CzForeignTaxCreditSummary(),
                              Decimal("0"), Decimal("0"), "CZK", items=[])
    lines = {ln.code: ln for s in form.sections for ln in s.lines}
    return liability, lines


class TestV01CurrencyOnTheForm:
    def test_a_taxable_currency_result_is_in_the_10_total(self):
        liability, lines = _form("60000")

        assert lines["CZ_DAP_10_CURRENCY"].value == Decimal("60000.00")
        assert "druh F" in lines["CZ_DAP_10_CURRENCY"].official_line_ref
        assert lines["CZ_DAP_10_TOTAL"].value == Decimal("70000.00")
        # ř. 40 now matches the base the tax was computed from.
        assert lines["CZ_DAP_10_TOTAL"].value == liability.combined_taxable_base

    def test_an_exempt_currency_result_shows_zero_and_says_why(self):
        _liability, lines = _form("40000")

        assert lines["CZ_DAP_10_CURRENCY"].value == Decimal("0.00")
        assert "Osvobozeno" in lines["CZ_DAP_10_CURRENCY"].note
        assert lines["CZ_DAP_10_TOTAL"].value == Decimal("10000.00")


# ---------------------------------------------------------------------------
# From the review: which ledger mismatches count, and a carried conversion
# under a mismatched ledger
# ---------------------------------------------------------------------------

def _year_end_rows(extra=()):
    return [
        _balance("CZK", "2025-01-01", "Starting Balance", "0"),
        _other_leg("CZK", "2025-12-30", "2026-01-02", "22000", "22000", "7102", "8102"),
        _balance("CZK", "2026-12-31", "Ending Balance", "22000"),
        _balance("USD", "2025-01-01", "Starting Balance", "0"),
        _row("USD", "2025-12-01", "2025-12-03", "SELL", "Sell 10 ALFA", "7101",
             "1000", "1000", "8101", asset_class="STK", symbol="AAA"),
        _conversion_leg("USD", "2025-12-30", "2026-01-02", "-1000", "0", "7102", "8102"),
        *extra,
        _balance("USD", "2026-12-31", "Ending Balance", "0"),
    ]


# A USD row in June 2026 whose Balance column disagrees with the replay.
_USD_MISMATCH_2026 = _row("USD", "2026-06-01", "2026-06-03", "DIV", "Dividend", "",
                          "5", "999", "8201")


class TestWhichMismatchesCount:
    def test_a_home_currency_mismatch_touches_no_fx_result(self, tmp_path):
        rows = _year_end_rows()
        rows.insert(2, _row("CZK", "2026-03-01", "2026-03-01", "DEP", "Deposit", "",
                            "100", "5", "8301"))
        path = _write(tmp_path, rows)
        gains = compute_currency_gains(parse_statement_of_funds_csv(str(path)),
                                       rate_lookup=_year_rates)

        assert gains.ledger_problems == []

    def test_a_mismatch_after_the_year_does_not_block_it(self, tmp_path):
        path = _write(tmp_path, _year_end_rows([_USD_MISMATCH_2026]))
        gains = compute_currency_gains(parse_statement_of_funds_csv(str(path)),
                                       rate_lookup=_year_rates)

        assert gains.ledger_problems
        assert gains.problems_for_year(2025) == []
        assert gains.problems_for_year(2026)
        (item,) = _items([_conversion("8102", "2025-12-30")], gains, tax_year=2025)
        assert "nesouhlasí" not in item.tax_review_note


class TestCarriedConversionInTheSettlementYear:
    def test_under_a_mismatched_ledger_it_is_listed_and_blocks_filing(self, tmp_path):
        path = _write(tmp_path, _year_end_rows([_USD_MISMATCH_2026]))
        aggregator = _aggregator()

        result = aggregator.aggregate([], [], AssetResolver(AssetClassifier()), 2026,
                                      statement_of_funds_path=str(path))

        (item,) = [i for i in result.country_result["items"]
                   if i.item_type.name == "CURRENCY_CONVERSION"]
        assert item.gain_loss_czk is None and not item.included_in_tax_base
        assert item.tax_review_status is CzTaxReviewStatus.PENDING_MANUAL_REVIEW
        (note,) = result.sections["currency_ledger_mismatch"].notes
        assert note.startswith("REVIEW REQUIRED — DO NOT FILE")
        assert any(n.startswith("REVIEW REQUIRED — DO NOT FILE")
                   for n in result.sections["cz_10_summary"].notes)

    def test_with_a_sound_ledger_the_10_note_covers_it(self, tmp_path):
        path = _write(tmp_path, _year_end_rows())

        result = _aggregator().aggregate([], [], AssetResolver(AssetClassifier()),
                                         2026, statement_of_funds_path=str(path))

        assert "currency_ledger_mismatch" not in result.sections
        (note,) = [n for n in result.sections["cz_10_summary"].notes
                   if "conversion(s)" in n]
        assert note.startswith("§10 currency exchange: 1 conversion(s)")


def _aggregator():
    from src.countries.cz.fx_policy import CzCurrencyConverter, CzFxPolicyConfig
    return CzechTaxAggregator(
        fx_converter=CzCurrencyConverter(_FlatCnb(), CzFxPolicyConfig()))
