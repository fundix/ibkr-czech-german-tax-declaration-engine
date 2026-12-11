# src/countries/cz/fx_mode_compare.py
"""
Side-by-side comparison of the two legal CZ FX conversion modes.

A taxpayer who does not keep accounting books may choose, for the WHOLE
tax year, either daily ČNB rates or the GFŘ uniform rate (§38/1 ZDP).
Both are legal; they generally yield different tax. This module compares
the final liability computed under each mode so the preparer can pick the
cheaper one.

Caveats surfaced in the output:
- One mode must be applied to ALL foreign-currency amounts of the year —
  no cherry-picking per transaction.
- Disposal legs are converted from their EUR-enriched amounts (daily ECB
  leg from the core pipeline x uniform/daily EUR->CZK), so the uniform
  figures for §10 carry a triangulation approximation until per-leg
  original-currency amounts exist (see M17/M18 in docs/future-work.md).
  Income and WHT convert directly from the original currency (exact).
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import List, Optional

from src.countries.base import TaxResult
from src.countries.cz.review_flags import do_not_file_sections

_LIABILITY_SECTION = "cz_tax_liability"
_FINAL_LINE = "final_czech_tax_after_credit_czk"


# Blocking sections that mean amounts are MISSING from a result's tax --
# not wrong in a way both sides share, but absent from one side. Comparing
# such a tax with another says nothing about which choice is cheaper
# (audit V06): either side can come out lower for that reason alone.
INCOMPLETE_SECTION_KEYS = ("fx_conversion_failed", "trades_without_eur_value",
                           "currency_ledger_mismatch", "currency_result_undetermined")

INCOMPLETE_VERDICT_CS = (
    "Verdikt se nevydává: v některé variantě chybí kurz a část částek v dani "
    "není (viz kontrolu výsledku). Přepočítejte, až budou kurzy dostupné."
)


BLOCKED_VERDICT_CS = (
    "Verdikt se nevydává: výsledek některé varianty se nesmí podat "
    "(NEPODÁVAT — viz kontrolu výsledku: nesoulad pozic, neprovedená korporátní "
    "akce, opce uzavřená za nulu …). Rozdíl daní může plynout právě z vadné "
    "položky. Nejdřív vyřešte blokující položky a přepočítejte."
)


def is_incomplete(result: Optional[TaxResult]) -> bool:
    """True when amounts are missing from *result*'s tax for want of a rate."""
    sections = getattr(result, "sections", None) or {}
    return any(key in sections for key in INCOMPLETE_SECTION_KEYS)


def is_blocked(result: Optional[TaxResult]) -> bool:
    """True when any section of *result* says it must not be filed.

    Wider than ``is_incomplete``: a year-end positions mismatch, an unapplied
    corporate action or an option closed at zero leave a figure wrong rather
    than missing, and the cheaper choice may come from that very figure
    (combined review of 2026-12, finding 2).
    """
    sections = getattr(result, "sections", None) or {}
    return bool(do_not_file_sections(sections))


def _liability_line(result: TaxResult, line: str) -> Optional[Decimal]:
    section = result.sections.get(_LIABILITY_SECTION)
    if section is None:
        return None
    value = section.line_items.get(line)
    return Decimal(value) if value is not None else None


_SEP_RECOMMENDED_LINE = "sep_recommended_separate"
_SEP_TOTAL_LINE = "sep_total_tax_czk"


def uses_separate_base(result: Optional[TaxResult]) -> bool:
    """True when *result* recommends the §16a separate base for foreign §8
    income (strictly cheaper by more than rounding)."""
    if result is None:
        return False
    return (_liability_line(result, _SEP_RECOMMENDED_LINE) == Decimal(1)
            and _liability_line(result, _SEP_TOTAL_LINE) is not None)


def recommended_final_tax(result: Optional[TaxResult]) -> Optional[Decimal]:
    """The tax *result* recommends paying: the §16a separate-base total when
    that is recommended, else the general-base tax after the credit.

    Every "which choice is cheaper" verdict ranks by this figure (audit V18):
    a choice that is dearer in the general base can still be the cheapest
    once its own §16a election is taken into account.
    """
    if result is None:
        return None
    if uses_separate_base(result):
        return _liability_line(result, _SEP_TOTAL_LINE)
    return _liability_line(result, _FINAL_LINE)


