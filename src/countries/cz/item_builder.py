# src/countries/cz/item_builder.py
"""
Builds ``CzTaxItem`` objects from core pipeline outputs.

Responsibilities:
1. Convert each ``RealizedGainLoss`` into a disposal ``CzTaxItem``.
2. Convert each income ``CashFlowEvent`` into an income ``CzTaxItem``.
3. Link ``WithholdingTaxEvent``s to their parent income items as ``CzWhtRecord``.
4. Perform per-event CZK conversion via ``CzCurrencyConverter``.
5. Populate asset metadata from ``AssetResolver``.

This module does **not** apply the time test, expense deductions, or
WHT credit calculation — those are downstream consumers of the items.
"""
from __future__ import annotations

import logging
import re
from datetime import date
from decimal import Decimal
from typing import Dict, List, Optional, Tuple
import uuid

from src.countries.cz.enums import (
    CzTaxSection,
    category_requires_manual_review,
    category_to_cz_section,
)
from src.countries.cz.currency_gains import CzCurrencyGains, CzCurrencyRecognition
from src.countries.cz.fx_policy import CzCurrencyConverter, FxConversionRecord
from src.countries.cz.tax_items import (
    CzTaxItem, CzTaxItemType, CzTaxReviewStatus, CzWhtRecord, is_unlinked_wht_refund,
)
from src.domain.assets import Asset
from src.domain.enums import AssetCategory, FinancialEventType, RealizationType
from src.domain.events import (
    CashFlowEvent,
    CorpActionStockDividend,
    CurrencyConversionEvent,
    FinancialEvent,
    WithholdingTaxEvent,
)
from src.domain.results import RealizedGainLoss
from src.identification.asset_resolver import AssetResolver
from src.utils.type_utils import parse_ibkr_date

logger = logging.getLogger(__name__)

_OPTION_REALIZATION_TYPES = {
    RealizationType.OPTION_TRADE_CLOSE_LONG,
    RealizationType.OPTION_TRADE_CLOSE_SHORT,
    RealizationType.OPTION_EXPIRED_LONG,
    RealizationType.OPTION_EXPIRED_SHORT,
}

# ---------------------------------------------------------------------------
# Asset metadata helper
# ---------------------------------------------------------------------------

def _asset_meta(asset: Optional[Asset]) -> dict:
    if asset is None:
        return {}
    return {
        "asset_id": asset.internal_asset_id,
        "asset_symbol": asset.ibkr_symbol,
        "asset_isin": getattr(asset, "ibkr_isin", None),
        "asset_description": asset.description,
        "asset_category": asset.asset_category.name if asset.asset_category else None,
    }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def build_tax_items(
    realized_gains_losses: List[RealizedGainLoss],
    financial_events: List[FinancialEvent],
    asset_resolver: AssetResolver,
    fx: Optional[CzCurrencyConverter] = None,
    home_currency: str = "CZK",
    currency_gains: Optional["CzCurrencyGains"] = None,
    config: Optional["CzTaxConfig"] = None,
    tax_year: Optional[int] = None,
) -> Tuple[List[CzTaxItem], List[FxConversionRecord]]:
    """
    Build ``CzTaxItem`` list from core pipeline outputs.

    Returns ``(items, fx_records)`` where *fx_records* is the full
    audit trail of all FX conversions performed.

    *currency_gains* is the replayed cash ledger, when the book has a
    Statement of Funds. Without it the currency items keep their old shape:
    the disposal is recorded, its gain is not computed.
    """
    fx_records: List[FxConversionRecord] = []

    # --- Phase 1: income events + WHT index ---
    income_items, wht_index = _build_income_items(
        financial_events, asset_resolver, fx, fx_records,
    )

    # --- Phase 2: link WHT to income items ---
    unlinked_wht_ids = _link_wht(income_items, wht_index, asset_resolver, fx, fx_records)

    # --- Phase 2b: create standalone items for unlinked WHT ---
    unlinked_items = _build_unlinked_wht_items(
        unlinked_wht_ids, wht_index, asset_resolver, fx, fx_records,
    )

    # --- Phase 3: disposal items from RGLs ---
    disposal_items = _build_disposal_items(
        realized_gains_losses, asset_resolver, fx, fx_records,
    )

    # --- Phase 4: currency conversions ---
    currency_items = _build_currency_items(
        financial_events, asset_resolver, fx, fx_records, home_currency,
        currency_gains=currency_gains, config=config, tax_year=tax_year,
    )

    all_items = income_items + unlinked_items + disposal_items + currency_items
    return all_items, fx_records


def is_foreign_currency_disposal(ev: CurrencyConversionEvent,
                                 home_currency: str = "CZK") -> bool:
    """Whether this conversion gives up a FOREIGN currency.

    Spending the home currency to buy a foreign one realises nothing — it only
    establishes what that foreign currency cost. Only the opposite direction,
    and a conversion between two foreign currencies, disposes of something
    whose value against the koruna can have moved.

    Shared with the plugin so the review note's count matches the items.
    """
    return (ev.from_currency or "").upper() != home_currency.upper()


