# tests/test_combined_review_2026_12.py
"""
Combined review of the 2026-11 audit fixes (PRs #71–#81), December 2026.

Each PR was reviewed alone; these are the bugs that came from their
combination. One class per finding:

1. A §10 currency result left unknown for want of a rate (since F2 one
   failed ČNB request is enough) blocked nothing and the run was reused.
2. The FX-mode and pairing compares recommended a choice whose result was
   blocked by an F1 section.
3. The year card and the run notes ignored ``do_not_file`` unless missing
   amounts or a year-end mismatch caused it.
4. The failed-conversion note, copied into the liability section, gave the
   form a "NEPODÁVAT" line whose value was a CZK amount shown as a count.
5. "annual_limit_applied" was set when the limit exempted nothing, and the
   sale simulator called a year with missing CZK proceeds "under the limit".
6. A conversion with one unknown part was filed with the known parts alone.
7. An unlinkable refund of withholding tax without a CZK amount blocked
   filing, though it is in no figure of the year.
8. Splitting a position flip dropped the option-premium flags, so the lot's
   original-currency figure missed the premium its EUR figure carries.
10. meta.json was rewritten in place: a failure mid-write destroyed it.
11. The code fingerprint was stamped even when src/ had changed on disk.

Synthetic values only: 1 USD = 20 CZK in February, 22 CZK in March.
"""
import datetime
import json
import uuid
from decimal import Decimal
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from src.classification.asset_classifier import AssetClassifier  # noqa: E402
from src.countries.base import TaxResult, TaxResultSection  # noqa: E402
from src.countries.cz.aggregation_service import (  # noqa: E402
    _flag_blocking_sections_in_form,
    option_events_closed_at_zero_section,
    unapplied_corporate_actions_section,
)
from src.countries.cz.config import CzTaxConfig  # noqa: E402
from src.countries.cz.currency_gains import (  # noqa: E402
    CzCurrencyRecognition,
    compute_currency_gains,
)
from src.countries.cz.enums import CzTaxSection  # noqa: E402
from src.countries.cz.fx_mode_compare import (  # noqa: E402
    CzFxModeComparison,
    is_incomplete,
)
from src.countries.cz.fx_policy import CzCurrencyConverter, CzFxPolicyConfig  # noqa: E402
from src.countries.cz.item_builder import _build_currency_items  # noqa: E402
from src.countries.cz.pairing_compare import CzPairingComparison  # noqa: E402
from src.countries.cz.plugin import (  # noqa: E402
    CzechTaxAggregator,
    CzechTaxClassifier,
    fx_conversion_failed_section,
)
from src.countries.cz.review_flags import do_not_file_sections  # noqa: E402
from src.countries.cz.tax_items import CzTaxItem, CzTaxItemType  # noqa: E402
from src.domain.enums import AssetCategory, FinancialEventType, RealizationType  # noqa: E402
from src.domain.events import CurrencyConversionEvent, TradeEvent  # noqa: E402
from src.domain.results import RealizedGainLoss  # noqa: E402
from src.engine.event_processors.option_processor import mark_premium_on_trade  # noqa: E402
from src.engine.fifo_manager import (  # noqa: E402
    _original_proceeds_of_sale,
    split_position_flip_event,
)
from src.engine.pairing import PairingMethod  # noqa: E402
from src.identification.asset_resolver import AssetResolver  # noqa: E402
from src.parsers.statement_of_funds_parser import parse_statement_of_funds_csv  # noqa: E402
from src.utils.cnb_exchange_rate_provider import CNBExchangeRateProvider, CnbSheet  # noqa: E402
from src.utils.exchange_rate_provider import RateFetchError  # noqa: E402
from src.webapp import services as services_module  # noqa: E402
from src.webapp.app import create_app  # noqa: E402
from src.webapp.quotes import QuoteService  # noqa: E402
from src.webapp.serializers import dump_json  # noqa: E402
from src.webapp.services import RunService, _missing_amount_count  # noqa: E402
from tests.test_audit_2026_11_group_a import _golden_aggregator, _sale  # noqa: E402
from tests.test_audit_2026_11_group_b import (  # noqa: E402
    HEADER,
    _balance,
    _conversion,
    _conversion_leg,
    _other_leg,
    _row,
)
from tests.test_cz_annual_limit_and_netting import SAMPLE_CNB, MockCNB, _resolver  # noqa: E402
from tests.test_cz_tax_items import (  # noqa: E402
    _STOCK_ID,
    _make_dividend,
    _register_stock,
    _resolver as _items_resolver,
)
from tests.test_webapp_services import _sim_position, stub_service  # noqa: E402,F401 — fixture

