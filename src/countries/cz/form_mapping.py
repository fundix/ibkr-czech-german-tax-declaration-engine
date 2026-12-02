# src/countries/cz/form_mapping.py
"""
Czech DAP-oriented form mapping layer.

Reads computed tax results (liability, netting, FTC) and assembles a
structured ``CzFormMappingResult`` oriented towards the Czech personal
income tax return (Přiznání k dani z příjmů fyzických osob).

This module does **not** compute any tax figures — it only reads
pre-computed data from ``CzTaxLiabilitySummary``, ``CzLossOffsettingResult``,
``CzForeignTaxCreditSummary``, and aggregated §8 totals.

Internal line codes (e.g. ``CZ_DAP_8_DIVIDENDS``) are stable identifiers
suitable for programmatic use.  ``official_line_ref`` values were verified
on 2026-07-03 against the official forms for tax period 2025:

- DAP 25 5405 MFin 5405 vzor č. 30 (2. oddíl ř. 36–45, 4. oddíl ř. 57–61)
- Příloha 2 – 25 5405/P2 vzor č. 21 (§10: tabulka druhů příjmů, ř. 207–209;
  druh D = prodej cenných papírů, druh F = jiné ostatní příjmy, kód „z" ve
  sloupci 5 pro příjmy ze zdrojů v zahraničí)
- Příloha 3 – 25 5405/P3 vzor č. 21 (§38f: ř. 321–330; metoda prostého
  zápočtu se podle §38f odst. 8 provádí za každý stát na samostatném listu)

The line numbering has been stable for years, but re-verify when a new
form vzor is published (source: financnisprava.gov.cz/assets/tiskopisy/).

Usage::

    mapping = build_form_mapping(liability, netting, ftc, div, interest, cur, items)
    for section in mapping.sections:
        for line in section.lines:
            print(f"{line.code}: {line.label} = {line.value}")
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Dict, List, Optional

from src.countries.cz.config import CzTaxConfig
from src.countries.cz.foreign_tax_credit import CzForeignTaxCreditSummary
from src.countries.cz.loss_offsetting import CzLossOffsettingResult
from src.countries.cz.tax_items import CzTaxItem, CzTaxReviewStatus
from src.countries.cz.tax_liability import CzTaxLiabilitySummary

ZERO = Decimal(0)
TWO = Decimal("0.01")


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

@dataclass
class CzFormLine:
    """One line in a DAP-oriented form section."""
    code: str                              # stable internal code
    label: str                             # human-readable Czech label
    value: Decimal                         # amount in CZK (or EUR fallback)
    official_line_ref: Optional[str] = None  # e.g. "ř. 38" — None until verified
    note: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "label": self.label,
            "value": str(self.value),
            "official_line_ref": self.official_line_ref,
            "note": self.note,
        }


@dataclass
class CzFormSection:
    """Logical section of the DAP form mapping."""
    section_id: str
    label: str
    lines: List[CzFormLine] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "section_id": self.section_id,
            "label": self.label,
            "lines": [ln.to_dict() for ln in self.lines],
            "notes": self.notes,
        }


@dataclass
class CzFormMappingResult:
    """Complete DAP-oriented form mapping."""
    sections: List[CzFormSection] = field(default_factory=list)
    currency: str = "CZK"
    limitation_notes: List[str] = field(default_factory=list)

    # Audit counts
    total_item_count: int = 0
    exempt_item_count: int = 0
    pending_item_count: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "currency": self.currency,
            "sections": [s.to_dict() for s in self.sections],
            "limitation_notes": self.limitation_notes,
            "total_item_count": self.total_item_count,
            "exempt_item_count": self.exempt_item_count,
            "pending_item_count": self.pending_item_count,
        }

    def get_section(self, section_id: str) -> Optional[CzFormSection]:
        for s in self.sections:
            if s.section_id == section_id:
                return s
        return None

    def get_line(self, code: str) -> Optional[CzFormLine]:
        for s in self.sections:
            for ln in s.lines:
                if ln.code == code:
                    return ln
        return None

    def add_blocking_warning(self, code: str, label: str, value: Decimal,
                             note: str) -> None:
        """Put a "do not file" finding into the warnings section.

        For findings decided after the mapping was built (the year-end
        positions check, statement rows the run left out — audit X21): the
        form page and form.json must say the figures are not to be filed,
        not only the review page. A note already listed is not repeated.
        """
        section = self.get_section("CZ_FORM_WARNINGS")
        if section is None:
            section = CzFormSection(section_id="CZ_FORM_WARNINGS",
                                    label="Upozornění a omezení")
            self.sections.append(section)
        if self.get_line(code) is None:
            section.lines.append(CzFormLine(
                code=code, label=label, value=value,
                note="Výsledek nepodávat — důvod v poznámkách níže a v kontrole výsledku",
            ))
        if note and note not in section.notes:
            section.notes.append(note)
        if note and note not in self.limitation_notes:
            self.limitation_notes.append(note)


# ---------------------------------------------------------------------------
# Builder
# ---------------------------------------------------------------------------

def build_form_mapping(
    liability: Optional[CzTaxLiabilitySummary],
    netting: Optional[CzLossOffsettingResult],
    ftc_summary: Optional[CzForeignTaxCreditSummary],
    taxable_dividends: Decimal,
    taxable_interest: Decimal,
    currency: str,
    items: Optional[List[CzTaxItem]] = None,
    tax_year: Optional[int] = None,
    config: Optional[CzTaxConfig] = None,
) -> CzFormMappingResult:
    """
    Build a DAP-oriented form mapping from pre-computed tax results.

    All values are read-only from existing computations — no tax logic here.
    *tax_year* and *config* only pick the §4 odst. 1 letters cited in the
    labels (they were renumbered); without them the latest known are cited.
    """
    q = lambda v: v.quantize(TWO) if v is not None else ZERO

    result = CzFormMappingResult(currency=currency)

    # --- Item counts ---
    if items:
        result.total_item_count = len(items)
        result.exempt_item_count = sum(1 for it in items if it.is_exempt)
        result.pending_item_count = sum(
            1 for it in items
            if it.tax_review_status == CzTaxReviewStatus.PENDING_MANUAL_REVIEW
        )

    # =====================================================================
    # §8 — Příjmy z kapitálového majetku
    # =====================================================================
    sec8 = CzFormSection(
        section_id="CZ_FORM_SECTION_8",
        label="§8 ZDP – Příjmy z kapitálového majetku",
    )

    sec8.lines.append(CzFormLine(
        code="CZ_DAP_8_DIVIDENDS",
        label="Dividendy ze zahraničí (hrubý příjem)",
        value=q(taxable_dividends),
        official_line_ref="ř. 38 DAP (součást úhrnu §8)",
    ))
    sec8.lines.append(CzFormLine(
        code="CZ_DAP_8_INTEREST",
        label="Úroky ze zahraničí (hrubý příjem)",
        value=q(taxable_interest),
        official_line_ref="ř. 38 DAP (součást úhrnu §8)",
    ))
    sec8_total = (liability.taxable_dividends + liability.taxable_interest) if liability else (taxable_dividends + taxable_interest)
    sec8.lines.append(CzFormLine(
        code="CZ_DAP_8_TOTAL",
        label="Dílčí základ §8 celkem",
        value=q(sec8_total),
        official_line_ref="ř. 38 DAP",
    ))

    if ftc_summary and ftc_summary.foreign_income_total_czk > ZERO:
        sec8.lines.append(CzFormLine(
            code="CZ_DAP_8_FOREIGN_INCOME",
            label="Zahraniční příjmy pro zápočet daně",
            value=q(ftc_summary.foreign_income_total_czk),
            official_line_ref="Příloha 3, ř. 321 (za každý stát samostatný list)",
            note="Podklad pro §38f",
        ))

    result.sections.append(sec8)

    # =====================================================================
    # §10 — Ostatní příjmy
    # =====================================================================
    sec10 = CzFormSection(
        section_id="CZ_FORM_SECTION_10",
        label="§10 ZDP – Ostatní příjmy",
    )

    # Use liability's floored values when available (no recomputation)
    sec_net_raw = netting.securities.net_taxable if netting else ZERO
    opt_net_raw = netting.options.net_taxable if netting else ZERO
    sec_val = liability.taxable_securities_net if liability else max(ZERO, sec_net_raw)
    opt_val = liability.taxable_options_net if liability else max(ZERO, opt_net_raw)

    sec10.lines.append(CzFormLine(
        code="CZ_DAP_10_SECURITIES",
        label="Cenné papíry – čistý zdanitelný výsledek",
        value=q(sec_val),
        official_line_ref="Příloha 2, tabulka §10 – druh D (prodej cenných papírů), kód „z“",
        note="Po kompenzaci zisků a ztrát; záporný výsledek = 0 pro DZD" if sec_net_raw < ZERO else None,
    ))
    sec10.lines.append(CzFormLine(
        code="CZ_DAP_10_OPTIONS",
        label="Opce a deriváty – čistý zdanitelný výsledek",
        value=q(opt_val),
        official_line_ref="Příloha 2, tabulka §10 – druh F (jiné ostatní příjmy), kód „z“",
        note="Po kompenzaci zisků a ztrát; záporný výsledek = 0 pro DZD" if opt_net_raw < ZERO else None,
    ))
    # The currency kind enters the base like the other two (tax_liability adds
    # it to the combined base), so the form has to carry it, or ř. 40 falls
    # short of the base the tax was computed from (audit V01). Already floored
    # at zero and zeroed by the occasional-income exemption.
    fx_net = getattr(netting, "currency", None) if netting else None
    fx_val = (liability.taxable_currency_net if liability
              else (fx_net.net_taxable if fx_net is not None else ZERO))
    if fx_val > ZERO or (fx_net is not None and fx_net.item_count_total):
        fx_note = None
        if fx_net is not None and fx_net.exempt_occasional:
            fx_note = ("Osvobozeno – kladné kurzové zisky nepřesáhly limit "
                       "příležitostného příjmu")
        elif fx_net is not None and fx_net.unutilized_loss > ZERO:
            fx_note = "Čistá ztráta; k rozdílu se nepřihlíží (§10 odst. 4), do DZD 0"
        sec10.lines.append(CzFormLine(
            code="CZ_DAP_10_CURRENCY",
            label="Směna cizí měny – čistý zdanitelný výsledek",
            value=q(fx_val),
            # The form has no letter of its own for currency exchange.
            official_line_ref="Příloha 2, tabulka §10 – druh F (jiné ostatní příjmy)",
            note=fx_note,
        ))
    sec10.lines.append(CzFormLine(
        code="CZ_DAP_10_TOTAL",
        label="Dílčí základ §10 celkem",
        value=q(sec_val + opt_val + fx_val),
        official_line_ref="Příloha 2, ř. 209 → ř. 40 DAP",
    ))

    # Supporting / audit info. Net results of the exempted sales (gains
    # minus losses); the letter of §4 odst. 1 is the one valid for the year
    # (audit V17) — none for a year whose letters are unverified.
    if netting:
        cfg = config or CzTaxConfig()
        exempt_note = ("Pouze podklad; nezahrnuto v DZD. Čistý výsledek "
                       "osvobozených prodejů (zisky minus ztráty).")
        sec10.lines.append(CzFormLine(
            code="CZ_DAP_10_EXEMPT_TIME_TEST",
            label=("Osvobozeno – časový test "
                   f"({cfg.paragraph_4_citation('time_test', tax_year)})"),
            value=q(netting.securities.exempt_time_test_total),
            note=exempt_note,
        ))
        sec10.lines.append(CzFormLine(
            code="CZ_DAP_10_EXEMPT_ANNUAL_LIMIT",
            label=("Osvobozeno – roční limit příjmů "
                   f"({cfg.paragraph_4_citation('annual_limit', tax_year)})"),
            value=q(netting.securities.exempt_annual_limit_total),
            note=exempt_note,
        ))

    sec10.notes.append("§10/4 expenses: acquisition costs and trade commissions are already reflected in cost basis / net proceeds per item; additional external expenses directly attributable to the sale (if any) must be added manually")
    result.sections.append(sec10)

    # =====================================================================
    # Daňová povinnost
    # =====================================================================
    sec_liability = CzFormSection(
        section_id="CZ_FORM_TAX_LIABILITY",
        label="Daňová povinnost",
    )

    if liability:
        sec_liability.lines.append(CzFormLine(
            code="CZ_DAP_TAXABLE_BASE",
            label="Základ daně celkem",
            value=q(liability.combined_taxable_base),
            official_line_ref="ř. 41–42 DAP (jen příjmy z IBKR, bez §6/§7/§9)",
        ))
        sec_liability.lines.append(CzFormLine(
            code="CZ_DAP_TAX_BASE_RATE",
            label=f"Daň ze základu do {liability.threshold} {currency} ({liability.base_rate*100:.0f} %)",
            value=q(liability.tax_at_base_rate),
            official_line_ref="ř. 57 DAP (součást výpočtu daně §16)",
        ))
        if liability.base_for_elevated_rate > ZERO:
            sec_liability.lines.append(CzFormLine(
                code="CZ_DAP_TAX_ELEVATED_RATE",
                label=f"Daň ze základu nad {liability.threshold} {currency} ({liability.elevated_rate*100:.0f} %)",
                value=q(liability.tax_at_elevated_rate),
                official_line_ref="ř. 57 DAP (součást výpočtu daně §16)",
            ))
        sec_liability.lines.append(CzFormLine(
            code="CZ_DAP_GROSS_TAX",
            label="Daň celkem (před zápočtem)",
            value=q(liability.gross_czech_tax),
            official_line_ref="ř. 57 DAP",
        ))
        sec_liability.lines.append(CzFormLine(
            code="CZ_DAP_FINAL_TAX",
            label="Daň po zápočtu zahraniční daně",
            value=q(liability.final_czech_tax_after_credit),
            official_line_ref="ř. 58 DAP (= ř. 330 Přílohy 3)",
        ))

        sec_liability.notes.extend(liability.limitation_notes)

    result.sections.append(sec_liability)

    # =====================================================================
    # Samostatný základ daně (§16a) — porovnání pro zahraniční příjmy §8
    # (dividendy i úroky: volba je možná jen pro všechny najednou)
    # =====================================================================
    cmp = liability.dividend_separate_base if liability else None
    if cmp is not None and cmp.available:
        sec_sep = CzFormSection(
            section_id="CZ_FORM_DIVIDEND_SEPARATE_BASE",
            label="Samostatný základ daně §16a – zahraniční dividendy a úroky (porovnání)",
        )
        sec_sep.lines.append(CzFormLine(
            code="CZ_DAP_16A_GENERAL_TOTAL",
            label="Varianta A – dividendy a úroky v obecném základu: celková daň",
            value=q(cmp.general_base_total_tax),
            official_line_ref="ř. 58 DAP (dividendy a úroky součástí §8, ř. 38)",
        ))
        sec_sep.lines.append(CzFormLine(
            code="CZ_DAP_16A_SEPARATE_BASE",
            label="Varianta B – samostatný základ daně (dividendy a úroky)",
            value=q(cmp.separate_dividend_base_rounded),
            official_line_ref="Příloha č. 4, ř. 409 (varianta B)",
            note=(f"Sazba {cmp.separate_dividend_rate * 100:.0f} %; dividendy "
                  f"{q(cmp.dividends)} + úroky {q(cmp.interest)}, "
                  f"zaokrouhleno na celé stokoruny dolů"),
        ))
        sec_sep.lines.append(CzFormLine(
            code="CZ_DAP_16A_SEPARATE_DIVIDEND_TAX",
            label="Varianta B – daň ze samostatného základu po zápočtu",
            value=q(cmp.separate_dividend_net_tax),
            official_line_ref="Příloha č. 4, ř. 410 − ř. 413 (před zaokrouhlením na ř. 414)",
            note=f"Daň {q(cmp.separate_dividend_gross_tax)} − zápočet {q(cmp.separate_dividend_ftc)}",
        ))
        sec_sep.lines.append(CzFormLine(
            code="CZ_DAP_16A_SEPARATE_GENERAL_TAX",
            label="Varianta B – daň z obecného základu (bez zahraničních dividend a úroků)",
            value=q(cmp.separate_general_base_net_tax),
            official_line_ref="ř. 58 DAP ve variantě B (před zaokrouhlením na ř. 60)",
        ))
        sec_sep.lines.append(CzFormLine(
            code="CZ_DAP_16A_SEPARATE_TOTAL",
            label="Varianta B – celková daň (samostatný + obecný základ)",
            value=q(cmp.separate_base_total_tax),
            official_line_ref="ř. 75 DAP ve variantě B (ř. 60 + ř. 74a)",
        ))
        sec_sep.lines.append(CzFormLine(
            code="CZ_DAP_16A_SAVING",
            label="Úspora varianty B oproti variantě A",
            value=q(cmp.saving),
        ))
        if cmp.recommended_mode == "separate":
            sec_sep.notes.append(
                f"DOPORUČENÍ: varianta B (samostatný základ §16a) je levnější o "
                f"{q(cmp.saving)} {currency}. Volba §16a je na poplatníkovi; při "
                f"jejím uplatnění zahraniční dividendy ani úroky nepatří do "
                f"ř. 38 (§8), ale do samostatného základu daně — volbu lze "
                f"učinit jen pro všechny tyto příjmy najednou (§8 odst. 8 ZDP)."
            )
        elif not cmp.same_tax_before_rounding:
            sec_sep.notes.append(
                "Samostatný základ daně §16a (zahraniční dividendy a úroky) by "
                "nepřinesl úsporu — doporučena varianta A."
            )
        else:
            # Both variants tax the same income at the same rate, so their
            # totals can differ by rounding only — said here, because the two
            # totals above may not match to the crown.
            sec_sep.notes.append(
                "Samostatný základ daně §16a (zahraniční dividendy a úroky) by "
                "nepřinesl úsporu: obecný základ nedosahuje zvýšené sazby, takže "
                "se v obou variantách daní vše stejnou sazbou. Liší-li se součty "
                "obou variant o několik korun, jde jen o zaokrouhlení (ve "
                "variantě B se na celé stokoruny dolů zaokrouhlují dva základy "
                "místo jednoho), ne o úsporu — doporučena varianta A."
            )
        result.sections.append(sec_sep)
        result.sections.append(_variant_b_section(cmp, q, currency))

    # =====================================================================
    # §38f — Zápočet zahraniční daně
    # =====================================================================
    sec_ftc = CzFormSection(
        section_id="CZ_FORM_FOREIGN_TAX_CREDIT",
        label="§38f ZDP – Zápočet zahraniční daně",
    )

    if ftc_summary:
        sec_ftc.lines.append(CzFormLine(
            code="CZ_DAP_FTC_PAID",
            label="Zahraniční daň zaplacená celkem",
            value=q(ftc_summary.foreign_tax_paid_total_czk),
            note="Skutečně sražená daň; nad rámec smluvní sazby nelze uvést na ř. 323",
        ))
        sec_ftc.lines.append(CzFormLine(
            code="CZ_DAP_FTC_PRELIMINARY",
            label="Předběžný zápočet (per-item cap)",
            value=q(ftc_summary.foreign_tax_creditable_total_czk),
            official_line_ref="Příloha 3, ř. 323 (úhrn za všechny státy; daň max. dle SZDZ)",
        ))

    if liability:
        sec_ftc.lines.append(CzFormLine(
            code="CZ_DAP_FTC_CZ_TAX_ON_FOREIGN",
            label="Česká daň připadající na zahraniční příjmy",
            value=q(liability.czech_tax_on_foreign_income),
            official_line_ref="Příloha 3, ř. 325 (úhrn za všechny státy)",
            note="Proporční metoda (§38f odst. 1 ZDP)",
        ))
        sec_ftc.lines.append(CzFormLine(
            code="CZ_DAP_FTC_FINAL",
            label="Konečný zápočet zahraniční daně",
            value=q(liability.final_creditable_ftc),
            official_line_ref="Příloha 3, ř. 328",
        ))
        # ř. 329 is defined as ř. 323 − ř. 328, i.e. only the treaty-eligible
        # credit the §38f caps took away. The excess withheld ABOVE the treaty
        # rate never entered ř. 323, so it cannot leave through ř. 329 either
        # — it is reclaimed from the source state, not deducted here.
        sec_ftc.lines.append(CzFormLine(
            code="CZ_DAP_FTC_NON_CREDITABLE",
            label="Nezapočtená daň (nad limit §38f)",
            value=q(liability.uncredited_ftc),
            official_line_ref="Příloha 3, ř. 329",
            note="Rozdíl ř. 323 − ř. 328. Jako výdaj podle § 24 odst. 2 písm. ch) "
                 "ZDP jej lze uplatnit až v následujícím zdaňovacím období, a jen "
                 "u příjmů, u nichž se uplatňují skutečné výdaje podle § 24 — "
                 "v praxi § 7 nebo § 9 bez paušálu. Základ z kapitálového "
                 "majetku (§ 8) ani z ostatních příjmů (§ 10) tento výdaj "
                 "nesnižuje; kdo má jen příjmy z IBKR, nevyužije jej.",
        ))
        if liability.treaty_excess_ftc > ZERO:
            sec_ftc.lines.append(CzFormLine(
                code="CZ_DAP_FTC_TREATY_EXCESS",
                label="Sraženo nad rámec smluvní sazby",
                value=q(liability.treaty_excess_ftc),
                note="Nepatří do přiznání — o vrácení je nutné požádat ve státě "
                     "zdroje. Sazba nad smlouvu bývá důsledkem chybějícího "
                     "formuláře (např. W-8BEN u US).",
            ))

    # Per-country breakdown
    if ftc_summary and ftc_summary.per_country:
        # The aggregate carries the PRELIMINARY per-item cap; what a state
        # actually got is decided later by §38f/8 and /1, and only the liability
        # knows it. Showing the preliminary figure let the separate sheets add
        # up to more than ř. 328 — a form the taxpayer cannot file.
        credited = (liability.per_state_credit or {}) if liability else {}
        for code, agg in sorted(ftc_summary.per_country.items()):
            actual = credited.get(code)
            capped = actual is not None and actual < agg.creditable_czk
            note = (f"Zaplaceno {q(agg.foreign_tax_paid_czk)}, "
                    # Per-country non_creditable is paid - per-item cap, i.e.
                    # the treaty excess for this state. Named accordingly so it
                    # is not read as the §38f shortfall on ř. 329.
                    f"nad smluvní sazbu {q(agg.non_creditable_czk)}")
            if capped:
                note += (f"; §38f snížil zápočet z {q(agg.creditable_czk)} "
                         f"na {q(actual)}")
            sec_ftc.lines.append(CzFormLine(
                code=f"CZ_DAP_FTC_COUNTRY_{code}",
                label=f"Země {code} – zaplaceno / započteno",
                value=q(actual if actual is not None else agg.creditable_czk),
                official_line_ref=f"Příloha 3 – samostatný list za stát {code} (§38f odst. 8)",
                note=note,
            ))

    result.sections.append(sec_ftc)

    # =====================================================================
    # Upozornění
    # =====================================================================
    sec_warnings = CzFormSection(
        section_id="CZ_FORM_WARNINGS",
        label="Upozornění a omezení",
    )

    if result.pending_item_count > 0:
        sec_warnings.lines.append(CzFormLine(
            code="CZ_DAP_WARN_PENDING",
            label="Položky vyžadující ruční kontrolu",
            value=Decimal(result.pending_item_count),
            note="Zkontrolujte items s tax_review_status=PENDING_MANUAL_REVIEW",
        ))

    sec_warnings.notes.extend([
        "Threshold pro zvýšenou sazbu se vztahuje na CELKOVÝ příjem poplatníka, "
        "nikoli jen na příjmy z IBKR. Pokud máte další příjmy, práh upravte.",
        "Sazby SZDZ (country_credit_caps) jsou ověřené pro portfoliové "
        "dividendy (17 států). Pro úroky platí čl. 11 smluv: ověřena je "
        "zatím jen sazba pro Irsko (0 %, daň z úroků se nezapočítává); "
        "daň sražená z úroků jiného státu jde k ruční kontrole.",
        "Čísla řádků odpovídají tiskopisům za zdaňovací období 2025 "
        "(DAP vzor č. 30, Příloha 2 vzor č. 21, Příloha 3 vzor č. 21) — "
        "při novém vzoru ověřte.",
        "Tento výstup NENÍ oficiální daňové přiznání. Slouží jako podklad "
        "pro ruční přepis do DAP nebo konzultaci s daňovým poradcem.",
    ])

    sec_warnings.notes.extend(_section_38v_notes(items or [], currency))

    if liability and liability.limitation_notes:
        sec_warnings.notes.extend(liability.limitation_notes)

    result.sections.append(sec_warnings)

    # =====================================================================
    # Audit / přílohy
    # =====================================================================
    sec_audit = CzFormSection(
        section_id="CZ_FORM_AUDIT",
        label="Audit podklady",
    )
    sec_audit.lines.append(CzFormLine(
        code="CZ_DAP_AUDIT_TOTAL_ITEMS",
        label="Celkový počet položek",
        value=Decimal(result.total_item_count),
    ))
    sec_audit.lines.append(CzFormLine(
        code="CZ_DAP_AUDIT_EXEMPT_ITEMS",
        label="Osvobozené položky",
        value=Decimal(result.exempt_item_count),
    ))
    sec_audit.lines.append(CzFormLine(
        code="CZ_DAP_AUDIT_PENDING_ITEMS",
        label="Položky k ruční kontrole",
        value=Decimal(result.pending_item_count),
    ))
    sec_audit.notes.append("Podrobnosti v JSON/XLSX exportu")

    result.sections.append(sec_audit)

    # Propagate liability limitation notes to top-level
    if liability and liability.limitation_notes:
        result.limitation_notes = list(liability.limitation_notes)

    return result


def _variant_b_section(cmp, q, currency: str) -> CzFormSection:
    """The return as filed with the §16a election (audit X22).

    Shown whenever the separate base was computed, recommended or not — the
    election is the taxpayer's. The variant-A lines above stay the primary
    ones. Rows are those of DAP vzor č. 30 and Příloha č. 4 (25 5405/P4
    vzor č. 13): foreign §8 income leaves ř. 38 ("Příjmy zahrnuté do
    samostatného základu daně na ř. 38 neuvádějte"), goes to ř. 401a, and
    its credit is worked out on ř. 411–413 instead of Příloha č. 3; ř. 414 is
    carried to ř. 74a and ř. 75 adds it to ř. 74.
    """
    recommended = cmp.recommended_mode == "separate"
    sec = CzFormSection(
        section_id="CZ_FORM_16A_VARIANT_B",
        label=("Varianta B – vyplnění DAP a Přílohy č. 4 při volbě §16a"
               + (" (doporučeno)" if recommended else " (jen pro srovnání)")),
    )
    sep_base_raw = cmp.separate_dividend_base
    gen_raw = cmp.separate_general_base_raw

    def line(code, label, value, ref, note=None):
        sec.lines.append(CzFormLine(code=code, label=label, value=q(value),
                                    official_line_ref=ref, note=note))

    line("CZ_16A_B_DAP_38", "Dílčí základ daně §8 (bez zahraničních dividend a úroků)",
         ZERO, "ř. 38 DAP",
         "Zahraniční dividendy a úroky se při volbě §16a na ř. 38 neuvádějí.")
    line("CZ_16A_B_DAP_40", "Dílčí základ daně §10", gen_raw,
         "ř. 40 DAP (z ř. 209 Přílohy č. 2)")
    line("CZ_16A_B_DAP_42", "Základ daně", gen_raw,
         "ř. 42 DAP (jen příjmy z IBKR)")
    line("CZ_16A_B_DAP_56", "Základ daně zaokrouhlený na celá sta Kč dolů",
         cmp.separate_general_base, "ř. 56 DAP")
    line("CZ_16A_B_DAP_57", "Daň podle § 16", cmp.separate_general_base_tax,
         "ř. 57 DAP")
    line("CZ_16A_B_DAP_58", "Daň podle § 16 (bez zápočtu z Přílohy č. 3)",
         cmp.separate_general_base_net_tax, "ř. 58 DAP")
    line("CZ_16A_B_DAP_60", "Daň celkem zaokrouhlená na celé Kč nahoru",
         cmp.separate_general_tax_rounded, "ř. 60 DAP")

    line("CZ_16A_B_P4_401A", "Příjmy podle § 8 ze zahraničí (dividendy a úroky)",
         sep_base_raw, "Příloha č. 4, ř. 401a",
         f"Dividendy {q(cmp.dividends)} + úroky {q(cmp.interest)}")
    line("CZ_16A_B_P4_406", "Úhrn dílčích samostatných základů (ř. 401 + ř. 401a)",
         sep_base_raw, "Příloha č. 4, ř. 406")
    line("CZ_16A_B_P4_409", "Součet dílčích základů zaokrouhlený na celá sta Kč dolů",
         cmp.separate_dividend_base_rounded, "Příloha č. 4, ř. 409")
    line("CZ_16A_B_P4_410", f"Daň se sazbou {cmp.separate_dividend_rate * 100:.0f} %",
         cmp.separate_dividend_gross_tax, "Příloha č. 4, ř. 410")
    line("CZ_16A_B_P4_411", "Úhrn příjmů, u nichž se uplatní zápočet",
         cmp.separate_credit_income, "Příloha č. 4, ř. 411")
    line("CZ_16A_B_P4_412", "Daň zaplacená v zahraničí (max. dle smlouvy)",
         cmp.separate_credit_paid, "Příloha č. 4, ř. 412")

    # The form caps the credit at 15 % of ř. 411 in one sum. The engine caps
    # it state by state with the base as it stands as the divisor (owner's
    # choice for audit W26, 2026-11-27), which can credit a few crowns less.
    # Shown as computed; the difference is put to the reader, not resolved.
    form_cap = min(cmp.separate_credit_paid,
                   (cmp.separate_credit_income * cmp.separate_dividend_rate).quantize(TWO))
    note_413 = None
    if q(form_cap) != q(cmp.separate_dividend_ftc):
        note_413 = (
            f"Podle textu ř. 413 (ř. 412, nejvýše 15 % z ř. 411) by zápočet "
            f"činil {q(form_cap)} {currency}. Výpočet omezuje zápočet za každý "
            f"stát zvlášť poměrem k nezaokrouhlenému základu (§38f odst. 1 a 8, "
            f"rozhodnutí z 27. 11. 2026, audit W26), proto vychází jinak. "
            f"Rozdíl ověřte s poradcem."
        )
    line("CZ_16A_B_P4_413", "Daň uznaná k zápočtu", cmp.separate_dividend_ftc,
         "Příloha č. 4, ř. 413", note_413)
    line("CZ_16A_B_P4_414", "Daň ze samostatného základu (zaokrouhleno na Kč nahoru)",
         cmp.separate_dividend_tax_rounded, "Příloha č. 4, ř. 414 → ř. 74a DAP")
    line("CZ_16A_B_DAP_74A", "Daň ze samostatného základu daně podle § 16a",
         cmp.separate_dividend_tax_rounded, "ř. 74a DAP (z ř. 414 Přílohy č. 4)")
    line("CZ_16A_B_DAP_75", "Daň celkem", cmp.separate_base_total_tax,
         "ř. 75 DAP (ř. 74 + ř. 74a)",
         "Ř. 74 zde rovná ř. 60 — slevy na dani (ř. 62–73) nejsou započteny.")

    sec.notes.extend([
        "Při volbě §16a se zápočet daně zaplacené v zahraničí z těchto příjmů "
        "počítá v Příloze č. 4 (ř. 411–413); Příloha č. 3 se pro dividendy a "
        "úroky z IBKR nepodává a ř. 58 nepřebírá částku z ř. 330.",
        "Řádky DAP obsahují jen příjmy z IBKR. Jiné příjmy (§6, §7, §9), "
        "nezdanitelné části základu (ř. 46–54) a slevy na dani doplňte; změní "
        "pak i ř. 56–60 a ř. 74.",
    ])
    return sec


# §38v odst. 1 ZDP: an exempt income above this amount is to be notified.
_SECTION_38V_THRESHOLD = Decimal("5000000")


def _section_38v_notes(items: List[CzTaxItem], currency: str) -> List[str]:
    """Exempt sales whose income exceeds 5 000 000 CZK (audit V21).

    §38v odst. 1 ZDP: a taxpayer who "obdrží příjem, který je od daně ...
    osvobozen a je vyšší než 5000000 Kč" has to notify the tax office by the
    filing deadline (odst. 2: amount, description, date). The statute speaks
    of one income; the lots of one sale are counted together, so a sale is
    taken as one security sold on one day. The income is the proceeds before
    the costs of the sale where known, else the net proceeds.
    """
    if currency.upper() != "CZK":
        return []
    sales: Dict[tuple, Decimal] = {}
    labels: Dict[tuple, str] = {}
    for it in items:
        if not it.is_exempt:
            continue
        amount = (it.proceeds_before_costs_czk
                  if it.proceeds_before_costs_czk is not None else it.proceeds_czk)
        if amount is None or amount <= ZERO:
            continue
        key = (it.asset_id or it.asset_symbol or it.source_event_id, it.event_date)
        sales[key] = sales.get(key, ZERO) + amount
        labels[key] = f"{it.asset_symbol or it.asset_isin or 'titul'} {it.event_date}"
    over = [(labels[k], v) for k, v in sales.items() if v > _SECTION_38V_THRESHOLD]
    if not over:
        return []
    listed = "; ".join(f"{label}: {amount:,.2f} Kč".replace(",", " ")
                       for label, amount in sorted(over))
    return [
        "§ 38v ZDP: osvobozený příjem vyšší než 5 000 000 Kč je nutné oznámit "
        "správci daně do konce lhůty pro podání přiznání (výše příjmu, popis "
        f"okolností, datum). Nad tuto hranici: {listed}. Za jeden příjem se "
        "zde bere prodej jednoho titulu v jednom dni (součet lotů, příjem před "
        "náklady prodeje) — ověřte s poradcem."
    ]
