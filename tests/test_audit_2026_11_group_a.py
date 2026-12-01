# tests/test_audit_2026_11_group_a.py
"""
Audit 2026-11, group A: amounts missing for want of a rate, and the 23 %
threshold of the current year.

* V03 — the 23 % threshold table ended with 2025, so 2026 silently used the
  2025 value; a year missing from the table now says so.
* X24 — an item whose CZK conversion failed counted as zero in every total
  while the tax looked computed; now a "DO NOT FILE" section names it.
* X01 — a trade with no EUR value was skipped by the FIFO with a log line
  only; now the result names it in a "DO NOT FILE" section.
* X28 — a run with such gaps was handed back by the compute cache later;
  its meta now counts them and the cache passes over it.
* V06 — the FX-mode and pairing comparisons picked a "cheaper" variant even
  when amounts were missing from one of them; now they give no verdict.

All figures are synthetic.
"""
import datetime
import shutil
from decimal import Decimal
from pathlib import Path

import pytest

import src.config as config
from src.countries.base import TaxResult, TaxResultSection
from src.countries.cz.config import CzTaxConfig
from src.countries.cz.fx_mode_compare import CzFxModeComparison
from src.countries.cz.fx_policy import CzCurrencyConverter, CzFxPolicyConfig
from src.countries.cz.pairing_compare import CzPairingComparison
from src.countries.cz.plugin import CzechTaxAggregator
from src.domain.enums import AssetCategory
from src.engine.pairing import PairingMethod
from src.webapp.services import RunService
from tests.support.golden_fx import GoldenCnbProvider, GoldenEcbProvider
from tests.test_audit_2026_07_fixes import _liability
from tests.test_cz_tax_items import (
    _STOCK_ID,
    _make_dividend,
    _make_rgl,
    _register_stock,
    _resolver,
)

SYNTHETIC = Path(__file__).resolve().parent.parent / "data" / "synthetic_2024"
SYNTHETIC_MAP = {
    "trades.csv": "trades.csv",
    "cash_transactions.csv": "cash_transactions.csv",
    "positions_start_of_year.csv": "positions_start.csv",
    "positions_end_of_year.csv": "positions_end.csv",
    "corporate_actions.csv": "corporate_actions.csv",
}


# ---------------------------------------------------------------------------
# V03 — the 23 % threshold
# ---------------------------------------------------------------------------

class TestV03ElevatedRateThreshold:
    def test_2026_and_2027_are_in_the_table(self):
        cfg = CzTaxConfig()
        assert cfg.elevated_rate_threshold_for_year(2026) == Decimal("1762812")
        assert cfg.elevated_rate_threshold_for_year(2027) == Decimal("1859868")

    def test_a_2026_base_between_the_two_thresholds_stays_at_15_percent(self):
        # Above the 2025 threshold (1 676 052), below the 2026 one.
        result = _liability(Decimal("1700000"), tax_year=2026)

        assert result.threshold == Decimal("1762812")
        assert result.base_for_elevated_rate == Decimal("0")
        assert result.gross_czech_tax == Decimal("255000.00")

    def test_a_year_missing_from_the_table_says_so(self):
        result = _liability(Decimal("100000"), tax_year=2030)

        flagged = [n for n in result.limitation_notes if "23 % threshold" in n]
        assert len(flagged) == 1
        assert flagged[0].startswith("REVIEW REQUIRED")
        assert "2030" in flagged[0] and "1859868" in flagged[0]

    def test_a_known_year_carries_no_such_note(self):
        result = _liability(Decimal("100000"), tax_year=2026)

        assert not [n for n in result.limitation_notes if "23 % threshold" in n]

    def test_an_explicit_threshold_is_not_a_guess(self):
        cfg = CzTaxConfig(elevated_rate_threshold_czk=Decimal("2000000"))
        result = _liability(Decimal("100000"), tax_year=2030, config=cfg)

        assert not [n for n in result.limitation_notes if "23 % threshold" in n]


# ---------------------------------------------------------------------------
# X24 — items with no CZK amount
# ---------------------------------------------------------------------------

def _golden_aggregator() -> CzechTaxAggregator:
    # Pinned ČNB rates: EUR on 2024-02-12 and 2024-06-14 among others, and
    # nothing at all within a week of 2024-08-20.
    converter = CzCurrencyConverter(GoldenCnbProvider(), CzFxPolicyConfig())
    return CzechTaxAggregator(fx_converter=converter)


def _sale():
    return _make_rgl(_STOCK_ID, AssetCategory.STOCK, Decimal("500"),
                     realization_date="2024-06-14", acquisition_date="2024-02-12",
                     holding_days=123, cost_basis=Decimal("1000"),
                     proceeds=Decimal("1500"))


