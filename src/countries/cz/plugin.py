# src/countries/cz/plugin.py
"""
Czech Republic TaxPlugin implementation.

Data flow:
1. Core pipeline produces ``RealizedGainLoss`` items and ``FinancialEvent`` items.
2. ``CzechTaxClassifier.classify()`` assigns a ``CzTaxSection`` bucket to each RGL.
3. ``CzechTaxAggregator.aggregate()`` converts each item to CZK via
   ``CzCurrencyConverter`` (direct foreign→CZK, per-event, daily ČNB rate)
   and sums the buckets into a ``TaxResult`` with audit metadata.
4. ``CzechOutputRenderer`` prints/exports the result.
"""
from __future__ import annotations

import datetime
import logging
from decimal import Decimal
from typing import Any, Dict, List, Optional

from src.countries.base import (
    OutputRenderer,
    TaxAggregator,
    TaxClassifier,
    TaxPlugin,
    TaxResult,
    TaxResultSection,
)
from src.countries.cz.config import CzTaxConfig
from src.countries.cz.enums import CzTaxSection, category_to_cz_section
from src.countries.cz.fx_policy import (
    CzCurrencyConverter,
    CzFxPolicyConfig,
    FxConversionRecord,
)
from src.countries.cz.annual_limit import (
    evaluate_annual_limit,
    evaluate_exempt_income_cap,
    missing_proceeds_disposals,
)
from src.countries.cz.currency_gains import (
    CzCurrencyRecognition, compute_currency_gains, rate_lookup_from_converter,
)
from src.parsers.statement_of_funds_parser import parse_statement_of_funds_csv
from src.countries.cz.foreign_tax_credit import CzForeignTaxCreditSummary, evaluate_foreign_tax_credit
from src.countries.cz.item_builder import (
    build_tax_items,
    is_foreign_currency_disposal,
)
from src.countries.cz.loss_offsetting import CzLossOffsettingResult, compute_loss_offsetting
from src.countries.cz.form_mapping import CzFormMappingResult, build_form_mapping
from src.countries.cz.tax_liability import CzTaxLiabilitySummary, compute_tax_liability
from src.countries.cz.tax_items import (
    CzTaxItem, CzTaxItemType, CzTaxReviewStatus, CzWhtRecord, is_unlinked_wht_refund,
)
from src.countries.cz.merger_treatment import CzMergerPolicy
from src.countries.cz.time_test import evaluate_time_test
from src.domain.assets import Asset
from src.domain.enums import AssetCategory, FinancialEventType
from src.domain.events import (
    CashFlowEvent,
    CurrencyConversionEvent,
    FinancialEvent,
    WithholdingTaxEvent,
)
from src.domain.results import RealizedGainLoss
from src.identification.asset_resolver import AssetResolver
from src.utils.exchange_rate_provider import ExchangeRateProvider
from src.utils.type_utils import parse_ibkr_date

logger = logging.getLogger(__name__)

# Module level: the §10 currency note needs it outside aggregate()'s scope.
ZERO = Decimal(0)


# ---------------------------------------------------------------------------
# CzechTaxClassifier
# ---------------------------------------------------------------------------

class CzechTaxClassifier:
    """
    Assigns a ``CzTaxSection`` to each ``RealizedGainLoss``.

    Sets ``rgl.cz_tax_section`` to the appropriate bucket (§8 or §10).
    Time-test exemption is applied **later** by ``evaluate_time_test()``
    on the ``CzTaxItem`` level, not here.
    """

    def __init__(self, config: Optional[CzTaxConfig] = None):
        self.config = config or CzTaxConfig()

    def classify(
        self,
        rgl: RealizedGainLoss,
        asset: Optional[Asset] = None,
    ) -> None:
        cat = rgl.asset_category_at_realization
        section = category_to_cz_section(cat.name)

        rgl.cz_tax_section = section  # type: ignore[attr-defined]

        # CZ has no Teilfreistellung — net = gross
        if rgl.gross_gain_loss_eur is not None:
            rgl.net_gain_loss_after_teilfreistellung_eur = rgl.gross_gain_loss_eur
        else:
            rgl.net_gain_loss_after_teilfreistellung_eur = None


# ---------------------------------------------------------------------------
# CzechTaxAggregator
# ---------------------------------------------------------------------------