def _build_currency_items(
    financial_events: List[FinancialEvent],
    resolver: AssetResolver,
    fx: Optional[CzCurrencyConverter],
    fx_records: List[FxConversionRecord],
    home_currency: str = "CZK",
    currency_gains: Optional["CzCurrencyGains"] = None,
    config: Optional["CzTaxConfig"] = None,
    today: Optional[date] = None,
    tax_year: Optional[int] = None,
) -> List[CzTaxItem]:
    """One item per FX conversion — the disposal of foreign currency.

    Disposing of a foreign currency is §10 income in CZ. The gain needs the
    rate the currency was ACQUIRED at, which no statement states: it has to be
    reconstructed by a FIFO over cash, and that needs the Statement of Funds,
    the only statement carrying balances at all.

    With *currency_gains* the item carries the real figure and the layers
    behind it. Without it — a book whose Statement of Funds was never
    downloaded — the item keeps its older, honest shape: the disposal is
    recorded at the day's ČNB rate to show its scale, and says outright that
    the gain was not computed.

    Either way the item stays PENDING_MANUAL_REVIEW and out of the tax base
    while ``currency_gains_in_tax_base`` is off, which is the default until the
    advisor settles netting inside the section and the trade-vs-settlement
    date. Making these items rather than a note means they reach the review
    page, the pending-items MCP tool and the XLSX for free.
    """
    items: List[CzTaxItem] = []
    recognition = (config.currency_recognition if config
                   else CzCurrencyRecognition.NARROW)
    in_base = bool(config and config.currency_gains_in_tax_base)
    seen_ids: set = set()
    problems = (currency_gains.problems_for_year(tax_year)
                if currency_gains is not None else [])
    for ev in financial_events:
        if not isinstance(ev, CurrencyConversionEvent):
            continue
        if not is_foreign_currency_disposal(ev, home_currency):
            continue
        # The disposed leg is what a gain would be measured on: the "from" side.
        disposed_currency = ev.from_currency
        disposed_amount = abs(ev.from_amount) if ev.from_amount is not None else None
        czk, fx_rec = _convert(disposed_amount, disposed_currency, ev.event_date,
                               fx, fx_records)
        asset = resolver.get_asset_by_id(ev.asset_internal_id)

        item = CzTaxItem(
            item_type=CzTaxItemType.CURRENCY_CONVERSION,
            section=CzTaxSection.CZ_10_CURRENCY,
            source_event_id=ev.event_id,
            event_date=ev.event_date,
            original_amount=disposed_amount,
            original_currency=disposed_currency,
            amount_czk=czk,
            fx=fx_rec,
            asset_symbol=f"{ev.from_currency}.{ev.to_currency}",
            asset_description=getattr(asset, "description", None),
        )
        realisations = (currency_gains.for_transaction(ev.ibkr_transaction_id)
                        if currency_gains else [])
        recognised = [r for r in realisations if r.recognised_under(recognition)]
        determined = [r for r in recognised if r.is_determined]

        opening = (f"Pozbytí {disposed_amount} {disposed_currency} za "
                   f"{ev.to_amount} {ev.to_currency} (kurz {ev.exchange_rate}). ")

        ev_on = parse_ibkr_date(ev.event_date)
        realised_years = {r.realisation.on.year for r in realisations
                          if r.realisation.on is not None}
        # Only forward: settlement never precedes the trade.
        belongs_to = (max(realised_years) if ev_on is not None and realised_years
                      and max(realised_years) > ev_on.year else None)
        seen_ids.add((ev.ibkr_transaction_id or "").strip())

        if currency_gains is None:
            item_gain = None
            note = opening + (
                "Kurzový rozdíl NENÍ spočítán — chybí hotovostní kniha "
                "(Statement of Funds). Částka v Kč je jen objem pozbytí "
                "přepočtený denním kurzem ČNB, NE zisk. Posuďte ručně."
            )
        elif problems:
            # A ledger that does not replay to IBKR's own balances has a row
            # dropped, doubled or out of order: none of its figures can be
            # filed, so none enters the base (audit V12).
            item_gain = None
            note = opening + _UNTRUSTED_LEDGER_NOTE
        elif belongs_to is not None:
            # Settled in a later year than it was traded: under the settlement
            # date it is realised -- and taxed -- in that year, whose run
            # lists it (audit V13).
            item_gain = None
            settled = max(r.realisation.on for r in realisations)
            note = opening + (
                f"Vypořádáno až {settled}, takže se kurzový výsledek realizuje "
                f"a zdaňuje v roce {belongs_to} (rozhodné je datum vypořádání) "
                f"a uvádí se ve výpočtu toho roku. V tomto roce se nezdaňuje."
            )
        elif not recognised and currency_gains.drew_on_debt(ev.ibkr_transaction_id):
            # Nothing of this conversion came out of a holding: the currency
            # given up was itself borrowed, so the taxpayer disposed of nothing
            # he owned. That is a determinate nil under §10, not an unknown —
            # drawing loan principal is not income (§3/4/b ZDP). Only when the
            # ledger shows the draw (audit V11); a fee sharing the legs' id
            # that came from held currency does not make it unknown.
            item_gain = Decimal("0")
            note = opening + _BORROWED_NOTE
        elif not realisations:
            # The ledger never saw this conversion: no TransactionID, or one
            # the Statement of Funds does not carry. That is not the "borrowed
            # currency" nil above -- the result is unknown (audit V11).
            item_gain = None
            note = opening + (
                f"Kurzový rozdíl NELZE URČIT — převod (TransactionID "
                f"{ev.ibkr_transaction_id or 'chybí'}) se v hotovostní knize "
                f"(Statement of Funds) nenašel. Výsledek NENÍ nula; do základu "
                f"nezahrnuto. Posuďte ručně."
            )
        elif not determined or len(determined) != len(recognised):
            # Unknown as soon as ONE recognised part is: summing the known
            # parts alone would file a partial result as the whole (combined
            # review of 2026-12, finding 6), unlike the next-year builder.
            item_gain = None
            undetermined = [r for r in recognised if not r.is_determined]
            note = opening + _undetermined_reason_cz(
                undetermined, today or date.today())
        else:
            item_gain = sum((r.gain_czk for r in determined), Decimal("0"))
            layers = [l for r in determined for l in r.realisation.layers]
            oldest = min((l.opened_on for l in layers if l.opened_on),
                         default=None)
            note = opening + (
                f"Kurzový rozdíl {item_gain:+.2f} Kč — spočítán FIFO nad "
                f"hotovostí z {len(layers)} nabývacích vrstev"
                + (f" (nejstarší {oldest})" if oldest else "")
                + f", výklad §10: {'úzký' if recognition is CzCurrencyRecognition.NARROW else 'široký'}. "
                + ("Zahrnuto do základu daně." if in_base else
                   "Do základu daně zatím NEZAHRNUTO — čeká na potvrzení "
                   "zápočtu ztrát uvnitř druhu příjmu a rozhodného data. "
                   "Posuďte ručně.")
            )

        item.is_taxable = bool(in_base and item_gain is not None)
        item.is_exempt = False
        item.included_in_tax_base = bool(in_base and item_gain is not None)
        item.qualifies_for_annual_limit = False
        if item_gain is not None:
            item.gain_loss_czk = item_gain
        item.tax_review_status = (
            CzTaxReviewStatus.RESOLVED
            if item.included_in_tax_base or (
                belongs_to is not None and not problems)
            else CzTaxReviewStatus.PENDING_MANUAL_REVIEW
        )
        item.tax_review_note = note
        if fx is not None and czk is None:
            item.fx_conversion_failed = True
        items.append(item)

    if currency_gains is not None and tax_year is not None:
        carried = currency_gains.realised_in_year_from_earlier_trades(tax_year)
        for tid, realisations in sorted(carried.items()):
            if tid in seen_ids:
                continue
            items.append(_currency_item_settled_this_year(
                tid, realisations, recognition, in_base, today,
                untrusted=bool(problems)))
    return items


