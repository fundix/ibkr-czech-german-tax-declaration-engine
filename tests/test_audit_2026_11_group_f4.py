# tests/test_audit_2026_11_group_f4.py
"""
Regression tests for the remaining findings of the 2026-11 audit (group F4):

* X23 — optimal pairing priced a lot whose time test is left to manual
  review at its full loss, although the filed base drops that loss; it could
  file a HIGHER base than FIFO. A category that may not be a security was
  even treated as exempt.
* V10 — a stock lot delivered by an exercise/assignment showed an original
  cost (USD) without the option premium, while its EUR cost had it.
* X16 — the cash part of a stock-and-cash merger was dropped.
* X13 — ``currency_short_fx_in_tax_base`` was a switch nothing read.
* V19 — the CLI had no way to pass the Statement of Funds, so a CLI run had
  no §10 FX gain and no transaction tax from it.
* W04 — a column added to the Flex query in a later year made every merged
  run of that year fail.
* D01 — tests reached the internet (Yahoo quotes).
* D02 — web tests failed to import without the ``web`` extra.
* D07 — the interpreter of the project venv was not pinned.

Everything is synthetic: invented symbols, ISINs, conids, account U1234567
and round amounts. Expected figures are worked out by hand in each test.
"""
import argparse
import ast
import socket
import sys
import tomllib
import uuid
from decimal import Decimal
from pathlib import Path

import pytest

import src.config as global_config
from src.countries.cz.config import CzTaxConfig
from src.countries.cz.optimal_pairing import rematch_cz_optimal
from src.domain.enums import AssetCategory, FinancialEventType
from src.domain.events import CorpActionMergerStock, TradeEvent
from src.engine.event_processors.corporate_action_processor import MergerStockProcessor
from src.engine.fifo_manager import FifoLedger, _original_cost_of_buy
from src.engine.pairing import PairingMethod
from src.parsers.domain_event_factory import DomainEventFactory
from src.utils.currency_converter import CurrencyConverter
from tests.support import network_guard
from tests.support.base import FifoTestCaseBase
from tests.support.mock_providers import MockECBExchangeRateProvider
from tests.test_audit_2026_11_batch3 import (
    STOCK, _corporate_action, _option_on, _position_row, _resolver, _trade_row,
)
from tests.test_merger_taxable_disposal import _lot, _setup

REPO = Path(__file__).resolve().parent.parent
USD_TO_EUR = Decimal("0.8")


# ---------------------------------------------------------------------------
# X23 — optimal prices an arc as the filed base will count it
# ---------------------------------------------------------------------------

def _ledger(category=AssetCategory.STOCK):
    provider = MockECBExchangeRateProvider(foreign_to_eur_init_value=Decimal("1.0"))
    return FifoLedger(
        asset_internal_id=uuid.uuid4(), asset_category=category,
        asset_multiplier_from_asset=None,
        currency_converter=CurrencyConverter(rate_provider=provider),
        exchange_rate_provider=provider,
        internal_working_precision=global_config.INTERNAL_CALCULATION_PRECISION,
        decimal_rounding_mode=global_config.DECIMAL_ROUNDING_MODE,
        pairing_method=PairingMethod.OPTIMAL,
    )


def _trade(ledger, kind, when, qty, eur, tx):
    ev = TradeEvent(asset_internal_id=ledger.asset_internal_id, event_date=when,
                    event_type=kind, quantity=Decimal(qty),
                    price_foreign_currency=Decimal("1"), ibkr_transaction_id=tx)
    ev.net_proceeds_or_cost_basis_eur = Decimal(eur)
    return ev


def _buy(ledger, when, qty, eur, tx):
    ledger.add_long_lot(_trade(ledger, FinancialEventType.TRADE_BUY_LONG,
                               when, qty, eur, tx))
    return ledger.lots[-1]


def _sell(ledger, when, qty, eur, tx):
    return ledger.consume_long_lots_for_sale(
        _trade(ledger, FinancialEventType.TRADE_SELL_LONG, when, f"-{qty}", eur, tx))