class TestX24ItemsWithoutCzkAmount:
    def test_a_dividend_without_a_rate_blocks_filing(self):
        resolver = _resolver()
        _register_stock(resolver)
        div = _make_dividend(_STOCK_ID, Decimal("100"), "USD",
                             event_date="2024-08-20")

        result = _golden_aggregator().aggregate([_sale()], [div], resolver, 2024)

        section = result.sections["fx_conversion_failed"]
        assert section.line_items["item_count"] == Decimal("1")
        (note,) = section.notes
        assert note.startswith("REVIEW REQUIRED — DO NOT FILE: 1 item(s)")
        assert "AAPL dividend on 2024-08-20" in note and "100 USD" in note
        # Next to the tax it makes wrong, and in the form's warnings.
        assert note in result.sections["cz_tax_liability"].notes
        assert note in result.country_result["form_mapping"].limitation_notes

    def test_the_dividend_really_is_missing_from_the_total(self):
        # What the note is about: the item counts as zero.
        resolver = _resolver()
        _register_stock(resolver)
        div = _make_dividend(_STOCK_ID, Decimal("100"), "USD",
                             event_date="2024-08-20")

        result = _golden_aggregator().aggregate([], [div], resolver, 2024)

        assert result.sections["cz_8_dividends"].line_items[
            "gross_dividends_czk"] == Decimal("0.00")
        assert "fx_conversion_failed" in result.sections

    def test_a_sale_without_a_proceeds_rate_blocks_filing(self):
        resolver = _resolver()
        _register_stock(resolver)
        late_sale = _make_rgl(_STOCK_ID, AssetCategory.STOCK, Decimal("500"),
                              realization_date="2024-08-20",
                              acquisition_date="2024-02-12", holding_days=190,
                              cost_basis=Decimal("1000"), proceeds=Decimal("1500"))

        result = _golden_aggregator().aggregate([late_sale], [], resolver, 2024)

        (note,) = result.sections["fx_conversion_failed"].notes
        assert "AAPL security_disposal on 2024-08-20" in note

    def test_every_rate_there_means_no_section(self):
        resolver = _resolver()
        _register_stock(resolver)

        result = _golden_aggregator().aggregate([_sale()], [], resolver, 2024)

        assert "fx_conversion_failed" not in result.sections
        assert not [n for n in result.sections["cz_tax_liability"].notes
                    if "DO NOT FILE" in n]

    def test_eur_mode_has_no_czk_to_miss(self):
        resolver = _resolver()
        _register_stock(resolver)
        div = _make_dividend(_STOCK_ID, Decimal("100"), "USD",
                             event_date="2024-08-20")

        result = CzechTaxAggregator().aggregate([_sale()], [div], resolver, 2024)

        assert "fx_conversion_failed" not in result.sections


# ---------------------------------------------------------------------------
# V06 — no verdict over a result with missing amounts
# ---------------------------------------------------------------------------

def _result(final_tax: str, incomplete: bool = False) -> TaxResult:
    sections = {
        "cz_tax_liability": TaxResultSection(
            section_key="cz_tax_liability", label="x",
            line_items={"final_czech_tax_after_credit_czk": Decimal(final_tax)},
        ),
    }
    if incomplete:
        sections["fx_conversion_failed"] = TaxResultSection(
            section_key="fx_conversion_failed", label="x",
            line_items={"item_count": Decimal("1")}, notes=["REVIEW REQUIRED"],
        )
    return TaxResult(country_code="cz", tax_year=2024, sections=sections)


class TestV06NoVerdictOverMissingAmounts:
    def test_fx_modes_with_a_gap_give_no_cheaper_mode(self):
        cmp = CzFxModeComparison(daily=_result("1000"),
                                 uniform=_result("900", incomplete=True))

        assert cmp.incomplete
        assert cmp.cheaper_mode is None
        lines = cmp.render_lines()
        assert any("Verdikt se nevydává" in line for line in lines)
        assert not any("Výhodnější je" in line for line in lines)

    def test_fx_modes_without_a_gap_still_compare(self):
        cmp = CzFxModeComparison(daily=_result("1000"), uniform=_result("900"))

        assert cmp.cheaper_mode == "uniform"

    def test_a_pairing_grid_with_a_gap_in_any_cell_gives_no_best_cell(self):
        # The gap is not in the cheapest cell: the verdict still cannot stand,
        # since the gappy cell could be the cheaper one with its amounts in.
        grid = CzPairingComparison(
            grid={("daily", "fifo"): _result("1000"),
                  ("daily", "lifo"): _result("800"),
                  ("daily", "weighted_average"): _result("1200", incomplete=True)},
            fx_modes=["daily"],
            pairing_methods=[PairingMethod.FIFO, PairingMethod.LIFO,
                             PairingMethod.WEIGHTED_AVERAGE],
        )

        assert grid.best_cell is None and grid.best_result is None
        lines = grid.render_lines()
        assert any("Verdikt se nevydává" in line for line in lines)
        assert not any("Nejvýhodnější" in line for line in lines)

    def test_a_pairing_grid_without_a_gap_still_picks(self):
        grid = CzPairingComparison(
            grid={("daily", "fifo"): _result("1000"),
                  ("daily", "lifo"): _result("800")},
            fx_modes=["daily"],
            pairing_methods=[PairingMethod.FIFO, PairingMethod.LIFO],
        )

        assert grid.best_cell == ("daily", "lifo")