class CzechTaxAggregator:
    """
    Builds ``CzTaxItem`` objects from core outputs, then aggregates
    them into CZ ``TaxResult`` sections.

    Every amount is converted to CZK **per-event** via ``CzCurrencyConverter``.
    Individual ``CzTaxItem``s (with full audit trail) are stored in
    ``TaxResult.country_result["items"]`` for downstream use (time test,
    WHT credit, JSON/XLSX export).

    §10/4 expenses: acquisition costs and trade commissions are already
    reflected in cost basis / net proceeds; additional external expenses
    directly attributable to a sale must be added manually.
    """

    def __init__(
        self,
        config: Optional[CzTaxConfig] = None,
        fx_converter: Optional[CzCurrencyConverter] = None,
    ):
        self.config = config or CzTaxConfig()
        self._fx = fx_converter

    def aggregate(
        self,
        realized_gains_losses: List[RealizedGainLoss],
        financial_events: List[FinancialEvent],
        asset_resolver: AssetResolver,
        tax_year: int,
        statement_of_funds_path: Optional[str] = None,
    ) -> TaxResult:
        TWO = Decimal("0.01")

        # --- Phase 0: replay the cash ledger, if the book has one ---
        # Must span every year on file, not the tax year alone: a dollar sold
        # this year may have arrived two years ago, as may the draw of a debt
        # repaid now. Needs an FX converter — without one the run is in
        # EUR-only mode and has no CZK rates to measure a gain against.
        currency_gains = None
        if statement_of_funds_path and self._fx is not None:
            currency_gains = compute_currency_gains(
                parse_statement_of_funds_csv(statement_of_funds_path),
                rate_lookup=rate_lookup_from_converter(self._fx),
                home_currency=self.config.home_currency,
                date_field=self.config.currency_movement_date,
            )

        # --- Phase 1: Build individual tax items with FX + WHT linking ---
        items, fx_records = build_tax_items(
            realized_gains_losses=realized_gains_losses,
            financial_events=financial_events,
            asset_resolver=asset_resolver,
            fx=self._fx,
            home_currency=self.config.home_currency,
            currency_gains=currency_gains,
            config=self.config,
            tax_year=tax_year,
        )

        # --- Phase 2: Apply time test (sets taxability fields in-place) ---
        evaluate_time_test(items, self.config, tax_year)

        # --- Phase 3: Apply annual exempt limit (after time test) ---
        has_fx = self._fx is not None
        annual_limit_proceeds = evaluate_annual_limit(
            items, self.config, has_fx, tax_year
        )

        # --- Phase 3b: §4/3 ZDP cap on time-test-exempt income (2025+) ---
        evaluate_exempt_income_cap(items, self.config, tax_year, has_fx)

        # --- Phase 4: Compute §10 loss offsetting ---
        netting = compute_loss_offsetting(items, has_fx)
        # The currency kind nets inside itself and floors at zero; its
        # exemption is a cliff on gross positive gains, so the threshold has to
        # be in place before compute_combined runs.
        netting.currency_exemption_enabled = (
            self.config.currency_occasional_exempt_enabled
        )
        netting.currency_exemption_threshold = (
            self.config.currency_occasional_exempt_limit_czk
        )
        netting.compute_combined()
        netting.annual_limit_eligible_proceeds = annual_limit_proceeds
        netting.annual_limit_threshold = self.config.annual_exempt_limit_czk
        # Not when a disposal has no CZK proceeds: the total is then unknown
        # and the limit was not granted (audit X02).
        # And only when the limit exempted something: a year whose every sale
        # passed the time test, or whose only open sale awaits its category
        # review (V14), was not helped by it, and the sale simulator warns
        # that crossing the limit makes such sales taxable (combined review
        # of 2026-12, finding 5).
        netting.annual_limit_applied = (
            self.config.annual_exempt_limit_enabled
            and annual_limit_proceeds <= self.config.annual_exempt_limit_czk
            and annual_limit_proceeds > ZERO
            and not missing_proceeds_disposals(items)
            and any(it.exempt_due_to_annual_limit for it in items)
        )
        netting.annual_limit_undeterminable = bool(
            self.config.annual_exempt_limit_enabled
            and has_fx
            and annual_limit_proceeds <= self.config.annual_exempt_limit_czk
            and missing_proceeds_disposals(items)
        )

        # --- Phase 5: Aggregate §8 income (dividends, interest) ---
        div_taxable = ZERO
        div_wht = ZERO
        div_count = 0
        int_taxable = ZERO
        int_wht = ZERO
        int_count = 0

        def _eur_wht_sum(records):
            # EUR mode: only EUR-denominated WHT can be summed (unit mismatch
            # otherwise) — mirrors the FTC guard.
            return sum(
                (
                    r.original_amount
                    for r in records
                    if r.original_amount is not None
                    and (r.original_currency or "EUR").upper() == "EUR"
                ),
                ZERO,
            )

        for it in items:
            if it.section == CzTaxSection.CZ_8_DIVIDENDS:
                if it.item_type == CzTaxItemType.OTHER:
                    # Unlinked WHT standalone item — count WHT only, not as
                    # income. A refund nothing could be linked to belongs to an
                    # earlier year and is left out (audit X05).
                    if is_unlinked_wht_refund(it):
                        continue
                    div_wht += it.total_wht_czk() if has_fx else sum(
                        (
                            # EUR mode: summing across currencies would mix
                            # units (USD 15 + EUR 10 ≠ "25 EUR") — count only
                            # EUR-denominated WHT, mirroring the FTC guard.
                            r.original_amount
                            for r in it.wht_records
                            if r.original_amount is not None
                            and (r.original_currency or "EUR").upper() == "EUR"
                        ),
                        ZERO,
                    )
                    continue
                div_count += 1
                if it.included_in_tax_base:
                    div_taxable += (it.amount_czk if has_fx else it.amount_eur) or ZERO
                    div_wht += it.total_wht_czk() if has_fx else sum(
                        (
                            # EUR mode: summing across currencies would mix
                            # units (USD 15 + EUR 10 ≠ "25 EUR") — count only
                            # EUR-denominated WHT, mirroring the FTC guard.
                            r.original_amount
                            for r in it.wht_records
                            if r.original_amount is not None
                            and (r.original_currency or "EUR").upper() == "EUR"
                        ),
                        ZERO,
                    )
            elif it.section == CzTaxSection.CZ_8_INTEREST:
                if it.item_type == CzTaxItemType.OTHER:
                    # Unlinked interest-style WHT — count WHT only, not income
                    # (and not a refund of an earlier year, audit X05).
                    if is_unlinked_wht_refund(it):
                        continue
                    int_wht += it.total_wht_czk() if has_fx else _eur_wht_sum(it.wht_records)
                    continue
                int_count += 1
                if it.included_in_tax_base:
                    int_taxable += (it.amount_czk if has_fx else it.amount_eur) or ZERO
                    int_wht += it.total_wht_czk() if has_fx else _eur_wht_sum(it.wht_records)

        cur = "CZK" if has_fx else "EUR"
        c = cur.lower()

        # --- Phase 6: Build TaxResult sections ---
        sections: Dict[str, TaxResultSection] = {}

        dividend_notes = [] if has_fx else ["no FX converter — amounts in EUR"]
        dividend_notes.extend(_income_kind_notes(items))
        sections["cz_8_dividends"] = TaxResultSection(
            section_key="cz_8_dividends",
            label=self.config.section_labels.get("cz_8_dividends", "§8 – Dividendy"),
            line_items={
                f"gross_dividends_{c}": div_taxable.quantize(TWO),
                f"wht_paid_{c}": div_wht.quantize(TWO),
                "item_count": Decimal(div_count),
            },
            notes=dividend_notes,
        )

        interest_notes = [] if has_fx else ["no FX converter — amounts in EUR"]
        # Margin/debit interest paid to the broker is excluded from §8 (no
        # expense deduction for individuals) — surface the excluded total so
        # the exclusion is auditable instead of silent.
        debit_interest_count = 0
        debit_interest_eur = ZERO
        for ev in financial_events:
            if getattr(ev, "event_type", None) == FinancialEventType.INTEREST_PAID_DEBIT:
                debit_interest_count += 1
                debit_interest_eur += ev.gross_amount_eur or ZERO
        if debit_interest_count:
            note = (
                f"{debit_interest_count} margin/debit interest charge(s) totalling "
                f"{debit_interest_eur.quantize(TWO)} EUR excluded — interest paid to "
                "the broker is not deductible from §8 income."
            )
            interest_notes.append(note)
            logger.info(note)

        sections["cz_8_interest"] = TaxResultSection(
            section_key="cz_8_interest",
            label=self.config.section_labels.get("cz_8_interest", "§8 – Úroky"),
            line_items={
                f"gross_interest_{c}": int_taxable.quantize(TWO),
                f"wht_paid_{c}": int_wht.quantize(TWO),
                "item_count": Decimal(int_count),
            },
            notes=interest_notes,
        )

        # --- Phase 5.5: Foreign tax credit (§38f ZDP) ---
        ftc_summary = evaluate_foreign_tax_credit(items, self.config, has_fx)

        # §10 netting summary (from loss_offsetting module)
        netting_items = netting.to_line_items(cur)
        cz10_notes = ["§10/4 expenses: acquisition costs, trade commissions and transaction taxes (e.g. stamp duty) are already reflected in cost basis / net proceeds per item; additional external expenses directly attributable to the sale (if any) must be added manually"]
        # The items themselves, so the note promises exactly the rows the
        # review page shows -- including a conversion traded last year and
        # settled in this one, which no event of this year brings in (V13).
        conversion_count = sum(
            1 for it in items
            if it.item_type is CzTaxItemType.CURRENCY_CONVERSION
        )
        # Conversions the cash ledger never saw (no TransactionID, or one the
        # Statement of Funds does not carry): their result is unknown, not the
        # nil of a conversion paid from borrowed currency (audit V11).
        unmatched = [] if currency_gains is None else [
            ev for ev in financial_events
            if isinstance(ev, CurrencyConversionEvent)
            and is_foreign_currency_disposal(ev, self.config.home_currency)
            and not currency_gains.for_transaction(ev.ibkr_transaction_id)
            and not currency_gains.drew_on_debt(ev.ibkr_transaction_id)
        ]
        if conversion_count:
            cz10_notes.append(self._currency_note(
                conversion_count, currency_gains, tax_year, netting,
                unmatched=unmatched,
            ))
            logger.warning(cz10_notes[-1])
        untrusted = (currency_gains.problems_for_year(tax_year)
                     if currency_gains is not None else [])
        if conversion_count and untrusted:
            # Its own section, so the run is counted as incomplete (V06/X28)
            # like the other cases that leave amounts out of the tax (V12).
            sections["currency_ledger_mismatch"] = TaxResultSection(
                section_key="currency_ledger_mismatch",
                label="Hotovostní kniha nesouhlasí se zůstatky IBKR",
                line_items={"item_count": Decimal(conversion_count)},
                notes=[
                    f"REVIEW REQUIRED — DO NOT FILE: the cash ledger does not "
                    f"replay to IBKR's own balances ({len(untrusted)} mismatch(es) "
                    f"up to this year, first: {untrusted[0]}), so none of the "
                    f"{conversion_count} currency conversion(s) of this year has "
                    "an FX result in the §10 base."
                ],
            )

        elif conversion_count and currency_gains is not None:
            # A trusted ledger can still leave a result unknown for want of a
            # rate. Unknown counts as zero in every total, so the run must not
            # be filed nor reused (combined review of 2026-12, finding 1).
            undetermined = currency_undetermined_section(
                currency_gains, tax_year, self.config.currency_recognition,
                datetime.date.today())
            if undetermined is not None:
                sections[undetermined.section_key] = undetermined

        sections["cz_10_summary"] = TaxResultSection(
            section_key="cz_10_summary",
            label="§10 ZDP – Souhrnný přehled",
            line_items=netting_items,
            notes=cz10_notes,
        )

        # --- Phase 7: Tax liability computation ---
        # Ahead of the §38f section, which reports per state what the
        # liability finally credited.
        liability = compute_tax_liability(
            taxable_dividends=div_taxable,
            taxable_interest=int_taxable,
            netting=netting,
            ftc_summary=ftc_summary,
            config=self.config,
            tax_year=tax_year,
            has_fx=has_fx,
        )

        # Foreign tax credit summary: the preliminary per-item caps and, per
        # state, the final credit after the §38f limits. The preliminary
        # per-state rows alone do not add up to the credit on the form, and
        # Příloha č. 3 is filled in state by state.
        ftc_items = ftc_summary.to_line_items(
            cur, credited_per_state=liability.per_state_credit)
        sections["cz_ftc_summary"] = TaxResultSection(
            section_key="cz_ftc_summary",
            label="§38f ZDP – Zápočet zahraniční daně (per-item caps)",
            line_items=ftc_items,
            notes=[
                "Per-item treaty/default cap applied (ftc_*_creditable, "
                "preliminary). ftc_<cc>_credited is what that state is finally "
                "credited after the §38f limits — the figure for its Příloha "
                "č. 3 sheet; those rows add up to final_creditable_ftc in the "
                "liability summary."
            ],
        )

        liability_items = liability.to_line_items(cur)
        sections["cz_tax_liability"] = TaxResultSection(
            section_key="cz_tax_liability",
            label="Daňová povinnost (§16 + §38f ZDP)",
            line_items=liability_items,
            notes=liability.limitation_notes,
        )
        unconverted = fx_conversion_failed_section(items) if has_fx else None
        if unconverted is not None:
            sections[unconverted.section_key] = unconverted
            # Next to the figure it makes wrong, not only on the review page.
            liability.limitation_notes.append(unconverted.notes[0])

        # --- Phase 8: Form mapping (DAP-oriented output) ---
        form_mapping = build_form_mapping(
            liability=liability,
            netting=netting,
            ftc_summary=ftc_summary,
            taxable_dividends=div_taxable,
            taxable_interest=int_taxable,
            currency=cur,
            items=items,
            tax_year=tax_year,
            config=self.config,
        )

        return TaxResult(
            country_code="cz",
            tax_year=tax_year,
            sections=sections,
            country_result={
                "items": items,
                "netting": netting,
                "ftc_summary": ftc_summary,
                "liability": liability,
                "form_mapping": form_mapping,
                "fx_conversion_records": fx_records,
                "fx_policy": self.config.fx_policy,
                "currency": cur,
                "currency_gains": currency_gains,
            },
        )

    def _currency_note(self, conversion_count, currency_gains, tax_year,
                       netting=None, today=None, unmatched=()) -> str:
        """The §10 currency line of the review page.

        Says what the outcome IS, not what the question was. "REVIEW REQUIRED"
        is reserved for what genuinely still needs a human: no ledger, a ledger
        that does not reconcile, a gain that could not be determined, or the
        disputed result of repaying borrowed currency.
        """
        if currency_gains is None:
            return (
                f"REVIEW REQUIRED: {conversion_count} currency conversion(s) found — "
                "FX gains are NOT computed: this book has no Statement of Funds, "
                "the only statement carrying the cash balances a currency FIFO "
                "needs. Each conversion is listed as a CURRENCY_CONVERSION item "
                "with the amount disposed of and its CZK volume at the day's rate. "
                "Download the Statement of Funds slot to have the gains computed."
            )
        problems = currency_gains.problems_for_year(tax_year)
        if problems:
            # None of its figures enters the base (audit V12) -- and the gains
            # left out may be taxable, so the result must not be filed.
            return (
                f"REVIEW REQUIRED — DO NOT FILE: {conversion_count} currency "
                f"conversion(s) found, "
                f"but the cash ledger does not replay to IBKR's own balances "
                f"({len(problems)} mismatch(es), first: "
                f"{problems[0]}). No FX gain from it can be "
                "trusted — a dropped, duplicated or misordered row is exactly what "
                "makes a currency FIFO silently wrong — so none of them is in the "
                "§10 base. Fix the Statement of Funds, or assess manually."
            )

        active = self.config.currency_recognition
        broad = currency_gains.total(CzCurrencyRecognition.BROAD, tax_year)
        short_fx = currency_gains.short_fx_total(tax_year)
        undetermined = currency_gains.undetermined(tax_year)
        fx = getattr(netting, "currency", None) if netting else None

        parts = [
            f"§10 currency exchange: {conversion_count} conversion(s), gains "
            f"{(fx.gains if fx else ZERO):+.2f} CZK against losses "
            f"{(fx.losses if fx else ZERO):.2f}, net "
            f"{(fx.raw_net if fx else ZERO):+.2f} CZK, from a FIFO over cash "
            f"(Statement of Funds) on the settlement date."
        ]
        if fx is not None and fx.exempt_occasional:
            parts.append(
                f"EXEMPT: the sum of POSITIVE gains ({fx.gains:.2f}) did not "
                f"exceed {fx.exemption_threshold:.2f} CZK, so nothing enters the "
                "base. Note the threshold is tested on gross gains — not on the "
                "net result and not on the volume converted — and losses neither "
                "lower the amount tested nor earn the exemption."
            )
        elif fx is not None and fx.unutilized_loss > ZERO:
            parts.append(
                f"Into the base: 0 CZK. The net loss of {fx.unutilized_loss:.2f} "
                "is disregarded under §10 odst. 4 — it does not reduce securities "
                "or any other kind, and does not carry to another year."
            )
        elif fx is not None:
            parts.append(f"Into the base: {fx.net_taxable:.2f} CZK.")

        parts.append(
            f"Recognition: {active.value} (losses net against gains inside the "
            f"kind, §10 odst. 5). For comparison the broad reading gives "
            f"{broad:+.2f} CZK."
        )
        if short_fx != ZERO:
            parts.append(
                f"REVIEW REQUIRED: repaying borrowed currency realised "
                f"{short_fx:+.2f} CZK. It is reported apart and NOT in the §10 "
                "base, and never netted against the gains above — §10 covers "
                "exchanging one's own money, not repaying a foreign-currency "
                "debt, and the treatment for an individual is unsettled."
            )
        parts.extend(_undetermined_parts(undetermined,
                                         today or datetime.date.today()))
        if unmatched:
            listed = ", ".join(
                f"{ev.event_date} (transaction {ev.ibkr_transaction_id or 'none'})"
                for ev in unmatched)
            parts.append(
                f"REVIEW REQUIRED: {len(unmatched)} conversion(s) are not in the "
                f"cash ledger at all — {listed}: no TransactionID, or one the "
                "Statement of Funds does not carry. Their FX result is unknown, "
                "not zero, and is not in the base."
            )
        parts.append(
            "Not carved out automatically: FX on a demonstrably regulated "
            "European market would need its own classification and cannot be "
            "told from these statements."
        )
        if tax_year >= 2026:
            parts.append(
                "For 2026, amendment 360/2025 Sb. left the §10 letter references "
                "in odst. 4-5 inconsistent with the new q/r — check the letter "
                "before citing it on the form."
            )
        return " ".join(parts)