def _optimal(ledger, rgls, config=None):
    return rematch_cz_optimal(rgls, {ledger.asset_internal_id: ledger}, [], 2025,
                              config=config)


class TestX23OptimalPricesAsFiled:
    """Lot A (first in, cost 100) has a holding start that is not
    established; lot B (cost 90) is an ordinary purchase. One share is sold
    for 80. A loses 20, B loses 10 -- but A's disposal is left to manual
    review, and the filed base keeps such a disposal's gain while dropping
    its loss: A files 0, B files -10. B is the better lot.
    """

    def _two_lots(self, category=AssetCategory.STOCK):
        ledger = _ledger(category)
        lot_a = _buy(ledger, "2025-01-10", "1", "100", "A")
        lot_a.holding_period_start_estimated = True
        _buy(ledger, "2025-02-10", "1", "90", "B")
        return ledger, _sell(ledger, "2025-09-01", "1", "80", "S")

    def test_the_lot_whose_loss_would_be_dropped_is_not_chosen(self):
        ledger, fifo = self._two_lots()
        assert [r.total_cost_basis_eur for r in fifo] == [Decimal("100")]

        out = _optimal(ledger, fifo)

        (rgl,) = out.realized_gains_losses
        assert rgl.total_cost_basis_eur == Decimal("90")
        assert rgl.gross_gain_loss_eur == Decimal("-10")
        assert out.plan == {"S": [("B", Decimal("1"))]}
        assert [lot.source_transaction_id for lot in ledger.lots] == ["A"]

    def test_with_the_time_test_off_the_full_loss_counts(self):
        """The time test off, nothing is left to review: every loss is in
        the base, so the bigger loss (lot A) is the optimum."""
        ledger, fifo = self._two_lots()

        out = _optimal(ledger, fifo, CzTaxConfig(time_test_enabled=False))

        (rgl,) = out.realized_gains_losses
        assert rgl.total_cost_basis_eur == Decimal("100")

    def test_a_category_that_may_not_be_a_security_is_never_exempt(self):
        """Lot A was bought five years before the sale. For a stock the time
        test exempts it; for a category that may not be a security the
        evaluator keeps every disposal taxable, so A's gain of 70 is filed in
        full and lot B (gain 5) is the better lot."""
        ledger = _ledger(AssetCategory.PRIVATE_SALE_ASSET)
        _buy(ledger, "2020-01-10", "1", "10", "A")
        _buy(ledger, "2025-02-10", "1", "75", "B")
        fifo = _sell(ledger, "2025-09-01", "1", "80", "S")
        assert [r.total_cost_basis_eur for r in fifo] == [Decimal("10")]

        out = _optimal(ledger, fifo)

        (rgl,) = out.realized_gains_losses
        assert rgl.total_cost_basis_eur == Decimal("75")
        assert rgl.gross_gain_loss_eur == Decimal("5")

    def test_a_stock_still_takes_the_exempt_lot(self):
        """Unchanged for a stock: the five-year-old lot is exempt, so selling
        it files nothing."""
        ledger = _ledger()
        _buy(ledger, "2020-01-10", "1", "10", "A")
        _buy(ledger, "2025-02-10", "1", "75", "B")
        fifo = _sell(ledger, "2025-09-01", "1", "80", "S")

        (rgl,) = _optimal(ledger, fifo).realized_gains_losses
        assert rgl.total_cost_basis_eur == Decimal("10")


# ---------------------------------------------------------------------------
# V10 — the original-currency cost of a delivered lot carries the premium
# ---------------------------------------------------------------------------

def _usd():
    return MockECBExchangeRateProvider(foreign_to_eur_init_value=USD_TO_EUR)


def _usd_stock():
    return dict(STOCK, symbol="SYNU", description="SYNTHETIC USD INC",
                isin="US0000000501", conid="900000501")


def _ledger_of(out, asset):
    (ledger,) = [led for aid, led in out.fifo_ledgers_by_asset_id.items()
                 if out.asset_resolver.get_asset_by_id(aid).ibkr_symbol == asset["symbol"]]
    return ledger


