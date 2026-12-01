"""
Regression tests for the 2026-07 calculation-audit fixes.

Each test pins the behaviour of one confirmed defect from AUDIT_REPORT_2026-07
so it cannot silently regress. Grouped by finding id (H1, H2, …).
Follows the pattern of tests/test_audit_fixes.py (previous audit round).
"""
import uuid
from decimal import Decimal

from src.countries.cz import item_builder
from src.countries.cz.config import CzTaxConfig
from src.countries.cz.enums import CzTaxSection
from src.countries.cz.fx_policy import CzCurrencyConverter, CzFxPolicyConfig
from src.countries.cz.tax_items import (
    CzTaxItem,
    CzTaxItemType,
    CzTaxReviewStatus,
)
from src.countries.cz.time_test import evaluate_time_test
from src.domain.enums import AssetCategory, RealizationType
from src.domain.results import RealizedGainLoss
from tests.test_audit_fixes import _DatedEurToCzkProvider, _NoneResolver


def _make_rgl(
    realization_type: RealizationType,
    asset_category: AssetCategory = AssetCategory.STOCK,
    acquisition_date: str = "2024-01-05",
    realization_date: str = "2024-06-05",
    cost_eur: Decimal = Decimal("800"),
    proceeds_eur: Decimal = Decimal("1000"),
) -> RealizedGainLoss:
    return RealizedGainLoss(
        originating_event_id=uuid.uuid4(),
        asset_internal_id=uuid.uuid4(),
        asset_category_at_realization=asset_category,
        acquisition_date=acquisition_date,
        realization_date=realization_date,
        realization_type=realization_type,
        quantity_realized=Decimal("100"),
        unit_cost_basis_eur=cost_eur / Decimal("100"),
        unit_realization_value_eur=proceeds_eur / Decimal("100"),
        total_cost_basis_eur=cost_eur,
        total_realization_value_eur=proceeds_eur,
        gross_gain_loss_eur=proceeds_eur - cost_eur,
    )


# Open 2024-01-05: 1 EUR = 25 CZK (rate 0.04). Cover 2024-06-05: 1 EUR = 20 CZK (rate 0.05).
_OPEN_25_COVER_20 = {
    "2024-01-05": Decimal("0.04"),
    "2024-06-05": Decimal("0.05"),
}


def _fx(rates=None) -> CzCurrencyConverter:
    return CzCurrencyConverter(
        provider=_DatedEurToCzkProvider(rates or _OPEN_25_COVER_20),
        policy=CzFxPolicyConfig(),
    )


# ---------------------------------------------------------------------------
# H1 — short positions: each leg converted at the date of its OWN cash flow
# (proceeds at the short OPENING, cost at the COVER — not the other way round)
# ---------------------------------------------------------------------------

class TestH1ShortLegsFxDates:
    def test_short_cover_proceeds_at_open_cost_at_cover(self):
        rgl = _make_rgl(RealizationType.SHORT_POSITION_COVER)
        items = item_builder._build_disposal_items([rgl], _NoneResolver(), _fx(), [])
        it = items[0]

        # Proceeds were received at the short OPENING (acquisition_date):
        # 1000 EUR @ 25 CZK = 25 000 CZK (NOT 1000 / 0.05 = 20 000).
        assert it.proceeds_czk == Decimal("25000")
        # Cost was paid at the COVER (realization_date):
        # 800 EUR @ 20 CZK = 16 000 CZK (NOT 800 / 0.04 = 20 000).
        assert it.cost_basis_czk == Decimal("16000")
        # Gain reflects the FX move of each actual cash flow: +9 000 CZK.
        assert it.gain_loss_czk == Decimal("9000")
        assert it.is_short_position is True

    def test_written_option_close_and_expiry_use_swapped_dates(self):
        for rt in (
            RealizationType.OPTION_TRADE_CLOSE_SHORT,
            RealizationType.OPTION_EXPIRED_SHORT,
        ):
            rgl = _make_rgl(rt, asset_category=AssetCategory.OPTION)
            items = item_builder._build_disposal_items([rgl], _NoneResolver(), _fx(), [])
            it = items[0]
            assert it.proceeds_czk == Decimal("25000"), rt
            assert it.cost_basis_czk == Decimal("16000"), rt
            assert it.is_short_position is True, rt

    def test_long_sale_unchanged_cost_at_acquisition(self):
        # Control: long positions keep the N1 semantics (cost @ acquisition,
        # proceeds @ disposal).
        rgl = _make_rgl(RealizationType.LONG_POSITION_SALE)
        items = item_builder._build_disposal_items([rgl], _NoneResolver(), _fx(), [])
        it = items[0]
        assert it.cost_basis_czk == Decimal("20000")   # 800 / 0.04
        assert it.proceeds_czk == Decimal("20000")     # 1000 / 0.05
        assert it.is_short_position is False


class TestH1ShortTimeTest:
    def _short_item(self) -> CzTaxItem:
        return CzTaxItem(
            item_type=CzTaxItemType.SECURITY_DISPOSAL,
            section=CzTaxSection.CZ_10_SECURITIES,
            source_event_id=uuid.uuid4(),
            event_date="2025-06-01",
            acquisition_date="2020-01-01",
            holding_period_days=1978,       # would pass the >1095d test
            is_short_position=True,
        )

    def test_short_position_never_time_test_exempt(self):
        item = self._short_item()
        evaluate_time_test([item], CzTaxConfig())
        assert item.is_exempt is False
        assert item.is_taxable is True
        assert item.included_in_tax_base is True
        assert item.tax_review_status == CzTaxReviewStatus.RESOLVED
        assert "Short position" in (item.tax_review_note or "")

    def test_long_position_still_exempt(self):
        item = self._short_item()
        item.is_short_position = False
        evaluate_time_test([item], CzTaxConfig())
        assert item.is_exempt is True
        assert item.included_in_tax_base is False


# ---------------------------------------------------------------------------
# H2 — the CZ plugin only produces CZK figures when an FX provider is wired in;
# pin the wiring building blocks used by main.py
# ---------------------------------------------------------------------------

class TestH2CnbProviderWiring:
    def test_config_defaults_point_to_cnb(self):
        cfg = CzTaxConfig()
        assert cfg.fx_policy.source == "cnb"
        assert cfg.cnb_cache_file_path

    def test_factory_builds_cnb_provider(self, tmp_path):
        from src.utils.cnb_exchange_rate_provider import CNBExchangeRateProvider
        from src.utils.fx_provider_factory import create_fx_provider

        provider = create_fx_provider(
            "cnb", cache_file_path=str(tmp_path / "cnb.json")
        )
        assert isinstance(provider, CNBExchangeRateProvider)

    def test_plugin_with_provider_gets_fx_converter(self, tmp_path):
        from src.countries.registry import get_tax_plugin
        from src.utils.fx_provider_factory import create_fx_provider

        provider = create_fx_provider(
            "cnb", cache_file_path=str(tmp_path / "cnb.json")
        )
        plugin = get_tax_plugin("cz", fx_provider=provider)
        aggregator = plugin.get_tax_aggregator()
        assert aggregator._fx is not None

    def test_plugin_without_provider_degrades_to_eur_mode(self):
        # Documents WHY main.py must pass the provider explicitly:
        # the plugin has no implicit fallback.
        from src.countries.registry import get_tax_plugin

        aggregator = get_tax_plugin("cz").get_tax_aggregator()
        assert aggregator._fx is None


# ---------------------------------------------------------------------------
# H3 — WHT refunds/reversals net against the original charge instead of
# counting as additional tax paid
# ---------------------------------------------------------------------------

class TestH3ParserWhtSign:
    def _wht_event_for_amount(self, amount: Decimal):
        from src.classification.asset_classifier import AssetClassifier
        from src.domain.events import WithholdingTaxEvent
        from src.identification.asset_resolver import AssetResolver
        from src.parsers.domain_event_factory import DomainEventFactory
        from src.parsers.raw_models import RawCashTransactionRecord

        factory = DomainEventFactory(AssetResolver(AssetClassifier()))
        rct = RawCashTransactionRecord(
            CurrencyPrimary="USD",
            Description="MSFT(US5949181045) CASH DIVIDEND - US TAX",
            SettleDate="2024-03-15",
            Type="Withholding Tax",
            Amount=amount,
            Symbol="MSFT",
            AssetClass="STK",
            TransactionID="1001",
            IssuerCountryCode="US",
            **{"ReportDate": "2024-03-15"},
        )
        events = factory.create_events_from_cash_transactions([rct])
        whts = [e for e in events if isinstance(e, WithholdingTaxEvent)]
        assert len(whts) == 1
        return whts[0]

    def test_withheld_tax_stored_positive(self):
        evt = self._wht_event_for_amount(Decimal("-10"))
        assert evt.gross_amount_foreign_currency == Decimal("10")

    def test_refund_stored_negative(self):
        # A positive IBKR WHT row is a refund/reversal — it must NOT become
        # additional tax paid.
        evt = self._wht_event_for_amount(Decimal("10"))
        assert evt.gross_amount_foreign_currency == Decimal("-10")