_BORROWED_NOTE = (
    "Z §10 nevzniká příjem — pozbytá měna nepocházela z držených "
    "vrstev, nýbrž z úvěru u brokera (čerpání jistiny není příjem, "
    "§3 odst. 4 písm. b) ZDP). Kurzový výsledek se projeví až při "
    "splátce úvěru a je veden zvlášť. Posuďte ručně."
)

_UNTRUSTED_LEDGER_NOTE = (
    "Kurzový rozdíl nelze použít — hotovostní kniha (Statement of "
    "Funds) nesouhlasí se zůstatky, které uvádí IBKR, takže FIFO nad "
    "hotovostí je nespolehlivé. Do základu NEZAHRNUTO; NEPODÁVAT, "
    "dokud se kniha neopraví. Posuďte ručně."
)


def _currency_item_settled_this_year(tid, realisations, recognition, in_base,
                                     today, untrusted=False) -> CzTaxItem:
    """The item of a conversion traded in an earlier year and settled in this
    one (audit V13): realised -- and taxed -- now, though no event of this
    year's statements brings it in. Built from the ledger's own rows."""
    first = realisations[0].realisation
    settled = max(r.realisation.on for r in realisations)
    recognised = [r for r in realisations if r.recognised_under(recognition)]
    determined = [r for r in recognised if r.is_determined]
    quantity = sum((r.realisation.quantity for r in realisations), Decimal("0"))
    booked = getattr(first.source_record, "date", None)
    opening = (f"Pozbytí {quantity} {first.currency} převodem obchodovaným "
               f"{booked} a vypořádaným {settled} (TransactionID {tid}). ")
    if untrusted:
        item_gain = None
        note = opening + _UNTRUSTED_LEDGER_NOTE
    elif recognised and len(determined) == len(recognised):
        item_gain = sum((r.gain_czk for r in determined), Decimal("0"))
        note = opening + (
            f"Kurzový rozdíl {item_gain:+.2f} Kč patří do tohoto roku — "
            f"rozhodné je datum vypořádání. "
            + ("Zahrnuto do základu daně." if in_base else
               "Do základu daně zatím NEZAHRNUTO. Posuďte ručně.")
        )
    else:
        item_gain = None
        note = opening + _undetermined_reason_cz(
            [r for r in recognised if not r.is_determined] or recognised,
            today or date.today())
    movement = [r.realisation.movement_value for r in realisations]
    item = CzTaxItem(
        item_type=CzTaxItemType.CURRENCY_CONVERSION,
        section=CzTaxSection.CZ_10_CURRENCY,
        source_event_id=uuid.uuid5(uuid.NAMESPACE_OID, f"cz-fx-settled:{tid}"),
        event_date=settled.isoformat(),
        original_amount=quantity,
        original_currency=first.currency,
        amount_czk=(sum(movement, Decimal("0"))
                    if all(m is not None for m in movement) else None),
        asset_symbol=f"{first.currency}.?",
    )
    item.is_taxable = bool(in_base and item_gain is not None)
    item.is_exempt = False
    item.included_in_tax_base = bool(in_base and item_gain is not None)
    item.qualifies_for_annual_limit = False
    if item_gain is not None:
        item.gain_loss_czk = item_gain
    item.tax_review_status = (
        CzTaxReviewStatus.RESOLVED if item.included_in_tax_base
        else CzTaxReviewStatus.PENDING_MANUAL_REVIEW
    )
    item.tax_review_note = note
    return item