SETTLES = datetime.date(2025, 3, 12)


# ---------------------------------------------------------------------------
# 1 — an unknown currency result blocks filing and the cache
# ---------------------------------------------------------------------------

class _CnbDownOn(CNBExchangeRateProvider):
    """Answers every day with a sheet, except the days in ``down``."""

    def __init__(self, *args, down=(), **kwargs):
        self.down = set(down)
        super().__init__(*args, **kwargs)

    def _fetch_rates_for_date(self, d):
        if d in self.down:
            raise RateFetchError(f"synthetic outage on {d}")
        sheet = CnbSheet()
        day = d
        while day.weekday() >= 5:
            day -= datetime.timedelta(days=1)
        sheet.sheet_date = day
        sheet["USD"] = Decimal("1") / (Decimal("20") if d.month == 2 else Decimal("22"))
        return sheet


def _sof(tmp_path: Path) -> Path:
    rows = [
        _balance("CZK", "2025-01-01", "Starting Balance", "0"),
        _other_leg("CZK", "2025-03-10", "2025-03-12", "22000", "22000", "7102", "8102"),
        _balance("CZK", "2025-12-31", "Ending Balance", "22000"),
        _balance("USD", "2025-01-01", "Starting Balance", "0"),
        _row("USD", "2025-02-10", "2025-02-12", "SELL", "Sell 10 ALFA", "7101",
             "1000", "1000", "8101", asset_class="STK", symbol="AAA"),
        _conversion_leg("USD", "2025-03-10", "2025-03-12", "-1000", "0", "7102", "8102"),
        _balance("USD", "2025-12-31", "Ending Balance", "0"),
    ]
    path = tmp_path / "sof.csv"
    path.write_text("\n".join([HEADER] + rows) + "\n", encoding="utf-8")
    return path


def _currency_run(tmp_path: Path, down=()):
    provider = _CnbDownOn(cache_file_path=str(tmp_path / f"cnb{len(down)}.json"),
                          down=down)
    aggregator = CzechTaxAggregator(
        fx_converter=CzCurrencyConverter(provider, CzFxPolicyConfig()))
    event = CurrencyConversionEvent(
        asset_internal_id=uuid.uuid4(), event_date="2025-03-10",
        from_currency="USD", from_amount=Decimal("-1000"),
        to_currency="CZK", to_amount=Decimal("22000"),
        exchange_rate=Decimal("22"), ibkr_transaction_id="8102")
    return aggregator.aggregate([], [event], AssetResolver(AssetClassifier()), 2025,
                                statement_of_funds_path=str(_sof(tmp_path)))


def _exported(result: TaxResult) -> dict:
    return {"sections": {key: {"line_items": {k: str(v) for k, v in s.line_items.items()},
                               "notes": list(s.notes)}
                         for key, s in result.sections.items()}}


class TestF1UnknownCurrencyResultBlocks:
    def test_control_with_cnb_answering_nothing_blocks(self, tmp_path):
        result = _currency_run(tmp_path)

        assert "currency_result_undetermined" not in result.sections
        assert do_not_file_sections(result.sections) == []

    def test_a_cnb_outage_on_the_settlement_day_blocks_filing(self, tmp_path):
        result = _currency_run(tmp_path, down={SETTLES})

        section = result.sections["currency_result_undetermined"]
        assert section.line_items["item_count"] == Decimal(1)
        assert "currency_result_undetermined" in do_not_file_sections(result.sections)
        assert "2025-03-12" in section.notes[0]

    def test_it_counts_as_missing_so_the_run_is_not_reused(self, tmp_path):
        result = _currency_run(tmp_path, down={SETTLES})

        assert _missing_amount_count(_exported(result)) == 1
        assert is_incomplete(result)

    def test_the_item_says_to_rerun_not_that_cnb_has_no_rate(self, tmp_path):
        result = _currency_run(tmp_path, down={SETTLES})

        (item,) = [it for it in result.country_result["items"]
                   if it.item_type is CzTaxItemType.CURRENCY_CONVERSION]
        assert item.gain_loss_czk is None
        assert "nebyla dostupná" in item.tax_review_note
        assert "Spusťte výpočet znovu" in item.tax_review_note


# ---------------------------------------------------------------------------
# 2 — the compares do not recommend a blocked result
# ---------------------------------------------------------------------------

def _result(tax: str, extra: TaxResultSection) -> TaxResult:
    sections = {
        "cz_tax_liability": TaxResultSection(
            "cz_tax_liability", "Daňová povinnost",
            {"final_czech_tax_after_credit_czk": Decimal(tax)}, []),
        extra.section_key: extra,
    }
    return TaxResult(country_code="cz", tax_year=2024, sections=sections,
                     country_result={})


