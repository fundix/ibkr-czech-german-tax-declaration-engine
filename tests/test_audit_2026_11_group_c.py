# tests/test_audit_2026_11_group_c.py
"""
Audit 2026-11, group C: security identity and reading the statements.

* V22 — a ticker merged two securities with different conid and ISIN into
  one FIFO ledger, silently. Merging stays (an ISIN change under the same
  ticker depends on it), but a conflict no corporate action explains is
  now reported for review.
* V24 / V25 — a "Return of Capital" and a "Payment In Lieu" were plain §8
  dividends with nothing to say so; the figures stay, the rows are flagged.
* X25 — a payment in lieu CHARGED to a short seller reduced §8 income as a
  negative dividend; it is now left out of §8 and flagged.
* V26 — cash rows of a type nothing handles were dropped at DEBUG level.
* V27 — rejected rows of all four statements went to print(); a cash row
  without SettleDate was rejected whole.
* X18 — FUT, FOP and WAR rows were classified as stocks.
* X19 — an empty TradeMoney / Proceeds cell made the trade's gross 0.

All figures are synthetic.
"""
from datetime import date
from decimal import Decimal

import pytest

from src.classification.asset_classifier import AssetClassifier
from src.countries.cz.fx_policy import CzCurrencyConverter, CzFxPolicyConfig
from src.countries.cz.plugin import CzechTaxAggregator
from src.countries.cz.tax_items import CzTaxReviewStatus
from src.domain.enums import AssetCategory
from src.identification.asset_resolver import AssetResolver
from src.parsers.cash_transactions_parser import parse_cash_transactions_csv
from src.parsers.domain_event_factory import DomainEventFactory
from src.parsers.raw_models import RawCashTransactionRecord, RawTradeRecord
from src.parsers.trades_parser import parse_trades_csv
from tests.support.base import FifoTestCaseBase
from tests.support.golden_fx import GoldenCnbProvider
from tests.test_audit_2026_11_batch3 import STOCK, TAX_YEAR, _ca_row, _one_to_one, _trade_row
from tests.test_cz_tax_items import (
    MockCNBProvider,
    SAMPLE_CNB,
    _STOCK_ID,
    _make_dividend,
    _register_stock,
    _resolver,
)


# ---------------------------------------------------------------------------
# V22 — one ticker, two identities
# ---------------------------------------------------------------------------

OTHER = dict(STOCK, isin="US0000000299", conid="900000299",
             description="ANOTHER COMPANY SHARING THE TICKER")


class TestV22TickerWithTwoIdentities(FifoTestCaseBase):
    def test_a_conflict_no_corporate_action_explains_is_reported(self):
        trades = [
            _trade_row(**STOCK, trade_date="2025-01-15", quantity="10", price="10",
                       buy_sell="BUY", open_close="O", tx_id="7001"),
            _trade_row(**OTHER, trade_date="2025-02-15", quantity="5", price="20",
                       buy_sell="BUY", open_close="O", tx_id="7002"),
        ]

        out = self._run_pipeline(trades_data=trades, tax_year=TAX_YEAR,
                                 custom_rate_provider=_one_to_one(), country_code="cz")

        (issue,) = [i for i in out.input_issues if "two identities" in i]
        assert "Symbol SYNA" in issue
        assert "900000201" in issue and "900000299" in issue
        assert "no corporate action links them" in issue

    def test_an_isin_change_is_explained_by_its_corporate_action(self):
        renamed = dict(STOCK, isin="US0000000203", conid="900000203")
        change = ("SYNA(US0000000201) CUSIP/ISIN CHANGE TO (US0000000203) "
                  "({symbol}, SYNTHETIC ALPHA INC, {isin})")
        rows = [
            _ca_row(symbol="SYNA.OLD", isin="US0000000201", conid="900000201",
                    description=change.format(symbol="SYNA.OLD", isin="US0000000201"),
                    report_date="2025-03-03", ca_type="IC", action_id="9101",
                    quantity="-10"),
            _ca_row(symbol="SYNA", isin="US0000000203", conid="900000203",
                    description=change.format(symbol="SYNA", isin="US0000000203"),
                    report_date="2025-03-03", ca_type="IC", action_id="9101",
                    quantity="10"),
        ]
        trades = [
            _trade_row(**STOCK, trade_date="2025-01-20", quantity="10",
                       price="30", buy_sell="BUY", open_close="O", tx_id="7101"),
            _trade_row(**renamed, trade_date="2025-06-10", quantity="-10",
                       price="33", buy_sell="SELL", open_close="C", tx_id="7102"),
        ]

        out = self._run_pipeline(trades_data=trades, corporate_actions_data=rows,
                                 tax_year=TAX_YEAR, custom_rate_provider=_one_to_one(),
                                 country_code="cz")

        assert not [i for i in out.input_issues if "two identities" in i]
        # Still one security: the sale meets the purchase.
        (rgl,) = out.realized_gains_losses
        assert rgl.quantity_realized == Decimal("10")

    def test_the_czech_result_lists_the_issues(self):
        from types import SimpleNamespace
        from src.countries.cz.aggregation_service import run_cz_aggregation

        processing = SimpleNamespace(
            realized_gains_losses=[], processed_income_events=[],
            asset_resolver=AssetResolver(AssetClassifier()),
            input_issues=["Trade row 7 (trades.csv) was left out: Symbol: Field required"],
        )

        result = run_cz_aggregation(processing, TAX_YEAR, "daily",
                                    fx_provider=GoldenCnbProvider())

        (note,) = result.sections["input_issues"].notes
        assert note.startswith("REVIEW REQUIRED: 1 statement row(s)")
        assert "Trade row 7" in note