# ---------------------------------------------------------------------------
# X01 + X28 — end to end through the web service
# ---------------------------------------------------------------------------

class _EcbWithoutMay20(GoldenEcbProvider):
    """No ECB rate within a week of 2024-05-20: the OLDCO sale (2002) on that
    day gets no EUR value."""
    USD_PER_EUR = {d: r for d, r in GoldenEcbProvider.USD_PER_EUR.items()
                   if d != datetime.date(2024, 5, 20)}


class _CnbWithoutSeptember10(GoldenCnbProvider):
    """No ČNB rate within a week of 2024-09-10: the ALPHA sale (2003) on that
    day gets no CZK proceeds."""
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
    # The first run writes the classification file, which is part of the
    # fingerprint: only later runs can match one.
    svc._execute_run("2024-first", 2024, "daily",
                     ecb_provider=GoldenEcbProvider(),
                     cz_fx_provider=GoldenCnbProvider())
    yield svc
    svc.runner.shutdown(wait=False)


class TestX01TradesWithoutEurValue:
    def test_the_result_names_the_trade_the_fifo_left_out(self, service):
        meta = service._execute_run("2024-no-ecb", 2024, "daily",
                                    ecb_provider=_EcbWithoutMay20(),
                                    cz_fx_provider=GoldenCnbProvider())

        result = service.load_result(meta["run_id"], "daily")
        section = result["sections"]["trades_without_eur_value"]
        assert section["line_items"]["trade_count"] == "1"
        (note,) = section["notes"]
        assert note.startswith("REVIEW REQUIRED — DO NOT FILE: 1 event(s)")
        assert "In the tax year — OLDCO: sale of -50 (in USD) on 2024-05-20" in note
        assert "transaction 2002" in note
        assert "opening lots" not in note.split("Re-run")[0].split("In the tax year")[0]

    def test_a_complete_run_has_no_such_section(self, service):
        meta = service._execute_run("2024-ok", 2024, "daily",
                                    ecb_provider=GoldenEcbProvider(),
                                    cz_fx_provider=GoldenCnbProvider())

        result = service.load_result(meta["run_id"], "daily")
        assert "trades_without_eur_value" not in result["sections"]
        assert "fx_conversion_failed" not in result["sections"]
        assert "missing_amounts" not in meta
        assert "missing_amount_count" not in meta["summary"]["daily"]


class TestX28RunsWithMissingAmountsAreNotReused:
    def test_a_complete_run_is_reused(self, service):
        # The control: same inputs, every rate there.
        meta = service._execute_run("2024-ok", 2024, "daily",
                                    ecb_provider=GoldenEcbProvider(),
                                    cz_fx_provider=GoldenCnbProvider())

        assert service.find_cached_run(2024, "daily", "fifo") == meta["run_id"]

    @pytest.mark.parametrize("ecb,cnb", [
        (_EcbWithoutMay20, GoldenCnbProvider),        # a trade with no EUR value
        (GoldenEcbProvider, _CnbWithoutSeptember10),  # an item with no CZK amount
    ])
    def test_a_run_with_missing_amounts_is_flagged_and_not_reused(
            self, service, ecb, cnb):
        meta = service._execute_run("2024-gap", 2024, "daily",
                                    ecb_provider=ecb(), cz_fx_provider=cnb())

        assert meta["missing_amounts"] == 1
        assert meta["summary"]["daily"]["missing_amount_count"] == 1
        assert any("NEPODÁVAT" in note for note in meta["notes"])
        assert service.find_cached_run(2024, "daily", "fifo") is None

    def test_the_item_without_a_czk_amount_is_the_alpha_sale(self, service):
        meta = service._execute_run("2024-no-cnb", 2024, "daily",
                                    ecb_provider=GoldenEcbProvider(),
                                    cz_fx_provider=_CnbWithoutSeptember10())

        result = service.load_result(meta["run_id"], "daily")
        (note,) = result["sections"]["fx_conversion_failed"]["notes"]
        assert "ALPHA security_disposal on 2024-09-10" in note

    def test_both_sides_of_a_comparison_are_counted(self, service):
        meta = service._execute_run("2024-gap-compare", 2024, "compare",
                                    ecb_provider=_EcbWithoutMay20(),
                                    cz_fx_provider=GoldenCnbProvider())

        assert meta["summary"]["daily"]["missing_amount_count"] == 1
        assert meta["summary"]["uniform"]["missing_amount_count"] == 1
        assert meta["missing_amounts"] == 1
        # The note names both modes.
        assert any("denní kurz: 1" in n and "jednotný kurz: 1" in n
                   for n in meta["notes"])
        assert service.find_cached_run(2024, "compare", "fifo") is None


