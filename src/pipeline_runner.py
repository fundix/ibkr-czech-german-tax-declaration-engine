# src/pipeline_runner.py
import logging
import os
from decimal import Decimal, getcontext
from typing import Any, Optional, Tuple, List, Dict # Python 3.8 compatibility for List, Dict

# Configuration
import src.config as config

# Domain objects and Enums (assuming they are accessible)
from src.domain.assets import Asset # For type hinting if needed
from src.domain.events import FinancialEvent
from src.domain.results import RealizedGainLoss, VorabpauschaleData

# Core components
from src.parsers.parsing_orchestrator import ParsingOrchestrator
from src.classification.asset_classifier import AssetClassifier
from src.processing.enrichment import enrich_financial_events
from src.utils.currency_converter import CurrencyConverter
from src.utils.historical_price_provider import HistoricalPriceProvider
from src.utils.exchange_rate_provider import ECBExchangeRateProvider, ExchangeRateProvider # Added base for custom provider
from src.engine.calculation_engine import run_main_calculations
from src.engine.pairing import PairingHistory, PairingMethod
from src.identification.asset_resolver import AssetResolver
from src.countries.registry import get_tax_plugin

logger = logging.getLogger(__name__)

class ProcessingOutput:
    """
    Encapsulates the results of the core processing pipeline.
    """
    def __init__(self,
                 realized_gains_losses: List[RealizedGainLoss],
                 vorabpauschale_items: List[VorabpauschaleData],
                 processed_income_events: List[FinancialEvent], # Assuming this is the third item from run_main_calculations
                 all_financial_events_enriched: List[FinancialEvent],
                 asset_resolver: AssetResolver,
                 eoy_mismatch_error_count: int,
                 fifo_ledgers_by_asset_id: Optional[Dict[Any, Any]] = None,
                 eoy_mismatch_details: Optional[List[Dict[str, Any]]] = None,
                 unapplied_corporate_actions: Optional[List[Dict[str, Any]]] = None,
                 option_events_closed_at_zero: Optional[List[Dict[str, Any]]] = None,
                 pairing_method: Optional[PairingMethod] = None,
                 pairing_plan: Optional[Dict[str, List[Tuple[str, Decimal]]]] = None,
                 soy_unverified_symbols: Optional[List[str]] = None,
                 trades_without_eur_value: Optional[List[Dict[str, Any]]] = None,
                 input_issues: Optional[List[str]] = None):
        self.realized_gains_losses = realized_gains_losses
        self.vorabpauschale_items = vorabpauschale_items
        self.processed_income_events = processed_income_events
        self.all_financial_events_enriched = all_financial_events_enriched
        self.asset_resolver = asset_resolver
        self.eoy_mismatch_error_count = eoy_mismatch_error_count
        # One entry per mismatched position (symbol, description, calculated,
        # reported) -- the CZ aggregation turns it into a blocking review note.
        self.eoy_mismatch_details = list(eoy_mismatch_details or [])
        # One entry per corporate action that moves shares but that the engine
        # has no rule for (symbol, date, type, quantity change, whether the
        # shares are held as a zero-cost placeholder) -- likewise a blocking
        # review note in the CZ aggregation.
        self.unapplied_corporate_actions = list(unapplied_corporate_actions or [])
        # One entry per option exercise or assignment that had neither a
        # delivery trade nor an amount on its own row: it was closed on the
        # option at zero, which means a trade or a settlement amount is
        # missing from the inputs. Also a review note in the CZ aggregation.
        self.option_events_closed_at_zero = list(option_events_closed_at_zero or [])
        # The method this run paired with, and -- for ``optimal`` -- which lots
        # each tax-year sale consumed (sale TransactionID -> [(lot
        # TransactionID, quantity)]). Stored when the year is marked filed so
        # a later year can replay it.
        self.pairing_method = pairing_method
        self.pairing_plan = dict(pairing_plan or {})
        # Symbols whose start-of-year lots came from a fallback after an
        # earlier year filed with a non-FIFO method: which lots they are is
        # not established, so their dates are marked estimated.
        self.soy_unverified_symbols = list(soy_unverified_symbols or [])
        # One entry per trade the FIFO left out because enrichment gave it no
        # EUR value (a missing ECB rate): every realised result built on that
        # ledger is incomplete. A blocking review note in the CZ aggregation
        # (audit X01).
        self.trades_without_eur_value = list(trades_without_eur_value or [])
        # Statement rows that did not make it into the run (rejected by
        # validation, cash types nothing handles) and symbols merged across
        # two identities -- a review note in the CZ aggregation (V22/V26/V27).
        self.input_issues = list(input_issues or [])
        # Final FIFO ledgers (open lots after all tax-year events) keyed by
        # asset internal id — end-of-year open positions for portfolio views.
        self.fifo_ledgers_by_asset_id = fifo_ledgers_by_asset_id or {}
        # For EOY state checks in tests, final assets can be fetched from asset_resolver
        self.final_assets_by_id: Dict[Any, Asset] = asset_resolver.assets_by_internal_id