def _undetermined_reason_cz(undetermined, today: date) -> str:
    """Why a conversion's FX result cannot be stated, in the reader's terms.

    The causes call for different actions. A settlement date after *today*
    has no ČNB rate yet — a re-run after it fixes that by itself. A past day
    without a rate, or a consumed layer without an acquisition rate (an
    opening balance with no history behind it), needs a human.
    """
    if undetermined and all(r.awaits_future_rate(today) for r in undetermined):
        latest = max(r.realisation.on for r in undetermined)
        return (
            f"Kurzový rozdíl zatím NELZE určit — ČNB ke dni vypořádání "
            f"{latest} kurz ještě nevyhlásila (datum je v budoucnu). NENÍ to "
            f"nula. Spusťte výpočet znovu po {latest}."
        )
    if any(r.lacks_layer_rate for r in undetermined):
        return (
            "Kurzový rozdíl NELZE určit — u spotřebovaných vrstev chybí "
            "nabývací kurz (např. počáteční zůstatek bez historie). NENÍ to "
            "nula. Posuďte ručně."
        )
    days = sorted({str(r.realisation.on) for r in undetermined
                   if r.lacks_movement_rate and r.realisation.on})
    if days:
        return (
            f"Kurzový rozdíl NELZE určit — kurz ČNB ke dni {', '.join(days)} "
            f"se nepodařilo získat (ČNB nebyla dostupná, nebo kurz pro tuto "
            f"měnu nemá). NENÍ to nula. Spusťte výpočet znovu, až bude kurz "
            f"k dispozici; nepodávejte."
        )
    return "Kurzový rozdíl NELZE určit. NENÍ to nula. Posuďte ručně."


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------

def _convert(
    amount: Optional[Decimal],
    currency: Optional[str],
    date_str: str,
    fx: Optional[CzCurrencyConverter],
    fx_records: List[FxConversionRecord],
) -> Tuple[Optional[Decimal], Optional[FxConversionRecord]]:
    """Convert *amount* to CZK.  Returns (czk_amount, record).

    Behaviour:
    - ``amount is None`` → ``(None, None)``.
    - No FX converter configured (``fx is None``) → return the amount unchanged
      (the plugin runs in EUR mode and labels its output "amounts in EUR").
    - FX configured but the conversion cannot be performed (unparseable date, or
      no ČNB rate even after fallback) → ``(None, None)``.  The caller MUST treat
      a ``None`` CZK value as a *failed* conversion and flag the item for review.
      It must NEVER substitute the un-converted foreign amount into a CZK field —
      doing so would book e.g. 1000 USD as 1000 CZK (~22× understatement).
    """
    if amount is None:
        return None, None
    if fx is None:
        return amount, None
    if currency is None:
        currency = "EUR"
    dt = parse_ibkr_date(date_str)
    if dt is None:
        return None, None
    rec = fx.convert_to_czk(amount, currency, dt)
    if rec is None:
        return None, None
    fx_records.append(rec)
    return rec.converted_amount_czk, rec


def _convert_eur(
    eur_amount: Optional[Decimal],
    date_str: str,
    fx: Optional[CzCurrencyConverter],
    fx_records: List[FxConversionRecord],
) -> Tuple[Optional[Decimal], Optional[FxConversionRecord]]:
    return _convert(eur_amount, "EUR", date_str, fx, fx_records)


def cost_leg_czk(
    total_eur: Optional[Decimal],
    cost_date: str,
    components: Optional[List[Tuple[str, Decimal]]],
    fx: Optional[CzCurrencyConverter],
    fx_records: Optional[List[FxConversionRecord]] = None,
) -> Tuple[Optional[Decimal], Optional[FxConversionRecord]]:
    """The CZK acquisition cost of a long disposal (or a lot), per payment day.

    Each part of the cost converts at the rate of the day it was paid (NSS
    2 Afs 4/2019-35). Without *components* that is the whole *total_eur* on
    *cost_date* -- exactly the conversion this module always made. With them
    (a weighted average blends purchases of several days) every component
    converts on its own date; if any of them cannot be converted the cost is
    unknown, ``(None, None)``, and the caller flags the item.

    Shared with the optimal pairing's objective (``optimal_pairing``), so the
    cost the solver minimises is the cost that is filed.
    """
    records = fx_records if fx_records is not None else []
    if not components:
        return _convert_eur(total_eur, cost_date, fx, records)
    staged: List[FxConversionRecord] = []
    total = Decimal(0)
    first: Optional[FxConversionRecord] = None
    for day, amount in components:
        czk, rec = _convert_eur(amount, day, fx, staged)
        if czk is None:
            return None, None
        total += czk
        if first is None:
            first = rec
    records.extend(staged)
    return total, first


# --- Income items ----------------------------------------------------------