class TestParserCommissionSign:
    """IBKR signs IBCommission from the cash side; we store it as a cost.

    Taking the magnitude booked the occasional rebate as another fee, so it
    raised a basis and lowered proceeds by the amount IBKR had paid back.
    Six such rows sit in the real 2025/2026 books.
    """

    def _trade_event(self, commission: Decimal, buy_sell: str = "BUY"):
        from src.classification.asset_classifier import AssetClassifier
        from src.domain.events import TradeEvent
        from src.identification.asset_resolver import AssetResolver
        from src.parsers.domain_event_factory import DomainEventFactory
        from src.parsers.raw_models import RawTradeRecord

        factory = DomainEventFactory(AssetResolver(AssetClassifier()))
        # The real SPLG 260116P00078000 rebate row, trades.csv 2025.
        rt = RawTradeRecord(**{
            "ClientAccountID": "U1", "CurrencyPrimary": "USD",
            "AssetClass": "OPT", "Symbol": "SPLG  260116P00078000",
            "Description": "SPLG 16JAN26 78.0 P", "Multiplier": "100",
            "Strike": "78", "Expiry": "2026-01-16", "Put/Call": "P",
            "UnderlyingSymbol": "SPLG", "TradeDate": "2025-10-03",
            "Quantity": "2" if buy_sell == "BUY" else "-2",
            "TradePrice": "1.95", "IBCommission": commission,
            "IBCommissionCurrency": "USD", "Buy/Sell": buy_sell,
            "TransactionID": "9001", "Open/CloseIndicator": "O",
        })
        all_events, _, _ = factory.create_events_from_trades([rt])
        trades = [e for e in all_events if isinstance(e, TradeEvent)]
        assert len(trades) == 1
        return trades[0]

    def test_charged_commission_stored_as_a_positive_cost(self):
        evt = self._trade_event(Decimal("-1.00"))
        assert evt.commission_foreign_currency == Decimal("1.00")

    def test_rebate_stored_as_a_negative_cost(self):
        evt = self._trade_event(Decimal("0.6082"))
        assert evt.commission_foreign_currency == Decimal("-0.6082")

    def test_absent_commission_is_a_clean_zero(self):
        evt = self._trade_event(None)
        assert evt.commission_foreign_currency == Decimal("0")

    def _net_eur(self, commission: Decimal, buy_sell: str = "BUY") -> Decimal:
        """Parser -> enrichment, with EUR as the trade currency so the net is
        readable without an FX table."""
        from src.processing.enrichment import enrich_financial_events

        evt = self._trade_event(commission, buy_sell)
        evt.local_currency = "EUR"
        evt.commission_currency = "EUR"
        enrich_financial_events([evt], _fx(), 28, "ROUND_HALF_UP")
        return evt.net_proceeds_or_cost_basis_eur

    def test_rebate_lowers_the_cost_basis(self):
        # 2 x 1.95 x 100 = 390 gross; the 0.6082 credit comes OFF the basis.
        assert self._net_eur(Decimal("0.6082")) == Decimal("389.3918")

    def test_charged_commission_still_raises_the_cost_basis(self):
        assert self._net_eur(Decimal("-1.00")) == Decimal("391.00")

    def test_rebate_raises_the_proceeds_on_a_sale(self):
        assert self._net_eur(Decimal("0.6082"), "SELL") == Decimal("390.6082")


class TestH3RefundLinking:
    def _events(self, refund_amount=Decimal("-15"), refund_date="2024-05-20"):
        from src.domain.events import CashFlowEvent, WithholdingTaxEvent
        from src.domain.enums import FinancialEventType

        asset_id = uuid.uuid4()
        div = CashFlowEvent(
            asset_internal_id=asset_id,
            event_date="2024-03-15",
            event_type=FinancialEventType.DIVIDEND_CASH,
            gross_amount_foreign_currency=Decimal("100"),
            local_currency="USD",
            ibkr_transaction_id="1000",
            ibkr_activity_description="MSFT(US5949181045) CASH DIVIDEND",
        )
        charge = WithholdingTaxEvent(
            asset_internal_id=asset_id,
            event_date="2024-03-15",
            source_country_code="US",
            gross_amount_foreign_currency=Decimal("15"),
            local_currency="USD",
            ibkr_transaction_id="1001",
            ibkr_activity_description="MSFT(US5949181045) CASH DIVIDEND - US TAX",
        )
        refund = WithholdingTaxEvent(
            asset_internal_id=asset_id,
            event_date=refund_date,
            source_country_code="US",
            gross_amount_foreign_currency=refund_amount,
            local_currency="USD",
            ibkr_transaction_id="5000",
            ibkr_activity_description="MSFT(US5949181045) CASH DIVIDEND - US TAX (REFUND)",
        )
        return div, charge, refund

    def test_late_refund_links_to_same_income_as_prior_charge(self):
        from src.processing.withholding_tax_linker import WithholdingTaxLinker

        div, charge, refund = self._events()
        links, unlinked = WithholdingTaxLinker().link_withholding_tax_events(
            [div, charge, refund]
        )
        assert len(links) == 2
        assert unlinked == []
        assert refund.taxed_income_event_id == div.event_id
        refund_links = [l for l in links if "refund_of_prior_wht" in l.match_criteria]
        assert len(refund_links) == 1
        assert refund_links[0].linked_income_event_id == div.event_id

    def test_oversized_refund_stays_unlinked(self):
        from src.processing.withholding_tax_linker import WithholdingTaxLinker

        div, charge, refund = self._events(refund_amount=Decimal("-20"))
        links, unlinked = WithholdingTaxLinker().link_withholding_tax_events(
            [div, charge, refund]
        )
        assert len(links) == 1
        assert unlinked == [refund]


class TestH3FtcNetting:
    def _div_with_wht(self, wht_czk_amounts) -> CzTaxItem:
        from src.countries.cz.tax_items import CzWhtRecord

        item = CzTaxItem(
            item_type=CzTaxItemType.DIVIDEND,
            section=CzTaxSection.CZ_8_DIVIDENDS,
            source_event_id=uuid.uuid4(),
            event_date="2024-03-15",
            amount_czk=Decimal("2500"),
            amount_eur=Decimal("100"),
        )
        for amount in wht_czk_amounts:
            item.wht_records.append(CzWhtRecord(
                wht_event_id=uuid.uuid4(),
                event_date="2024-03-15",
                original_amount=amount / Decimal("25"),
                original_currency="USD",
                amount_czk=amount,
                source_country="US",
            ))
        return item

    def test_full_refund_nets_to_zero_credit(self):
        from src.countries.cz.foreign_tax_credit import evaluate_foreign_tax_credit

        item = self._div_with_wht([Decimal("375"), Decimal("-375")])
        summary = evaluate_foreign_tax_credit([item], CzTaxConfig(), has_fx=True)
        rec = summary.records[0]
        assert rec.foreign_tax_paid_czk == Decimal("0")
        assert rec.actual_creditable_czk == Decimal("0")

    def test_partial_refund_credits_net_amount(self):
        from src.countries.cz.foreign_tax_credit import evaluate_foreign_tax_credit

        item = self._div_with_wht([Decimal("750"), Decimal("-375")])
        summary = evaluate_foreign_tax_credit([item], CzTaxConfig(), has_fx=True)
        rec = summary.records[0]
        assert rec.foreign_tax_paid_czk == Decimal("375")
        # Cap 15 % × 2500 = 375 → the net amount is fully creditable.
        assert rec.actual_creditable_czk == Decimal("375")

    def test_negative_net_paid_never_yields_negative_credit(self):
        from src.countries.cz.foreign_tax_credit import evaluate_foreign_tax_credit

        item = self._div_with_wht([Decimal("-125")])
        summary = evaluate_foreign_tax_credit([item], CzTaxConfig(), has_fx=True)
        rec = summary.records[0]
        assert rec.actual_creditable_czk == Decimal("0")
        # Invariant paid = creditable + non_creditable still holds.
        assert rec.foreign_tax_paid_czk == rec.actual_creditable_czk + rec.non_creditable_czk


# ---------------------------------------------------------------------------
# M4 — two same-day dividends on one asset: each WHT goes to its own dividend
# (an id-only tie-break sent both WHTs to one dividend, and the per-item FTC
# cap then swallowed part of the credit)
# ---------------------------------------------------------------------------

class TestM4WhtDistribution:
    def _make_income(self, asset_id, amount, tx_id):
        from src.domain.enums import FinancialEventType
        from src.domain.events import CashFlowEvent

        return CashFlowEvent(
            asset_internal_id=asset_id,
            event_date="2024-03-15",
            event_type=FinancialEventType.DIVIDEND_CASH,
            gross_amount_foreign_currency=amount,
            local_currency="USD",
            ibkr_transaction_id=tx_id,
            ibkr_activity_description="ABC(US000) CASH DIVIDEND",
        )

    def _make_wht(self, asset_id, amount, tx_id):
        from src.domain.events import WithholdingTaxEvent

        return WithholdingTaxEvent(
            asset_internal_id=asset_id,
            event_date="2024-03-15",
            source_country_code="US",
            gross_amount_foreign_currency=amount,
            local_currency="USD",
            ibkr_transaction_id=tx_id,
            ibkr_activity_description="ABC(US000) CASH DIVIDEND - US TAX",
        )

    def test_core_linker_distributes_by_plausible_rate(self):
        from src.processing.withholding_tax_linker import WithholdingTaxLinker

        asset_id = uuid.uuid4()
        # Non-sequential tx ids → all pairings score the same confidence (80).
        div_a = self._make_income(asset_id, Decimal("100"), "5000000")
        div_b = self._make_income(asset_id, Decimal("200"), "7000000")
        wht_a = self._make_wht(asset_id, Decimal("15"), "6000000")
        wht_b = self._make_wht(asset_id, Decimal("30"), "8000000")

        links, unlinked = WithholdingTaxLinker().link_withholding_tax_events(
            [div_a, div_b, wht_a, wht_b]
        )
        assert unlinked == []
        by_wht = {l.withholding_tax_event_id: l.linked_income_event_id for l in links}
        # 15/100 and 30/200 are both exactly 15 % — the plausible pairing.
        assert by_wht[wht_a.event_id] == div_a.event_id
        assert by_wht[wht_b.event_id] == div_b.event_id

    def test_item_builder_fallback_does_not_overwrite(self):
        asset_id = uuid.uuid4()

        def _income_item(amount):
            return CzTaxItem(
                item_type=CzTaxItemType.DIVIDEND,
                section=CzTaxSection.CZ_8_DIVIDENDS,
                source_event_id=uuid.uuid4(),
                event_date="2024-03-15",
                asset_id=asset_id,
                original_amount=amount,
                original_currency="USD",
                amount_eur=amount,
            )

        item_a = _income_item(Decimal("100"))
        item_b = _income_item(Decimal("200"))
        wht_a = self._make_wht(asset_id, Decimal("15"), "6000000")
        wht_b = self._make_wht(asset_id, Decimal("30"), "8000000")

        unlinked = item_builder._link_wht(
            [item_a, item_b],
            {wht_a.event_id: wht_a, wht_b.event_id: wht_b},
            _NoneResolver(),
            None,
            [],
        )
        assert unlinked == set()
        assert [r.original_amount for r in item_a.wht_records] == [Decimal("15")]
        assert [r.original_amount for r in item_b.wht_records] == [Decimal("30")]