# ---------------------------------------------------------------------------
# V24 / V25 / X25 — what kind of payment a dividend row is
# ---------------------------------------------------------------------------

def _dividend(amount, description, event_date="2025-03-25"):
    ev = _make_dividend(_STOCK_ID, Decimal(amount), "USD", event_date=event_date,
                        source_country="US")
    ev.ibkr_activity_description = description
    return ev


def _aggregate(events):
    resolver = _resolver()
    _register_stock(resolver)
    provider = MockCNBProvider(responses={date(2025, 3, 25): SAMPLE_CNB})
    aggregator = CzechTaxAggregator(
        fx_converter=CzCurrencyConverter(provider=provider, policy=CzFxPolicyConfig()))
    return aggregator.aggregate([], events, resolver, 2025)


def _items(result):
    return [i for i in result.country_result["items"] if i.item_type.name == "DIVIDEND"]


class TestIncomeKinds:
    def test_a_payment_in_lieu_keeps_its_figure_and_is_flagged(self):
        plain = _aggregate([_dividend("100", "AAPL(US0378331005) Cash Dividend USD 0.25")])
        lieu = _aggregate([_dividend(
            "100", "AAPL(US0378331005) Payment in Lieu of Dividend (Ordinary Dividend)")])

        (item,) = _items(lieu)
        assert item.income_kind == "payment_in_lieu"
        assert item.included_in_tax_base
        assert "Payment In Lieu" in item.tax_review_note
        assert (lieu.sections["cz_8_dividends"].line_items["gross_dividends_czk"]
                == plain.sections["cz_8_dividends"].line_items["gross_dividends_czk"])
        assert any(n.startswith("REVIEW REQUIRED: 1 substitute dividend")
                   for n in lieu.sections["cz_8_dividends"].notes)

    def test_a_return_of_capital_keeps_its_figure_and_is_flagged(self):
        result = _aggregate([_dividend(
            "100", "SYNA(US0000000201) Cash Dividend USD 0.10 per Share (Return of Capital)")])

        (item,) = _items(result)
        assert item.income_kind == "return_of_capital"
        assert item.included_in_tax_base
        assert any("Return of Capital" in n
                   for n in result.sections["cz_8_dividends"].notes)

    def test_a_payment_in_lieu_charged_to_a_short_seller_is_not_negative_income(self):
        result = _aggregate([
            _dividend("100", "AAPL(US0378331005) Cash Dividend USD 0.25"),
            _dividend("-40", "AAPL(US0378331005) Payment in Lieu of Dividend"),
        ])

        charged = [i for i in _items(result) if i.income_kind == "payment_in_lieu_debit"]
        assert len(charged) == 1
        assert not charged[0].included_in_tax_base
        assert charged[0].tax_review_status is CzTaxReviewStatus.PENDING_MANUAL_REVIEW
        # Only the real dividend is in §8: 100 USD at 22.345.
        assert (result.sections["cz_8_dividends"].line_items["gross_dividends_czk"]
                == Decimal("2234.50"))

    def test_a_reversal_of_a_payment_in_lieu_still_nets(self):
        result = _aggregate([
            _dividend("40", "AAPL(US0378331005) Payment in Lieu of Dividend"),
            _dividend("-40", "AAPL(US0378331005) Payment in Lieu of Dividend"),
        ])

        assert not [i for i in _items(result) if i.income_kind == "payment_in_lieu_debit"]
        assert (result.sections["cz_8_dividends"].line_items["gross_dividends_czk"]
                == Decimal("0.00"))


# ---------------------------------------------------------------------------
# V26 — cash rows nothing handles
# ---------------------------------------------------------------------------