def _build_income_items(
    events: List[FinancialEvent],
    resolver: AssetResolver,
    fx: Optional[CzCurrencyConverter],
    fx_records: List[FxConversionRecord],
) -> Tuple[List[CzTaxItem], Dict[uuid.UUID, WithholdingTaxEvent]]:
    """
    Build income ``CzTaxItem``s from ``CashFlowEvent``s.

    Also collects a dict of ``WithholdingTaxEvent``s keyed by event_id
    for later linking.
    """
    items: List[CzTaxItem] = []
    wht_events: Dict[uuid.UUID, WithholdingTaxEvent] = {}

    for ev in events:
        if isinstance(ev, WithholdingTaxEvent):
            wht_events[ev.event_id] = ev
            continue

        if isinstance(ev, CorpActionStockDividend):
            # A taxable stock/scrip dividend is income at the FMV of the
            # received shares (the FIFO lot gets the same FMV as cost basis,
            # so skipping it here meant the income was never taxed at all).
            item = _build_stock_dividend_item(ev, resolver, fx, fx_records)
            if item is not None:
                items.append(item)
            continue

        if not isinstance(ev, CashFlowEvent):
            continue

        if ev.event_type == FinancialEventType.DIVIDEND_CASH:
            item_type = CzTaxItemType.DIVIDEND
            section = CzTaxSection.CZ_8_DIVIDENDS
        elif ev.event_type == FinancialEventType.DISTRIBUTION_FUND:
            item_type = CzTaxItemType.FUND_DISTRIBUTION
            section = CzTaxSection.CZ_8_DIVIDENDS
        elif ev.event_type == FinancialEventType.INTEREST_RECEIVED:
            item_type = CzTaxItemType.INTEREST
            section = CzTaxSection.CZ_8_INTEREST
        elif ev.event_type == FinancialEventType.INTEREST_PAID_STUECKZINSEN:
            # Accrued interest PAID on a bond purchase reduces §8 interest
            # income. The event stores the cost as a positive number, so it
            # enters as a NEGATIVE interest item (previously it silently
            # vanished and §8 interest was overstated by the paid accrual).
            item_type = CzTaxItemType.INTEREST
            section = CzTaxSection.CZ_8_INTEREST
        elif ev.event_type == FinancialEventType.INTEREST_PAID_DEBIT:
            # Margin/debit interest paid to the broker is NOT deductible from
            # §8 capital income for individuals (§8 allows no expense
            # deduction here), so it must not become a negative §8 item or
            # enter the FTC foreign-income base. The aggregator surfaces the
            # excluded total as a note on the interest section.
            continue
        else:
            continue

        sign = (
            Decimal("-1")
            if ev.event_type == FinancialEventType.INTEREST_PAID_STUECKZINSEN
            else Decimal("1")
        )

        # Prefer original currency for direct conversion
        orig_amt = ev.gross_amount_foreign_currency
        orig_cur = ev.local_currency
        if orig_amt is not None and orig_cur is not None:
            orig_amt = sign * orig_amt
            czk, fx_rec = _convert(orig_amt, orig_cur, ev.event_date, fx, fx_records)
        else:
            orig_amt = sign * ev.gross_amount_eur if ev.gross_amount_eur is not None else None
            orig_cur = "EUR"
            czk, fx_rec = _convert_eur(orig_amt, ev.event_date, fx, fx_records)

        asset = resolver.get_asset_by_id(ev.asset_internal_id)
        meta = _asset_meta(asset)

        amount_eur = (
            sign * ev.gross_amount_eur if ev.gross_amount_eur is not None else None
        )
        item = CzTaxItem(
            item_type=item_type,
            section=section,
            source_event_id=ev.event_id,
            event_date=ev.event_date,
            original_amount=orig_amt,
            original_currency=orig_cur,
            amount_eur=amount_eur,
            amount_czk=czk,
            fx=fx_rec,
            source_country=getattr(ev, "source_country_code", None),
            **meta,
        )
        if fx is not None and czk is None:
            item.fx_conversion_failed = True
        _mark_income_kind(item, ev)
        items.append(item)

    _mark_payments_in_lieu_charged(items)
    return items, wht_events


def _mark_income_kind(item: CzTaxItem, ev: CashFlowEvent) -> None:
    """Flag a substitute dividend (V25) or a return of capital (V24).

    The amounts stay as they are -- §8 dividend, conservatively -- because
    how either is taxed is a question for the tax advisor; the flag and the
    note make sure it is asked rather than settled by default.
    """
    if item.item_type not in (CzTaxItemType.DIVIDEND, CzTaxItemType.FUND_DISTRIBUTION):
        return
    desc = (getattr(ev, "ibkr_activity_description", None) or "").upper()
    if "IN LIEU" in desc:
        item.income_kind = "payment_in_lieu"
        item.tax_review_note = (
            "Náhradní platba za dividendu (Payment In Lieu) — vedena jako §8 "
            "dividenda se státem zdroje emitenta a se zápočtem daně; zda jde o "
            "příjem podle §8 a zda lze započíst, je otázka pro poradce."
        )
    elif "RETURN OF CAPITAL" in desc:
        item.income_kind = "return_of_capital"
        item.tax_review_note = (
            "IBKR ji označuje jako návratnost kapitálu (Return of Capital) — "
            "vedena konzervativně jako §8 dividenda, nabývací cena se nesnižuje; "
            "zda místo toho snížit nabývací cenu, je otázka pro poradce."
        )


def _mark_payments_in_lieu_charged(items: List[CzTaxItem]) -> None:
    """A NEGATIVE substitute dividend with no positive row it reverses is a
    payment charged to a short seller (audit X25): a cost, not negative §8
    income. A negative row that mirrors a positive one of the same security
    is a reversal and stays where it is, netting the original."""
    lieu = [it for it in items if it.income_kind == "payment_in_lieu"]
    positives = [it for it in lieu if (it.original_amount or 0) > 0]
    for it in lieu:
        if it.original_amount is None or it.original_amount >= 0:
            continue
        twin = next((p for p in positives
                     if p.asset_id == it.asset_id
                     and p.original_amount == -it.original_amount
                     and p.original_currency == it.original_currency), None)
        if twin is not None:
            positives.remove(twin)
            continue
        it.income_kind = "payment_in_lieu_debit"
        it.tax_review_note = (
            "Záporná náhradní platba za dividendu bez kladného protějšku v tomto "
            "roce — buď ÚČTOVANÁ krátkému prodejci (výdaj, ne záporný příjem §8), "
            "nebo storno platby z loňského roku. Z dividend vyřazena; posuďte "
            "ručně."
        )