# ---------------------------------------------------------------------------
# M20 — a dividend reversal row keeps its negative sign even when the IBKR
# Code column (Di/In/Po) is populated
# ---------------------------------------------------------------------------

class TestM20DividendReversalSign:
    def test_reversal_with_code_di_stays_negative(self):
        from src.classification.asset_classifier import AssetClassifier
        from src.domain.enums import FinancialEventType
        from src.identification.asset_resolver import AssetResolver
        from src.parsers.domain_event_factory import DomainEventFactory
        from src.parsers.raw_models import RawCashTransactionRecord

        factory = DomainEventFactory(AssetResolver(AssetClassifier()))
        rct = RawCashTransactionRecord(
            CurrencyPrimary="USD",
            Description="ABC(US000) CASH DIVIDEND - REVERSAL",
            SettleDate="2024-03-20",
            Type="Dividends",
            Amount=Decimal("-100"),
            Symbol="ABC",
            AssetClass="STK",
            TransactionID="2001",
            Code="Di",
            IssuerCountryCode="US",
            **{"ReportDate": "2024-03-20"},
        )
        events = factory.create_events_from_cash_transactions([rct])
        divs = [e for e in events if e.event_type == FinancialEventType.DIVIDEND_CASH]
        assert len(divs) == 1
        assert divs[0].gross_amount_foreign_currency == Decimal("-100")


# ---------------------------------------------------------------------------
# M1 — time test compares CALENDAR years, not a fixed 1095-day count
# ---------------------------------------------------------------------------

class TestM1TimeTestCalendarYears:
    def _item(self, acquisition: str, event: str) -> CzTaxItem:
        return CzTaxItem(
            item_type=CzTaxItemType.SECURITY_DISPOSAL,
            section=CzTaxSection.CZ_10_SECURITIES,
            source_event_id=uuid.uuid4(),
            event_date=event,
            acquisition_date=acquisition,
        )

    def test_third_anniversary_across_leap_day_is_taxable(self):
        # 2021-06-01 → 2024-06-01 is 1096 days (window contains 2024-02-29),
        # but the holding period is EXACTLY 3 years — not exceeded → taxable.
        item = self._item("2021-06-01", "2024-06-01")
        evaluate_time_test([item], CzTaxConfig())
        assert item.is_exempt is False
        assert item.is_taxable is True

    def test_day_after_third_anniversary_is_exempt(self):
        item = self._item("2021-06-01", "2024-06-02")
        evaluate_time_test([item], CzTaxConfig())
        assert item.is_exempt is True

    def test_feb29_acquisition_anniversary_is_feb28(self):
        # Feb 29 acquisition: the 3-year period ends on 2027-02-28 (§33 DŘ) —
        # selling that day is still within the period → taxable.
        item = self._item("2024-02-29", "2027-02-28")
        evaluate_time_test([item], CzTaxConfig())
        assert item.is_exempt is False

        item = self._item("2024-02-29", "2027-03-01")
        evaluate_time_test([item], CzTaxConfig())
        assert item.is_exempt is True

    def test_non_leap_window_boundary_unchanged(self):
        # Control: no Feb 29 in the window — anniversary day still taxable,
        # the day after exempt (same as the old 1095-day behaviour).
        item = self._item("2021-03-01", "2024-03-01")
        evaluate_time_test([item], CzTaxConfig())
        assert item.is_exempt is False

        item = self._item("2021-03-02", "2024-03-03")
        evaluate_time_test([item], CzTaxConfig())
        assert item.is_exempt is True


# ---------------------------------------------------------------------------
# M5 — option premiums survive partial delivery fills and Decimal-format
# differences; M10 — 0DTE: a same-day option BUY sorts before its expiry
# ---------------------------------------------------------------------------

class _MapResolver:
    def __init__(self, assets):
        self._by_id = {a.internal_asset_id: a for a in assets}

    def get_asset_by_id(self, aid):
        return self._by_id.get(aid)


def _option_stock_pair():
    from src.domain.assets import Option, Stock

    stock = Stock(ibkr_symbol="ABC")
    stock.ibkr_conid = "111"
    option = Option(
        option_type="C", strike_price=Decimal("50"),
        expiry_date="2024-06-21", ibkr_symbol="ABC 240621C50",
    )
    option.underlying_ibkr_conid = "111"
    option.multiplier = Decimal("100")
    option.underlying_asset_internal_id = stock.internal_asset_id
    return option, stock


class TestM5OptionPremiumLinking:
    def _fill(self, stock, qty, tx_id):
        from src.domain.enums import FinancialEventType
        from src.domain.events import TradeEvent

        return TradeEvent(
            asset_internal_id=stock.internal_asset_id,
            event_date="2024-06-21",
            quantity=qty,
            price_foreign_currency=Decimal("50"),
            event_type=FinancialEventType.TRADE_BUY_LONG,
            ibkr_transaction_id=tx_id,
        )

    def test_partial_fills_link_to_same_exercise(self):
        from src.domain.events import OptionExerciseEvent
        from src.processing.option_trade_linker import OptionTradeLinker

        option, stock = _option_stock_pair()
        resolver = _MapResolver([option, stock])
        # quantity "1.0" → expected qty 100.0: the old string key ("100.0")
        # never matched a fill quantity of "100", and partial fills (50+50)
        # never matched the exact-quantity key at all.
        exercise = OptionExerciseEvent(
            asset_internal_id=option.internal_asset_id,
            event_date="2024-06-21",
            quantity_contracts=Decimal("1.0"),
        )
        fills = [self._fill(stock, Decimal("50"), "1"), self._fill(stock, Decimal("50"), "2")]

        linker = OptionTradeLinker(resolver)
        lookup = linker._build_option_event_lookup([exercise])
        linker.link_trades(fills, lookup)

        assert all(f.related_option_event_id == exercise.event_id for f in fills)

    def test_premium_allocated_pro_rata_across_fills(self):
        from src.engine.event_processors.trade_processor import TradeProcessor
        from tests.test_audit_fixes import _make_ledger

        option, stock = _option_stock_pair()
        resolver = _MapResolver([option, stock])
        opt_event_id = uuid.uuid4()
        pending = {opt_event_id: {
            "premium_eur": Decimal("200"),
            "premium_remaining_eur": Decimal("200"),
            "option_asset_id": option.internal_asset_id,
            "option_type": "C",
            "expected_stock_qty": Decimal("100"),
            "remaining_stock_qty": Decimal("100"),
        }}
        context = {
            "asset_resolver": resolver,
            "pending_option_adjustments": pending,
            "tax_classifier": None,
        }
        ledger = _make_ledger()

        fills = [self._fill(stock, Decimal("50"), "1"), self._fill(stock, Decimal("50"), "2")]
        for f in fills:
            f.net_proceeds_or_cost_basis_eur = Decimal("2500")
            f.related_option_event_id = opt_event_id

        TradeProcessor().process(fills[0], ledger, context)
        # Long-call exercise premium raises the buy cost pro-rata: +200×50/100.
        assert fills[0].net_proceeds_or_cost_basis_eur == Decimal("2600")
        assert opt_event_id in pending   # half the delivery still outstanding

        TradeProcessor().process(fills[1], ledger, context)
        assert fills[1].net_proceeds_or_cost_basis_eur == Decimal("2600")
        assert pending == {}             # fully consumed, nothing lost


class TestM10ZeroDteOrdering:
    def test_same_day_option_buy_sorts_before_expiry(self):
        from src.domain.enums import FinancialEventType
        from src.domain.events import OptionExpirationWorthlessEvent, TradeEvent
        from src.utils.sorting_utils import get_event_sort_key

        option, stock = _option_stock_pair()
        resolver = _MapResolver([option, stock])

        buy = TradeEvent(
            asset_internal_id=option.internal_asset_id,
            event_date="2024-06-21",
            quantity=Decimal("1"),
            price_foreign_currency=Decimal("1.50"),
            event_type=FinancialEventType.TRADE_BUY_LONG,
            ibkr_transaction_id="200",
        )
        expiry = OptionExpirationWorthlessEvent(
            asset_internal_id=option.internal_asset_id,
            event_date="2024-06-21",
            quantity_contracts=Decimal("1"),
        )
        expiry.ibkr_transaction_id = "100"   # lower tx id — order must still hold

        # The opening trade must process first, else the expiry hits an empty
        # ledger and the premium loss is never realized.
        assert get_event_sort_key(buy, resolver) < get_event_sort_key(expiry, resolver)

        # A same-day STOCK (delivery) trade still sorts AFTER the lifecycle
        # event, which stores the pending premium adjustment it consumes.
        stock_trade = TradeEvent(
            asset_internal_id=stock.internal_asset_id,
            event_date="2024-06-21",
            quantity=Decimal("100"),
            price_foreign_currency=Decimal("50"),
            event_type=FinancialEventType.TRADE_BUY_LONG,
            ibkr_transaction_id="50",
        )
        assert get_event_sort_key(expiry, resolver) < get_event_sort_key(stock_trade, resolver)


# ---------------------------------------------------------------------------
# M7 — SOY reconstruction with excess history keeps the NEWEST lots
# M8 — SOY fallback lots carry an "estimated acquisition" flag through to
#      the CZ time test
# M13 — trades dropped for missing EUR enrichment are counted, not silent
# ---------------------------------------------------------------------------

def _soy_stock(symbol="ABC", qty="100", cost="5000"):
    from src.domain.assets import Stock

    stock = Stock(ibkr_symbol=symbol)
    stock.soy_quantity = Decimal(qty)
    stock.soy_cost_basis_amount = Decimal(cost)
    stock.soy_cost_basis_currency = "EUR"
    return stock


def _trade(asset_id, date, qty, net_eur, tx, event_type=None):
    from src.domain.enums import FinancialEventType
    from src.domain.events import TradeEvent

    return TradeEvent(
        asset_internal_id=asset_id,
        event_date=date,
        quantity=qty,
        price_foreign_currency=Decimal("10"),
        event_type=event_type or FinancialEventType.TRADE_BUY_LONG,
        net_proceeds_or_cost_basis_eur=net_eur,
        ibkr_transaction_id=tx,
    )