def _income_kind_notes(items) -> List[str]:
    """Review notes for the §8 rows whose treatment is the advisor's call
    (audit V24/V25) or that were taken out of §8 (X25)."""
    def count(kind):
        return sum(1 for it in items if getattr(it, "income_kind", None) == kind)

    notes = []
    if count("payment_in_lieu"):
        notes.append(
            f"REVIEW REQUIRED: {count('payment_in_lieu')} substitute dividend(s) "
            "(Payment In Lieu) are counted as §8 dividends with the issuer's "
            "country and a foreign tax credit. Whether a payment in lieu is §8 "
            "income and creditable is a question for the tax advisor."
        )
    if count("return_of_capital"):
        notes.append(
            f"REVIEW REQUIRED: {count('return_of_capital')} payment(s) IBKR marks "
            "as Return of Capital are counted as §8 dividends (conservative); "
            "the acquisition cost is not reduced. Whether to reduce it instead "
            "is a question for the tax advisor."
        )
    if count("payment_in_lieu_debit"):
        notes.append(
            f"REVIEW REQUIRED: {count('payment_in_lieu_debit')} substitute "
            "dividend(s) CHARGED to a short position are not negative §8 income "
            "and are left out of the dividends; assess them as a cost of the "
            "short sale by hand."
        )
    return notes