def _build_stock_dividend_item(
    ev: CorpActionStockDividend,
    resolver: AssetResolver,
    fx: Optional[CzCurrencyConverter],
    fx_records: List[FxConversionRecord],
) -> Optional[CzTaxItem]:
    """§8 dividend item for a taxable stock/scrip dividend, valued at FMV."""
    if ev.quantity_new_shares_received is None or ev.quantity_new_shares_received <= Decimal(0):
        return None
    if ev.fmv_per_new_share_eur is None:
        logger.error(
            f"Stock dividend event {ev.event_id}: missing fmv_per_new_share_eur — "
            "cannot value the dividend income. Review FMV data."
        )
        return None

    total_fmv_eur = ev.quantity_new_shares_received * ev.fmv_per_new_share_eur
    czk, fx_rec = _convert_eur(total_fmv_eur, ev.event_date, fx, fx_records)

    asset = resolver.get_asset_by_id(ev.asset_internal_id)
    meta = _asset_meta(asset)

    item = CzTaxItem(
        item_type=CzTaxItemType.DIVIDEND,
        section=CzTaxSection.CZ_8_DIVIDENDS,
        source_event_id=ev.event_id,
        event_date=ev.event_date,
        original_amount=total_fmv_eur,
        original_currency="EUR",
        amount_eur=total_fmv_eur,
        amount_czk=czk,
        fx=fx_rec,
        quantity=ev.quantity_new_shares_received,
        **meta,
    )
    item.tax_review_note = (
        f"Stock dividend: {ev.quantity_new_shares_received} share(s) valued at "
        f"FMV {ev.fmv_per_new_share_eur} EUR/share (the FIFO lot carries the "
        "same FMV as cost basis)."
    )
    if fx is not None and czk is None:
        item.fx_conversion_failed = True
    return item


# --- WHT linking -----------------------------------------------------------

# Most common treaty WHT rate — used ONLY as a tie-break when several
# same-day income items are plausible targets for one WHT event.
_WHT_RATE_ANCHOR = Decimal("0.15")


def _pick_wht_target(
    wht: WithholdingTaxEvent,
    candidates: List[CzTaxItem],
) -> CzTaxItem:
    """Choose the income item a WHT event most plausibly belongs to.

    Prefer items without a WHT already attached, then the item whose
    implied WHT/income ratio is closest to the most common treaty rate.
    (A dict-overwrite previously sent every same-day WHT to one item,
    where the per-item FTC cap swallowed part of the credit.)
    """
    wht_amount = wht.gross_amount_foreign_currency

    def _key(it: CzTaxItem):
        income = it.original_amount or it.amount_eur
        if wht_amount is not None and income is not None and income > Decimal(0):
            closeness = ((wht_amount.copy_abs() / income) - _WHT_RATE_ANCHOR).copy_abs()
        else:
            closeness = Decimal("999")
        return (len(it.wht_records) > 0, closeness)

    return min(candidates, key=_key)


def _link_wht(
    income_items: List[CzTaxItem],
    wht_events: Dict[uuid.UUID, WithholdingTaxEvent],
    resolver: AssetResolver,
    fx: Optional[CzCurrencyConverter],
    fx_records: List[FxConversionRecord],
) -> set:
    """Attach WHT events to their parent income items.

    Linking strategy (in priority order):
    1. ``wht.taxed_income_event_id`` matches an income item's ``source_event_id``.
    2. Same ``asset_internal_id`` + same ``event_date``.
    3. Same ``asset_internal_id`` (nearest date, ±3 days).

    Returns the set of WHT event IDs that could NOT be linked.
    """
    linked_wht_ids: set = set()

    # Index income items by event_id and by (asset_id, date)
    by_event_id: Dict[uuid.UUID, CzTaxItem] = {
        it.source_event_id: it for it in income_items
    }
    by_asset_date: Dict[Tuple, List[CzTaxItem]] = {}
    by_asset: Dict[uuid.UUID, List[CzTaxItem]] = {}
    for it in income_items:
        if it.asset_id is not None:
            by_asset_date.setdefault((it.asset_id, it.event_date), []).append(it)
            by_asset.setdefault(it.asset_id, []).append(it)

    for wht_id, wht in wht_events.items():
        target: Optional[CzTaxItem] = None

        # Strategy 1: explicit link
        if wht.taxed_income_event_id and wht.taxed_income_event_id in by_event_id:
            target = by_event_id[wht.taxed_income_event_id]

        # Strategy 2: same asset + same date (multiple same-day income items
        # are possible — pick the most plausible, don't overwrite)
        if target is None:
            candidates = by_asset_date.get((wht.asset_internal_id, wht.event_date))
            if candidates:
                target = _pick_wht_target(wht, candidates)

        # Strategy 3: same asset, nearest date within ±3 days
        if target is None and wht.asset_internal_id in by_asset:
            wht_dt = parse_ibkr_date(wht.event_date)
            if wht_dt:
                candidates = by_asset[wht.asset_internal_id]
                best = None
                best_delta = 999
                for c in candidates:
                    c_dt = parse_ibkr_date(c.event_date)
                    if c_dt:
                        delta = abs((c_dt - wht_dt).days)
                        if delta <= 3 and delta < best_delta:
                            best = c
                            best_delta = delta
                if best is not None:
                    target = best

        if target is None:
            # Cannot link — will be emitted as standalone item
            continue

        # Build WHT record
        orig_amt = wht.gross_amount_foreign_currency
        orig_cur = wht.local_currency
        if orig_amt is not None and orig_cur is not None:
            czk, fx_rec = _convert(orig_amt, orig_cur, wht.event_date, fx, fx_records)
        else:
            orig_amt = wht.gross_amount_eur or Decimal(0)
            orig_cur = "EUR"
            czk, fx_rec = _convert_eur(wht.gross_amount_eur, wht.event_date, fx, fx_records)

        wht_rec = CzWhtRecord(
            wht_event_id=wht.event_id,
            event_date=wht.event_date,
            original_amount=orig_amt if orig_amt is not None else Decimal(0),
            original_currency=orig_cur or "EUR",
            amount_czk=czk,
            fx=fx_rec,
            source_country=getattr(wht, "source_country_code", None),
        )
        if fx is not None and czk is None:
            target.fx_conversion_failed = True
        target.wht_records.append(wht_rec)
        linked_wht_ids.add(wht_id)

    return set(wht_events.keys()) - linked_wht_ids