class TestM7SoyExcessKeepsNewest:
    def test_excess_reconstruction_keeps_newest_lots(self):
        from tests.test_audit_fixes import _make_ledger

        ledger = _make_ledger()
        stock = _soy_stock()
        # An unreported historical sale is missing from the input: the
        # reconstruction yields 200 shares, the broker reports SOY = 100.
        # FIFO says the missing sale consumed the OLDEST (2019) lot, so the
        # surviving position must be the 2023 lot (cost 5000), not 2019.
        buys = [
            _trade(stock.internal_asset_id, "2019-05-10", Decimal("100"), Decimal("1000"), "10"),
            _trade(stock.internal_asset_id, "2023-08-15", Decimal("100"), Decimal("5000"), "20"),
        ]
        ledger.initialize_lots_from_soy(stock, buys, tax_year=2025)

        assert len(ledger.lots) == 1
        assert ledger.lots[0].acquisition_date == "2023-08-15"
        assert ledger.lots[0].total_cost_basis_eur == Decimal("5000")


class TestM8SoyFallbackEstimatedFlag:
    def test_fallback_lot_rgl_is_flagged(self):
        from src.domain.enums import FinancialEventType
        from tests.test_audit_fixes import _make_ledger

        ledger = _make_ledger()
        stock = _soy_stock(qty="100", cost="2000")
        ledger.initialize_lots_from_soy(stock, [], tax_year=2025)   # no history → fallback

        sell = _trade(
            stock.internal_asset_id, "2025-06-01", Decimal("-100"),
            Decimal("6000"), "99", event_type=FinancialEventType.TRADE_SELL_LONG,
        )
        rgls = ledger.consume_long_lots_for_sale(sell)
        assert len(rgls) == 1
        assert rgls[0].acquisition_date == "2024-12-31"          # synthetic date
        assert rgls[0].is_acquisition_estimated is True

    def test_real_lot_rgl_not_flagged(self):
        from src.domain.enums import FinancialEventType
        from tests.test_audit_fixes import _make_ledger

        ledger = _make_ledger()
        aid = uuid.uuid4()
        ledger.add_long_lot(_trade(aid, "2024-01-10", Decimal("100"), Decimal("1000"), "1"))
        rgls = ledger.consume_long_lots_for_sale(_trade(
            aid, "2024-06-01", Decimal("-100"), Decimal("1500"), "2",
            event_type=FinancialEventType.TRADE_SELL_LONG,
        ))
        assert rgls[0].is_acquisition_estimated is False

    def test_time_test_flags_estimated_acquisition(self):
        item = CzTaxItem(
            item_type=CzTaxItemType.SECURITY_DISPOSAL,
            section=CzTaxSection.CZ_10_SECURITIES,
            source_event_id=uuid.uuid4(),
            event_date="2025-06-01",
            acquisition_date="2024-12-31",
            acquisition_date_estimated=True,
        )
        evaluate_time_test([item], CzTaxConfig())
        # The synthetic date must not be trusted in either direction — the
        # position may actually be exempt; flag for manual review.
        assert item.is_exempt is False
        assert item.is_taxable is True
        assert item.tax_review_status == CzTaxReviewStatus.PENDING_MANUAL_REVIEW
        # The note deliberately does not name a cause: the same flag is raised
        # by a 31-Dec seed, by a snapshot row whose only date was the broker's
        # US holding basis, and by one where that basis disagrees with the lot
        # open date. It must say the date is unestablished and that the test was
        # not evaluated.
        note = item.tax_review_note or ""
        assert "not established" in note
        assert "NOT evaluated" in note


class TestM13DroppedTradesVisible:
    def test_unenriched_trades_counted(self):
        from src.domain.enums import FinancialEventType
        from tests.test_audit_fixes import _make_ledger

        ledger = _make_ledger()
        aid = uuid.uuid4()
        ledger.add_long_lot(_trade(aid, "2024-01-10", Decimal("10"), None, "1"))
        assert ledger.lots == []
        assert ledger.dropped_unenriched_events == 1

        rgls = ledger.consume_long_lots_for_sale(_trade(
            aid, "2024-02-10", Decimal("-10"), None, "2",
            event_type=FinancialEventType.TRADE_SELL_LONG,
        ))
        assert rgls == []
        assert ledger.dropped_unenriched_events == 2


# ---------------------------------------------------------------------------
# L5 — negative net proceeds (commission > gross) keep their sign
# L6 — cash merger consumes only quantity_disposed (partial tenders)
# L10 — prefetch_rates actually fills the CNB cache
# ---------------------------------------------------------------------------

class TestL5NegativeNetProceeds:
    def test_sale_with_commission_exceeding_gross(self):
        from src.domain.enums import FinancialEventType
        from tests.test_audit_fixes import _make_ledger

        ledger = _make_ledger()
        aid = uuid.uuid4()
        ledger.add_long_lot(_trade(aid, "2024-01-10", Decimal("1"), Decimal("5.00"), "1"))
        # Gross 0.05, commission 1.00 → net −0.95; the old copy_abs() turned
        # this into +0.95 proceeds (gain error +1.90).
        rgls = ledger.consume_long_lots_for_sale(_trade(
            aid, "2024-02-10", Decimal("-1"), Decimal("-0.95"), "2",
            event_type=FinancialEventType.TRADE_SELL_LONG,
        ))
        assert rgls[0].total_realization_value_eur == Decimal("-0.95")
        assert rgls[0].gross_gain_loss_eur == Decimal("-5.95")


class TestL6PartialCashMerger:
    def test_merger_consumes_only_disposed_quantity(self):
        from src.domain.events import CorpActionMergerCash
        from tests.test_audit_fixes import _make_ledger

        ledger = _make_ledger()
        aid = ledger.asset_internal_id
        ledger.add_long_lot(_trade(aid, "2024-01-10", Decimal("60"), Decimal("600"), "1"))
        ledger.add_long_lot(_trade(aid, "2024-02-10", Decimal("40"), Decimal("400"), "2"))

        event = CorpActionMergerCash(
            asset_internal_id=aid,
            event_date="2024-06-01",
            cash_per_share_foreign_currency=Decimal("12"),
            quantity_disposed=Decimal("40"),   # partial tender — NOT the full 100
        )
        event.cash_per_share_eur = Decimal("12")

        rgls = ledger.consume_all_lots_for_cash_merger(event)
        # FIFO: 40 shares out of the first (60-share) lot.
        assert sum(r.quantity_realized for r in rgls) == Decimal("40")
        assert sum(r.total_cost_basis_eur for r in rgls) == Decimal("400")
        # 60 shares remain held (20 from lot 1 + 40 from lot 2).
        assert sum(l.quantity for l in ledger.lots) == Decimal("60")
        assert sum(l.total_cost_basis_eur for l in ledger.lots) == Decimal("600")


class TestL10PrefetchFillsCache:
    def test_prefetch_stores_rates_and_get_rate_reuses(self, tmp_path):
        from datetime import date as _date

        from src.utils.cnb_exchange_rate_provider import CNBExchangeRateProvider

        calls = []

        class _CountingProvider(CNBExchangeRateProvider):
            def _fetch_rates_for_date(self, query_date):
                calls.append(query_date)
                return {"USD": Decimal("0.0447"), "EUR": Decimal("0.0411")}

        provider = _CountingProvider(cache_file_path=str(tmp_path / "cnb.json"))
        provider.prefetch_rates(_date(2024, 3, 15), _date(2024, 3, 15), {"USD"})
        assert "2024-03-15" in provider.rates_cache
        assert len(calls) == 1

        rate = provider.get_rate(_date(2024, 3, 15), "USD")
        assert rate == Decimal("0.0447")
        # get_rate must be served from the prefetched cache — no second fetch.
        assert len(calls) == 1


# ---------------------------------------------------------------------------
# M6 — taxable stock dividend produces a §8 income item at FMV (and a
#      missing FMV never loses ledger quantity)
# M12 — capital repayment reduces basis PRO-RATA by lot quantity
# M22 — PRIVATE_SALE_ASSET / unknown categories get manual review, not
#       silent securities exemptions
# L4 — §4/3 ZDP 40M cap on time-test-exempt income (2025+)
# ---------------------------------------------------------------------------

class TestM6StockDividendIncome:
    def _event(self, fmv_eur):
        from src.domain.events import CorpActionStockDividend

        ev = CorpActionStockDividend(
            asset_internal_id=uuid.uuid4(),
            event_date="2024-05-20",
            quantity_new_shares_received=Decimal("10"),
        )
        ev.fmv_per_new_share_eur = fmv_eur
        return ev

    def test_stock_dividend_creates_dividend_item_at_fmv(self):
        ev = self._event(Decimal("34.9"))
        items, _ = item_builder.build_tax_items([], [ev], _NoneResolver(), None)
        divs = [i for i in items if i.item_type == CzTaxItemType.DIVIDEND]
        assert len(divs) == 1
        assert divs[0].section == CzTaxSection.CZ_8_DIVIDENDS
        assert divs[0].amount_eur == Decimal("349.0")

    def test_missing_fmv_keeps_ledger_quantity(self):
        from tests.test_audit_fixes import _make_ledger

        ledger = _make_ledger()
        ev = self._event(None)
        ev.asset_internal_id = ledger.asset_internal_id
        ledger.add_lot_for_stock_dividend(ev)
        # The shares must not vanish — a zero-cost lot is created instead.
        assert sum(l.quantity for l in ledger.lots) == Decimal("10")
        assert sum(l.total_cost_basis_eur for l in ledger.lots) == Decimal("0")