class TestV10DeliveredLotKeepsThePremiumInItsCurrency(FifoTestCaseBase):

    def test_assigned_put(self):
        """Put written for 3.00: 300 received, 1 commission -> 299 kept.
        Assigned: 100 shares at the strike 50 plus 1 commission = 5001.
        The lot cost 5001 - 299 = 4702 USD, the same amount as its EUR cost."""
        stock = _usd_stock()
        put = _option_on(stock, put_call="P", strike="50", expiry="2025-03-21",
                         conid="900000511")
        trades = [
            _trade_row(**put, trade_date="2025-03-03", quantity="-1", price="3.00",
                       buy_sell="SELL", open_close="O", tx_id="2001", currency="USD"),
            _trade_row(**put, trade_date="2025-03-21", quantity="1", price="0",
                       buy_sell="BUY", open_close="C", tx_id="2002",
                       commission="0", notes="A", currency="USD"),
            _trade_row(**stock, trade_date="2025-03-21", quantity="100", price="50",
                       buy_sell="BUY", open_close="O", tx_id="2003", notes="A",
                       currency="USD"),
        ]

        out = self._run_pipeline(trades_data=trades, tax_year=2025,
                                 custom_rate_provider=_usd(), country_code="cz")

        (lot,) = _ledger_of(out, stock).lots
        assert lot.cost_currency == "USD"
        assert lot.total_cost_original == Decimal("4702.00")
        assert lot.total_cost_basis_eur == lot.total_cost_original * USD_TO_EUR

    def test_exercised_call(self):
        """Call bought for 2.00: 200 plus 1 commission = 201 paid. Exercised:
        100 shares at the strike 40 plus 1 commission = 4001. The lot cost
        4001 + 201 = 4202 USD."""
        stock = _usd_stock()
        call = _option_on(stock, put_call="C", strike="40", expiry="2025-03-21",
                          conid="900000512")
        trades = [
            _trade_row(**call, trade_date="2025-03-03", quantity="1", price="2.00",
                       buy_sell="BUY", open_close="O", tx_id="2101", currency="USD"),
            _trade_row(**call, trade_date="2025-03-21", quantity="-1", price="0",
                       buy_sell="SELL", open_close="C", tx_id="2102",
                       commission="0", notes="EX", currency="USD"),
            _trade_row(**stock, trade_date="2025-03-21", quantity="100", price="40",
                       buy_sell="BUY", open_close="O", tx_id="2103", notes="EX",
                       currency="USD"),
        ]

        out = self._run_pipeline(trades_data=trades, tax_year=2025,
                                 custom_rate_provider=_usd(), country_code="cz")

        (lot,) = _ledger_of(out, stock).lots
        assert lot.total_cost_original == Decimal("4202.00")
        assert lot.total_cost_basis_eur == lot.total_cost_original * USD_TO_EUR

    def test_assigned_call_opens_a_short_at_the_premium_raised_proceeds(self):
        """Naked call written for 2.00: 200 less 1 commission = 199 kept.
        Assigned: 100 shares sold short at 45 less 1 commission = 4499. The
        short lot brought 4499 + 199 = 4698 USD."""
        stock = _usd_stock()
        call = _option_on(stock, put_call="C", strike="45", expiry="2025-03-21",
                          conid="900000513")
        trades = [
            _trade_row(**call, trade_date="2025-03-03", quantity="-1", price="2.00",
                       buy_sell="SELL", open_close="O", tx_id="2201", currency="USD"),
            _trade_row(**call, trade_date="2025-03-21", quantity="1", price="0",
                       buy_sell="BUY", open_close="C", tx_id="2202",
                       commission="0", notes="A", currency="USD"),
            _trade_row(**stock, trade_date="2025-03-21", quantity="-100", price="45",
                       buy_sell="SELL", open_close="O", tx_id="2203", notes="A",
                       currency="USD"),
        ]

        out = self._run_pipeline(trades_data=trades, tax_year=2025,
                                 custom_rate_provider=_usd(), country_code="cz")

        (short,) = _ledger_of(out, stock).short_lots
        assert short.proceeds_currency == "USD"
        assert short.total_sale_proceeds_original == Decimal("4698.00")
        assert (short.total_sale_proceeds_eur
                == short.total_sale_proceeds_original * USD_TO_EUR)

    def test_assignment_of_an_earlier_year(self):
        """The same put, assigned in 2024: the start-of-year lot rebuilt by
        replaying 2024 carries the premium in USD as well."""
        stock = _usd_stock()
        put = _option_on(stock, put_call="P", strike="50", expiry="2024-03-15",
                         conid="900000514")
        trades = [
            _trade_row(**put, trade_date="2024-03-01", quantity="-1", price="3.00",
                       buy_sell="SELL", open_close="O", tx_id="2301", currency="USD"),
            _trade_row(**put, trade_date="2024-03-15", quantity="1", price="0",
                       buy_sell="BUY", open_close="C", tx_id="2302",
                       commission="0", notes="A", currency="USD"),
            _trade_row(**stock, trade_date="2024-03-15", quantity="100", price="50",
                       buy_sell="BUY", open_close="O", tx_id="2303", notes="A",
                       currency="USD"),
        ]

        out = self._run_pipeline(
            trades_data=trades, tax_year=2025,
            positions_start_data=[_position_row(stock, "100", currency="USD")],
            positions_end_data=[_position_row(stock, "100", currency="USD")],
            custom_rate_provider=_usd(), country_code="cz")

        (lot,) = _ledger_of(out, stock).lots
        assert lot.acquisition_date == "2024-03-15"
        assert lot.total_cost_original == Decimal("4702.00")
        assert lot.total_cost_basis_eur == lot.total_cost_original * USD_TO_EUR