# --- Unlinked WHT items ----------------------------------------------------

# Interest-withholding description pattern (mirrors the core WHT linker).
_INTEREST_WHT_PATTERN = re.compile(
    r"WITHHOLDING\s*(?:@\s*\d{1,3}(?:\.\d+)?%)?\s*ON\s*(?:CREDIT\s*)?INT",
    re.IGNORECASE,
)

def _build_unlinked_wht_items(
    unlinked_ids: set,
    wht_events: Dict[uuid.UUID, WithholdingTaxEvent],
    resolver: AssetResolver,
    fx: Optional[CzCurrencyConverter],
    fx_records: List[FxConversionRecord],
) -> List[CzTaxItem]:
    """Create standalone ``CzTaxItem`` for each WHT that could not be linked.

    These items appear in the output with ``item_type=OTHER`` and carry
    the WHT as a self-referencing ``CzWhtRecord`` so the amount is not lost.
    """
    items: List[CzTaxItem] = []
    for wht_id in unlinked_ids:
        wht = wht_events.get(wht_id)
        if wht is None:
            continue

        orig_amt = wht.gross_amount_foreign_currency
        orig_cur = wht.local_currency
        if orig_amt is not None and orig_cur is not None:
            czk, fx_rec = _convert(orig_amt, orig_cur, wht.event_date, fx, fx_records)
        else:
            orig_amt = wht.gross_amount_eur or Decimal(0)
            orig_cur = "EUR"
            czk, fx_rec = _convert_eur(wht.gross_amount_eur, wht.event_date, fx, fx_records)

        asset = resolver.get_asset_by_id(wht.asset_internal_id)
        meta = _asset_meta(asset)

        wht_rec = CzWhtRecord(
            wht_event_id=wht.event_id,
            event_date=wht.event_date,
            original_amount=orig_amt if orig_amt is not None else Decimal(0),
            original_currency=orig_cur or "EUR",
            amount_czk=czk,
            fx=fx_rec,
            source_country=getattr(wht, "source_country_code", None),
        )

        # Classify by likely underlying income: interest-style WHT (broker
        # interest on cash balances, "WITHHOLDING ... ON CREDIT INT" rows)
        # belongs to the interest section — hardcoding dividends misstated
        # the per-section wht_paid figures.
        desc = (wht.ibkr_activity_description or "").upper()
        is_interest_like = bool(_INTEREST_WHT_PATTERN.search(desc)) or (
            getattr(asset, "asset_category", None) == AssetCategory.CASH_BALANCE
        )
        section = (
            CzTaxSection.CZ_8_INTEREST if is_interest_like
            else CzTaxSection.CZ_8_DIVIDENDS
        )

        item = CzTaxItem(
            item_type=CzTaxItemType.OTHER,
            section=section,
            source_event_id=wht.event_id,
            event_date=wht.event_date,
            original_amount=orig_amt,
            original_currency=orig_cur,
            amount_eur=wht.gross_amount_eur,
            amount_czk=czk,
            fx=fx_rec,
            wht_records=[wht_rec],
            **meta,
        )
        item.tax_review_note = "Unlinked WHT — no matching income event found"
        if is_unlinked_wht_refund(item):
            # A refund nothing in this year can be linked to: typically tax
            # withheld in an earlier year and returned now. It does not reduce
            # the tax paid this year, and whether it changes anything depends
            # on what was credited back then (audit X05, owner's choice of
            # 2026-12-02: keep it out of this year's figure, review it).
            item.tax_review_status = CzTaxReviewStatus.PENDING_MANUAL_REVIEW
            item.tax_review_note = (
                f"Vratka srážkové daně ({orig_amt} {orig_cur}, {wht.event_date}), "
                f"kterou nelze spárovat s žádným příjmem ani srážkou tohoto roku "
                f"— nejspíš vratka daně z dřívějšího roku. Do daně zaplacené "
                f"v zahraničí za tento rok se nepočítá. Byla-li vrácená daň "
                f"v původním roce započtena (Příloha č. 3), podejte za ten rok "
                f"dodatečné přiznání; vratka daně sražené nad smluvní sazbu "
                f"zápočet nemění."
            )
        if fx is not None and czk is None:
            item.fx_conversion_failed = True
        items.append(item)

    return items


# --- Disposal items --------------------------------------------------------

# Realization types where the position was opened by a SALE and closed by a
# purchase (or expiry): the cash flows are reversed relative to a long
# position — proceeds were received at rgl.acquisition_date (opening) and the
# cost was paid at rgl.realization_date (cover/close).
_SHORT_REALIZATION_TYPES = {
    RealizationType.SHORT_POSITION_COVER,
    RealizationType.OPTION_TRADE_CLOSE_SHORT,
    RealizationType.OPTION_EXPIRED_SHORT,
}