def _unapplied_spinoff():
    return unapplied_corporate_actions_section([{
        "symbol": "PARENT", "quantity_change": Decimal("10"),
        "event_date": "2024-05-01", "ca_type": "SO", "action_id": "1",
        "placeholder_lot": True,
    }])


class TestF2ComparesSkipBlockedResults:
    def test_pairing_matrix_recommends_no_cell_when_one_is_blocked(self):
        block = _unapplied_spinoff()
        matrix = CzPairingComparison(
            grid={("daily", "fifo"): _result("1500", block),
                  ("daily", "lifo"): _result("900", block)},
            fx_modes=["daily"],
            pairing_methods=[PairingMethod.FIFO, PairingMethod.LIFO])

        assert matrix.best_cell is None
        lines = matrix.render_lines()
        assert not any("Nejvýhodnější" in line for line in lines)
        assert any("NEPODÁVAT" in line for line in lines)

    def test_fx_compare_gives_no_verdict_when_a_mode_is_blocked(self):
        block = option_events_closed_at_zero_section([{
            "symbol": "X", "event": "exercise", "contracts": 1,
            "event_date": "2024-03-01"}])
        comparison = CzFxModeComparison(daily=_result("1000", block),
                                        uniform=_result("1200", block))

        assert comparison.cheaper_mode is None
        assert not any("Výhodnější" in line for line in comparison.render_lines())


# ---------------------------------------------------------------------------
# 3 — the year card and the run notes show any block
# ---------------------------------------------------------------------------

def _blocked_summary():
    return {"daily": {"combined_base_czk": "1000.00", "final_tax_czk": "150.00",
                      "pending_review_count": 0, "do_not_file": True,
                      "do_not_file_sections": ["Neprovedené korporátní akce"]}}


class TestF3AnyBlockIsShown:
    def test_a_run_note_names_the_block(self):
        note = services_module._blocking_run_note(_blocked_summary(), 0, 0)

        assert "NEPODÁVAT" in note
        assert "Neprovedené korporátní akce" in note

    def test_no_second_note_when_a_specific_one_covers_it(self):
        note_for = services_module._blocking_run_note
        assert note_for(_blocked_summary(), 2, 0) is None
        assert note_for(_blocked_summary(), 0, 1) is None
        assert note_for({"daily": {"final_tax_czk": "1"}}, 0, 0) is None

    def test_the_year_card_shows_a_badge(self, tmp_path):
        svc = RunService(
            data_dir=tmp_path / "data", runs_dir=tmp_path / "runs",
            quote_service=QuoteService(fetcher=lambda _s: None,
                                       overrides_path=tmp_path / "data" / "symbol_map.json"))
        (tmp_path / "data").mkdir(parents=True)
        run_dir = svc.runs_dir / "2025-20260301-101010-abc123"
        run_dir.mkdir(parents=True)
        (run_dir / "meta.json").write_text(json.dumps({
            "run_id": run_dir.name, "tax_year": 2025, "fx_mode": "daily",
            "pairing_method": "fifo", "modes": ["daily"],
            "created_at": "2026-03-01T10:10:10+00:00", "duration_s": 1.0,
            "summary": _blocked_summary(), "notes": [], "account_ids": [],
            "input_fingerprint": "x",
            "fingerprint_version": services_module._FINGERPRINT_VERSION,
            "code_fingerprint": services_module._CODE_FINGERPRINT,
        }), encoding="utf-8")
        try:
            with TestClient(create_app(services=svc)) as client:
                html = client.get("/").text
        finally:
            svc.runner.shutdown(wait=False)
        start = html.find("Rok 2025")
        card = html[start:start + 2000]
        assert "nepodávat" in card


# ---------------------------------------------------------------------------
# 4 — a figure section is not a form warning of its own
# ---------------------------------------------------------------------------

class TestF4NoAmountShownAsCount:
    def test_only_the_blocking_section_gets_a_form_warning(self):
        resolver = _items_resolver()
        _register_stock(resolver)
        dividend = _make_dividend(_STOCK_ID, Decimal("100"), "USD",
                                  event_date="2024-08-20")
        result = _golden_aggregator().aggregate([_sale()], [dividend], resolver, 2024)

        _flag_blocking_sections_in_form(result)
        warnings = result.country_result["form_mapping"].get_section("CZ_FORM_WARNINGS")
        codes = {line.code: line.value for line in warnings.lines}
        assert codes["CZ_DAP_WARN_FX_CONVERSION_FAILED"] == Decimal(1)
        assert "CZ_DAP_WARN_CZ_TAX_LIABILITY" not in codes