# ---------------------------------------------------------------------------
# X01 — events of earlier years, stock dividends (ledger level)
# ---------------------------------------------------------------------------

from src.domain.assets import Stock
from src.domain.enums import FinancialEventType
from src.domain.events import CorpActionStockDividend, TradeEvent
from src.countries.cz.aggregation_service import trades_without_eur_value_section
from tests.test_cz_pairing_methods import _ledger


def _history_buy(ledger, when, tx_id, cost):
    ev = TradeEvent(
        asset_internal_id=ledger.asset_internal_id, event_date=when,
        quantity=Decimal("1"), price_foreign_currency=Decimal("10"),
        event_type=FinancialEventType.TRADE_BUY_LONG, ibkr_transaction_id=tx_id,
    )
    ev.net_proceeds_or_cost_basis_eur = None if cost is None else Decimal(cost)
    return ev


def _asset(ledger, soy_quantity):
    asset = Stock(asset_category=AssetCategory.STOCK, description="SYNTH CO")
    asset.internal_asset_id = ledger.asset_internal_id
    asset.ibkr_symbol = "SYNT"
    asset.soy_quantity = Decimal(soy_quantity)
    return asset


class TestX01EarlierYears:
    """The opening lots are rebuilt by replaying earlier years through the
    same ledger methods. A trade there with no EUR value matters only if the
    replayed lots become the opening lots."""

    def _replay(self, soy_quantity):
        ledger = _ledger(PairingMethod.FIFO)
        history = [_history_buy(ledger, "2021-03-01", "11", "100"),
                   _history_buy(ledger, "2021-04-01", "12", None)]
        ledger.initialize_lots_from_soy(_asset(ledger, soy_quantity), history, 2024)
        return ledger

    def test_a_closed_position_leaves_nothing_to_report(self):
        ledger = self._replay("0")

        assert ledger.dropped_unenriched_details == []
        assert ledger.dropped_unenriched_events == 0

    def test_a_replay_replaced_by_the_fallback_leaves_nothing_to_report(self):
        # The broker reports 2 shares, the replay has 1: the opening lot comes
        # from the reported totals, not from the replay.
        ledger = self._replay("2")

        assert ledger.dropped_unenriched_details == []

    def test_a_replay_that_builds_the_opening_lots_is_reported_as_such(self):
        ledger = self._replay("1")

        (gap,) = ledger.dropped_unenriched_details
        assert gap["opening_lots"] is True
        assert gap["transaction_id"] == "12" and gap["side"] == "buy"

    def test_the_note_tells_the_two_kinds_apart(self):
        rows = [
            {"symbol": "SYNT", "side": "buy", "quantity": Decimal("1"),
             "event_date": "2021-04-01", "transaction_id": "12", "opening_lots": True},
            {"symbol": "SYNT", "side": "sale", "quantity": Decimal("-1"),
             "event_date": "2024-04-01", "transaction_id": "13"},
        ]
        (note,) = trades_without_eur_value_section(rows).notes

        assert note.startswith("REVIEW REQUIRED — DO NOT FILE: 2 event(s)")
        assert "In the tax year — SYNT: sale of -1 on 2024-04-01" in note
        assert ("In the history replayed to build the opening lots — "
                "SYNT: buy of 1 on 2021-04-01") in note

    def test_a_stock_dividend_without_a_value_is_reported(self):
        ledger = _ledger(PairingMethod.FIFO)
        ev = CorpActionStockDividend(
            asset_internal_id=ledger.asset_internal_id, event_date="2024-05-02",
            quantity_new_shares_received=Decimal("3"),
            fmv_per_new_share_foreign_currency=Decimal("10"),
            ca_action_id_ibkr="SD1",
        )
        ev.fmv_per_new_share_eur = None   # enrichment found no ECB rate

        ledger.add_lot_for_stock_dividend(ev)

        (gap,) = ledger.dropped_unenriched_details
        assert gap["side"] == "stock dividend" and gap["transaction_id"] == "SD1"
        assert gap["quantity"] == Decimal("3")
        # The shares are still there, at zero cost.
        assert sum(lot.quantity for lot in ledger.lots) == Decimal("3")