class TestM12ProRataCapitalRepayment:
    def test_repayment_allocated_per_share(self):
        from src.domain.enums import FinancialEventType
        from tests.test_audit_fixes import _make_ledger

        ledger = _make_ledger()
        aid = uuid.uuid4()
        ledger.add_long_lot(_trade(aid, "2020-01-02", Decimal("100"), Decimal("1000"), "1"))
        ledger.add_long_lot(_trade(aid, "2024-01-02", Decimal("100"), Decimal("1000"), "2"))

        excess = ledger.reduce_cost_basis_for_capital_repayment(Decimal("1000"))
        assert excess == Decimal("0")
        # 1000 across 200 shares = 5/share → each 100-share lot loses 500
        # (the old sequential logic gave 0 / 1000).
        assert [l.total_cost_basis_eur for l in ledger.lots] == [Decimal("500"), Decimal("500")]

    def test_repayment_exceeding_basis_returns_excess(self):
        from tests.test_audit_fixes import _make_ledger

        ledger = _make_ledger()
        aid = uuid.uuid4()
        ledger.add_long_lot(_trade(aid, "2024-01-02", Decimal("100"), Decimal("2000"), "1"))
        excess = ledger.reduce_cost_basis_for_capital_repayment(Decimal("2500"))
        assert excess == Decimal("500")
        assert ledger.lots[0].total_cost_basis_eur == Decimal("0")


class TestM22CategoryReview:
    def test_private_sale_asset_not_silently_exempted(self):
        rgl = _make_rgl(
            RealizationType.LONG_POSITION_SALE,
            asset_category=AssetCategory.PRIVATE_SALE_ASSET,
            acquisition_date="2020-01-05",
            realization_date="2024-06-05",   # > 3 years — a security would be exempt
        )
        items = item_builder._build_disposal_items([rgl], _NoneResolver(), None, [])
        item = items[0]
        assert item.category_needs_review is True

        evaluate_time_test([item], CzTaxConfig())
        assert item.is_exempt is False
        assert item.is_taxable is True
        assert item.tax_review_status == CzTaxReviewStatus.PENDING_MANUAL_REVIEW
        assert "may not be a security" in (item.tax_review_note or "")

    def test_regular_stock_unaffected(self):
        rgl = _make_rgl(
            RealizationType.LONG_POSITION_SALE,
            acquisition_date="2020-01-05",
            realization_date="2024-06-05",
        )
        items = item_builder._build_disposal_items([rgl], _NoneResolver(), None, [])
        assert items[0].category_needs_review is False
        evaluate_time_test(items, CzTaxConfig())
        assert items[0].is_exempt is True


class TestL4ExemptIncomeCap:
    def _exempt_item(self, proceeds_czk) -> CzTaxItem:
        from src.countries.cz.tax_items import CzExemptionReason

        return CzTaxItem(
            item_type=CzTaxItemType.SECURITY_DISPOSAL,
            section=CzTaxSection.CZ_10_SECURITIES,
            source_event_id=uuid.uuid4(),
            event_date="2025-06-15",
            proceeds_czk=proceeds_czk,
            is_taxable=False,
            is_exempt=True,
            exemption_reason=CzExemptionReason.TIME_TEST_PASSED,
            included_in_tax_base=False,
        )

    def test_cap_exceeded_flags_exempt_items(self):
        from src.countries.cz.annual_limit import evaluate_exempt_income_cap

        items = [self._exempt_item(Decimal("25000000")), self._exempt_item(Decimal("20000000"))]
        total = evaluate_exempt_income_cap(items, CzTaxConfig(), tax_year=2025, has_fx=True)
        assert total == Decimal("45000000")
        for it in items:
            assert it.tax_review_status == CzTaxReviewStatus.PENDING_MANUAL_REVIEW
            assert "§4/3" in (it.tax_review_note or "")

    def test_cap_not_applied_before_2025(self):
        from src.countries.cz.annual_limit import evaluate_exempt_income_cap

        items = [self._exempt_item(Decimal("45000000"))]
        evaluate_exempt_income_cap(items, CzTaxConfig(), tax_year=2024, has_fx=True)
        assert items[0].tax_review_status == CzTaxReviewStatus.RESOLVED

    def test_under_cap_untouched(self):
        from src.countries.cz.annual_limit import evaluate_exempt_income_cap

        items = [self._exempt_item(Decimal("39000000"))]
        evaluate_exempt_income_cap(items, CzTaxConfig(), tax_year=2025, has_fx=True)
        assert items[0].tax_review_status == CzTaxReviewStatus.RESOLVED


class TestM15ConversionWarning:
    def test_conversion_note_in_cz10_summary(self):
        from src.countries.cz.plugin import CzechTaxAggregator
        from src.domain.events import CurrencyConversionEvent
        from src.identification.asset_resolver import AssetResolver
        from src.classification.asset_classifier import AssetClassifier

        # Selling USD for koruna: the direction that disposes of a foreign
        # currency. The reverse (spending koruna to buy USD) realises nothing
        # and is deliberately not counted — see TestM15ConversionItems.
        conv = CurrencyConversionEvent(
            asset_internal_id=uuid.uuid4(),
            event_date="2024-04-02",
            from_currency="USD", from_amount=Decimal("10000"),
            to_currency="CZK", to_amount=Decimal("220000"),
            exchange_rate=Decimal("22"),
        )
        aggregator = CzechTaxAggregator(config=CzTaxConfig())
        result = aggregator.aggregate([], [conv], AssetResolver(AssetClassifier()), 2024)
        notes = result.sections["cz_10_summary"].notes
        assert any("currency conversion" in n for n in notes)


class TestM15ConversionItems:
    """Each conversion is visible and reviewable, and values nothing.

    The note alone told the taxpayer that 17 conversions existed without
    saying which — they appeared in no item, sheet or page.
    """

    def _items(self, *conversions):
        from src.classification.asset_classifier import AssetClassifier
        from src.countries.cz.item_builder import build_tax_items
        from src.identification.asset_resolver import AssetResolver

        items, _ = build_tax_items(
            [], list(conversions), AssetResolver(AssetClassifier()), _fx())
        return [i for i in items
                if i.item_type == CzTaxItemType.CURRENCY_CONVERSION]

    @staticmethod
    def _conv(frm, amount, to, to_amount, rate, date="2024-01-05"):
        from src.domain.events import CurrencyConversionEvent
        return CurrencyConversionEvent(
            asset_internal_id=uuid.uuid4(), event_date=date,
            from_currency=frm, from_amount=Decimal(amount),
            to_currency=to, to_amount=Decimal(to_amount),
            exchange_rate=Decimal(rate),
        )

    def test_the_disposed_leg_is_what_gets_recorded(self):
        """A gain would be measured on the currency given up, not received."""
        [item] = self._items(
            self._conv("EUR", "1807", "USD", "2129.3", "1.1783"))
        assert item.original_currency == "EUR"
        assert item.original_amount == Decimal("1807")
        assert item.asset_symbol == "EUR.USD"
        assert item.amount_czk is not None          # CZK volume, not a gain

    def test_it_is_flagged_and_stays_out_of_the_tax_base(self):
        [item] = self._items(
            self._conv("EUR", "1807", "USD", "2129.3", "1.1783"))
        assert item.section == CzTaxSection.CZ_10_CURRENCY
        assert item.included_in_tax_base is False
        assert item.is_taxable is False
        assert item.qualifies_for_annual_limit is False
        assert item.tax_review_status == CzTaxReviewStatus.PENDING_MANUAL_REVIEW
        assert "NENÍ spočítán" in item.tax_review_note

    def test_the_time_test_leaves_it_alone(self):
        """The unknown-type catch-all would mark it taxable and resolved,
        claiming a figure the engine never computed."""
        from src.countries.cz.time_test import evaluate_time_test

        items = self._items(self._conv("EUR", "1807", "USD", "2129.3", "1.1783"))
        evaluate_time_test(items, CzTaxConfig(), 2024)
        assert items[0].included_in_tax_base is False
        assert items[0].tax_review_status == CzTaxReviewStatus.PENDING_MANUAL_REVIEW

    def test_the_annual_limit_does_not_count_it(self):
        from src.countries.cz.annual_limit import evaluate_annual_limit

        items = self._items(self._conv("EUR", "1807", "USD", "2129.3", "1.1783"))
        evaluate_annual_limit(items, CzTaxConfig(), has_fx=True)
        assert items[0].qualifies_for_annual_limit is False
        assert items[0].is_exempt is False

    def test_conversions_do_not_move_the_tax(self):
        """The whole point: recorded, never valued."""
        from src.classification.asset_classifier import AssetClassifier
        from src.countries.cz.plugin import CzechTaxAggregator
        from src.identification.asset_resolver import AssetResolver

        def _tax(events):
            agg = CzechTaxAggregator(config=CzTaxConfig())
            res = agg.aggregate([], events, AssetResolver(AssetClassifier()), 2024)
            # Suffix follows the working currency (EUR without an FX converter).
            lines = res.sections["cz_tax_liability"].line_items
            return next(v for k, v in lines.items()
                        if k.startswith("final_czech_tax_after_credit_"))

        without = _tax([])
        with_conv = _tax([
            self._conv("EUR", "1807", "USD", "2129.3", "1.1783"),
            self._conv("GBP", "1394", "USD", "1885.8", "1.3528"),
        ])
        assert with_conv == without

    def test_one_item_per_conversion(self):
        assert len(self._items(
            self._conv("EUR", "1000", "USD", "1100", "1.1"),
            self._conv("GBP", "500", "CHF", "530", "1.06", date="2024-06-05"),
        )) == 2

    def test_spending_koruna_to_buy_a_currency_is_not_a_disposal(self):
        """It only establishes what the foreign currency cost. Flagging it would
        put rows on the review page with nothing to review."""
        assert self._items(
            self._conv("CZK", "11706.87", "USD", "582.91", "20.0835")) == []

    def test_the_note_counts_what_the_review_page_shows(self):
        from src.classification.asset_classifier import AssetClassifier
        from src.countries.cz.plugin import CzechTaxAggregator
        from src.identification.asset_resolver import AssetResolver

        events = [
            self._conv("CZK", "11706.87", "USD", "582.91", "20.0835"),  # not one
            self._conv("EUR", "1042", "USD", "1228.41", "1.1789"),      # is one
        ]
        agg = CzechTaxAggregator(config=CzTaxConfig(), fx_converter=_fx())
        res = agg.aggregate([], events, AssetResolver(AssetClassifier()), 2024)
        note = next(n for n in res.sections["cz_10_summary"].notes
                    if "currency conversion" in n)
        assert "1 currency conversion(s)" in note
        rows = [i for i in res.country_result["items"]
                if i.item_type == CzTaxItemType.CURRENCY_CONVERSION]
        assert len(rows) == 1