# ---------------------------------------------------------------------------
# 5 — the annual-limit flags the sale simulator reads
# ---------------------------------------------------------------------------

def _long_held_sale() -> RealizedGainLoss:
    rgl = RealizedGainLoss(
        originating_event_id=uuid.uuid4(),
        asset_internal_id=uuid.uuid4(),
        asset_category_at_realization=AssetCategory.STOCK,
        acquisition_date="2020-01-06",
        realization_date="2025-03-25",
        realization_type=RealizationType.LONG_POSITION_SALE,
        quantity_realized=Decimal("10"),
        unit_cost_basis_eur=Decimal("10"),
        unit_realization_value_eur=Decimal("50"),
        total_cost_basis_eur=Decimal("100"),
        total_realization_value_eur=Decimal("500"),
        gross_gain_loss_eur=Decimal("400"),
        holding_period_days=1905,
        holding_period_start="2020-01-06",
    )
    CzechTaxClassifier().classify(rgl)
    return rgl


def _sim_result(existing: str, *, undeterminable: str = "0"):
    return {"sections": {
        "cz_10_summary": {"line_items": {
            "annual_limit_applied": "0",
            "annual_limit_undeterminable": undeterminable,
            "annual_limit_eligible_proceeds_czk": existing,
            "annual_limit_threshold_czk": "100000.00",
            "sec_taxable_gains_czk": "0",
            "sec_taxable_losses_czk": "0",
        }},
        "cz_tax_liability": {"line_items": {"combined_taxable_base_czk": "0"}},
    }}


class TestF5AnnualLimitFlags:
    def test_limit_not_applied_when_the_time_test_exempted_everything(self):
        converter = CzCurrencyConverter(
            provider=MockCNB(responses={datetime.date(2020, 1, 6): SAMPLE_CNB,
                                        datetime.date(2025, 3, 25): SAMPLE_CNB}),
            policy=CzFxPolicyConfig())
        result = CzechTaxAggregator(fx_converter=converter).aggregate(
            [_long_held_sale()], [], _resolver(), 2025)

        items = result.country_result["items"]
        assert items and all(not it.exempt_due_to_annual_limit for it in items)
        lines = result.sections["cz_10_summary"].line_items
        assert lines["annual_limit_applied"] == Decimal(0)

    def test_simulator_is_not_under_the_limit_when_proceeds_are_missing(self, stub_service):
        sim = stub_service._compute_simulation(
            _sim_position(), Decimal("10"), Decimal("20"),
            _sim_result("50000", undeterminable="1"), Decimal(0),
            datetime.date.today().year, "fifo")

        assert sim["annual_limit"]["under_limit"] is False

    def test_control_simulator_under_the_limit_when_determinable(self, stub_service):
        sim = stub_service._compute_simulation(
            _sim_position(), Decimal("10"), Decimal("20"),
            _sim_result("50000"), Decimal(0), datetime.date.today().year, "fifo")

        assert sim["annual_limit"]["under_limit"] is True


# ---------------------------------------------------------------------------
# 6 — one unknown part makes the conversion unknown
# ---------------------------------------------------------------------------

class TestF6PartlyUnknownConversion:
    def test_the_known_part_alone_is_not_filed_as_the_result(self, tmp_path):
        rows = [
            _balance("CZK", "2025-01-01", "Starting Balance", "0"),
            _other_leg("CZK", "2025-03-10", "2025-03-10", "22000", "22000", "7102", "8102"),
            _balance("CZK", "2025-12-31", "Ending Balance", "22000"),
            _balance("USD", "2025-01-01", "Starting Balance", "0"),
            _row("USD", "2025-02-10", "2025-02-10", "SELL", "Sell 10 ALFA", "7101",
                 "1000", "1000", "8101", asset_class="STK", symbol="AAA"),
            _row("USD", "2025-02-11", "2025-02-11", "SELL", "Sell 1 BETA", "7103",
                 "10", "1010", "8103", asset_class="STK", symbol="BBB"),
            _conversion_leg("USD", "2025-03-10", "2025-03-10", "-1000", "10", "7102", "8102"),
            _row("USD", "2025-03-10", "2025-03-10", "FOREX", "Commission for Forex Trade",
                 "7102", "-10", "0", "8102"),
            _balance("USD", "2025-12-31", "Ending Balance", "0"),
        ]
        path = tmp_path / "sof.csv"
        path.write_text("\n".join([HEADER] + rows) + "\n", encoding="utf-8")

        def rates(on, currency):
            if currency == "CZK":
                return Decimal("1")
            if on == datetime.date(2025, 2, 10):
                return None  # the day the 1000 USD came in has no rate
            return Decimal("20") if on.month == 2 else Decimal("22")

        gains = compute_currency_gains(
            list(parse_statement_of_funds_csv(str(path))), rate_lookup=rates)
        config = CzTaxConfig()
        config.currency_recognition = CzCurrencyRecognition.BROAD
        (item,) = _build_currency_items(
            [_conversion("8102", "2025-03-10", "-1000", "22000")],
            AssetResolver(AssetClassifier()), None, [],
            currency_gains=gains, config=config,
            today=datetime.date(2026, 12, 1), tax_year=2025)

        assert item.gain_loss_czk is None
        assert "NELZE" in item.tax_review_note