class TestV10UnknownPremiumGivesNoOriginal:
    """A premium whose amount in the trade's currency is unknown would leave
    the original cost short by it: no original is shown instead (the UI
    falls back to EUR)."""

    @staticmethod
    def _delivery(**premium):
        ev = TradeEvent(asset_internal_id=uuid.uuid4(), event_date="2025-03-21",
                        event_type=FinancialEventType.TRADE_BUY_LONG,
                        quantity=Decimal("100"), price_foreign_currency=Decimal("50"),
                        ibkr_transaction_id="T", local_currency="USD",
                        gross_amount_foreign_currency=Decimal("5000"))
        ev.commission_foreign_currency = Decimal("1")
        ev.commission_currency = "USD"
        for name, value in premium.items():
            setattr(ev, name, value)
        return ev

    def test_no_premium_is_the_plain_cost(self):
        assert _original_cost_of_buy(self._delivery()) == (Decimal("5001"), "USD")

    def test_a_known_premium_is_added(self):
        ev = self._delivery(option_premium_applied=True,
                            option_premium_original=Decimal("-299"),
                            option_premium_currency="USD")
        assert _original_cost_of_buy(ev) == (Decimal("4702"), "USD")

    def test_a_premium_without_its_original_amount(self):
        ev = self._delivery(option_premium_applied=True)
        assert _original_cost_of_buy(ev) == (None, None)

    def test_a_premium_in_another_currency(self):
        ev = self._delivery(option_premium_applied=True,
                            option_premium_original=Decimal("-299"),
                            option_premium_currency="EUR")
        assert _original_cost_of_buy(ev) == (None, None)


# ---------------------------------------------------------------------------
# X16 — the cash part of a stock-and-cash merger
# ---------------------------------------------------------------------------

MERGER = ("OLDC(US0000000601) MERGED(Acquisition) WITH US0000000602 1 FOR 2 "
          "({symbol}, {name}, {isin})")


def _merger_rows(proceeds_out, proceeds_in="0"):
    return [
        _corporate_action(
            Symbol="OLDC", ISIN="US0000000601", Conid="900000601",
            Description=MERGER.format(symbol="OLDC", name="OLDCO INC",
                                      isin="US0000000601"),
            Type="TC", ActionID="7101", Quantity="-100", Proceeds=proceeds_out,
            **{"Report Date": "2025-06-10"}),
        _corporate_action(
            Symbol="NEWC", ISIN="US0000000602", Conid="900000602",
            Description=MERGER.format(symbol="NEWC", name="NEWCO CORP",
                                      isin="US0000000602"),
            Type="TC", ActionID="7101", Quantity="50", Proceeds=proceeds_in,
            **{"Report Date": "2025-06-10"}),
    ]