# ---------------------------------------------------------------------------
# M19 — "C;O" indicator (position flip in one trade): close the existing
# position and open the opposite one instead of crashing the run
# ---------------------------------------------------------------------------

class TestM19PositionFlip:
    def test_parser_flip_indicator_maps_to_close_type(self):
        from types import SimpleNamespace

        from src.classification.asset_classifier import AssetClassifier
        from src.domain.enums import FinancialEventType
        from src.identification.asset_resolver import AssetResolver
        from src.parsers.domain_event_factory import DomainEventFactory

        factory = DomainEventFactory(AssetResolver(AssetClassifier()))

        def _rt(buy_sell):
            return SimpleNamespace(
                buy_sell=buy_sell, open_close_indicator="C;O",
                quantity="150", transaction_id="1", trade_id="1", notes_codes="",
            )

        # The type is the CLOSE part; the remainder opens the opposite side.
        assert factory._determine_trade_event_type(_rt("SELL")) == FinancialEventType.TRADE_SELL_LONG
        assert factory._determine_trade_event_type(_rt("BUY")) == FinancialEventType.TRADE_BUY_SHORT_COVER

    def test_sell_flip_closes_long_and_opens_short(self):
        from src.domain.enums import FinancialEventType
        from tests.test_audit_fixes import _make_ledger

        ledger = _make_ledger()
        aid = uuid.uuid4()
        ledger.add_long_lot(_trade(aid, "2024-01-10", Decimal("10"), Decimal("100"), "1"))

        sell = _trade(
            aid, "2024-06-10", Decimal("-15"), Decimal("180"), "2",
            event_type=FinancialEventType.TRADE_SELL_LONG,
        )
        sell.allows_position_flip = True   # parser sets this for "C;O"

        rgls = ledger.consume_long_lots_for_sale(sell)   # previously ValueError
        assert len(rgls) == 1
        assert rgls[0].quantity_realized == Decimal("10")
        assert rgls[0].total_realization_value_eur == Decimal("120")   # 10 × 12
        # The remaining 5 opened a short position at the same per-unit proceeds.
        assert len(ledger.short_lots) == 1
        assert ledger.short_lots[0].quantity_shorted == Decimal("5")
        assert ledger.short_lots[0].total_sale_proceeds_eur == Decimal("60")

    def test_buy_flip_covers_short_and_opens_long(self):
        from src.domain.enums import FinancialEventType
        from tests.test_audit_fixes import _make_ledger

        ledger = _make_ledger()
        aid = uuid.uuid4()
        ledger.add_short_lot(_trade(
            aid, "2024-01-10", Decimal("-10"), Decimal("100"), "1",
            event_type=FinancialEventType.TRADE_SELL_SHORT_OPEN,
        ))

        cover = _trade(
            aid, "2024-06-10", Decimal("15"), Decimal("150"), "2",
            event_type=FinancialEventType.TRADE_BUY_SHORT_COVER,
        )
        cover.allows_position_flip = True

        rgls = ledger.consume_short_lots_for_cover(cover)
        assert len(rgls) == 1
        assert rgls[0].quantity_realized == Decimal("10")
        # The remaining 5 opened a long position at the same per-unit cost.
        assert len(ledger.lots) == 1
        assert ledger.lots[0].quantity == Decimal("5")
        assert ledger.lots[0].total_cost_basis_eur == Decimal("50")

    def test_flip_survives_historical_replay(self):
        """A flip inside the replayed history must open the opposite position.

        Reproduces the real NU trade (2025-07-23, BUY 40 against a 20 short):
        the inline remainder handling is disabled during replay, so before the
        split the cover raised UserWarning, marked the reconstruction
        inconsistent and discarded it — losing the real acquisition date.
        """
        from src.domain.enums import FinancialEventType
        from tests.test_audit_fixes import _make_ledger

        ledger = _make_ledger()
        stock = _soy_stock(symbol="NU", qty="20", cost="260")
        aid = stock.internal_asset_id

        short_open = _trade(
            aid, "2025-07-23", Decimal("-20"), Decimal("240"), "1",
            event_type=FinancialEventType.TRADE_SELL_SHORT_OPEN,
        )
        flip = _trade(
            aid, "2025-07-23", Decimal("40"), Decimal("520"), "4371904017",
            event_type=FinancialEventType.TRADE_BUY_SHORT_COVER,
        )
        flip.allows_position_flip = True

        ledger.initialize_lots_from_soy(stock, [short_open, flip], tax_year=2026)

        # Reconstruction survived: one long lot of 20, real trade date, and
        # half the flip's cost (20 of 40 units) — not a 31 Dec fallback lot.
        assert len(ledger.lots) == 1
        assert ledger.lots[0].quantity == Decimal("20")
        assert ledger.lots[0].acquisition_date == "2025-07-23"
        assert ledger.lots[0].total_cost_basis_eur == Decimal("260")
        assert not ledger.lots[0].source_transaction_id.startswith("SOY_")
        assert ledger.short_lots == []

    def test_split_close_only_when_position_fully_absorbs_flip(self):
        """C;O whose quantity the existing position absorbs is a pure close."""
        from src.domain.enums import FinancialEventType
        from src.engine.fifo_manager import split_position_flip_event

        aid = uuid.uuid4()
        flip = _trade(
            aid, "2025-07-23", Decimal("40"), Decimal("520"), "9",
            event_type=FinancialEventType.TRADE_BUY_SHORT_COVER,
        )
        flip.allows_position_flip = True

        subs = split_position_flip_event(flip, Decimal("0"), Decimal("60"))
        assert len(subs) == 1
        assert subs[0].event_type == FinancialEventType.TRADE_BUY_SHORT_COVER
        assert subs[0].quantity == Decimal("40")

    def test_split_apportions_amounts_and_keeps_non_flip_untouched(self):
        from src.domain.enums import FinancialEventType
        from src.engine.fifo_manager import split_position_flip_event

        aid = uuid.uuid4()
        plain = _trade(aid, "2025-07-23", Decimal("40"), Decimal("520"), "9",
                       event_type=FinancialEventType.TRADE_BUY_SHORT_COVER)
        assert split_position_flip_event(plain, Decimal("0"), Decimal("5")) == [plain]

        flip = _trade(aid, "2025-07-23", Decimal("40"), Decimal("520"), "9",
                      event_type=FinancialEventType.TRADE_BUY_SHORT_COVER)
        flip.allows_position_flip = True
        flip.commission_eur = Decimal("4")

        close, open_ = split_position_flip_event(flip, Decimal("0"), Decimal("10"))
        assert (close.event_type, close.quantity) == (
            FinancialEventType.TRADE_BUY_SHORT_COVER, Decimal("10"))
        assert (open_.event_type, open_.quantity) == (
            FinancialEventType.TRADE_BUY_LONG, Decimal("30"))
        # Amounts split proportionally; the per-unit price is unchanged.
        assert close.net_proceeds_or_cost_basis_eur == Decimal("130")
        assert open_.net_proceeds_or_cost_basis_eur == Decimal("390")
        assert close.commission_eur == Decimal("1")
        assert open_.commission_eur == Decimal("3")
        assert open_.price_foreign_currency == flip.price_foreign_currency
        # Sub-events must not re-split, and keep the source trade traceable.
        assert not getattr(open_, "allows_position_flip", False)
        assert open_.ibkr_transaction_id == "9"

    def test_without_flag_insufficient_lots_still_fail(self):
        import pytest as _pytest

        from src.domain.enums import FinancialEventType
        from tests.test_audit_fixes import _make_ledger

        ledger = _make_ledger()
        aid = uuid.uuid4()
        ledger.add_long_lot(_trade(aid, "2024-01-10", Decimal("10"), Decimal("100"), "1"))
        sell = _trade(
            aid, "2024-06-10", Decimal("-15"), Decimal("180"), "2",
            event_type=FinancialEventType.TRADE_SELL_LONG,
        )
        with _pytest.raises(ValueError):
            ledger.consume_long_lots_for_sale(sell)


# ---------------------------------------------------------------------------
# M9 — prior-year exercise/assignment premiums reach the SOY reconstruction
# (historical premium pre-pass + lifecycle consumption in the replay)
# ---------------------------------------------------------------------------