@dataclass
class CzFxModeComparison:
    """Final-liability comparison of DAILY vs UNIFORM FX modes."""

    daily: TaxResult
    uniform: TaxResult

    @property
    def daily_final_tax(self) -> Optional[Decimal]:
        return _liability_line(self.daily, _FINAL_LINE)

    @property
    def uniform_final_tax(self) -> Optional[Decimal]:
        return _liability_line(self.uniform, _FINAL_LINE)

    @property
    def daily_recommended_tax(self) -> Optional[Decimal]:
        return recommended_final_tax(self.daily)

    @property
    def uniform_recommended_tax(self) -> Optional[Decimal]:
        return recommended_final_tax(self.uniform)

    @property
    def incomplete(self) -> bool:
        return is_incomplete(self.daily) or is_incomplete(self.uniform)

    @property
    def blocked(self) -> bool:
        return is_blocked(self.daily) or is_blocked(self.uniform)

    @property
    def cheaper_mode(self) -> Optional[str]:
        """"daily" / "uniform" / "equal" by the tax each mode recommends
        paying (with its §16a election, if recommended); None if either run
        lacks a figure, has amounts missing from its tax or must not be
        filed."""
        if self.incomplete or self.blocked:
            return None
        d, u = self.daily_recommended_tax, self.uniform_recommended_tax
        if d is None or u is None:
            return None
        if d == u:
            return "equal"
        return "daily" if d < u else "uniform"

    def render_lines(self) -> List[str]:
        """Human-readable summary for console output."""
        lines = [
            "=== Porovnání kurzových režimů (§38/1 ZDP) ===",
            f"{'':28}{'denní kurz':>14}{'jednotný kurz':>16}",
        ]
        for label, key in [
            ("kombinovaný základ", "combined_taxable_base_czk"),
            ("daň před zápočtem", "gross_czech_tax_czk"),
            ("zápočet §38f", "final_creditable_ftc_czk"),
            ("výsledná daň", _FINAL_LINE),
        ]:
            d = _liability_line(self.daily, key)
            u = _liability_line(self.uniform, key)
            d_s = f"{d:,.2f}" if d is not None else "n/a"
            u_s = f"{u:,.2f}" if u is not None else "n/a"
            lines.append(f"{label:<28}{d_s:>14}{u_s:>16}")
        if uses_separate_base(self.daily) or uses_separate_base(self.uniform):
            row = []
            for result in (self.daily, self.uniform):
                value = recommended_final_tax(result)
                text = f"{value:,.2f}" if value is not None else "n/a"
                row.append(text + ("*" if uses_separate_base(result) else ""))
            lines.append(f"{'doporučená daň':<28}{row[0]:>14}{row[1]:>16}")
            lines.append("* se samostatným základem §16a pro zahraniční příjmy §8")

        d, u = self.daily_recommended_tax, self.uniform_recommended_tax
        if self.incomplete:
            lines.append(INCOMPLETE_VERDICT_CS)
        elif self.blocked:
            lines.append(BLOCKED_VERDICT_CS)
        elif d is not None and u is not None:
            delta = (d - u).copy_abs()
            mode = self.cheaper_mode
            winner = {"daily": self.daily, "uniform": self.uniform}.get(mode)
            with_16a = " se samostatným základem §16a" if uses_separate_base(winner) else ""
            verdict = {
                "daily": f"Výhodnější je DENNÍ kurz{with_16a} (úspora {delta:,.2f} CZK).",
                "uniform": f"Výhodnější je JEDNOTNÝ kurz{with_16a} (úspora {delta:,.2f} CZK).",
                "equal": "Oba režimy vycházejí stejně.",
            }[mode]
            lines.append(verdict)
        lines += [
            "Pozn.: režim se volí pro CELÝ rok a všechny měny najednou;",
            "u §10 prodejů jde jednotný přepočet přes EUR nohy (aproximace,",
            "viz docs/future-work.md M17/M18). Před podáním ověřte s poradcem.",
        ]
        return lines