# ---------------------------------------------------------------------------
# 7 — an unlinkable WHT refund does not block
# ---------------------------------------------------------------------------

class TestF7UnlinkedRefundDoesNotBlock:
    def _item(self, amount: str) -> CzTaxItem:
        item = CzTaxItem(item_type=CzTaxItemType.OTHER,
                         section=CzTaxSection.CZ_8_DIVIDENDS,
                         source_event_id="w1", event_date="2025-04-01",
                         original_amount=Decimal(amount), original_currency="USD")
        item.fx_conversion_failed = True
        return item

    def test_a_refund_with_no_czk_amount_is_not_blocking(self):
        assert fx_conversion_failed_section([self._item("-15")]) is None

    def test_control_withheld_tax_with_no_czk_amount_still_blocks(self):
        assert fx_conversion_failed_section([self._item("15")]) is not None


# ---------------------------------------------------------------------------
# 8 — a split flip keeps its share of the premium in its original figure
# ---------------------------------------------------------------------------

class TestF8FlipKeepsThePremium:
    def test_the_opening_half_carries_its_share_of_the_premium(self):
        # Assigned call delivers SELL 200 at 100 USD while long 100; premium
        # 500 USD = 450 EUR (1 USD = 0.9 EUR), commission 1 USD.
        event = TradeEvent(
            uuid.uuid4(), "2024-03-01", quantity=Decimal("-200"),
            price_foreign_currency=Decimal("100"),
            event_type=FinancialEventType.TRADE_SELL_LONG,
            commission_foreign_currency=Decimal("1"), commission_currency="USD",
            commission_eur=Decimal("0.9"), transaction_tax_eur=Decimal("0"),
            net_proceeds_or_cost_basis_eur=Decimal("17999.1") + Decimal("450"),
            local_currency="USD", gross_amount_foreign_currency=Decimal("20000"),
            gross_amount_eur=Decimal("18000"), ibkr_transaction_id="T1")
        event.allows_position_flip = True
        mark_premium_on_trade(
            event, {"premium_remaining_eur": Decimal("450"),
                    "premium_original_remaining": Decimal("500"),
                    "premium_currency": "USD"},
            Decimal(1), Decimal("450"), Decimal("500"))

        _close, opening = split_position_flip_event(event, Decimal("100"), Decimal("0"))

        original, currency = _original_proceeds_of_sale(opening)
        assert currency == "USD"
        # Half of (20 000 − 1 + 500) USD, as the scaled EUR net says.
        assert original == Decimal("10249.5")
        assert opening.net_proceeds_or_cost_basis_eur / Decimal("0.9") == Decimal("10249.5")


# ---------------------------------------------------------------------------
# 10 — meta.json survives a failed write
# ---------------------------------------------------------------------------

class TestF10AtomicJsonWrite:
    def test_a_failed_write_leaves_the_old_file_whole(self, tmp_path):
        path = tmp_path / "meta.json"
        dump_json({"run_id": "kept"}, path)

        with pytest.raises(TypeError):
            dump_json({"run_id": "new", "bad": object()}, path)

        assert json.loads(path.read_text(encoding="utf-8")) == {"run_id": "kept"}
        assert sorted(p.name for p in tmp_path.iterdir()) == ["meta.json"]


# ---------------------------------------------------------------------------
# 11 — no code fingerprint when src/ changed under the process
# ---------------------------------------------------------------------------

class TestF11CodeChangedOnDisk:
    def test_a_changed_source_tree_stamps_no_fingerprint(self, monkeypatch):
        monkeypatch.setattr(services_module, "_code_fingerprint",
                            lambda _root: "0000000000000000")

        assert services_module._current_code_fingerprint() is None

    def test_control_unchanged_source_stamps_the_import_fingerprint(self):
        assert (services_module._current_code_fingerprint()
                == services_module._CODE_FINGERPRINT)