class TestM9HistoricalPremiums:
    def _setup(self):
        from src.domain.assets import Option, Stock
        from src.utils.currency_converter import CurrencyConverter
        from tests.support.mock_providers import MockECBExchangeRateProvider

        stock = Stock(ibkr_symbol="XYZ")
        stock.ibkr_conid = "222"
        option = Option(
            option_type="P", strike_price=Decimal("50"),
            expiry_date="2024-12-20", ibkr_symbol="XYZ 241220P50",
        )
        option.underlying_ibkr_conid = "222"
        option.multiplier = Decimal("100")
        option.underlying_asset_internal_id = stock.internal_asset_id

        provider = MockECBExchangeRateProvider(foreign_to_eur_init_value=Decimal("1.0"))
        converter = CurrencyConverter(rate_provider=provider)
        return stock, option, _MapResolver([option, stock]), converter, provider

    def _run_prepass(self, events_by_asset, resolver, converter, provider):
        import src.config as global_config
        from src.engine.calculation_engine import _apply_historical_option_premiums

        _apply_historical_option_premiums(
            historical_events_by_asset=events_by_asset,
            asset_resolver=resolver,
            currency_converter=converter,
            exchange_rate_provider=provider,
            internal_calculation_precision=global_config.INTERNAL_CALCULATION_PRECISION,
            decimal_rounding_mode=global_config.DECIMAL_ROUNDING_MODE,
        )

    def test_prior_year_put_assignment_premium_reduces_stock_basis(self):
        from src.domain.enums import FinancialEventType
        from src.domain.events import OptionAssignmentEvent

        stock, option, resolver, converter, provider = self._setup()

        # 12/2024 (prior year): write a put for 300 EUR premium, get assigned,
        # stock delivered at 5 000 EUR. Correct basis = 5 000 − 300 = 4 700.
        short_open = _trade(
            option.internal_asset_id, "2024-12-01", Decimal("-1"), Decimal("300"), "10",
            event_type=FinancialEventType.TRADE_SELL_SHORT_OPEN,
        )
        assignment = OptionAssignmentEvent(
            asset_internal_id=option.internal_asset_id,
            event_date="2024-12-15",
            quantity_contracts=Decimal("1"),
        )
        assignment.ibkr_transaction_id = "11"
        stock_buy = _trade(stock.internal_asset_id, "2024-12-15", Decimal("100"), Decimal("5000"), "12")
        stock_buy.related_option_event_id = assignment.event_id

        self._run_prepass(
            {
                option.internal_asset_id: [short_open, assignment],
                stock.internal_asset_id: [stock_buy],
            },
            resolver, converter, provider,
        )
        # Previously the reconstruction saw the raw 5 000 EUR.
        assert stock_buy.net_proceeds_or_cost_basis_eur == Decimal("4700")

    def test_soy_reconstruction_uses_adjusted_basis(self):
        from src.domain.enums import FinancialEventType
        from src.domain.events import OptionAssignmentEvent
        from tests.test_audit_fixes import _make_ledger

        stock, option, resolver, converter, provider = self._setup()
        stock.soy_quantity = Decimal("100")
        stock.soy_cost_basis_amount = Decimal("4700")
        stock.soy_cost_basis_currency = "EUR"

        short_open = _trade(
            option.internal_asset_id, "2024-12-01", Decimal("-1"), Decimal("300"), "10",
            event_type=FinancialEventType.TRADE_SELL_SHORT_OPEN,
        )
        assignment = OptionAssignmentEvent(
            asset_internal_id=option.internal_asset_id,
            event_date="2024-12-15",
            quantity_contracts=Decimal("1"),
        )
        stock_buy = _trade(stock.internal_asset_id, "2024-12-15", Decimal("100"), Decimal("5000"), "12")
        stock_buy.related_option_event_id = assignment.event_id

        self._run_prepass(
            {
                option.internal_asset_id: [short_open, assignment],
                stock.internal_asset_id: [stock_buy],
            },
            resolver, converter, provider,
        )

        ledger = _make_ledger()
        ledger.initialize_lots_from_soy(stock, [stock_buy], tax_year=2025)
        assert len(ledger.lots) == 1
        # The SOY lot carries the premium-adjusted basis (was 5 000 before).
        assert ledger.lots[0].total_cost_basis_eur == Decimal("4700")

    def test_option_reconstruction_consumes_lifecycle_events(self):
        from src.domain.enums import AssetCategory as _AC
        from src.domain.events import OptionExerciseEvent
        from tests.test_audit_fixes import _make_ledger

        stock, option, resolver, converter, provider = self._setup()
        option.soy_quantity = Decimal("1")
        option.soy_cost_basis_amount = Decimal("300")
        option.soy_cost_basis_currency = "EUR"

        buy = _trade(option.internal_asset_id, "2024-11-01", Decimal("2"), Decimal("600"), "1")
        exercise = OptionExerciseEvent(
            asset_internal_id=option.internal_asset_id,
            event_date="2024-12-15",
            quantity_contracts=Decimal("1"),
        )

        ledger = _make_ledger(asset_category=_AC.OPTION, multiplier=Decimal("100"))
        ledger.asset_internal_id = option.internal_asset_id
        # Previously the exercise was invisible here: reconstructed qty 2 vs
        # reported SOY 1. Now the lifecycle event consumes the exercised lot.
        ledger.initialize_lots_from_soy(option, [buy, exercise], tax_year=2025)
        assert sum(l.quantity for l in ledger.lots) == Decimal("1")
        assert sum(l.total_cost_basis_eur for l in ledger.lots) == Decimal("300")


# ---------------------------------------------------------------------------
# L11 — a future-dated rate request is refused instead of silently served
# L13 — standalone interest-style WHT lands in the interest section
# ---------------------------------------------------------------------------

class _FridayOnlyProvider:
    """CNB-style provider stub with rates published only on 2024-03-15."""

    def __init__(self):
        from src.utils.cnb_exchange_rate_provider import CNBExchangeRateProvider
        import tempfile, os

        class _P(CNBExchangeRateProvider):
            def _fetch_rates_for_date(self, query_date):
                from datetime import date as _date
                if query_date == _date(2024, 3, 15):
                    return {"USD": Decimal("0.04")}
                return None

        self.provider = _P(cache_file_path=
            os.path.join(tempfile.mkdtemp(), "cnb.json"))


class TestL9FallbackDateInAuditTrail:
    def test_weekend_conversion_records_real_rate_date(self):
        from datetime import date as _date

        provider = _FridayOnlyProvider().provider
        fx = CzCurrencyConverter(provider=provider, policy=CzFxPolicyConfig())
        # Saturday 2024-03-16 → Friday's rate must be used AND recorded.
        rec = fx.convert_to_czk(Decimal("100"), "USD", _date(2024, 3, 16))
        assert rec is not None
        assert rec.converted_amount_czk == Decimal("2500")
        assert rec.event_date == "2024-03-16"
        assert rec.fx_date_used == "2024-03-15"          # real rate date
        assert "fallback" in (rec.conversion_note or "").lower()

    def test_same_day_conversion_has_no_note(self):
        from datetime import date as _date

        provider = _FridayOnlyProvider().provider
        fx = CzCurrencyConverter(provider=provider, policy=CzFxPolicyConfig())
        rec = fx.convert_to_czk(Decimal("100"), "USD", _date(2024, 3, 15))
        assert rec.fx_date_used == "2024-03-15"
        assert rec.conversion_note is None


class TestL11FutureDateRefused:
    def test_future_date_returns_none(self):
        from datetime import date as _date, timedelta as _td

        provider = _FridayOnlyProvider().provider
        future = _date.today() + _td(days=30)
        # ČNB would answer with today's sheet — the provider must refuse.
        assert provider.get_rate(future, "USD") is None


class TestL13StandaloneWhtSection:
    def _wht(self, description, amount=Decimal("10")):
        from src.domain.events import WithholdingTaxEvent

        return WithholdingTaxEvent(
            asset_internal_id=uuid.uuid4(),
            event_date="2024-03-15",
            source_country_code="IE",
            gross_amount_foreign_currency=amount,
            local_currency="EUR",
            ibkr_activity_description=description,
            ibkr_transaction_id="1",
        )

    def test_interest_style_wht_goes_to_interest_section(self):
        interest_wht = self._wht("WITHHOLDING @ 20% ON CREDIT INT FOR MAR-2024")
        dividend_wht = self._wht("ABC(US000) CASH DIVIDEND - US TAX")
        wht_index = {interest_wht.event_id: interest_wht,
                     dividend_wht.event_id: dividend_wht}

        items = item_builder._build_unlinked_wht_items(
            set(wht_index.keys()), wht_index, _NoneResolver(), None, [],
        )
        sections = {i.source_event_id: i.section for i in items}
        assert sections[interest_wht.event_id] == CzTaxSection.CZ_8_INTEREST
        assert sections[dividend_wht.event_id] == CzTaxSection.CZ_8_DIVIDENDS


# ---------------------------------------------------------------------------
# M16 — paid Stückzinsen (accrued interest on a bond purchase) reduce §8
# interest income instead of silently vanishing
# ---------------------------------------------------------------------------

class TestM16Stueckzinsen:
    def test_paid_accrued_interest_reduces_interest_income(self):
        from src.domain.enums import FinancialEventType
        from src.domain.events import CashFlowEvent

        aid = uuid.uuid4()
        received = CashFlowEvent(
            asset_internal_id=aid,
            event_date="2024-04-01",
            event_type=FinancialEventType.INTEREST_RECEIVED,
            gross_amount_foreign_currency=Decimal("500"),
            local_currency="EUR",
            gross_amount_eur=Decimal("500"),
        )
        paid = CashFlowEvent(
            asset_internal_id=aid,
            event_date="2024-03-01",
            event_type=FinancialEventType.INTEREST_PAID_STUECKZINSEN,
            gross_amount_foreign_currency=Decimal("400"),   # stored as positive cost
            local_currency="EUR",
            gross_amount_eur=Decimal("400"),
        )
        items, _ = item_builder.build_tax_items([], [received, paid], _NoneResolver(), None)
        interest = [i for i in items if i.item_type == CzTaxItemType.INTEREST]
        assert len(interest) == 2
        amounts = sorted(i.amount_eur for i in interest)
        # Net §8 interest is 500 − 400 = 100, not 500.
        assert amounts == [Decimal("-400"), Decimal("500")]
        assert all(i.section == CzTaxSection.CZ_8_INTEREST for i in interest)


# ---------------------------------------------------------------------------
# L7 — event sort keys must not compare raw AssetCategory enums (TypeError)
# ---------------------------------------------------------------------------

class TestL7SortKeyEnums:
    def test_same_txid_different_categories_sortable(self):
        from src.domain.enums import FinancialEventType
        from src.domain.events import TradeEvent
        from src.utils.sorting_utils import get_event_sort_key

        cats = {}

        class _CatResolver:
            def get_asset_by_id(self, aid):
                class _A:
                    pass
                a = _A()
                a.asset_category = cats[aid]
                return a

        aid_stock, aid_bond = uuid.uuid4(), uuid.uuid4()
        cats[aid_stock] = AssetCategory.STOCK
        cats[aid_bond] = AssetCategory.BOND

        def _trade(aid):
            return TradeEvent(
                asset_internal_id=aid, event_date="2024-05-01",
                quantity=Decimal("10"), price_foreign_currency=Decimal("5"),
                event_type=FinancialEventType.TRADE_BUY_LONG,
                ibkr_transaction_id="100",   # identical → comparison reaches the category
            )

        resolver = _CatResolver()
        events = [_trade(aid_stock), _trade(aid_bond)]
        # Raw enums in the key tuple raised TypeError here.
        ordered = sorted(events, key=lambda e: get_event_sort_key(e, resolver))
        assert len(ordered) == 2


# ---------------------------------------------------------------------------
# M2 — 23 % threshold is a per-year statutory value (1 935 552 was 2023 only)
# L2 — statutory DAP rounding (§16/2 ZDP base, §146/1 DŘ tax)
# M21 — EUR mode must not compare a EUR base against the CZK threshold
# ---------------------------------------------------------------------------