def fx_conversion_failed_section(items) -> Optional[TaxResultSection]:
    """A blocking review section for items with no CZK amount, or None.

    An item whose foreign→CZK conversion failed is pending review and kept
    "in the base" -- but with no CZK figure, so every total counts it as
    zero (audit X24). The tax then looks computed while income is missing
    from it: it is understated, and nothing said not to file it.

    Currency conversions are left out: their unknown results have a blocking
    section of their own (``currency_undetermined_section``). So is a refund
    of withholding tax that nothing in the year links to: it is in no figure
    of the year (audit X05), so its missing CZK amount understates nothing.
    """
    failed = [it for it in items
              if getattr(it, "fx_conversion_failed", False)
              and it.item_type is not CzTaxItemType.CURRENCY_CONVERSION
              and not is_unlinked_wht_refund(it)]
    if not failed:
        return None
    listed = "; ".join(
        f"{it.asset_symbol or it.asset_description or '?'}"
        f" {it.item_type.name.lower()} on {it.event_date or '?'}"
        + (f" ({it.original_amount} {it.original_currency})"
           if it.original_amount is not None and it.original_currency else "")
        for it in failed
    )
    note = (
        f"REVIEW REQUIRED — DO NOT FILE: {len(failed)} item(s) could not be "
        f"converted to CZK (no ČNB rate) — {listed}. They are pending review, "
        "but with no CZK amount every total counts them as ZERO, so the tax base "
        "and the tax are understated. Re-run once the rates are available, or "
        "convert these items by hand."
    )
    return TaxResultSection(
        section_key="fx_conversion_failed",
        label="Položky bez přepočtu na Kč",
        line_items={"item_count": Decimal(len(failed))},
        notes=[note],
    )


