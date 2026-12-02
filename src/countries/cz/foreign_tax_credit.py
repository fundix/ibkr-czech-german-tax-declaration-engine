# src/countries/cz/foreign_tax_credit.py
"""
Czech preliminary foreign tax credit evaluator (§38f ZDP).

Computes a **preliminary** (per-item) foreign tax credit for §8 income
items (dividends, interest) that have linked withholding-tax records.

"Preliminary" means:
- The credit is capped per-item at ``cap_rate × gross_income_czk``.
- The final §38f credit on the full Czech tax return may be further
  limited by the overall Czech tax liability on foreign income, which
  requires the full DAP computation (not yet implemented).
- This module produces the *maximum* credit that CAN be claimed,
  subject to the per-item / per-country cap.

Key design:
- ``cap_rate`` per country comes from ``CzTaxConfig.country_credit_caps``
  (treaty-based), falling back to ``default_max_credit_rate``.
- Each item gets a ``CzForeignTaxCreditRecord`` attached.
- A ``CzForeignTaxCreditSummary`` aggregates totals + per-country breakdown.
- Items without ``source_country`` are marked ``PENDING_MANUAL_REVIEW``.
- Items without linked WHT get a zero-credit record (no crash).

Run AFTER item building and time-test / annual-limit evaluation.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Dict, List, Optional

from src.countries.cz.config import CzTaxConfig
from src.countries.cz.enums import CzTaxSection
from src.countries.cz.tax_items import CzTaxItem, CzTaxItemType, CzTaxReviewStatus

logger = logging.getLogger(__name__)

ZERO = Decimal(0)
TWO = Decimal("0.01")

# Item types eligible for foreign tax credit analysis
_FTC_ELIGIBLE_TYPES = {
    CzTaxItemType.DIVIDEND,
    CzTaxItemType.FUND_DISTRIBUTION,
    CzTaxItemType.INTEREST,
}

# FTC income categories — a breakdown of the credit by kind of income. They do
# not decide which tax base an item belongs to: dividends and interest are
# both foreign §8 income, and the §16a election moves all of it into the
# separate base together (§8 odst. 8 ZDP), so the liability layer credits
# against whole per-state totals in either scenario.
CATEGORY_DIVIDEND = "dividend"
CATEGORY_INTEREST = "interest"
_INTEREST_ITEM_TYPES = {CzTaxItemType.INTEREST}


def _ftc_category(item_type: "CzTaxItemType") -> str:
    return CATEGORY_INTEREST if item_type in _INTEREST_ITEM_TYPES else CATEGORY_DIVIDEND


# ---------------------------------------------------------------------------
# Per-item credit record
# ---------------------------------------------------------------------------

@dataclass
class CzForeignTaxCreditRecord:
    """Preliminary foreign tax credit computation for one income item."""

    source_event_id: str
    source_country: Optional[str]
    gross_income_czk: Decimal
    foreign_tax_paid_czk: Decimal

    # Cap computation
    configured_cap_rate: Decimal
    max_creditable_czk: Decimal       # cap_rate × gross_income_czk
    actual_creditable_czk: Decimal    # min(paid, max_creditable)
    non_creditable_czk: Decimal       # paid - actual_creditable
    # True when no treaty rate is configured for this country and the generic
    # default was applied. The default happens to equal several real treaty
    # caps, so a display that just prints the number cannot be distinguished
    # from a verified one — and a treaty that is actually LOWER means the
    # credit here is too generous.
    cap_rate_defaulted: bool = False

    # Income category ("dividend" | "interest") — a breakdown only; both kinds
    # share one tax base in either scenario of the liability layer.
    category: str = CATEGORY_DIVIDEND
    review_status: str = "RESOLVED"
    review_note: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source_event_id": self.source_event_id,
            "source_country": self.source_country,
            "gross_income_czk": str(self.gross_income_czk),
            "foreign_tax_paid_czk": str(self.foreign_tax_paid_czk),
            "configured_cap_rate": str(self.configured_cap_rate),
            "cap_rate_defaulted": self.cap_rate_defaulted,
            "max_creditable_czk": str(self.max_creditable_czk),
            "actual_creditable_czk": str(self.actual_creditable_czk),
            "non_creditable_czk": str(self.non_creditable_czk),
            "category": self.category,
            "review_status": self.review_status,
            "review_note": self.review_note,
        }


# ---------------------------------------------------------------------------
# Per-country aggregate
# ---------------------------------------------------------------------------

@dataclass
class CzCountryCreditAggregate:
    """Aggregated FTC figures for one source country."""
    country: str
    gross_income_czk: Decimal = ZERO
    foreign_tax_paid_czk: Decimal = ZERO
    creditable_czk: Decimal = ZERO
    non_creditable_czk: Decimal = ZERO
    item_count: int = 0
    # Per-category split (dividend vs interest) of the figures above. The
    # §38f/8 per-state cap works on the state's total, never on one category.
    dividend_gross_income_czk: Decimal = ZERO
    dividend_creditable_czk: Decimal = ZERO
    interest_gross_income_czk: Decimal = ZERO
    interest_creditable_czk: Decimal = ZERO


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------

@dataclass
class CzForeignTaxCreditSummary:
    """Aggregate foreign tax credit summary across all eligible items."""

    foreign_tax_paid_total_czk: Decimal = ZERO
    foreign_tax_creditable_total_czk: Decimal = ZERO
    foreign_tax_non_creditable_total_czk: Decimal = ZERO
    foreign_income_total_czk: Decimal = ZERO
    pending_review_total_czk: Decimal = ZERO
    pending_review_count: int = 0
    item_count: int = 0

    # Per-category totals (dividend vs interest); they add up to the totals
    # above and are a breakdown only.
    dividend_income_total_czk: Decimal = ZERO
    dividend_creditable_total_czk: Decimal = ZERO
    interest_income_total_czk: Decimal = ZERO
    interest_creditable_total_czk: Decimal = ZERO

    per_country: Dict[str, CzCountryCreditAggregate] = field(default_factory=dict)
    records: List[CzForeignTaxCreditRecord] = field(default_factory=list)

    def to_line_items(
        self,
        currency: str,
        credited_per_state: Optional[Dict[str, Decimal]] = None,
    ) -> Dict[str, Decimal]:
        """Summary rows, with a breakdown per source state.

        ``credited_per_state`` is what each state was FINALLY credited once
        the §38f limits were applied (``CzTaxLiabilitySummary.per_state_credit``)
        — the figure that state's own Příloha č. 3 sheet carries. When given,
        every state gets a ``ftc_<cc>_credited`` row beside its preliminary
        ``ftc_<cc>_creditable`` (the per-item treaty caps added up); a state
        missing from the mapping was credited nothing and says so with a zero.
        The credited rows add up to the liability's final credit, which the
        creditable ones need not. Without the mapping only the preliminary
        rows can be written.
        """
        c = currency.lower()
        d: Dict[str, Decimal] = {
            f"ftc_foreign_income_total_{c}": self.foreign_income_total_czk.quantize(TWO),
            f"ftc_foreign_tax_paid_{c}": self.foreign_tax_paid_total_czk.quantize(TWO),
            f"ftc_creditable_{c}": self.foreign_tax_creditable_total_czk.quantize(TWO),
            f"ftc_non_creditable_{c}": self.foreign_tax_non_creditable_total_czk.quantize(TWO),
            f"ftc_pending_review_{c}": self.pending_review_total_czk.quantize(TWO),
            "ftc_item_count": Decimal(self.item_count),
            "ftc_pending_count": Decimal(self.pending_review_count),
        }
        # Per-country breakdown
        for code, agg in sorted(self.per_country.items()):
            d[f"ftc_{code.lower()}_paid_{c}"] = agg.foreign_tax_paid_czk.quantize(TWO)
            d[f"ftc_{code.lower()}_creditable_{c}"] = agg.creditable_czk.quantize(TWO)
            if credited_per_state is not None:
                d[f"ftc_{code.lower()}_credited_{c}"] = credited_per_state.get(
                    code, ZERO
                ).quantize(TWO)
            d[f"ftc_{code.lower()}_non_creditable_{c}"] = agg.non_creditable_czk.quantize(TWO)
        return d


# ---------------------------------------------------------------------------
# Evaluator
# ---------------------------------------------------------------------------

def evaluate_foreign_tax_credit(
    items: List[CzTaxItem],
    config: CzTaxConfig,
    has_fx: bool,
) -> CzForeignTaxCreditSummary:
    """
    Compute preliminary foreign tax credit for eligible §8 income items.

    Attaches a ``CzForeignTaxCreditRecord`` to each eligible item
    as ``item.ftc_record`` (dynamic attribute).

    Returns a ``CzForeignTaxCreditSummary`` with totals and per-country
    breakdown.
    """
    summary = CzForeignTaxCreditSummary()

    if not config.foreign_tax_credit_enabled:
        return summary

    for it in items:
        if it.item_type not in _FTC_ELIGIBLE_TYPES:
            continue
        if not it.included_in_tax_base:
            continue

        summary.item_count += 1

        gross = (it.amount_czk if has_fx else it.amount_eur) or ZERO
        skipped_foreign_wht = False
        if has_fx:
            wht_paid = it.total_wht_czk()
        else:
            # No FX converter: gross is in EUR. Only WHT already denominated in EUR
            # can be capped against a EUR gross; summing a foreign-currency WHT here
            # would compare e.g. USD against a EUR cap (unit mismatch). Include only
            # EUR WHT and flag the item if any foreign-currency WHT had to be skipped.
            wht_paid = sum(
                (
                    r.original_amount
                    for r in it.wht_records
                    if r.original_amount is not None
                    and (r.original_currency or "EUR").upper() == "EUR"
                ),
                ZERO,
            )
            skipped_foreign_wht = any(
                r.original_amount is not None
                and (r.original_currency or "EUR").upper() != "EUR"
                for r in it.wht_records
            )

        # Source country: the income event's own IssuerCountryCode first, then
        # the first WHT record. WHT alone is not enough — a payer that withheld
        # nothing still has a source state, and pooling those into UNKNOWN also
        # costs them their treaty cap rate.
        source_country: Optional[str] = None
        if it.source_country:
            source_country = it.source_country.upper()
        else:
            for r in it.wht_records:
                if r.source_country:
                    source_country = r.source_country.upper()
                    break

        # Determine cap rate. Whether it came from a verified treaty entry or
        # from the generic default is recorded: the default equals several real
        # caps, so the number alone cannot tell a reader which it was — and a
        # country whose actual treaty is lower gets too much credit here.
        cap_rate_defaulted = not (
            source_country and source_country in config.country_credit_caps
        )
        cap_rate = (config.default_max_credit_rate if cap_rate_defaulted
                    else config.country_credit_caps[source_country])
        # Interest has a treaty article of its own (čl. 11), and its rate is
        # often lower than the dividend one — for Ireland it is nil (audit
        # X26). A state whose interest rate has been read gets that cap.
        is_interest = it.item_type in _INTEREST_ITEM_TYPES
        interest_cap_verified = bool(
            is_interest and source_country
            and source_country in config.country_interest_credit_caps
        )
        if interest_cap_verified:
            cap_rate = config.country_interest_credit_caps[source_country]
            cap_rate_defaulted = False

        # Compute cap. Negative gross income (a reversal/correction) bears no
        # Czech tax, so it can never support a credit — clamp to zero rather
        # than taking the absolute value.
        max_creditable = (max(gross, ZERO) * cap_rate).quantize(TWO)
        # Net WHT paid can be negative when refunds exceed charges on this
        # item (data anomaly) — a credit can never be negative, so floor at 0.
        # The invariant paid = creditable + non_creditable is preserved.
        actual_creditable = min(max(wht_paid, ZERO), max_creditable)
        non_creditable = wht_paid - actual_creditable

        # Review status
        review_status = "RESOLVED"
        review_note: Optional[str] = None

        if not source_country and wht_paid > ZERO:
            review_status = "PENDING_MANUAL_REVIEW"
            review_note = (
                "Missing source_country on WHT record — "
                "default cap rate applied; manual verification needed"
            )
            summary.pending_review_count += 1
            summary.pending_review_total_czk += wht_paid
        elif is_interest and not interest_cap_verified and wht_paid > ZERO:
            # Tax withheld on interest by a state whose interest rate is not
            # in the table: the dividend cap is applied, which can be too
            # generous (owner's choice of 2026-12-02: keep it, but review).
            review_status = "PENDING_MANUAL_REVIEW"
            review_note = (
                f"Daň sražená z úroků ({source_country}): sazba smlouvy pro "
                f"úroky (čl. 11) není v tabulce ověřena, k zápočtu je použit "
                f"strop pro dividendy {cap_rate * 100:.0f} %. U úroků bývá "
                f"sazba nižší nebo nulová — ověřte smlouvu; co smlouva "
                f"nepřipouští, se nezapočítává a vymáhá se ve státě zdroje."
            )
            summary.pending_review_count += 1
            summary.pending_review_total_czk += wht_paid

        if wht_paid == ZERO:
            review_note = "No linked WHT — zero credit"

        if skipped_foreign_wht:
            review_status = "PENDING_MANUAL_REVIEW"
            review_note = (
                (review_note + "; " if review_note else "")
                + "Foreign-currency WHT excluded from EUR-mode credit cap "
                "(no FX converter) — manual review required"
            )

        category = _ftc_category(it.item_type)

        record = CzForeignTaxCreditRecord(
            source_event_id=str(it.source_event_id),
            source_country=source_country,
            gross_income_czk=gross,
            foreign_tax_paid_czk=wht_paid,
            configured_cap_rate=cap_rate,
            cap_rate_defaulted=cap_rate_defaulted,
            max_creditable_czk=max_creditable,
            actual_creditable_czk=actual_creditable,
            non_creditable_czk=non_creditable,
            category=category,
            review_status=review_status,
            review_note=review_note,
        )

        # Attach to item as dynamic attribute
        it.ftc_record = record  # type: ignore[attr-defined]

        # Escalate onto the item itself. Every review surface — the web review
        # page, the MCP pending-items tool, the JSON export, the form-mapping
        # warning count, the PDF pending block — filters on
        # item.tax_review_status, so a status left only on the record was
        # invisible everywhere except one XLSX column. Both branches above can
        # raise it: a missing source country, and a foreign-currency WHT that
        # EUR mode had to drop from the cap.
        if review_status == "PENDING_MANUAL_REVIEW":
            it.tax_review_status = CzTaxReviewStatus.PENDING_MANUAL_REVIEW
            if review_note and review_note not in (it.tax_review_note or ""):
                it.tax_review_note = (
                    f"{it.tax_review_note}; {review_note}"
                    if it.tax_review_note else review_note
                )

        # Update summary
        summary.records.append(record)
        summary.foreign_income_total_czk += gross
        summary.foreign_tax_paid_total_czk += wht_paid
        summary.foreign_tax_creditable_total_czk += actual_creditable
        summary.foreign_tax_non_creditable_total_czk += non_creditable

        # Per-category totals
        if category == CATEGORY_INTEREST:
            summary.interest_income_total_czk += gross
            summary.interest_creditable_total_czk += actual_creditable
        else:
            summary.dividend_income_total_czk += gross
            summary.dividend_creditable_total_czk += actual_creditable

        # Per-country aggregate
        country_key = source_country or "UNKNOWN"
        if country_key not in summary.per_country:
            summary.per_country[country_key] = CzCountryCreditAggregate(country=country_key)
        agg = summary.per_country[country_key]
        agg.gross_income_czk += gross
        agg.foreign_tax_paid_czk += wht_paid
        agg.creditable_czk += actual_creditable
        agg.non_creditable_czk += non_creditable
        agg.item_count += 1
        if category == CATEGORY_INTEREST:
            agg.interest_gross_income_czk += gross
            agg.interest_creditable_czk += actual_creditable
        else:
            agg.dividend_gross_income_czk += gross
            agg.dividend_creditable_czk += actual_creditable

    return summary