class TestX16ParserKeepsTheCash:

    def test_the_disposing_row_carries_its_proceeds(self, tmp_path):
        events = DomainEventFactory(_resolver(tmp_path)) \
            .create_events_from_corporate_actions(_merger_rows("1250"))
        (merger,) = [e for e in events if isinstance(e, CorpActionMergerStock)]
        assert merger.gross_amount_foreign_currency == Decimal("1250")

    def test_a_pure_share_exchange_has_none(self, tmp_path):
        events = DomainEventFactory(_resolver(tmp_path)) \
            .create_events_from_corporate_actions(_merger_rows("0"))
        (merger,) = [e for e in events if isinstance(e, CorpActionMergerStock)]
        assert merger.gross_amount_foreign_currency == Decimal("0")


def _with_boot(event, foreign, eur):
    event.gross_amount_foreign_currency = Decimal(foreign)
    event.gross_amount_eur = None if eur is None else Decimal(eur)
    event.local_currency = "USD"
    return event


class TestX16MergerProcessor:

    def test_the_cash_is_part_of_the_disposal_proceeds(self, tmp_path):
        """6 + 4 old shares (basis 60 and 40). Ratio 1 at 50 -> 300 and 200
        of shares; the 100 EUR of cash splits 60/40 by quantity. Proceeds
        360 and 240, gains 300 and 200."""
        lots = [_lot("2020-01-10", "6", "60.00", "t1"),
                _lot("2021-01-11", "4", "40.00", "t2")]
        event, source, target, ctx = _setup(tmp_path, source_lots=lots)
        _with_boot(event, "125", "100")

        out = MergerStockProcessor().process(event, source, ctx)

        assert [r.total_realization_value_eur for r in out] == [
            Decimal("360"), Decimal("240")]
        assert [r.gross_gain_loss_eur for r in out] == [
            Decimal("300.00"), Decimal("200.00")]
        # The new shares cost what they are worth -- the cash is not in it.
        assert sum(lot.total_cost_basis_eur for lot in target.lots) == Decimal("500")

    def test_a_cash_part_that_cannot_be_converted_is_refused(self, tmp_path):
        lots = [_lot("2020-01-10", "10", "100.00", "t1")]
        event, source, target, ctx = _setup(tmp_path, source_lots=lots)
        _with_boot(event, "125", None)

        with pytest.raises(ValueError, match="could not be converted"):
            MergerStockProcessor().process(event, source, ctx)

    def test_a_deferred_merger_with_cash_is_refused(self, tmp_path):
        lots = [_lot("2020-01-10", "10", "100.00", "t1")]
        event, source, target, ctx = _setup(tmp_path, source_lots=lots,
                                            regime="qualified_23b")
        _with_boot(event, "125", "100")

        with pytest.raises(ValueError, match="X16"):
            MergerStockProcessor().process(event, source, ctx)
        assert [lot.quantity for lot in source.lots] == [Decimal("10")]


# ---------------------------------------------------------------------------
# X13 — no switch that nothing reads
# ---------------------------------------------------------------------------

def test_x13_there_is_no_switch_for_borrowed_currency():
    assert not hasattr(CzTaxConfig(), "currency_short_fx_in_tax_base")


# ---------------------------------------------------------------------------
# V19 — the CLI passes the Statement of Funds
# ---------------------------------------------------------------------------