def currency_undetermined_section(currency_gains, tax_year: int, recognition,
                                  today: datetime.date
                                  ) -> Optional[TaxResultSection]:
    """A blocking section for §10 currency results that could not be stated.

    A result with no rate behind it -- the day's ČNB rate could not be had
    (ČNB unreachable or no rate), or a consumed layer has no acquisition
    rate -- is not zero, yet every total counts it as zero: the §10 base is
    understated. Only results the active reading counts are blocking, and
    not those that merely await a rate ČNB has not published yet: the year
    is then still open and a re-run settles them by itself.
    """
    blocking = [r for r in currency_gains.undetermined(tax_year)
                if r.recognised_under(recognition)
                and not r.awaits_future_rate(today)]
    if not blocking:
        return None
    days = sorted({str(r.realisation.on) for r in blocking
                   if r.lacks_movement_rate and r.realisation.on})
    no_layer = sum(1 for r in blocking if r.lacks_layer_rate)
    causes = []
    if days:
        causes.append(f"no ČNB rate could be had for {', '.join(days)} "
                      "(ČNB unreachable or no rate published)")
    if no_layer:
        causes.append(f"{no_layer} consume currency with no acquisition rate "
                      "(e.g. an opening balance with no history)")
    note = (
        f"REVIEW REQUIRED — DO NOT FILE: {len(blocking)} §10 currency "
        f"result(s) could not be determined — {'; '.join(causes)}. They are "
        "not zero, but every total counts them as zero, so the §10 base may be "
        "understated. Re-run once the rates are available, or assess by hand."
    )
    return TaxResultSection(
        section_key="currency_result_undetermined",
        label="Kurzové rozdíly bez kurzu",
        line_items={"item_count": Decimal(len(blocking))},
        notes=[note],
    )