def _build_disposal_items(
    rgls: List[RealizedGainLoss],
    resolver: AssetResolver,
    fx: Optional[CzCurrencyConverter],
    fx_records: List[FxConversionRecord],
) -> List[CzTaxItem]:
    items: List[CzTaxItem] = []

    for rgl in rgls:
        cat = rgl.asset_category_at_realization
        # Prefer classifier's section if already set on the RGL
        section = getattr(rgl, "cz_tax_section", None) or category_to_cz_section(cat.name)

        # Determine item type
        if cat in (AssetCategory.OPTION, AssetCategory.CFD):
            if rgl.realization_type in (RealizationType.OPTION_EXPIRED_LONG, RealizationType.OPTION_EXPIRED_SHORT):
                item_type = CzTaxItemType.OPTION_EXPIRY_WORTHLESS
            elif rgl.realization_type in (RealizationType.OPTION_TRADE_CLOSE_LONG, RealizationType.OPTION_TRADE_CLOSE_SHORT):
                item_type = CzTaxItemType.OPTION_CLOSE
            else:
                item_type = CzTaxItemType.OPTION_CLOSE
        else:
            item_type = CzTaxItemType.SECURITY_DISPOSAL

        # FX conversion (NSS 2 Afs 4/2019-35): each cash flow is converted at
        # the rate of the day it actually occurred, so the currency movement
        # between the two legs is reflected in the §10 gain. A single
        # sale-date rate applied to BOTH legs (the prior practice the Supreme
        # Administrative Court rejected) is NOT used.
        #
        # For LONG positions the cost was paid at acquisition and the proceeds
        # received at disposal. For SHORT positions (short cover, closing or
        # expiry of a written option) the RGL date semantics are reversed:
        # the proceeds were received when the position was OPENED
        # (= rgl.acquisition_date) and the cost was paid at the COVER
        # (= rgl.realization_date).
        is_short = rgl.realization_type in _SHORT_REALIZATION_TYPES
        if is_short:
            cost_date = rgl.realization_date
            proceeds_date = rgl.acquisition_date or rgl.realization_date
        else:
            # Per-leg FX (NSS 2 Afs 4/2019-35): the cost leg converts at the rate
            # of the day the cost was actually paid. For a holding carried over by
            # a qualified merger (§23b/§23c) no cash moved at the merger — the
            # cost was paid when the OLD share was bought, which is exactly
            # holding_period_start. Byte-identical for every non-carried lot.
            # If a future cash-boot merger breaks that coincidence, give FifoLot a
            # dedicated cost_basis_date rather than overloading this field.
            cost_date = (
                rgl.holding_period_start or rgl.acquisition_date or rgl.realization_date
            )
            proceeds_date = rgl.realization_date
        if is_short:
            cost_czk, fx_cost = _convert_eur(rgl.total_cost_basis_eur, cost_date, fx, fx_records)
        else:
            cost_czk, fx_cost = cost_leg_czk(
                rgl.total_cost_basis_eur, cost_date,
                getattr(rgl, "cost_basis_components_eur", None), fx, fx_records)
        proceeds_czk, fx_proceeds = _convert_eur(rgl.total_realization_value_eur, proceeds_date, fx, fx_records)
        # The same proceeds before the costs of the sale, at the same day's
        # rate: what the annual limit is tested on (audit V15). Converted
        # into a scratch list so the audit trail keeps one record per leg.
        before_costs_eur = getattr(rgl, "total_realization_value_before_costs_eur", None)
        before_costs_czk: Optional[Decimal] = None
        if before_costs_eur is not None:
            before_costs_czk, _ = _convert_eur(before_costs_eur, proceeds_date, fx, [])

        # §10 gain in CZK = proceeds(@sale) − cost(@acquisition).
        gl_czk: Optional[Decimal] = None
        if cost_czk is not None and proceeds_czk is not None:
            gl_czk = proceeds_czk - cost_czk

        asset = resolver.get_asset_by_id(rgl.asset_internal_id)
        meta = _asset_meta(asset)

        item = CzTaxItem(
            item_type=item_type,
            section=section,
            source_event_id=rgl.originating_event_id,
            event_date=rgl.realization_date,
            acquisition_date=rgl.acquisition_date,
            holding_period_start=rgl.holding_period_start,
            holding_period_start_estimated=getattr(
                rgl, "holding_period_start_estimated", False),
            holding_period_days=rgl.holding_period_days,
            original_amount=rgl.gross_gain_loss_eur,
            original_currency="EUR",
            amount_eur=rgl.gross_gain_loss_eur,
            amount_czk=gl_czk,
            cost_basis_eur=rgl.total_cost_basis_eur,
            proceeds_eur=rgl.total_realization_value_eur,
            gain_loss_eur=rgl.gross_gain_loss_eur,
            cost_basis_czk=cost_czk,
            proceeds_czk=proceeds_czk,
            gain_loss_czk=gl_czk,
            fx=fx_proceeds,
            fx_cost_basis=fx_cost,
            fx_proceeds=fx_proceeds,
            quantity=rgl.quantity_realized,
            is_short_position=is_short,
            acquisition_date_estimated=getattr(rgl, "is_acquisition_estimated", False),
            category_needs_review=category_requires_manual_review(cat.name),
            **meta,
        )
        item.proceeds_before_costs_eur = before_costs_eur
        item.proceeds_before_costs_czk = before_costs_czk
        if fx is not None and (cost_czk is None or proceeds_czk is None):
            item.fx_conversion_failed = True
        items.append(item)

    return items