def run_core_processing_pipeline(
    trades_file_path: str,
    cash_transactions_file_path: str,
    positions_start_file_path: str,
    positions_end_file_path: str,
    corporate_actions_file_path: str,
    interactive_classification_mode: bool,
    tax_year_to_process: int = config.TAX_YEAR, # Allow override for testing
    custom_rate_provider: Optional[ExchangeRateProvider] = None, # For testing ECB mock
    country_code: str = "de",
    pairing_method: PairingMethod = PairingMethod.FIFO,
    statement_of_funds_file_path: Optional[str] = None,
    pairing_history: Optional[PairingHistory] = None,
    pairing_objective_converter: Optional[Any] = None,
) -> ProcessingOutput:
    """
    Runs the core data processing pipeline: parsing, enrichment, and calculations.
    Returns a ProcessingOutput object containing all relevant results.
    """
    logger.info("Initializing system components for pipeline...")
    asset_classifier = AssetClassifier(
        cache_file_path=config.CLASSIFICATION_CACHE_FILE_PATH, # Renamed from CLASSIFICATION_CACHE_FILE
    )
    asset_resolver = AssetResolver(asset_classifier=asset_classifier)
    orchestrator = ParsingOrchestrator(
        asset_resolver=asset_resolver,
        asset_classifier=asset_classifier,
        interactive_classification=interactive_classification_mode
    )

    logger.info("Starting parsing pipeline...")
    try:
        all_financial_events_raw = orchestrator.run_parsing_pipeline(
            trades_file=trades_file_path,
            cash_transactions_file=cash_transactions_file_path,
            positions_start_file=positions_start_file_path,
            positions_end_file=positions_end_file_path,
            corporate_actions_file=corporate_actions_file_path
        )
    except ValueError as e:
        logger.critical(f"Parsing pipeline failed: {e}. Check input data and configuration.")
        # Re-raise or handle as per application's error strategy for pipeline failures
        raise  # Or sys.exit(1) if this function is allowed to terminate
    except Exception as e:
        logger.critical(f"Parsing pipeline failed with unexpected error: {e}", exc_info=True)
        raise

    logger.info(f"Parsing pipeline completed. Discovered {len(asset_resolver.assets_by_internal_id)} unique assets.")
    logger.info(f"Generated {len(all_financial_events_raw)} raw financial event objects.")

    if custom_rate_provider:
        rate_provider = custom_rate_provider
        logger.info("Using custom exchange rate provider.")
    else:
        rate_provider = ECBExchangeRateProvider(
            cache_file_path=config.ECB_RATES_CACHE_FILE_PATH, # Renamed from ECB_RATES_CACHE_FILE
            max_fallback_days_override=config.MAX_FALLBACK_DAYS_EXCHANGE_RATES,
            currency_code_mapping_override=config.CURRENCY_CODE_MAPPING_ECB
        )
        try:
            logger.info("ECB exchange rates provider initialized.")
        except Exception as e:
            logger.error(f"Failed to load ECB exchange rates: {e}. Currency conversions might fail.")
            # Decide on error strategy: raise, or continue with potential failures later?
            # For now, logging error and continuing.

    currency_converter = CurrencyConverter(rate_provider=rate_provider)

    if statement_of_funds_file_path and os.path.exists(statement_of_funds_file_path):
        # A Trades query without the Taxes column leaves a market's
        # transaction tax out of cost and proceeds; the Statement of Funds
        # carries it per TransactionID. Must precede enrichment.
        from src.parsers.statement_of_funds_parser import parse_statement_of_funds_csv
        from src.processing.trade_tax_backfill import apply_statement_of_funds_trade_taxes
        apply_statement_of_funds_trade_taxes(
            all_financial_events_raw,
            parse_statement_of_funds_csv(statement_of_funds_file_path),
        )

    logger.info("Enriching financial events (e.g., EUR conversion)...")
    financial_events_enriched = enrich_financial_events(
        financial_events=all_financial_events_raw,
        currency_converter=currency_converter,
        internal_calculation_precision=config.INTERNAL_CALCULATION_PRECISION, # Renamed parameter
        decimal_rounding_mode=config.DECIMAL_ROUNDING_MODE
    )
    logger.info(f"Enrichment completed. {len(financial_events_enriched)} events processed.")

    logger.info(f"Running calculation engine for tax year {tax_year_to_process}...")
    eoy_mismatch_error_count_calc = 0
    eoy_mismatch_details = []
    unapplied_corporate_actions = []
    option_events_closed_at_zero = []
    try:
        # Ensure run_main_calculations uses the passed tax_year_to_process
        _tax_plugin = get_tax_plugin(country_code)
        _tax_classifier = _tax_plugin.get_tax_classifier()
        logger.info(f"Using tax classifier for country: {country_code}")
        (realized_gains_losses, vorabpauschale_items, processed_income_events,
         eoy_mismatch_error_count_calc, fifo_ledgers, eoy_mismatch_details,
         unapplied_corporate_actions, option_events_closed_at_zero) = run_main_calculations(
            financial_events=financial_events_enriched,
            asset_resolver=orchestrator.asset_resolver, # Use the resolver from the orchestrator
            currency_converter=currency_converter,
            exchange_rate_provider=rate_provider,
            tax_year=tax_year_to_process,
            internal_calculation_precision=config.INTERNAL_CALCULATION_PRECISION, # Renamed parameter
            decimal_rounding_mode=config.DECIMAL_ROUNDING_MODE,
            tax_classifier=_tax_classifier.classify,
            merger_policy=getattr(_tax_plugin, "get_merger_policy", lambda: None)(),
            security_price_provider=HistoricalPriceProvider(),
            pairing_method=pairing_method,
            # A placeholder lot yields a figure that is only safe next to a
            # note saying so. A country layer whose result reports unapplied
            # corporate actions says it does; for any other the engine holds
            # nothing and stops at a sale it cannot match, as it always did.
            hold_unapplied_shares_as_placeholders=bool(
                getattr(_tax_plugin, "reports_unapplied_corporate_actions", False)),
            pairing_history=pairing_history,
        )
    except Exception as e:
        logger.critical(f"Calculation engine failed with unexpected error: {e}", exc_info=True)
        raise # Re-raise for higher level handling or test assertion

    logger.info("Calculation engine run completed.")
    if eoy_mismatch_error_count_calc > 0:
         logger.warning(f"Calculation engine reported {eoy_mismatch_error_count_calc} EOY quantity mismatch errors.")

    # Tax-optimal pairing is a CZ §10 feature: the core ran FIFO (OPTIMAL
    # behaves as FIFO at the ledger level); re-match eligible assets to
    # minimise the §10 taxable base, then re-classify the new RGLs. The
    # converter (one FX mode's) makes the objective the CZK base that is
    # filed; without it the EUR gain is minimised.
    pairing_plan: Dict[str, List[Tuple[str, Decimal]]] = {}
    if pairing_method == PairingMethod.OPTIMAL and country_code == "cz":
        from src.countries.cz.optimal_pairing import rematch_cz_optimal
        outcome = rematch_cz_optimal(
            realized_gains_losses=realized_gains_losses,
            fifo_ledgers=fifo_ledgers,
            all_financial_events=financial_events_enriched,
            tax_year=tax_year_to_process,
            classifier=_tax_classifier.classify,
            fx=pairing_objective_converter,
        )
        realized_gains_losses = outcome.realized_gains_losses
        pairing_plan = outcome.plan

    soy_unverified_symbols = sorted({
        _symbol_of(orchestrator.asset_resolver, asset_id)
        for asset_id, ledger in fifo_ledgers.items()
        if getattr(ledger, "soy_lots_unverified", False)
    })

    trades_without_eur_value = [
        {**detail, "symbol": _symbol_of(orchestrator.asset_resolver,
                                        detail.get("asset_internal_id"))}
        for ledger in fifo_ledgers.values()
        for detail in getattr(ledger, "dropped_unenriched_details", [])
    ]
    trades_without_eur_value.sort(key=lambda d: (str(d.get("event_date") or ""),
                                                 str(d.get("transaction_id") or "")))

    return ProcessingOutput(
        realized_gains_losses=realized_gains_losses,
        vorabpauschale_items=vorabpauschale_items,
        processed_income_events=processed_income_events,
        all_financial_events_enriched=financial_events_enriched,
        asset_resolver=orchestrator.asset_resolver,
        eoy_mismatch_error_count=eoy_mismatch_error_count_calc,
        fifo_ledgers_by_asset_id=fifo_ledgers,
        eoy_mismatch_details=eoy_mismatch_details,
        unapplied_corporate_actions=unapplied_corporate_actions,
        option_events_closed_at_zero=option_events_closed_at_zero,
        pairing_method=pairing_method,
        pairing_plan=pairing_plan,
        soy_unverified_symbols=soy_unverified_symbols,
        trades_without_eur_value=trades_without_eur_value,
        input_issues=list(getattr(orchestrator, "input_issues", [])),
    )


def _symbol_of(asset_resolver: AssetResolver, asset_id) -> str:
    asset = asset_resolver.get_asset_by_id(asset_id)
    if asset is None:
        return str(asset_id)
    return asset.ibkr_symbol or asset.get_classification_key()