# ---------------------------------------------------------------------------
# CzechOutputRenderer
# ---------------------------------------------------------------------------

def _undetermined_parts(undetermined, today) -> List[str]:
    """The §10 note's account of FX results that could not be stated, by cause.

    The causes call for different actions, so they are not lumped together:
    a settlement date after *today* has no ČNB rate yet and resolves itself
    on a re-run; a past day without a rate, or a consumed layer without an
    acquisition rate, needs a human. None of them is zero.
    """
    waiting = [r for r in undetermined if r.awaits_future_rate(today)]
    rest = [r for r in undetermined if not r.awaits_future_rate(today)]
    no_layer_rate = [r for r in rest if r.lacks_layer_rate]
    no_day_rate = [r for r in rest
                   if r.lacks_movement_rate and not r.lacks_layer_rate]
    parts: List[str] = []
    if waiting:
        latest = max(r.realisation.on for r in waiting)
        parts.append(
            f"NOT YET DETERMINABLE: {len(waiting)} realisation(s) settle after "
            f"today (latest {latest}), so ČNB has not published those rates "
            f"yet — they are not zero; re-run the calculation after {latest} "
            "(ČNB publishes around 14:30)."
        )
    if no_layer_rate:
        parts.append(
            f"REVIEW REQUIRED: {len(no_layer_rate)} realisation(s) consume "
            "currency with no acquisition rate (e.g. an opening balance with "
            "no history behind it; for a repaid debt, no rate for the day it "
            "was drawn) — those are not zero."
        )
    if no_day_rate:
        days = sorted({str(r.realisation.on) for r in no_day_rate
                       if r.realisation.on})
        parts.append(
            f"REVIEW REQUIRED: {len(no_day_rate)} realisation(s) have no ČNB "
            f"rate for their own date ({', '.join(days)}): ČNB could not be "
            "reached or has no rate — those are not zero; re-run when the "
            "rates are available."
        )
    return parts