def _liability(base_czk, tax_year=2024, has_fx=True, config=None):
    from src.countries.cz.foreign_tax_credit import CzForeignTaxCreditSummary
    from src.countries.cz.loss_offsetting import CzLossOffsettingResult
    from src.countries.cz.tax_liability import compute_tax_liability

    netting = CzLossOffsettingResult()
    netting.securities.taxable_gains = base_czk
    netting.compute_combined()
    return compute_tax_liability(
        taxable_dividends=Decimal("0"),
        taxable_interest=Decimal("0"),
        netting=netting,
        ftc_summary=CzForeignTaxCreditSummary(),
        config=config or CzTaxConfig(),
        tax_year=tax_year,
        has_fx=has_fx,
    )


class TestM2ThresholdPerYear:
    def test_statutory_values(self):
        cfg = CzTaxConfig()
        assert cfg.elevated_rate_threshold_for_year(2023) == Decimal("1935552")
        assert cfg.elevated_rate_threshold_for_year(2024) == Decimal("1582812")
        assert cfg.elevated_rate_threshold_for_year(2025) == Decimal("1676052")

    def test_unknown_year_falls_back_to_nearest_earlier(self):
        cfg = CzTaxConfig()
        # The latest year in the table stands in for a later one.
        assert cfg.elevated_rate_threshold_for_year(2030) == Decimal("1859868")

    def test_explicit_override_wins(self):
        cfg = CzTaxConfig(elevated_rate_threshold_czk=Decimal("100000"))
        assert cfg.elevated_rate_threshold_for_year(2024) == Decimal("100000")

    def test_2024_base_above_new_threshold_hits_23_percent(self):
        # Base 1 600 000 was below the old (2023) threshold of 1 935 552 —
        # for 2024 the portion above 1 582 812 must be taxed at 23 %.
        result = _liability(Decimal("1600000"), tax_year=2024)
        assert result.threshold == Decimal("1582812")
        assert result.base_for_elevated_rate == Decimal("17188")
        # 1 582 812 × 15 % + 17 188 × 23 % = 237 421.80 + 3 953.24 → ceil
        assert result.final_czech_tax_after_credit == Decimal("241376")


class TestL2DapRounding:
    def test_base_rounded_down_to_hundreds_tax_up_to_whole_czk(self):
        result = _liability(Decimal("123456.78"), tax_year=2024)
        assert result.combined_taxable_base_rounded == Decimal("123400")
        # 123 400 × 15 % = 18 510 exactly.
        assert result.final_czech_tax_after_credit == Decimal("18510")


# ---------------------------------------------------------------------------
# M3 — a disposal with failed FX conversion makes the 100k annual total
# unknowable: the remaining items must NOT be exempted
# ---------------------------------------------------------------------------

def _limit_item(proceeds_czk, fx_failed=False) -> CzTaxItem:
    item = CzTaxItem(
        item_type=CzTaxItemType.SECURITY_DISPOSAL,
        section=CzTaxSection.CZ_10_SECURITIES,
        source_event_id=uuid.uuid4(),
        event_date="2024-06-15",
        acquisition_date="2024-01-10",
        proceeds_czk=proceeds_czk,
        gain_loss_czk=Decimal("1000") if proceeds_czk is not None else None,
        is_taxable=True,
        included_in_tax_base=True,
    )
    if fx_failed:
        item.fx_conversion_failed = True
        item.tax_review_status = CzTaxReviewStatus.PENDING_MANUAL_REVIEW
    return item


class TestM3AnnualLimitFxFailed:
    def test_fx_failed_disposal_blocks_exemption(self):
        from src.countries.cz.annual_limit import evaluate_annual_limit

        ok = _limit_item(Decimal("60000"))
        failed = _limit_item(None, fx_failed=True)   # true proceeds unknown
        evaluate_annual_limit([ok, failed], CzTaxConfig(), has_fx=True)

        # 60 000 ≤ 100 000, but the total is incomplete → no exemption.
        assert ok.is_exempt is False
        assert ok.is_taxable is True
        assert ok.tax_review_status == CzTaxReviewStatus.PENDING_MANUAL_REVIEW
        assert "FX conversion failed" in (ok.tax_review_note or "")

    def test_without_fx_failures_exemption_still_granted(self):
        from src.countries.cz.annual_limit import evaluate_annual_limit
        from src.countries.cz.tax_items import CzExemptionReason

        ok = _limit_item(Decimal("60000"))
        evaluate_annual_limit([ok], CzTaxConfig(), has_fx=True)
        assert ok.is_exempt is True
        assert ok.exemption_reason == CzExemptionReason.ANNUAL_LIMIT_NOT_EXCEEDED


# ---------------------------------------------------------------------------
# M14 — a PENDING loss must not reduce the tax base (a pending GAIN stays in,
# conservative in both directions)
# ---------------------------------------------------------------------------

class TestM14PendingLossExcluded:
    def _pending_item(self, gain_loss_czk) -> CzTaxItem:
        return CzTaxItem(
            item_type=CzTaxItemType.SECURITY_DISPOSAL,
            section=CzTaxSection.CZ_10_SECURITIES,
            source_event_id=uuid.uuid4(),
            event_date="2024-06-15",
            gain_loss_czk=gain_loss_czk,
            is_taxable=True,
            included_in_tax_base=True,
            tax_review_status=CzTaxReviewStatus.PENDING_MANUAL_REVIEW,
        )

    def _taxable_gain(self, gain_loss_czk) -> CzTaxItem:
        return CzTaxItem(
            item_type=CzTaxItemType.SECURITY_DISPOSAL,
            section=CzTaxSection.CZ_10_SECURITIES,
            source_event_id=uuid.uuid4(),
            event_date="2024-06-15",
            gain_loss_czk=gain_loss_czk,
            is_taxable=True,
            included_in_tax_base=True,
        )

    def test_pending_loss_does_not_reduce_base(self):
        from src.countries.cz.loss_offsetting import compute_loss_offsetting

        result = compute_loss_offsetting(
            [self._taxable_gain(Decimal("100000")), self._pending_item(Decimal("-50000"))],
            has_fx=True,
        )
        assert result.securities.taxable_losses == Decimal("0")
        assert result.securities.net_taxable == Decimal("100000")
        # The excluded amount stays visible for manual review.
        assert result.securities.pending_total == Decimal("50000")

    def test_pending_gain_stays_in_base(self):
        from src.countries.cz.loss_offsetting import compute_loss_offsetting

        result = compute_loss_offsetting(
            [self._pending_item(Decimal("50000"))],
            has_fx=True,
        )
        assert result.securities.taxable_gains == Decimal("50000")
        assert result.securities.net_taxable == Decimal("50000")


# ---------------------------------------------------------------------------
# L3 — §38f/8: the simple foreign tax credit is capped PER STATE, not on the
# aggregate — excess credit from one state must not use another's headroom
# ---------------------------------------------------------------------------

class TestL3PerStateFtcCap:
    def _summary(self, with_per_country=True):
        from src.countries.cz.foreign_tax_credit import (
            CzCountryCreditAggregate,
            CzForeignTaxCreditSummary,
        )

        s = CzForeignTaxCreditSummary()
        s.foreign_income_total_czk = Decimal("200000")
        s.foreign_tax_creditable_total_czk = Decimal("26000")
        s.foreign_tax_paid_total_czk = Decimal("26000")
        if with_per_country:
            s.per_country = {
                "DE": CzCountryCreditAggregate(
                    country="DE",
                    gross_income_czk=Decimal("100000"),
                    foreign_tax_paid_czk=Decimal("26000"),
                    creditable_czk=Decimal("26000"),
                ),
                "US": CzCountryCreditAggregate(
                    country="US",
                    gross_income_czk=Decimal("100000"),
                    foreign_tax_paid_czk=Decimal("0"),
                    creditable_czk=Decimal("0"),
                ),
            }
        return s

    def test_per_state_cap_blocks_cross_subsidy(self):
        from src.countries.cz.foreign_tax_credit import CzForeignTaxCreditSummary
        from src.countries.cz.loss_offsetting import CzLossOffsettingResult
        from src.countries.cz.tax_liability import compute_tax_liability

        # DE dividends 100k with 26k creditable WHT (26 % treaty-style cap) +
        # US income 100k with none. Base 200k → gross tax 30k. The aggregate
        # cap (30k) would allow the full 26k; per-state the DE cap is
        # 30k × 100k/200k = 15k.
        result = compute_tax_liability(
            taxable_dividends=Decimal("200000"),
            taxable_interest=Decimal("0"),
            netting=CzLossOffsettingResult(),
            ftc_summary=self._summary(),
            config=CzTaxConfig(),
            tax_year=2024,
            has_fx=True,
        )
        assert result.gross_czech_tax == Decimal("30000.00")
        assert result.final_creditable_ftc == Decimal("15000.00")
        assert any("§38f/8" in n for n in result.limitation_notes)

    def test_aggregate_fallback_without_per_country(self):
        from src.countries.cz.loss_offsetting import CzLossOffsettingResult
        from src.countries.cz.tax_liability import compute_tax_liability

        result = compute_tax_liability(
            taxable_dividends=Decimal("200000"),
            taxable_interest=Decimal("0"),
            netting=CzLossOffsettingResult(),
            ftc_summary=self._summary(with_per_country=False),
            config=CzTaxConfig(),
            tax_year=2024,
            has_fx=True,
        )
        assert result.final_creditable_ftc == Decimal("26000")


class TestM21EurModeGuards:
    def test_eur_mode_skips_threshold_and_rounding(self):
        # 2 000 000 EUR ≈ 50M CZK is far above any CZK threshold, but in EUR
        # mode the 23 % bracket must not fire (and must be flagged) instead
        # of comparing EUR against a CZK constant.
        result = _liability(Decimal("2000000"), tax_year=2024, has_fx=False)
        assert result.base_for_elevated_rate == Decimal("0")
        assert result.combined_taxable_base_rounded == Decimal("2000000")
        assert result.final_czech_tax_after_credit == Decimal("300000.00")
        assert any("no FX provider" in n for n in result.limitation_notes)