class TestV19StatementOfFundsOnTheCli:

    def test_the_option_is_parsed(self, monkeypatch, tmp_path):
        from src.cli import parse_arguments
        sof = tmp_path / "statement_of_funds.csv"
        sof.write_text("x\n")
        monkeypatch.setattr(sys, "argv", ["main", "--statement-of-funds", str(sof)])
        assert parse_arguments().statement_of_funds == str(sof)

    def test_a_missing_file_is_an_error(self, monkeypatch, tmp_path, capsys):
        from src.cli import parse_arguments
        monkeypatch.setattr(sys, "argv", ["main", "--statement-of-funds",
                                          str(tmp_path / "missing.csv")])
        with pytest.raises(SystemExit):
            parse_arguments()
        assert "file not found" in capsys.readouterr().err

    def test_main_hands_it_to_the_pipeline(self, monkeypatch, tmp_path):
        import src.main as main
        seen = {}

        class _Stop(Exception):
            pass

        def _pipeline(**kwargs):
            seen.update(kwargs)
            raise _Stop

        args = argparse.Namespace(
            trades="t", cash="c", pos_start="s", pos_end="e", corp_actions="a",
            interactive=False, tax_year=2025, country="de",
            statement_of_funds=str(tmp_path / "sof.csv"))
        monkeypatch.setattr(main, "parse_arguments", lambda: args)
        monkeypatch.setattr(main, "run_core_processing_pipeline", _pipeline)
        with pytest.raises(SystemExit):
            main.main_application()
        assert seen["statement_of_funds_file_path"] == str(tmp_path / "sof.csv")

    def test_the_pairing_matrix_hands_it_to_every_cell(self, monkeypatch):
        from src.countries.cz import aggregation_service as svc
        seen = []

        def _aggregation(*_args, statement_of_funds_path=None, **_kwargs):
            seen.append(statement_of_funds_path)
            raise RuntimeError("stop")

        monkeypatch.setattr(svc, "run_cz_aggregation", _aggregation)
        with pytest.raises(RuntimeError, match="stop"):
            svc.run_cz_pairing_matrix(lambda *_a, **_k: object(), 2025,
                                      fx_modes=("daily",),
                                      pairing_methods=(PairingMethod.FIFO,),
                                      statement_of_funds_path="sof.csv")
        assert seen == ["sof.csv"]


# ---------------------------------------------------------------------------
# W04 — year files with different columns are joined by column name
# ---------------------------------------------------------------------------

@pytest.fixture
def service(tmp_path):
    from src.webapp.services import RunService
    from tests.test_webapp_services import offline_quotes
    svc = RunService(data_dir=tmp_path / "data", runs_dir=tmp_path / "runs",
                     quote_service=offline_quotes(tmp_path / "data"))
    yield svc
    svc.runner.shutdown(wait=False)


def _year_file(service, year, text, name="trades.csv"):
    d = service.data_dir / str(year)
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(text)


class TestW04MergeByColumnName:

    def test_a_column_added_later_is_kept_and_left_empty_before(self, service, tmp_path):
        _year_file(service, 2024,
                   '"Symbol","TransactionID","Price"\n"AAA","t1","10"\n')
        _year_file(service, 2025,
                   '"Symbol","TransactionID","Price","Taxes"\n"BBB","t2","20","-1"\n')
        notes = []

        merged = service._merge_years("trades", 2025, tmp_path / "m.csv", notes=notes)

        assert merged.read_text().splitlines() == [
            '"Symbol","TransactionID","Price","Taxes"',
            '"AAA","t1","10",""',
            '"BBB","t2","20","-1"',
        ]
        (note,) = notes
        assert "podle názvů sloupců" in note and "2024: Taxes" in note

    def test_columns_in_another_order_land_under_their_names(self, service, tmp_path):
        _year_file(service, 2024, '"Symbol","Price"\n"AAA","10"\n')
        _year_file(service, 2025, '"Price","Symbol"\n"20","BBB"\n')

        merged = service._merge_years("trades", 2025, tmp_path / "m.csv")

        assert merged.read_text().splitlines() == [
            '"Symbol","Price"', '"AAA","10"', '"BBB","20"']

    def test_an_overlapping_trade_is_merged_once(self, service, tmp_path):
        """The same trade exported into both years (overlapping Flex
        periods): equal on its id and on every column both years have."""
        _year_file(service, 2024,
                   '"Symbol","TransactionID","Price"\n"AAA","t1","10"\n')
        _year_file(service, 2025,
                   '"Symbol","TransactionID","Price","Taxes"\n'
                   '"AAA","t1","10","-1"\n"BBB","t2","20","0"\n')
        notes = []

        merged = service._merge_years("trades", 2025, tmp_path / "m.csv", notes=notes)

        assert merged.read_text().splitlines() == [
            '"Symbol","TransactionID","Price","Taxes"',
            '"AAA","t1","10",""',
            '"BBB","t2","20","0"',
        ]
        assert any("1 duplicitních" in n for n in notes)

    def test_repeated_headers_are_dropped(self, service, tmp_path):
        _year_file(service, 2024, '"Symbol","Price"\n"AAA","10"\n"Symbol","Price"\n')
        _year_file(service, 2025, '"Symbol","Price","Taxes"\n"BBB","20","0"\n')

        merged = service._merge_years("trades", 2025, tmp_path / "m.csv")

        assert merged.read_text().splitlines() == [
            '"Symbol","Price","Taxes"', '"AAA","10",""', '"BBB","20","0"']

    def test_identical_headers_keep_the_bytes(self, service, tmp_path):
        """The usual case is untouched: rows are copied as they are, so the
        input fingerprint of an existing dataset does not change."""
        _year_file(service, 2024, '"Symbol","Price"\nAAA,10\n')
        _year_file(service, 2025, '"Symbol","Price"\nBBB,20\n')

        merged = service._merge_years("trades", 2025, tmp_path / "m.csv")

        assert merged.read_text().splitlines() == ['"Symbol","Price"', "AAA,10", "BBB,20"]