class CzechOutputRenderer:
    """
    Renders a CZ ``TaxResult`` to the console (simple section dump).

    File outputs live in ``src/countries/cz/exporters/`` (JSON, XLSX, PDF).
    """

    def render_console(
        self,
        tax_result: TaxResult,
        realized_gains_losses: List[RealizedGainLoss],
        financial_events: List[FinancialEvent],
        asset_resolver: AssetResolver,
    ) -> None:
        cr = tax_result.country_result or {}
        cur = cr.get("currency", "EUR")
        policy = cr.get("fx_policy")
        policy_desc = f" | FX: {policy.source} / {policy.mode.name.lower()}" if policy else ""

        print(f"\n--- Přehled pro daňové přiznání ČR za rok {tax_result.tax_year}{policy_desc} ---")
        print(f"--- Částky v {cur} ---\n")

        for key, section in tax_result.sections.items():
            print(f"  {section.label}")
            for item_key, value in section.line_items.items():
                print(f"    {item_key}: {value}")
            for note in section.notes:
                print(f"    ⚠ {note}")
            print()

        fx_records = cr.get("fx_conversion_records", [])
        if fx_records:
            print(f"  FX konverzí provedeno: {len(fx_records)}")

        print("--- Konec přehledu ---\n")

    def render_pdf(
        self,
        tax_result: TaxResult,
        realized_gains_losses: List[RealizedGainLoss],
        financial_events: List[FinancialEvent],
        asset_resolver: AssetResolver,
        output_path: str,
    ) -> None:
        logger.warning(
            f"CZ PDF report generation is not implemented yet. "
            f"Output path '{output_path}' ignored."
        )