def _cash_row(**overrides):
    row = dict(CurrencyPrimary="USD", Description="Commission adjustment",
               SettleDate="2025-04-01", Type="Commission Adjustments",
               Amount="-3.50", TransactionID="88001")
    row.update(overrides)
    return RawCashTransactionRecord(**row)


class TestV26UnprocessedCashRows:
    def test_an_unhandled_type_is_reported(self):
        factory = DomainEventFactory(asset_resolver=AssetResolver(AssetClassifier()))

        events = factory.create_events_from_cash_transactions([_cash_row()])

        assert events == []
        (message,) = factory.unprocessed_cash_rows
        assert "88001" in message and "Commission Adjustments" in message
        assert "no rule handles this type" in message

    def test_deposits_are_left_out_quietly(self):
        factory = DomainEventFactory(asset_resolver=AssetResolver(AssetClassifier()))

        factory.create_events_from_cash_transactions(
            [_cash_row(Type="Deposits/Withdrawals", Amount="1000")])

        assert factory.unprocessed_cash_rows == []


# ---------------------------------------------------------------------------
# V27 — rejected rows reported; SettleDate optional
# ---------------------------------------------------------------------------

class TestV27RejectedRows:
    def test_a_rejected_row_is_reported_not_printed(self, tmp_path, capsys):
        path = tmp_path / "trades.csv"
        path.write_text(
            "CurrencyPrimary,AssetClass,Symbol,Description,TradeDate,Quantity,TradePrice\n"
            "USD,STK,SYNA,SYNTHETIC ALPHA INC,2025-01-15,10,10\n"
            # No TradeDate: the row cannot be dated and is rejected.
            "USD,STK,SYNA,SYNTHETIC ALPHA INC,,10,10\n",
            encoding="utf-8")
        issues = []

        rows = parse_trades_csv(str(path), issues=issues)

        assert len(rows) == 1
        (issue,) = issues
        assert issue.startswith("Trade row 3 (trades.csv) was left out")
        assert "trade_date" in issue or "TradeDate" in issue
        assert capsys.readouterr().out == ""

    def test_a_cash_row_without_settle_date_is_kept(self, tmp_path):
        path = tmp_path / "cash.csv"
        path.write_text(
            "CurrencyPrimary,Description,DateTime,Type,Amount,TransactionID\n"
            "USD,Cash Dividend,2025-03-25;120000,Dividends,10,88002\n",
            encoding="utf-8")
        issues = []

        (row,) = parse_cash_transactions_csv(str(path), issues=issues)

        assert issues == []
        assert row.settle_date is None and row.date_time == "2025-03-25;120000"


# ---------------------------------------------------------------------------
# X18 / X19
# ---------------------------------------------------------------------------

class TestX18AssetClasses:
    @pytest.mark.parametrize("ibkr_class,expected", [
        ("FOP", AssetCategory.OPTION),
        ("FUT", AssetCategory.CFD),
        ("WAR", AssetCategory.PRIVATE_SALE_ASSET),
        ("STK", AssetCategory.STOCK),
    ])
    def test_is_not_a_stock_by_default(self, ibkr_class, expected):
        category, _ = AssetClassifier().preliminary_classify(
            ibkr_asset_class=ibkr_class, ibkr_sub_category=None,
            description="SYNTHETIC INSTRUMENT", symbol="SYNZ")

        assert category is expected


class TestX19EmptyAmountCells:
    def _row(self, **cells):
        base = dict(CurrencyPrimary="USD", AssetClass="STK", Symbol="SYNA",
                    Description="SYNTHETIC ALPHA INC", TradeDate="2025-01-15",
                    Quantity="10", TradePrice="12.5")
        base.update(cells)
        return RawTradeRecord(**base)

    def test_an_empty_cell_is_not_reported_not_zero(self):
        row = self._row(TradeMoney="", Proceeds=" ")

        assert row.trade_money is None and row.proceeds is None

    def test_a_reported_amount_stays(self):
        assert self._row(TradeMoney="125").trade_money == Decimal("125")
        assert self._row(Proceeds="0").proceeds == Decimal("0")


class TestV22SameIsinTwoListings:
    def test_two_conids_with_one_isin_are_no_conflict(self):
        resolver = AssetResolver(AssetClassifier())
        for conid in ("900000201", "900000202"):
            resolver.get_or_create_asset(
                raw_isin="US0000000201", raw_conid=conid, raw_symbol="SYNA",
                raw_currency="USD", raw_ibkr_asset_class="STK",
                raw_description="SYNTHETIC ALPHA INC")

        assert resolver.identity_conflicts == []