# ---------------------------------------------------------------------------
# D01 — no test reaches another machine
# ---------------------------------------------------------------------------

class TestD01NoInternet:

    def test_a_connection_to_another_machine_is_refused(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            with pytest.raises(network_guard.NetworkBlockedInTests):
                s.connect(("203.0.113.1", 443))  # TEST-NET-3

    def test_connect_ex_is_refused_too(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            with pytest.raises(network_guard.NetworkBlockedInTests):
                s.connect_ex(("203.0.113.1", 443))

    def test_loopback_is_allowed(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            with socket.create_connection(server.getsockname(), timeout=2):
                pass

    def test_the_web_service_tests_ask_no_quote_provider(self, tmp_path):
        from src.webapp.quotes import yahoo_fetch
        from tests.test_webapp_services import offline_quotes
        quotes = offline_quotes(tmp_path)
        assert quotes._fetcher is not yahoo_fetch
        assert quotes._fetcher("SYNA") is None


# ---------------------------------------------------------------------------
# D02 — web tests skip without the web extra
# ---------------------------------------------------------------------------

_WEB_MODULES = ("fastapi", "starlette", "src.webapp.app", "src.webapp.routes")


def _top_level_imports(tree):
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield node.lineno, node.module


def _importorskip_line(tree, module):
    for node in tree.body:
        for call in ast.walk(node):
            if (isinstance(call, ast.Call)
                    and getattr(call.func, "attr", None) == "importorskip"
                    and call.args and getattr(call.args[0], "value", None) == module):
                return node.lineno
    return None


def test_d02_every_web_test_skips_without_fastapi():
    offenders = []
    for path in sorted((REPO / "tests").rglob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        web = [line for line, name in _top_level_imports(tree)
               if any(name == m or name.startswith(m + ".") for m in _WEB_MODULES)]
        if not web:
            continue
        guard = _importorskip_line(tree, "fastapi")
        if guard is None or guard > min(web):
            offenders.append(path.name)
    assert offenders == []


# ---------------------------------------------------------------------------
# D07 — the interpreter is pinned
# ---------------------------------------------------------------------------

def test_d07_python_version_is_pinned_and_allowed():
    pinned = (REPO / ".python-version").read_text().strip()
    major, minor = (int(p) for p in pinned.split(".")[:2])
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    requires = project["project"]["requires-python"]
    assert requires.startswith(">=")
    low = tuple(int(p) for p in requires[2:].split(".")[:2])
    assert (major, minor) >= low
    assert project["tool"]["uv"]["python-preference"] == "only-managed"