# ---------------------------------------------------------------------------
# CzechTaxPlugin
# ---------------------------------------------------------------------------

class CzechTaxPlugin:
    """
    Czech Republic tax plugin implementing the ``TaxPlugin`` Protocol.

    Usage::

        plugin = CzechTaxPlugin()
        classifier = plugin.get_tax_classifier()
        aggregator = plugin.get_tax_aggregator()
        renderer  = plugin.get_output_renderer()

    To enable CZK conversion, supply an ``ExchangeRateProvider``
    (typically ``CNBExchangeRateProvider``) or let the plugin
    create one from the configured ``fx_policy.source``::

        from src.utils.fx_provider_factory import create_fx_provider
        provider = create_fx_provider("cnb")
        plugin = CzechTaxPlugin(fx_provider=provider)
    """

    def __init__(
        self,
        config: Optional[CzTaxConfig] = None,
        fx_provider: Optional[ExchangeRateProvider] = None,
        **kwargs,
    ):
        self._config = config or CzTaxConfig()
        self._fx_provider = fx_provider
        # Accept and ignore unknown kwargs for registry compatibility
        if kwargs:
            logger.debug(f"CzechTaxPlugin ignoring unknown kwargs: {list(kwargs.keys())}")

    @property
    def country_code(self) -> str:
        return "cz"

    @property
    def config(self) -> CzTaxConfig:
        return self._config

    def get_tax_classifier(self) -> CzechTaxClassifier:
        return CzechTaxClassifier(config=self._config)

    def get_merger_policy(self) -> CzMergerPolicy:
        """Czech §23b/§23c regimes, as recorded per merger event."""
        return CzMergerPolicy()

    # The Czech result names every corporate action the engine could not apply
    # (aggregation_service.unapplied_corporate_actions_section) and marks a
    # sale from a placeholder lot for review. That is what allows the engine to
    # keep such a run alive with zero-cost placeholder lots instead of stopping
    # at the first sale of shares it has no lot for.
    reports_unapplied_corporate_actions = True

    def get_tax_aggregator(self) -> CzechTaxAggregator:
        fx_converter: Optional[CzCurrencyConverter] = None
        if self._fx_provider is not None:
            fx_converter = CzCurrencyConverter(
                provider=self._fx_provider,
                policy=self._config.fx_policy,
            )
        return CzechTaxAggregator(config=self._config, fx_converter=fx_converter)

    def get_output_renderer(self) -> CzechOutputRenderer:
        return CzechOutputRenderer()
