# src/webapp/services.py
"""
Service layer of the local web GUI.

Every capability lives here first; web routes (and later MCP tools) are thin
wrappers. This module deliberately imports NO web framework — it is plain
engine-as-a-library orchestration, unit-testable without FastAPI.

Data layout:
- inputs:  ``data/webapp/<year>/<canonical name>`` (see settings.SLOT_FILES)
- runs:    ``out/webapp_runs/<run_id>/`` with ``inputs/`` (the exact merged
           files the engine consumed), ``meta.json``, ``result.<mode>.json``,
           ``result.<mode>.xlsx``, ``result.<mode>.pdf``, ``form.<mode>.json``

Trades and corporate actions are merged across ALL dataset years <= the tax
year (ascending) before a run: the engine reconstructs start-of-year FIFO
lots by replaying pre-tax-year trades, so history must be present. Cash
transactions are taken from the tax year only (out-of-year income events are
filtered by the engine anyway). ``positions_start`` falls back to the
previous year's ``positions_end``; ``corp_actions`` falls back to a
header-only file.
"""
from __future__ import annotations

import csv
import hashlib
import logging
import re
import secrets
import shutil
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from dataclasses import dataclass, field
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import src.config as config
from src.countries.cz.aggregation_service import (
    cz_fx_setup, run_cz_aggregation, run_cz_compare,
)
from src.countries.cz.config import CzTaxConfig
from src.countries.cz.time_test import time_test_deadline
from src.engine.pairing import (
    PairingHistory, PairingMethod, coerce as coerce_pairing_method,
)
from src.parsers.positions_parser import parse_positions_csv
from src.parsers.statement_of_funds_parser import (
    EndingBalances, ending_balances, parse_statement_of_funds_csv,
)
from src.pipeline_runner import run_core_processing_pipeline
from src.utils.decimal_context import setup_decimal_context
from src.utils.type_utils import parse_ibkr_date
from src.webapp import settings
from src.webapp.ibkr_flex import (
    FLEX_SLOT_LABELS,
    FLEX_SLOTS,
    INTER_QUERY_DELAY_S,
    FlexConfig,
    FlexFetchError,
    fetch_statement,
    load_flex_config,
    save_flex_config,
)
from src.webapp.jobs import JobRunner, JobState, engine_file_lock
from src.webapp.serializers import dump_json, format_quantity, load_json

logger = logging.getLogger(__name__)

FX_MODES = ("daily", "uniform", "compare")
# Single-method pairing choices offered in the web GUI (the full FX×method
# matrix / 'compare' lives on the CLI — `--cz-pairing-method compare`).
PAIRING_METHODS = ("fifo", "lifo", "weighted_average", "optimal")

# Result items that represent a realized §10 disposal (carry gain/loss legs).
DISPOSAL_ITEM_TYPES = ("SECURITY_DISPOSAL", "OPTION_CLOSE", "OPTION_EXPIRY_WORTHLESS")

# Initial ordering of the per-symbol disposal rows. "gain_desc" is the default
# because the question being asked is "what did I earn on" — ordering by
# magnitude answers a different one, putting the worst loss above every
# moderate win. The table is click-sortable, so this only sets the first view.
DISPOSAL_SORTS = {
    "gain_desc": (lambda a: a["gain_loss_czk"], True),
    "gain_asc": (lambda a: a["gain_loss_czk"], False),
    "abs_desc": (lambda a: abs(a["gain_loss_czk"]), True),
    "proceeds_desc": (lambda a: a["proceeds_czk"], True),
    "symbol": (lambda a: a["symbol"], False),
}
DEFAULT_DISPOSAL_SORT = "gain_desc"


def symbol_matches(sym: str, category: Optional[str],
                   description: Optional[str], want: str) -> bool:
    """Whether a result row belongs to the ticker the user typed.

    A stock symbol also claims the options written on it, in both key styles
    (OCC ``PYPL  260731C00061000`` and marker-first ``C TUI  20260619 9 M``),
    plus a description-prefix fallback for listings whose stock ticker differs
    from the option key's underlying token (stock ``TUI1`` vs option
    ``C TUI …`` — IBKR's option description opens with the stock ticker,
    "TUI1 19DEC25 6.4 C").

    Shared by the disposals ranking and the items list so typing a ticker
    means the same thing on both.
    """
    if not want:
        return True
    up = sym.upper()
    if up == want:
        return True
    if category != "OPTION":
        return False
    if _OCC_KEY_TAIL.search(up):               # OCC: underlying first
        return up.startswith(want + " ")
    if (up[:2] in ("C ", "P ")                 # marker-first key style
            and up[2:].lstrip().startswith(want + " ")):
        return True
    return (description or "").upper().startswith(want + " ")


def item_matches(it: Dict[str, Any], *, category: Optional[str] = None,
                 date_from: Optional[str] = None,
                 date_to: Optional[str] = None) -> bool:
    """Category and date-window filter shared by the disposals and items views.

    Category keys on ``asset_category``, never ``item_type``: a CFD is emitted
    as ``OPTION_CLOSE`` (item_builder), so an item_type filter would silently
    count CFDs among the options.

    Both date bounds are inclusive and expect a full ISO ``YYYY-MM-DD``, which
    is what ``<input type="date">`` submits and which compares correctly as a
    string. A row with no date falls outside any window that is set.
    """
    if category and (it.get("asset_category") or "") != category:
        return False
    if date_from or date_to:
        when = it.get("event_date") or ""
        if date_from and when < date_from:
            return False
        if date_to and when > date_to:
            return False
    return True


def parse_date_bound(value: Optional[str], field: str) -> Optional[str]:
    """Validate one inclusive date bound and return it canonicalised.

    The window is compared as TEXT, which is exact for ``YYYY-MM-DD`` and
    silently wrong for anything else. ``"2026-03"`` sorts below every day in
    March, so passing it as ``date_to`` excludes the whole month and the caller
    is told there were no disposals — an answer indistinguishable from the truth,
    and an MCP client has no way to notice it asked wrongly. So a malformed
    bound raises rather than quietly emptying the result.

    ``"20260315"`` is a valid ISO date but a WRONG comparison key (it sorts
    above every hyphenated one), which is why the parsed date is re-rendered
    rather than the input passed through.
    """
    if value in (None, ""):
        return None
    text = str(value).strip()
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        raise ValueError(
            f"{field} musí být datum ve formátu YYYY-MM-DD — dostal jsem "
            f"{text!r}. Zkrácený zápis jako '2026-03' by tiše vyprázdnil "
            f"výsledek, proto ho neberu."
        ) from None


def parse_date_window(date_from: Optional[str], date_to: Optional[str]
                      ) -> Tuple[Optional[str], Optional[str]]:
    """Both bounds validated, and refused if they exclude everything."""
    start = parse_date_bound(date_from, "date_from")
    end = parse_date_bound(date_to, "date_to")
    if start and end and start > end:
        raise ValueError(
            f"date_from ({start}) je po date_to ({end}) — takové okno nemůže "
            f"nic obsahovat."
        )
    return start, end


def _qty_display(value: Any) -> str:
    """FIFO quantities carry eight tail zeros; "5.00000000" reads as noise.

    Same formatting as the ``qty`` template filter, but **empty** rather than a
    dash for a missing value: this one is baked into the options payload, where
    the card renders it bare.
    """
    if value in (None, ""):
        return ""
    return format_quantity(value)

# Sell-target ladder ("prodejní zóny") — user state, not a run artifact.
SELL_TARGETS_FILE = "sell_targets.json"
SELL_TARGETS_LOCK = "sell_targets.lock"
SELL_TARGETS_VERSION = 1
MAX_ZONES_PER_SYMBOL = 10
MAX_TARGET_SYMBOLS = 200
MAX_IMPORT_LINES = 500

# Which run each closed year was FILED with -- user state, not a run artifact.
# The start-of-year lots of a later year are rebuilt by replaying the earlier
# years, each with the method it was filed with (audit V04); an unmarked year
# is taken as filed FIFO.
FILED_YEARS_FILE = "filed_years.json"
FILED_YEARS_LOCK = "filed_years.lock"
FILED_YEARS_VERSION = 1

# Live quotes are one HTTP round trip per symbol (~200 ms), fetched inline by
# the sell-zone ladder before it can render. Measured on the real portfolio:
# 24 holdings took 4.5 s serially. Pure I/O, so a small pool collapses that to
# roughly one round trip; kept modest because it is all one host.
QUOTE_FETCH_WORKERS = 8

# Slices the allocation doughnut draws before folding the rest into "ostatní".
# 12 keeps the legend readable; the book runs to 36 rows, so the fold matters.
ALLOCATION_SLICES = 12

# Bumped whenever the live-valuation headline changes meaning, so stored
# snapshots computed the old way are never charted next to new ones. v2: option
# contracts are valued at their multiplier and written legs subtract — worth
# ~+11% on the real book, which the trend chart drew as an overnight gain. v3:
# the headline is the NET value — positions plus the cash ledger, margin debt
# included. A valuation without a cash ledger still yields the positions-only
# figure and is tagged v2, so each card charts its own comparable series.
VALUATION_FORMULA_VERSION = "v3"
POSITIONS_ONLY_FORMULA_VERSION = "v2"

# How far a payer's effective withholding rate may sit above its treaty cap
# before the dividends page calls it over-withheld. Half a point: the per-item
# cap is rounded to whole hellers, so several small payouts can land a few
# hundredths over 15% with nothing actually wrong (e.g. 30.06 on 200.00 =
# 15.03%). Every real gap is an order of magnitude wider — US 30 vs 15,
# SE 30 vs 15, CH 35 vs 15, IE 25 vs 15.
TREATY_RATE_TOLERANCE = Decimal("0.005")

# Days to expiry at which a written in-the-money contract stops being something
# to watch and becomes something to act on. An American option can be assigned
# any day it is in the money, but it clusters at expiry and around ex-dividend
# dates — which this tool cannot see, so time and moneyness are the whole
# signal here.
ASSIGNMENT_URGENT_DAYS = 7
ASSIGNMENT_NEAR_DAYS = 30

# Fuzzy description→symbol matching for the spreadsheet import. Deliberately
# strict: a WRONG symbol in a sell plan is far worse than an unresolved row the
# user picks from a dropdown. Measured on the real sheet, 0.72 keeps the good
# matches (KWEB .95, BABA .89, FLXK .88) and rejects the dangerous near-miss
# ("Duolingo Inc" scored .58 against PYPL). MARGIN forces a clear winner.
_MATCH_THRESHOLD = 0.72
_MATCH_MARGIN = 0.08

# Thousands separators a Czech spreadsheet paste can carry: plain space,
# no-break, narrow no-break, thin.
_DEC_JUNK = str.maketrans("", "", "    ")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _lot_is_exempt(lot: Dict[str, Any], time_test_applies: bool,
                   today: date) -> Optional[bool]:
    """Is this lot past the §4/1/u holding test?

    Returns ``None`` for "cannot tell" — ``time_test_deadline`` is absent
    whenever an acquisition date was estimated, and such a lot must never be
    silently counted as exempt OR as taxable. Callers that need a hard bool
    (the sale simulator) treat ``None`` as not-exempt, which is the
    conservative direction.

    Single source of truth so the simulator and the sell-zone overview cannot
    drift apart on what "exempt" means.
    """
    if not time_test_applies:
        return False
    deadline = lot.get("time_test_deadline")
    if not deadline:
        return None
    return today > date.fromisoformat(deadline)


def _norm_text(value: Any) -> str:
    """Diacritic-free, punctuation-free, lowercase, single-spaced.

    Used for both header detection and description matching, so "Wix.Com Ltd"
    and "WIX.COM LTD" collapse to the same key.
    """
    s = unicodedata.normalize("NFKD", str(value or ""))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


def _split_import_line(line: str) -> List[str]:
    """Split one pasted line into fields.

    Tab first (a Sheets/Excel paste is TSV), then semicolon (Czech Excel CSV).
    Plain comma is NEVER a delimiter — it collides with the Czech decimal
    comma, and "1 234,50" would silently become two columns.
    """
    if "\t" in line:
        parts = line.split("\t")
    elif ";" in line:
        parts = line.split(";")
    else:
        parts = re.split(r"\s{2,}", line)
    return [p.strip() for p in parts]


def _parse_decimal_cz(text: Any, field: str) -> Decimal:
    """Parse a Czech-formatted decimal ("1 234,50", "70", "12,5 %") → Decimal.

    Shared by the form path and the bulk-import path so the two can never
    drift apart. Raises ValueError with a Czech message the routes surface
    verbatim as a flash.
    """
    raw = str(text or "").strip()
    cleaned = raw.translate(_DEC_JUNK)
    for junk in ("Kč", "CZK", "$", "%"):
        cleaned = cleaned.replace(junk, "")
    cleaned = cleaned.replace(",", ".")
    if not cleaned:
        raise ValueError(f"Chybí {field}.")
    try:
        value = Decimal(cleaned)
    except (InvalidOperation, ArithmeticError):
        raise ValueError(f"{field.capitalize()} není číslo: {raw!r}.") from None
    if not value.is_finite():
        raise ValueError(f"{field.capitalize()} není konečné číslo: {raw!r}.")
    return value

# OCC option keys end with yymmdd + C/P + 8-digit strike ("SYNO  281215P00010000").
_OCC_KEY_TAIL = re.compile(r"\d{6}[CP]\d{8}$")

# The same two key styles, captured. IBKR's positions statement exports neither
# Strike, Expiry nor Put/Call, so a positions-only refresh has to read them back
# out of the contract key itself.
_OCC_KEY = re.compile(r"(?P<ymd>\d{6})(?P<kind>[CP])(?P<strike>\d{8})$")
_MARKER_KEY = re.compile(
    r"^(?P<kind>[CP])\s+\S+\s+(?P<ymd>\d{8})\s+(?P<strike>\d+(?:\.\d+)?)")


def parse_option_key(symbol: str) -> Dict[str, Any]:
    """Recover strike, expiry and Call/Put from an option's contract key.

    Handles both styles IBKR emits — OCC with the underlying first
    ("SYNB  280121C00025000" → 2028-01-21 call, strike 25) and the
    marker-first European form ("C TUI  20260918 8 M" → 2026-09-18 call,
    strike 8). Unknown shapes come back all ``None`` rather than guessed.
    """
    blank = {"option_type": None, "strike_price": None, "expiry_date": None}
    key = (symbol or "").strip().upper()
    if not key:
        return blank

    occ = _OCC_KEY.search(key)
    if occ:
        try:
            expiry = datetime.strptime(occ["ymd"], "%y%m%d").date()
        except ValueError:
            return blank
        # OCC pads the strike to eight digits in thousandths of a unit.
        strike = Decimal(occ["strike"]) / Decimal(1000)
        return {"option_type": occ["kind"], "expiry_date": expiry.isoformat(),
                "strike_price": strike}

    marker = _MARKER_KEY.match(key)
    if marker:
        try:
            expiry = datetime.strptime(marker["ymd"], "%Y%m%d").date()
        except ValueError:
            return blank
        return {"option_type": marker["kind"], "expiry_date": expiry.isoformat(),
                "strike_price": Decimal(marker["strike"])}
    return blank

# Placeholder account label until real multi-account support lands. Runs are
# tagged with the IBKR account id(s) found in their inputs; a run with no
# account column falls back to this so the dashboard can always group by one.
DEFAULT_ACCOUNT = "default"
# IBKR statements name the account column differently per report; trades/cash/
# corp actions use ClientAccountID, positions use AccountId in some exports.
_ACCOUNT_COLUMNS = ("ClientAccountID", "AccountId", "AccountAlias")
# Bump when the fingerprint recipe changes, OR when an engine change makes the
# same inputs produce a different result — the hash covers inputs only, so
# without a bump the cache happily serves a run computed by the old code.
# v2: §4 odst. 1 letter corrected (w → u/t) and time-test-exempt proceeds now
#     count toward the 100k limit sum.
# v3: the holding period is measured from holding_period_start, so the frozen
#     time_test_deadline in portfolio.json and the CZK cost basis of a carried
#     lot both change.
# v4: a stock-for-stock merger is now applied (carry-over or taxable disposal)
#     instead of aborting the run.
# v5: option contracts are valued at their multiplier and written legs counted;
#     a commission rebate lowers the basis instead of raising it; SE/CN/HK/KZ
#     gained verified treaty caps below the old 15% default (SE alone moves the
#     2025 tax by ~70 CZK); ř. 329 and the per-state sheets changed meaning.
#     Same inputs, different figures — every earlier run must be recomputed
#     rather than served from cache.
# v6: no tax figure changes — the portfolio SNAPSHOT gained fields (each lot's
#     cost in the currency it was bought in, and in CZK at its acquisition-date
#     rate). The cache hands back a whole earlier run directory, so without a
#     bump a recompute would serve a portfolio.json that predates the fields and
#     the positions page would show dashes forever.
# v7: the ČNB rate cache no longer serves the previous day's sheet for a day
#     that was first asked about before its afternoon fixing. Entries written
#     by the old code are re-checked against ČNB on first use, so a run that
#     converted on such a day now gets a different CZK figure from the same
#     statements — and the fingerprint does not cover the rate cache, so only
#     a bump retires the runs computed from the wrong rates.
# v9: options and corporate actions (v8 was set aside for the §16a /
#     treaty-cap batch, developed in parallel; that one landed later, as
#     v10). An option on an ETF carries its premium into the
#     delivered shares; a delivery is matched to its exercise/assignment on the
#     side as well; an exercise or assignment that delivers nothing is closed
#     on the option at the amount on its row; a merger finds its acquirer by
#     ISIN; a split reported as two rows is applied once and follows the new
#     ISIN; a corporate action with no handler is reported and its shares held
#     as a zero-cost placeholder. Statements with any of these events give
#     different figures — or a result where the run used to stop.
# v10: six corrections to the tax and credit figures (audit 2026-11, batch
#     2). Not v8, which was never released: v9 reached main first, and a run
#     stamped v9 was computed without these corrections, so it has to count
#     as older too.
#     The §16a comparison now moves foreign interest into the separate base
#     together with the dividends, keeps the taxable §10 currency result in
#     the general base of that scenario, divides the §38f ratio there by the
#     unrounded base like the general path, and no longer reports a difference
#     of rounding as a saving — its figures and its advice change. Korean
#     dividends are credited at the 5 % treaty rate instead of the 15 %
#     default, which raises the tax. A tax row between two same-size income
#     rows is linked by its TransactionID instead of a per-run uuid, which
#     decides where the per-item credit cap falls. The §38f summary gained the
#     final credit per state (ftc_<cc>_credited), and the per-state credits
#     are whole hellers that add up to the total, with a zero for a state
#     credited nothing. Same statements, different figures and rows.
# v11: earlier years are replayed with the pairing method they were filed
#     with (filed_years.json; unmarked = FIFO) instead of the run's own, so a
#     LIFO / weighted-average / optimal run gets different opening lots. The
#     weighted average converts its cost per payment date and no longer
#     averages short positions; optimal minimises the CZK base, respects the
#     order of trades within a day and leaves its own lots in portfolio.json.
#     A FIFO run's figures do not move, but its meta gained the earlier
#     years' pairing, which the stale-run check reads.
# v12: amounts missing for want of a rate block filing (audit 2026-11,
#     group A). An item with no CZK amount and a trade the FIFO left out for
#     want of a EUR value each add a "DO NOT FILE" section, the run's meta
#     counts them, and such a run is never reused. The 23 % threshold of
#     2026 is 1 762 812 CZK (2027: 1 859 868) instead of the 2025 value, and
#     a year missing from that table says so. Same statements, a different
#     result wherever a rate is missing or the base passes the threshold.
# v13: the §10 currency book (audit 2026-11, group B). Rows of one currency
#     keep their own file order within a day instead of following another
#     currency's block; a conversion the ledger never saw is unknown instead
#     of a nil from borrowed currency; a ledger that does not replay to IBKR's
#     balances keeps every FX result out of the base; a conversion traded in
#     December and settled in January is taxed in January's year; the form
#     carries the currency kind in §10 and in its total (ř. 40).
# v14: reading the statements (audit 2026-11, group C). Payments in lieu and
#     returns of capital are flagged on their §8 rows; a payment in lieu
#     charged to a short seller leaves §8; rows rejected by validation, cash
#     rows of a type nothing handles and a ticker merged across two
#     identities reach a review section; FUT/FOP/WAR are no longer stocks; an
#     empty TradeMoney/Proceeds cell is not a zero gross.
# v15: checks and blocks around §10 (audit 2026-11, group F1). The 100k
#     limit no longer exempts a sale whose category is unconfirmed; when a
#     disposal has no CZK proceeds the items left pending on the limit net
#     their losses too, and the limit is not reported as applied;
#     combined_net_taxable adds the floored kinds; the "Osvobozeno" sums are
#     signed; a year-end positions mismatch (and any other "DO NOT FILE"
#     section) is counted in the JSON warnings, the run summary and the form
#     warnings. Same statements, different figures in those cases.
# v16: tax law (audit 2026-11, group F3). The 100 000 CZK limit is
#     tested on proceeds before the costs of the sale; Irish tax on interest
#     is not creditable and other states' interest tax goes to review; an
#     unlinkable refund of withholding tax leaves the year's tax paid; the
#     §16a total rounds each tax up on its own line (ř. 60 + ř. 74a), and the
#     verdicts rank the tax each choice recommends paying. The form gained
#     the variant-B lines and a §38v notice.
# v17: audit 2026-11, group F4. Optimal
#     pairing prices a lot whose time test is left to review as the filed
#     base counts it (its loss is dropped) and never exempts a category that
#     may not be a security; the cash part of a stock-and-cash merger is part
#     of the disposal's proceeds; a delivered lot's original-currency cost
#     carries the option premium. Same statements, different figures
#     wherever one of these applies.
# v18: combined review of the 2026-11 audit fixes (2026-12). A §10 currency
#     result left unknown for want of a rate is a blocking section and a
#     missing amount; a conversion counts as unknown as soon as one of its
#     parts is; a refund of withholding tax that is in no figure no longer
#     blocks; "annual_limit_applied" means the limit exempted something, and
#     "annual_limit_undeterminable" is a new summary line; a run blocked by
#     any section says so in its notes and summary. Same statements,
#     different flags or figures in those cases.
_FINGERPRINT_VERSION = "v18"


def _code_fingerprint(root: Path) -> str:
    """A hash of every Python source under *root* (audit W02).

    The compute cache hands back a stored run for the same statements only
    when this matches too, so a change to the calculation that nobody marked
    by bumping ``_FINGERPRINT_VERSION`` still recomputes. It is taken once, at
    import: the code a process runs is the code it imported, even after the
    files on disk have been updated under it. Other files (templates, static
    assets, compiled bytecode) do not compute anything and are left out.
    """
    h = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if "__pycache__" in path.parts:
            continue
        try:
            data = path.read_bytes()
        except OSError:
            data = b"<unreadable>"
        h.update(rel.encode() + b"\0" + data + b"\0")
    return h.hexdigest()[:16]


# The source of src/ as this process imported it — see _code_fingerprint.
# The manual version above still says when stored runs are stale for the
# user to see; this only keeps the cache from reusing other code's results.
_SRC_ROOT = Path(__file__).resolve().parents[1]
_CODE_FINGERPRINT = _code_fingerprint(_SRC_ROOT)


def _current_code_fingerprint() -> Optional[str]:
    """The code fingerprint to stamp on a run, or ``None``.

    The import-time hash describes the modules this process loaded at start;
    many of the calculation's modules (optimal pairing, the solver, the
    exporters) are imported only by the first run that needs them. When src/
    has changed on disk since start, such a run may have computed with code
    the hash does not describe, so it is stamped with none and never reused
    (combined review of 2026-12, finding 11).
    """
    if _code_fingerprint(_SRC_ROOT) != _CODE_FINGERPRINT:
        logger.warning(
            "The source under src/ changed after this process started; the run "
            "is not stamped for reuse. Restart the server to run the new code."
        )
        return None
    return _CODE_FINGERPRINT

# Czech gloss for the shared AssetClassifier dialog labels (German origin).
# Keyed on the exact label from AssetClassifier.classification_options() —
# unmapped labels fall back to the original string.
CLASSIFY_LABELS_CZ = {
    "Aktienfonds (KAP-INV)": "Akciový fond",
    "Mischfonds (KAP-INV)": "Smíšený fond",
    "Immobilienfonds (KAP-INV)": "Nemovitostní fond",
    "Auslands-Immobilienfonds (KAP-INV)": "Zahraniční nemovitostní fond",
    "Sonstige Investmentfonds (KAP-INV)": "Ostatní investiční fond",
    "§23 EStG / Anlage SO (z.B. Gold-ETC, Krypto-ETP)": "Ostatní majetek §10 (zlato/krypto ETC/ETP)",
    "Aktie (Anlage KAP)": "Akcie",
    "Anleihe (Anlage KAP)": "Dluhopis",
    "Option/Termingeschäft (Anlage KAP)": "Opce / termínový obchod",
    "CFD (Anlage KAP)": "CFD",
    "Cash / Währungssaldo (ECHT)": "Hotovost / měnový zůstatek",
    "Devisenhandelspaar (z.B. EUR.USD) - wird als UNKNOWN klassifiziert":
        "Měnový pár (např. EUR.USD) — neznámé",
    "Sonstiges (Standard Anlage KAP)": "Ostatní (výchozí — akcie)",
}


# A closed year's statements are complete only once IBKR has booked its last
# trading day and the corrections that trail it. A file written before this
# many days of the NEXT year have passed is a picture of a year still open:
# everything a Year-to-Date query returned while the year ran, and also a
# download made on 1 January, hours before IBKR closed its books.
YEAR_SETTLE_DAYS = 7


# The record model each statement slot is read into: a file for the slot has
# to carry the columns the model cannot do without.
def _slot_models():
    from src.parsers.raw_models import (
        RawCashTransactionRecord, RawCorporateActionRecord, RawPositionRecord,
        RawStatementOfFundsRecord, RawTradeRecord,
    )
    return {
        "trades": RawTradeRecord, "cash": RawCashTransactionRecord,
        "positions_start": RawPositionRecord, "positions_end": RawPositionRecord,
        # The Flex slot name of the positions statement.
        "positions": RawPositionRecord,
        "corp_actions": RawCorporateActionRecord,
        "statement_of_funds": RawStatementOfFundsRecord,
    }


def check_statement(slot: str, content: bytes, *, columns: bool = True) -> None:
    """Raise ValueError (Czech) unless *content* is a CSV of *slot*'s kind.

    The header must carry every column the slot's record model requires,
    which tells a trades file from a cash file and an XML or HTML answer
    from either (audit W23). A file with only a header is a valid, empty
    statement.
    """
    model = _slot_models().get(slot)
    if model is None:
        return
    text = content.decode("utf-8-sig", errors="replace").lstrip()
    if text.startswith("<"):
        raise ValueError("soubor není CSV (vypadá jako XML nebo HTML).")
    if not columns:
        # A Flex answer comes from the query configured for the slot; what
        # goes wrong there is an error page instead of a CSV, not another kind
        # of statement.
        return
    first_line = text.splitlines()[0] if text else ""
    header = {h.strip() for h in next(csv.reader([first_line]), [])}
    required = [f.alias or name for name, f in model.model_fields.items()
                if f.is_required()]
    missing = [col for col in required if col not in header]
    if missing:
        raise ValueError(
            f"soubor nevypadá jako výpis „{slot}“ — chybí sloupce {', '.join(missing)}.")


def _set_aside_if_unreadable(path: Path, key: str) -> Optional[Path]:
    """Move an unreadable or malformed store out of the way before a write.

    Reading such a store yields an empty one -- right for showing a page --
    but a write on top of that empty store replaced the file with this one
    change, and every other entry was gone for good (audit W11). The file is
    kept next to the store, timestamped, and the write starts afresh.
    Returns the backup's path, or None when the store was fine or absent.
    """
    if not path.is_file():
        return None
    try:
        data = load_json(path)
        if isinstance(data, dict) and isinstance(data.get(key), dict):
            return None
    except Exception:  # noqa: BLE001 — unreadable is exactly the case handled
        pass
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.stem}.unreadable-{stamp}{path.suffix}")
    shutil.move(str(path), str(backup))
    logger.warning(f"{path} could not be read; kept as {backup.name} and started afresh.")
    return backup


def _missing_amount_count(exported: Dict[str, Any]) -> int:
    """How many amounts an exported result lacks for want of a rate.

    The counts of its blocking sections: items with no CZK amount, trades
    the FIFO left out with no EUR value (audit X24/X01), and currency
    conversions whose FX result a mismatched cash ledger kept out (V12).
    """
    sections = exported.get("sections") or {}
    total = 0
    for key, line in (("fx_conversion_failed", "item_count"),
                      ("trades_without_eur_value", "trade_count"),
                      ("currency_ledger_mismatch", "item_count"),
                      ("currency_result_undetermined", "item_count")):
        value = ((sections.get(key) or {}).get("line_items") or {}).get(line)
        if value is not None:
            total += int(Decimal(str(value)))
    return total


def _blocking_run_note(summary: Dict[str, Any], missing_amounts: int,
                       eoy_mismatches: int) -> Optional[str]:
    """The run note for a block that the specific notes do not cover.

    Missing amounts and a year-end positions mismatch have run notes of their
    own. Any other block (an unapplied corporate action, an option closed at
    zero, ...) says so on every page and in the MCP run_notes as well, not
    only on the review page (combined review of 2026-12, finding 3).
    """
    if missing_amounts or eoy_mismatches:
        return None
    if not any(s.get("do_not_file") for s in summary.values()):
        return None
    labels = sorted({label for s in summary.values()
                     for label in s.get("do_not_file_sections") or []})
    listed = f" ({'; '.join(labels)})" if labels else ""
    return (f"Výsledek obsahuje blokující položky{listed} — NEPODÁVAT; "
            f"podrobnosti v kontrole výsledku.")


def _year_settled_at(year: int) -> datetime:
    """The moment from which a download of ``year`` can be taken as complete."""
    return datetime(year + 1, 1, 1) + timedelta(days=YEAR_SETTLE_DAYS)


def _written_at(path: Path) -> datetime:
    """When a statement file was last written — i.e. downloaded or uploaded."""
    return datetime.fromtimestamp(path.stat().st_mtime)


def _effective_fx_mode(fx_mode: str, tax_year: int, current_year: int):
    """Downgrade compare→daily for the RUNNING year.

    The GFŘ publishes the jednotný kurz only AFTER the year ends, so the
    uniform column of a running-year comparison cannot be computed (every
    conversion fails → nonsense totals + a wall of pending items)."""
    if fx_mode == "compare" and tax_year >= current_year:
        return "daily", [
            "Jednotný kurz pro běžící rok ještě neexistuje (GFŘ jej vyhlašuje "
            "až po konci roku) — spočítán pouze denní kurz ČNB."
        ]
    return fx_mode, []


def _reject_optimal_with_compare(pairing_method: str, fx_mode: str) -> None:
    """``optimal`` minimises the CZK base, which depends on the rates: the
    pairing found for one FX mode is not the optimum of the other (W06)."""
    if pairing_method == PairingMethod.OPTIMAL.value and fx_mode == "compare":
        raise ValueError(
            "Daňově optimální párování závisí na kurzu — zvolte denní kurz ČNB "
            "nebo jednotný kurz, ne porovnání obou.")


@dataclass
class YearDataset:
    year: int
    files: Dict[str, Optional[Path]]  # slot -> path or None
    notes: List[str] = field(default_factory=list)
    # The filed_years.json entry of this year (pairing_method, fx_mode,
    # run_id, marked_at), or None when no run is marked as filed.
    filed: Optional[Dict[str, Any]] = None

    @property
    def missing_required(self) -> List[str]:
        return [s for s in settings.REQUIRED_SLOTS if self.files.get(s) is None]

    @property
    def run_ready(self) -> bool:
        return not self.missing_required


class RunService:
    """Orchestrates datasets, engine runs, and persisted results."""

    def __init__(
        self,
        data_dir: Optional[Path] = None,
        runs_dir: Optional[Path] = None,
        runner: Optional[JobRunner] = None,
        quote_service=None,
        converter_factory=None,
    ):
        self.data_dir = Path(data_dir) if data_dir else settings.DATA_DIR
        self.runs_dir = Path(runs_dir) if runs_dir else settings.RUNS_DIR
        self.runner = runner or JobRunner()
        from src.webapp.quotes import QuoteService
        self.quotes = quote_service or QuoteService(
            overrides_path=self.data_dir / "symbol_map.json"
        )
        # Factory (not instance): the CNB provider is built lazily on the
        # worker thread; tests inject a stub with fixed rates.
        self._converter_factory = converter_factory or self._cz_converter

    def _today(self) -> date:
        """The calendar date that decides whether a tax year is still running."""
        return date.today()

    # ------------------------------------------------------------------
    # Datasets
    # ------------------------------------------------------------------

    def list_years(self) -> List[YearDataset]:
        datasets = []
        filed = self.load_filed_years().get("years", {})
        if self.data_dir.is_dir():
            for year_dir in sorted(self.data_dir.iterdir()):
                if not (year_dir.is_dir() and year_dir.name.isdigit()):
                    continue
                year = int(year_dir.name)
                files = {
                    slot: (year_dir / name if (year_dir / name).is_file() else None)
                    for slot, name in settings.SLOT_FILES.items()
                }
                ds = YearDataset(year=year, files=files,
                                 filed=self._filed_summary(filed.get(str(year))))
                if files["positions_start"] is None:
                    prev = self._positions_end_of(year - 1)
                    ds.notes.append(
                        f"pozice na začátku roku: použije se konec roku {year - 1}"
                        if prev else
                        "pozice na začátku roku: prázdné (účet bez pozic na začátku roku)"
                    )
                if files["corp_actions"] is None:
                    ds.notes.append("korporátní akce: žádné (prázdný soubor)")
                datasets.append(ds)
        return datasets

    def get_year(self, year: int) -> Optional[YearDataset]:
        return next((d for d in self.list_years() if d.year == year), None)

    def save_upload(self, year: int, slot: str, content: bytes) -> Path:
        if slot not in settings.SLOT_FILES:
            raise ValueError(f"Neznámý typ souboru: {slot}")
        # One wrong file in a slot -- another statement, an HTML page, an
        # export of another query -- replaced the one before it for good
        # (audit W23): check it first, and keep what it replaces.
        check_statement(slot, content)
        year_dir = self.data_dir / str(year)
        year_dir.mkdir(parents=True, exist_ok=True)
        target = year_dir / settings.SLOT_FILES[slot]
        if target.is_file():
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = target.with_name(f"{target.name}.{stamp}.bak")
            serial = 1
            while backup.exists():
                serial += 1
                backup = target.with_name(f"{target.name}.{stamp}-{serial}.bak")
            shutil.copy2(target, backup)
        target.write_bytes(content)
        logger.info(f"Uploaded {slot} for {year} -> {target}")
        return target

    def delete_year_dataset(self, year: int) -> Path:
        """Soft-delete a year's input dataset: move it to ``data_dir/_trash``.

        Deliberately NOT a hard delete — the manually exported statements may
        be irreplaceable (the Flex Web Service reaches only ~1 year back).
        Persisted runs keep their own input copies, so history stays intact.
        Returns the trash path the dataset was moved to.
        """
        year_dir = self.data_dir / str(year)
        if not year_dir.is_dir():
            raise ValueError(f"Pro rok {year} nejsou nahraná žádná data.")
        trash_dir = self.data_dir / "_trash"
        trash_dir.mkdir(parents=True, exist_ok=True)
        target = trash_dir / f"{year}-{datetime.now():%Y%m%d-%H%M%S}"
        shutil.move(str(year_dir), str(target))
        logger.info(f"Dataset {year} moved to trash: {target}")
        return target

    def _positions_end_of(self, year: int) -> Optional[Path]:
        p = self.data_dir / str(year) / settings.SLOT_FILES["positions_end"]
        return p if p.is_file() else None

    # ------------------------------------------------------------------
    # Input assembly
    # ------------------------------------------------------------------

    # ID columns used to drop duplicate rows when dataset years overlap
    # (e.g. a rolling-window Flex query period instead of Year to Date).
    _DEDUP_ID_COLUMNS = ("TransactionID", "ActionID")

    def _merge_years(
        self,
        slot: str,
        tax_year: int,
        target: Path,
        notes: Optional[List[str]] = None,
    ) -> Optional[Path]:
        """Concatenate a slot's files across all dataset years <= tax_year.

        Byte-identical rows sharing the same TransactionID/ActionID are
        written only once: overlapping Flex query periods export the same
        trades into two year files, and duplicated trades corrupt the SOY
        FIFO reconstruction. Rows are never dropped on the ID alone —
        distinct rows may legitimately share an ActionID (multi-leg
        corporate actions). Files without an ID column are kept verbatim.

        Header rows repeated mid-file are dropped: IBKR inserts them between
        export sections (multi-account) and hand-concatenated uploads carry
        one per source file. Parsed as data they would reach the parsers —
        and corporate-action rows validate even with non-numeric decimals
        (safe_decimal -> 0), creating a phantom asset named "Symbol".

        Years exported with different columns (a column added to the Flex
        query later, e.g. Taxes) are joined by column name, see
        ``_merge_by_column_names`` (audit W04).
        """
        sources = []
        for ds in self.list_years():
            if ds.year <= tax_year and ds.files.get(slot):
                sources.append((ds.year, ds.files[slot]))
        if not sources:
            return None

        loaded = []
        for year, src in sources:
            with open(src, encoding="utf-8-sig", newline="") as fh:
                lines = fh.readlines()
            if lines:
                loaded.append((year, lines))
        if len({lines[0].strip() for _year, lines in loaded}) > 1:
            dropped, repeated_headers = self._merge_by_column_names(
                slot, loaded, target, notes)
            self._report_merge(slot, dropped, repeated_headers, notes)
            return target

        header = None
        id_index: Optional[int] = None
        seen: set = set()
        dropped = 0
        repeated_headers = 0
        with open(target, "w", encoding="utf-8", newline="") as out:
            for year, lines in loaded:
                if header is None:
                    header = lines[0].strip()
                    out.write(lines[0] if lines[0].endswith("\n") else lines[0] + "\n")
                    columns = next(csv.reader([header]))
                    id_index = next(
                        (columns.index(c) for c in self._DEDUP_ID_COLUMNS
                         if c in columns),
                        None,
                    )
                for line in lines[1:]:
                    if not line.strip():
                        continue
                    if line.strip() == header:
                        repeated_headers += 1
                        continue
                    if id_index is not None:
                        row = next(csv.reader([line]), [])
                        row_id = row[id_index] if id_index < len(row) else ""
                        if row_id:
                            key = (row_id, line.strip())
                            if key in seen:
                                dropped += 1
                                continue
                            seen.add(key)
                    out.write(line if line.endswith("\n") else line + "\n")

        self._report_merge(slot, dropped, repeated_headers, notes)
        return target

    def _merge_by_column_names(
        self,
        slot: str,
        loaded: List[Tuple[int, List[str]]],
        target: Path,
        notes: Optional[List[str]],
    ) -> Tuple[int, int]:
        """Join year files whose headers differ, column by column name.

        Adding a column to the Flex query (Taxes, say) changes the header of
        every later year; demanding identical headers made every run of
        those years fail (audit W04). The merged header is every column in
        order of first appearance; a year without a column gets an empty
        value there, which the parsers read as absent. Rows are written
        fully quoted, like IBKR's own export.

        A duplicate is a row whose TransactionID/ActionID and every column
        that ALL the years share are identical -- a column one year lacks
        cannot tell two copies of a trade apart. The earlier year's copy is
        kept. Returns ``(dropped duplicates, dropped repeated headers)``.
        """
        parsed = []
        columns: List[str] = []
        for year, lines in loaded:
            header_line = lines[0].strip()
            names = next(csv.reader([header_line]), [])
            for name in names:
                if name not in columns:
                    columns.append(name)
            parsed.append((year, names, header_line, lines[1:]))
        shared = [c for c in columns if all(c in names for _y, names, _h, _b in parsed)]
        id_column = next((c for c in self._DEDUP_ID_COLUMNS if c in columns), None)

        seen: set = set()
        dropped = 0
        repeated_headers = 0
        missing: List[str] = []
        with open(target, "w", encoding="utf-8", newline="") as out:
            writer = csv.writer(out, quoting=csv.QUOTE_ALL, lineterminator="\n")
            writer.writerow(columns)
            for year, names, header_line, body in parsed:
                absent = [c for c in columns if c not in names]
                if absent:
                    missing.append(f"{year}: {', '.join(absent)}")
                for line in body:
                    if not line.strip():
                        continue
                    if line.strip() == header_line:
                        repeated_headers += 1
                        continue
                    row = dict(zip(names, next(csv.reader([line]), [])))
                    row_id = row.get(id_column, "") if id_column else ""
                    if row_id:
                        key = (row_id, tuple(row.get(c, "") for c in shared))
                        if key in seen:
                            dropped += 1
                            continue
                        seen.add(key)
                    writer.writerow([row.get(c, "") for c in columns])

        note = (
            f"Sloučení souborů ({settings.SLOT_LABELS[slot]}): roky mají různé "
            f"sloupce, soubory jsou sloučeny podle názvů sloupců. Chybějící "
            f"sloupce zůstaly prázdné ({'; '.join(missing)})."
        )
        logger.info(note)
        if notes is not None:
            notes.append(note)
        return dropped, repeated_headers

    @staticmethod
    def _report_merge(slot: str, dropped: int, repeated_headers: int,
                      notes: Optional[List[str]]) -> None:
        """Log what a merge left out; a dropped duplicate is a run note."""
        if repeated_headers:
            logger.info(
                "Sloučení souborů (%s): odstraněno %d opakovaných hlaviček "
                "uvnitř souborů (IBKR je vkládá mezi sekce exportu).",
                settings.SLOT_LABELS[slot], repeated_headers,
            )
        if dropped:
            note = (
                f"Sloučení souborů ({settings.SLOT_LABELS[slot]}): odstraněno "
                f"{dropped} duplicitních řádků — období Flex queries se "
                f"překrývají, zkontrolujte nastavení Year to Date."
            )
            logger.warning(note)
            if notes is not None:
                notes.append(note)

    @staticmethod
    def _copy_csv(src: Path, target: Path) -> Path:
        """Copy a slot file into the run's inputs, dropping header rows
        repeated mid-file (same rationale as in _merge_years). Everything
        else is kept byte-verbatim; the stored dataset file is not touched.
        """
        with open(src, encoding="utf-8-sig", newline="") as fh:
            lines = fh.readlines()
        with open(target, "w", encoding="utf-8", newline="") as out:
            if not lines:
                return target
            header = lines[0].strip()
            out.write(lines[0] if lines[0].endswith("\n") else lines[0] + "\n")
            for line in lines[1:]:
                if line.strip() == header:
                    continue
                out.write(line)
        return target

    def _prepare_inputs(
        self,
        run_dir: Path,
        tax_year: int,
        notes: Optional[List[str]] = None,
    ) -> Dict[str, Path]:
        ds = self.get_year(tax_year)
        if ds is None:
            raise ValueError(f"Pro rok {tax_year} nejsou nahraná žádná data.")
        if not ds.run_ready:
            missing = ", ".join(settings.SLOT_LABELS[s] for s in ds.missing_required)
            raise ValueError(f"Pro rok {tax_year} chybí: {missing}")

        inputs_dir = run_dir / "inputs"
        inputs_dir.mkdir(parents=True, exist_ok=True)

        trades = self._merge_years("trades", tax_year, inputs_dir / "trades.csv",
                                   notes=notes)

        cash = inputs_dir / "cash_transactions.csv"
        self._copy_csv(ds.files["cash"], cash)

        pos_end = inputs_dir / "positions_end.csv"
        self._copy_csv(ds.files["positions_end"], pos_end)

        pos_start = inputs_dir / "positions_start.csv"
        if ds.files["positions_start"]:
            self._copy_csv(ds.files["positions_start"], pos_start)
        else:
            prev = self._positions_end_of(tax_year - 1)
            if prev:
                self._copy_csv(prev, pos_start)
            else:
                pos_start.write_text(settings.POSITIONS_HEADER, encoding="utf-8")

        corp = self._merge_years("corp_actions", tax_year,
                                 inputs_dir / "corporate_actions.csv", notes=notes)
        if corp is None:
            corp = inputs_dir / "corporate_actions.csv"
            corp.write_text(settings.CORP_ACTIONS_HEADER, encoding="utf-8")

        # Merged across ALL years, like trades: the currency FIFO measures a
        # disposal against the rate the currency was ACQUIRED at, and a dollar
        # sold in the tax year may have arrived two years earlier — as may the
        # draw of a debt repaid in it. Stays None when the slot was never
        # downloaded; there is simply no currency FIFO for such a book.
        sof = self._merge_years("statement_of_funds", tax_year,
                                inputs_dir / "statement_of_funds.csv",
                                notes=notes)

        return {
            "trades": trades,
            "cash": cash,
            "positions_start": pos_start,
            "positions_end": pos_end,
            "corp_actions": corp,
            "statement_of_funds": sof,
        }

    # ------------------------------------------------------------------
    # Compute cache (input fingerprint → reuse an identical past run)
    # ------------------------------------------------------------------

    def _dataset_source_files(self, tax_year: int) -> List[Path]:
        """Every source file that can feed a run for ``tax_year``.

        Conservative on purpose: hashes all dataset files of years <= tax_year
        (trades/corp actions are merged across history). Touching an unrelated
        earlier-year file only forces a harmless recompute — it can never make
        a stale result be reused.
        """
        paths: List[Path] = []
        for ds in self.list_years():
            if ds.year > tax_year:
                continue
            for p in ds.files.values():
                if p is not None:
                    paths.append(p)
        return sorted(set(paths))

    def _input_fingerprint(self, tax_year: int, fx_mode: str, pairing_method: str) -> str:
        """SHA-256 over the inputs + params that determine a run's output.

        Includes the effective fx_mode (running-year compare→daily), pairing
        method, all source CSVs, and the classification cache (which reshapes
        results). ECB rates are deliberately excluded: for a closed year they
        are stable, and a running year changes its data (→ new hash) anyway.
        """
        eff_mode, _ = _effective_fx_mode(fx_mode, tax_year, self._today().year)
        h = hashlib.sha256()
        h.update(
            f"{_FINGERPRINT_VERSION}|year={tax_year}|fx={eff_mode}"
            f"|pairing={pairing_method}".encode()
        )
        # How the earlier years were filed decides the opening lots. The
        # years only ASSUMED to be FIFO are hashed only when the run warns
        # about them: marking such a year FIFO changes nothing then, and must
        # not make a run without the warning look stale.
        pairing = self._pairing_context(tax_year, pairing_method)
        h.update(f"|history={pairing['history'].fingerprint()}".encode())
        if pairing["warn_assumed"]:
            h.update(("|assumed-fifo=" + ",".join(
                str(y) for y in pairing["assumed"])).encode())
        if self._unsettled_statements_from(tax_year) is not None:
            # A closed year computed from statements of a year still open
            # carries a warning. The same files were hashed while the year
            # ran, when there was nothing to warn about — without this the
            # cache hands back that earlier run and the warning never shows.
            h.update(b"|closed-year-from-unsettled-statements")
        for p in self._dataset_source_files(tax_year):
            try:
                data = p.read_bytes()
            except OSError:
                continue
            h.update(str(p).encode())
            h.update(str(len(data)).encode())
            h.update(data)
        try:
            cache_path = Path(config.CLASSIFICATION_CACHE_FILE_PATH)
            if cache_path.is_file():
                h.update(b"classify:")
                h.update(cache_path.read_bytes())
        except Exception:  # noqa: BLE001 — a missing/unreadable cache just omits it
            pass
        return h.hexdigest()

    def _new_run_id(self, tax_year: int) -> str:
        """A fresh run id: the year, the time to the second and a random tail.

        The time alone gave two runs started within one second the same id,
        and so one directory (audit D06). The tail sorts after the time, so
        ids still sort by when they were made; one already on disk is never
        handed out.
        """
        stamp = f"{tax_year}-{datetime.now():%Y%m%d-%H%M%S}"
        while True:
            run_id = f"{stamp}-{secrets.token_hex(3)}"
            if not (self.runs_dir / run_id).exists():
                return run_id

    def _mark_run_used(self, run_id: str) -> None:
        """Stamp a run reused from the compute cache with the time of use."""
        meta_path = self.runs_dir / run_id / "meta.json"
        try:
            meta = load_json(meta_path)
            meta["last_used_at"] = _utc_now_iso()
            dump_json(meta, meta_path)
        except Exception as exc:  # noqa: BLE001 — ordering only, never fatal
            logger.warning(f"Could not mark run {run_id} as used: {exc}")

    def find_cached_run(
        self, tax_year: int, fx_mode: str, pairing_method: str
    ) -> Optional[str]:
        """Return the run_id of an existing run with identical inputs, if any."""
        fp = self._input_fingerprint(tax_year, fx_mode, pairing_method)
        for meta in self.list_runs(limit=None):
            if meta.get("input_fingerprint") != fp:
                continue
            if meta.get("code_fingerprint") != _CODE_FINGERPRINT:
                # Same statements, other code (or a run from before the code
                # was stamped): its figures may not be what this code gives,
                # whether or not anyone bumped the fingerprint version (W02).
                continue
            if (meta.get("computed_before_year_settled")
                    or meta.get("unverified_rate_dates")
                    or meta.get("missing_amounts")):
                # Same inputs, but not a result to hand back: one was made
                # while its year was still open and says "recompute me" —
                # reused, it would say so for ever, even after statements
                # downloaded again came back byte for byte the same. The
                # second rests on rates nobody could check at the time, the
                # third lacks amounts for rates that were not there at all.
                continue
            run_id = meta.get("run_id")
            modes = meta.get("modes") or []
            if not run_id or not modes:
                continue
            # The reused result must still be on disk (runs can be pruned).
            if (self.runs_dir / run_id / f"result.{modes[0]}.json").is_file():
                return run_id
        return None

    def _extract_account_ids(self, inputs: Dict[str, Path]) -> List[str]:
        """Distinct IBKR account id(s) present in a run's input files."""
        accounts: set = set()
        for key in ("positions_end", "trades", "cash"):
            p = inputs.get(key)
            if not p or not Path(p).is_file():
                continue
            try:
                with open(p, encoding="utf-8-sig", newline="") as fh:
                    reader = csv.DictReader(fh)
                    fields = reader.fieldnames or []
                    col = next((c for c in _ACCOUNT_COLUMNS if c in fields), None)
                    if not col:
                        continue
                    for row in reader:
                        val = (row.get(col) or "").strip()
                        if val:
                            accounts.add(val)
            except Exception:  # noqa: BLE001 — never let account tagging fail a run
                continue
        return sorted(accounts) or [DEFAULT_ACCOUNT]

    # ------------------------------------------------------------------
    # Filed years (which run each closed year was filed with)
    # ------------------------------------------------------------------

    @property
    def filed_years_path(self) -> Path:
        return self.data_dir / FILED_YEARS_FILE

    def load_filed_years(self) -> Dict[str, Any]:
        """The filed-years registry; an empty one when there is none yet."""
        empty = {"version": FILED_YEARS_VERSION, "updated_at": None, "years": {}}
        path = self.filed_years_path
        if not path.is_file():
            return empty
        try:
            store = load_json(path)
        except Exception:  # noqa: BLE001 — an unreadable file must not stop a run
            logger.warning(f"Unreadable {path}; treating every year as filed FIFO.")
            return empty
        if not isinstance(store, dict) or not isinstance(store.get("years"), dict):
            return empty
        return store

    @staticmethod
    def _filed_summary(entry: Any) -> Optional[Dict[str, Any]]:
        """A registry entry as a year row shows it: which run, which method.

        Without the stored assignment of an ``optimal`` year -- one entry per
        sale, which belongs to the engine, not on a page or in an MCP answer.
        """
        if not isinstance(entry, dict):
            return None
        return {key: value for key, value in entry.items() if key != "pairing_plan"}

    def _dataset_year_numbers(self) -> List[int]:
        """The years that have a dataset directory, whatever is in it."""
        if not self.data_dir.is_dir():
            return []
        return sorted(int(p.name) for p in self.data_dir.iterdir()
                      if p.is_dir() and p.name.isdigit())

    def _write_filed_years(self, mutator) -> None:
        """Read-modify-write under its own lock (pattern: _write_sell_targets)."""
        with engine_file_lock(lock_file=self.data_dir / FILED_YEARS_LOCK):
            _set_aside_if_unreadable(self.filed_years_path, "years")
            store = self.load_filed_years()
            mutator(store)
            store["version"] = FILED_YEARS_VERSION
            store["updated_at"] = _utc_now_iso()
            self.filed_years_path.parent.mkdir(parents=True, exist_ok=True)
            dump_json(store, self.filed_years_path)

    def mark_run_filed(self, run_id: str, mode: Optional[str] = None) -> Dict[str, Any]:
        """Record that the tax return of a closed year was filed from *run_id*.

        Later years then replay this year with the run's pairing method (and,
        for ``optimal``, with the assignment the run stored). Returns the entry.
        """
        meta = self.get_run(run_id)
        if meta is None:
            raise ValueError(f"Výpočet {run_id} neexistuje.")
        year = meta.get("tax_year")
        if not isinstance(year, int) or year >= self._today().year:
            raise ValueError(
                f"Rok {year} ještě neskončil — jako podaný lze označit jen výpočet "
                "uzavřeného roku.")
        modes = list(meta.get("modes") or [])
        mode = mode or (modes[0] if modes else meta.get("fx_mode"))
        if modes and mode not in modes:
            raise ValueError(f"Výpočet {run_id} nemá kurzový režim {mode}.")
        method = meta.get("pairing_method") or PairingMethod.FIFO.value
        entry: Dict[str, Any] = {
            "pairing_method": method,
            "fx_mode": mode,
            "run_id": run_id,
            "marked_at": _utc_now_iso(),
        }
        if method == PairingMethod.OPTIMAL.value:
            plan_path = self.runs_dir / run_id / f"pairing_plan.{mode}.json"
            if not plan_path.is_file():
                raise ValueError(
                    f"Výpočet {run_id} nemá uložené párování prodejů s nákupy "
                    "(vznikl ve starší verzi programu). Rok "
                    f"{year} přepočítejte metodou „daňově optimální“ se stejným "
                    "kurzem a označte jako podaný nový výpočet.")
            entry["pairing_plan"] = (load_json(plan_path) or {}).get("plan") or {}

        def _mutate(store: Dict[str, Any]) -> None:
            store.setdefault("years", {})[str(year)] = entry

        self._write_filed_years(_mutate)
        logger.info(f"Year {year} marked as filed from run {run_id} ({method}, {mode}).")
        return entry

    def unmark_filed_year(self, year: int) -> bool:
        """Forget which run *year* was filed with; True when there was a mark."""
        removed = {"hit": False}

        def _mutate(store: Dict[str, Any]) -> None:
            removed["hit"] = store.setdefault("years", {}).pop(str(year), None) is not None

        self._write_filed_years(_mutate)
        return removed["hit"]

    def _pairing_history(
        self, tax_year: int, registry: Optional[Dict[str, Any]] = None,
    ) -> Tuple[PairingHistory, Dict[int, PairingMethod], List[int]]:
        """How every year before *tax_year* was filed.

        Returns the history for the engine, the effective method per year, and
        the years with no filed mark (taken as FIFO, the statutory default).
        """
        if registry is None:
            registry = self.load_filed_years().get("years", {})
        years = {y for y in self._dataset_year_numbers() if y < tax_year}
        years |= {int(y) for y in registry if str(y).isdigit() and int(y) < tax_year}
        methods: Dict[int, PairingMethod] = {}
        plans: Dict[int, Dict[str, Tuple[Tuple[str, Decimal], ...]]] = {}
        assumed: List[int] = []
        for year in sorted(years):
            entry = registry.get(str(year))
            if not isinstance(entry, dict):
                methods[year] = PairingMethod.FIFO
                assumed.append(year)
                continue
            try:
                method = coerce_pairing_method(entry.get("pairing_method"))
            except ValueError:
                method = PairingMethod.FIFO
            methods[year] = method
            plan = entry.get("pairing_plan")
            if method == PairingMethod.OPTIMAL and isinstance(plan, dict):
                plans[year] = {
                    str(tx): tuple((str(lot), Decimal(str(qty))) for lot, qty in rows)
                    for tx, rows in plan.items()
                }
        return PairingHistory(methods=methods, plans=plans), methods, assumed

    def _raw_run_metas(self) -> List[Dict[str, Any]]:
        """Every stored meta.json as written (no read-time flags)."""
        metas = []
        if self.runs_dir.is_dir():
            for run_dir in self.runs_dir.iterdir():
                meta_path = run_dir / "meta.json"
                if meta_path.is_file():
                    try:
                        metas.append(load_json(meta_path))
                    except Exception:
                        logger.warning(f"Unreadable meta.json in {run_dir}")
        return metas

    def _pairing_context(self, tax_year: int, pairing_method: str) -> Dict[str, Any]:
        """The pairing history of a run and whether it has to warn about it.

        The warning about years assumed FIFO is written only when something
        other than FIFO is in play -- this run's method, a year marked filed
        with another method, or a stored run of an unmarked year computed
        with another method. Otherwise FIFO everywhere is the plain truth.
        """
        history, methods, assumed = self._pairing_history(tax_year)
        warn = False
        if assumed:
            try:
                own = coerce_pairing_method(pairing_method)
            except ValueError:
                own = PairingMethod.FIFO
            warn = (
                own != PairingMethod.FIFO
                or any(m != PairingMethod.FIFO
                       for y, m in methods.items() if y not in assumed)
                or any(
                    meta.get("tax_year") in assumed
                    and (meta.get("pairing_method") or "fifo") != PairingMethod.FIFO.value
                    for meta in self._raw_run_metas()
                )
            )
        return {"history": history, "methods": methods, "assumed": assumed,
                "warn_assumed": warn}

    @staticmethod
    def _pairing_notes(tax_year: int, ctx: Dict[str, Any]) -> List[str]:
        """Czech notes for a run's header about the earlier years' pairing."""
        notes: List[str] = []
        if ctx["warn_assumed"]:
            years = ", ".join(str(y) for y in ctx["assumed"])
            notes.append(
                f"Roky {years} nejsou označené jako podané — loty k 1. 1. {tax_year} "
                "vycházejí z předpokladu, že byly podány metodou FIFO. Byl-li "
                "některý z nich podán jinou metodou, označte jeho podaný výpočet "
                "tlačítkem „Podáno“ a rok "
                f"{tax_year} přepočítejte."
            )
        non_fifo = [
            f"{y} – {m.label_cs}" for y, m in sorted(ctx["methods"].items())
            if m != PairingMethod.FIFO
        ]
        if non_fifo:
            notes.append(
                f"Loty k 1. 1. {tax_year} vycházejí z párování podaných dřívějších "
                f"let: {'; '.join(non_fifo)}."
            )
        return notes

    # ------------------------------------------------------------------
    # Runs
    # ------------------------------------------------------------------

    def start_run(
        self,
        tax_year: int,
        fx_mode: str,
        pairing_method: str = "fifo",
        force: bool = False,
    ) -> Tuple[Optional[str], str]:
        """Submit a run to the single-worker executor; returns (job_id, run_id).

        Dataset readiness is validated HERE, before submitting — the user gets
        the error immediately instead of a job that fails a poll later. When an
        identical run already exists and ``force`` is False, no job is queued:
        returns ``(None, cached_run_id)`` so the caller can jump straight to it.
        """
        if fx_mode not in FX_MODES:
            raise ValueError(f"Neznámý kurzový režim: {fx_mode}")
        if pairing_method not in PAIRING_METHODS:
            raise ValueError(f"Neznámá párovací metoda: {pairing_method}")
        _reject_optimal_with_compare(pairing_method, fx_mode)
        ds = self.get_year(tax_year)
        if ds is None:
            raise ValueError(f"Pro rok {tax_year} nejsou nahraná žádná data.")
        if not ds.run_ready:
            missing = ", ".join(settings.SLOT_LABELS[s] for s in ds.missing_required)
            raise ValueError(f"Pro rok {tax_year} chybí: {missing}")
        if not force:
            cached = self.find_cached_run(tax_year, fx_mode, pairing_method)
            if cached:
                logger.info(
                    f"Cache hit for {tax_year}/{fx_mode}/{pairing_method} → {cached}"
                )
                self._mark_run_used(cached)
                return None, cached
        run_id = self._new_run_id(tax_year)
        job_id = self.runner.submit(
            f"Výpočet {tax_year} ({fx_mode}/{pairing_method})",
            self._execute_run, run_id, tax_year, fx_mode, None, None, None, pairing_method,
        )
        return job_id, run_id

    def _execute_run(
        self,
        run_id: str,
        tax_year: int,
        fx_mode: str,
        ecb_provider=None,
        cz_fx_provider=None,
        extra_notes: Optional[List[str]] = None,
        pairing_method: str = "fifo",
    ) -> Dict[str, Any]:
        """Runs the full pipeline + CZ aggregation and persists everything.

        Executed on the JobRunner worker thread (decimal context set there).
        ``ecb_provider`` / ``cz_fx_provider`` pin the rates in offline tests;
        without ``cz_fx_provider`` the ČNB provider is built here, so the run
        can ask it afterwards which rates it could not verify.
        """
        started = time.monotonic()
        requested_fx_mode = fx_mode  # before compare→daily downgrade, for the fingerprint
        _reject_optimal_with_compare(pairing_method, requested_fx_mode)
        run_dir = self.runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)

        fx_mode, run_notes = _effective_fx_mode(fx_mode, tax_year, self._today().year)
        early_statements = self._unsettled_statements(tax_year)
        unsettled_from = early_statements[0][1] if early_statements else None
        if early_statements:
            run_notes.append(self._unsettled_year_note(tax_year, early_statements))
        if extra_notes:
            run_notes.extend(extra_notes)

        inputs = self._prepare_inputs(run_dir, tax_year, notes=run_notes)
        account_ids = self._extract_account_ids(inputs)
        input_fingerprint = self._input_fingerprint(
            tax_year, requested_fx_mode, pairing_method
        )

        pairing = coerce_pairing_method(pairing_method)
        # Earlier years are replayed with the method they were FILED with.
        pairing_ctx = self._pairing_context(tax_year, pairing.value)
        run_notes.extend(self._pairing_notes(tax_year, pairing_ctx))
        sof = inputs.get("statement_of_funds")
        sof_path = str(sof) if sof else None
        with engine_file_lock():
            if cz_fx_provider is None and fx_mode != "uniform":
                # Built here rather than inside the aggregation, so the run
                # can ask it afterwards which of its rates it could not
                # verify — and under the lock, as before: it reads the rate
                # cache when constructed and rewrites it whole when it saves.
                from src.utils.fx_provider_factory import create_fx_provider
                cz_cfg = CzTaxConfig()
                cz_fx_provider = create_fx_provider(
                    cz_cfg.fx_policy.source,
                    cache_file_path=cz_cfg.cnb_cache_file_path,
                )
            objective_converter = None
            if pairing == PairingMethod.OPTIMAL:
                # The optimum of the CZK base this run files: the same mode,
                # the same provider as its aggregation below (audit W06).
                _cfg, _provider, objective_converter = cz_fx_setup(
                    fx_mode, cz_fx_provider)
            processing = run_core_processing_pipeline(
                trades_file_path=str(inputs["trades"]),
                cash_transactions_file_path=str(inputs["cash"]),
                positions_start_file_path=str(inputs["positions_start"]),
                positions_end_file_path=str(inputs["positions_end"]),
                corporate_actions_file_path=str(inputs["corp_actions"]),
                interactive_classification_mode=False,
                tax_year_to_process=tax_year,
                custom_rate_provider=ecb_provider,
                country_code="cz",
                pairing_method=pairing,
                statement_of_funds_file_path=sof_path,
                pairing_history=pairing_ctx["history"],
                pairing_objective_converter=objective_converter,
            )
            unverified_symbols = list(
                getattr(processing, "soy_unverified_symbols", None) or [])
            if unverified_symbols:
                run_notes.append(
                    "U titulů " + ", ".join(unverified_symbols) + " nelze ověřit, "
                    f"které loty zůstaly k 1. 1. {tax_year}: dřívější rok byl podán "
                    "jinou metodou než FIFO a loty se musely převzít z výpisu "
                    "brokera, který páruje FIFO. Data nabytí jsou označena jako "
                    "odhadnutá — časový test těchto titulů zkontrolujte ručně."
                )

            compare_lines: List[str] = []
            if fx_mode == "compare":
                comparison = run_cz_compare(processing, tax_year,
                                            statement_of_funds_path=sof_path,
                                            daily_fx_provider=cz_fx_provider)
                compare_lines = list(comparison.render_lines())
                mode_results = [("daily", comparison.daily), ("uniform", comparison.uniform)]
            else:
                result = run_cz_aggregation(
                    processing, tax_year, fx_mode, fx_provider=cz_fx_provider,
                    statement_of_funds_path=sof_path,
                )
                mode_results = [(fx_mode, result)]

        from src.countries.cz.exporters.json_exporter import export_cz_to_json
        from src.countries.cz.exporters.pdf_exporter import export_cz_to_pdf
        from src.countries.cz.exporters.xlsx_exporter import export_cz_to_xlsx

        summary: Dict[str, Dict[str, Any]] = {}
        for mode, result in mode_results:
            export_cz_to_json(result, output=str(run_dir / f"result.{mode}.json"))
            export_cz_to_xlsx(result, output=str(run_dir / f"result.{mode}.xlsx"))
            export_cz_to_pdf(result, output=str(run_dir / f"result.{mode}.pdf"))

            cr = result.country_result or {}
            form_mapping = cr.get("form_mapping")
            if form_mapping is not None:
                dump_json(form_mapping.to_dict(), run_dir / f"form.{mode}.json")

            exported = load_json(run_dir / f"result.{mode}.json")
            liability = exported["sections"].get("cz_tax_liability", {}).get("line_items", {})
            warnings = exported.get("warnings", {})
            summary[mode] = {
                "combined_base_czk": liability.get("combined_taxable_base_czk"),
                "final_tax_czk": liability.get("final_czech_tax_after_credit_czk"),
                "pending_review_count": warnings.get("pending_review_count", 0),
            }
            missing = _missing_amount_count(exported)
            if missing:
                summary[mode]["missing_amount_count"] = missing
            # Section-level blocks that the item count above never saw
            # (audit W19): the year card and the review tab read these.
            if warnings.get("eoy_mismatch_count"):
                summary[mode]["eoy_mismatch_count"] = warnings["eoy_mismatch_count"]
            if warnings.get("do_not_file"):
                summary[mode]["do_not_file"] = True
                # Which blocks, by label, for the run note below (combined
                # review of 2026-12, finding 3).
                summary[mode]["do_not_file_sections"] = [
                    (exported["sections"].get(key) or {}).get("label") or key
                    for key in warnings.get("do_not_file_sections") or []
                ]

        if pairing == PairingMethod.OPTIMAL:
            # Which lots each sale consumed. Stored with the run, copied into
            # filed_years.json when the run is marked filed, and replayed by
            # every later year -- the solver cannot be re-run for a past year.
            plan = {
                str(tx): [[str(lot), format(Decimal(qty).normalize(), "f")]
                          for lot, qty in rows]
                for tx, rows in sorted((getattr(processing, "pairing_plan", None)
                                        or {}).items())
            }
            for mode, _result in mode_results:
                dump_json({"tax_year": tax_year, "fx_mode": mode, "plan": plan},
                          run_dir / f"pairing_plan.{mode}.json")

        # Its own converter, on its own provider: lots bought in earlier
        # years are converted only here, for the snapshot.
        # Under the engine lock like the run's own provider (audit E08): the
        # converter reads the rate cache when built and rewrites it whole when
        # it saves, so two processes outside the lock overwrite each other.
        with engine_file_lock():
            portfolio_converter = self._converter_factory()
            dump_json(
                self._build_portfolio(processing, tax_year, account_ids=account_ids,
                                      cz_converter=portfolio_converter),
                run_dir / "portfolio.json",
            )

        code_fingerprint = _current_code_fingerprint()
        meta = {
            "run_id": run_id,
            "tax_year": tax_year,
            "fx_mode": fx_mode,
            "pairing_method": pairing.value,
            "modes": [m for m, _ in mode_results],
            "created_at": datetime.now(timezone.utc).isoformat(),
            "duration_s": round(time.monotonic() - started, 1),
            "eoy_mismatch_error_count": processing.eoy_mismatch_error_count,
            "summary": summary,
            "compare_lines": compare_lines,
            "notes": run_notes,
            "account_ids": account_ids,
            "input_fingerprint": input_fingerprint,
            # Which version of the calculation made this run — see
            # _flag_stale_run for what reads it.
            "fingerprint_version": _FINGERPRINT_VERSION,
            # The code that made it; find_cached_run reuses a run only for
            # the same code (audit W02).
            "code_fingerprint": code_fingerprint,
            # How the earlier years were taken to be filed when this run was
            # computed; _flag_stale_run compares it with the registry now.
            "prior_year_pairing": {
                str(y): m.value for y, m in sorted(pairing_ctx["methods"].items())
            },
            "prior_year_pairing_assumed": list(pairing_ctx["assumed"]),
            "prior_year_pairing_fingerprint": pairing_ctx["history"].fingerprint(),
        }
        if unverified_symbols:
            meta["soy_unverified_symbols"] = unverified_symbols
        if unsettled_from is not None:
            # Structured twin of the note above (the dashboard card reads it).
            meta["unsettled_statements_from"] = unsettled_from.date().isoformat()
        unverified = sorted(
            set(getattr(cz_fx_provider, "unverified_dates_used", ()))
            | set(getattr(getattr(portfolio_converter, "provider", None),
                          "unverified_dates_used", ()))
        )
        if unverified:
            # Entries the old code wrote may hold the previous day's sheet,
            # and ČNB was not there to say. The figures stand, but not as a
            # result to hand back later in place of a computation:
            # find_cached_run passes over a run that carries this list.
            meta["unverified_rate_dates"] = unverified
            meta["notes"].append(
                f"U {len(unverified)} dnů se nepodařilo ověřit kurz ČNB uložený "
                f"starší verzí programu (ČNB nebyla dostupná) — může jít o kurz "
                f"předchozího dne. Přepočítejte, až bude ČNB dostupná; do té "
                f"doby se tento výsledek znovu nepoužije."
            )
        missing_amounts = max(
            (s.get("missing_amount_count", 0) for s in summary.values()), default=0)
        if missing_amounts:
            # A rate that could not be had now may be there on the next run
            # (ČNB or ECB unreachable, a sheet not yet published): this
            # result is not one to hand back later in place of a computation
            # -- find_cached_run passes over it (audit X28).
            meta["missing_amounts"] = missing_amounts
            # Name the mode: in a comparison the uniform side alone can lack
            # its rates (the GFŘ publishes them weeks after the year ends)
            # while the daily result is complete and fileable.
            mode_names = {"daily": "denní kurz", "uniform": "jednotný kurz"}
            affected = ", ".join(
                f"{mode_names.get(m, m)}: {s['missing_amount_count']}"
                for m, s in summary.items() if s.get("missing_amount_count"))
            meta["notes"].append(
                f"V dani chybí částky ({affected}) — chybí kurz, nebo hotovostní "
                f"kniha nesouhlasí se zůstatky IBKR (viz kontrolu výsledku). Daň "
                f"v tomto režimu je podhodnocená, výsledek v něm NEPODÁVAT. "
                f"Přepočítejte po nápravě; do té doby se tento výsledek znovu "
                f"nepoužije."
            )
        eoy_mismatches = max(
            (s.get("eoy_mismatch_count", 0) for s in summary.values()), default=0)
        if eoy_mismatches:
            # On every page of the run and in the MCP run_notes, not only on
            # the review page (audit W19). Both FX modes come from the same
            # ledger, so the count is one figure.
            meta["notes"].append(
                f"Pozice ke konci roku nesouhlasí s výpisem brokera (počet "
                f"titulů: {eoy_mismatches}) — v knize chybí, přebývá nebo je "
                f"špatně spárovaný obchod, takže žádnému zisku z ní nelze "
                f"věřit. Výsledek NEPODÁVAT; podrobnosti v kontrole výsledku."
            )
        block_note = _blocking_run_note(summary, missing_amounts, eoy_mismatches)
        if block_note:
            meta["notes"].append(block_note)
        if code_fingerprint is None:
            meta["notes"].append(
                "Zdrojový kód se od spuštění serveru změnil — tento výsledek se "
                "znovu nepoužije. Restartujte server, ať běží nový kód."
            )
        dump_json(meta, run_dir / "meta.json")
        logger.info(f"Run {run_id} finished in {meta['duration_s']} s.")
        return meta

    # ------------------------------------------------------------------
    # IBKR Flex Web Service (automated statement download)
    # ------------------------------------------------------------------

    # slot -> canonical dataset file. Positions land as positions_end: for
    # the RUNNING year that means "state as of the last business day" — the
    # engine then validates FIFO against the current holdings and the tax
    # summary is a running estimate.
    _FLEX_SLOT_FILES = {
        "trades": "trades.csv",
        "cash": "cash_transactions.csv",
        "positions": "positions_end.csv",
        "corp_actions": "corporate_actions.csv",
        "statement_of_funds": "statement_of_funds.csv",
    }

    def _flex_statement_path(self, year: int, slot: str) -> Path:
        return self.data_dir / str(year) / self._FLEX_SLOT_FILES[slot]

    def _unsettled_statements(self, tax_year: int) -> List[Tuple[str, datetime]]:
        """The too-early statements of a CLOSED year: (slot, written), oldest first.

        Empty for the running year and for a closed year whose statements
        were all written after it settled. The file time is the only witness:
        a positions statement carries no date, and a year with no trade in
        its last week looks the same in the rows either way.
        """
        if tax_year >= self._today().year:
            return []
        settled_at = _year_settled_at(tax_year)
        early = [
            (slot, _written_at(path))
            for slot, path in ((slot, self._flex_statement_path(tax_year, slot))
                               for slot in self._FLEX_SLOT_FILES)
            if path.is_file() and _written_at(path) < settled_at
        ]
        return sorted(early, key=lambda pair: pair[1])

    def _unsettled_statements_from(self, tax_year: int) -> Optional[datetime]:
        """When the earliest too-early statement of a closed year was written."""
        early = self._unsettled_statements(tax_year)
        return early[0][1] if early else None

    @staticmethod
    def _unsettled_year_note(tax_year: int,
                             early: List[Tuple[str, datetime]]) -> str:
        """Why a closed year computed from too-early statements is not final.

        Nothing else would say so: the positions snapshot is as old as the
        trades, so the ledger reconciles to it and the result looks complete.
        The statements are named, because a slot with no Flex query is not
        fixed by downloading again — that one has to be uploaded.
        """
        written = early[0][1]
        when = f"{written.day}. {written.month}. {written.year}"
        which = ", ".join(FLEX_SLOT_LABELS.get(slot, slot) for slot, _ in early)
        if written.year <= tax_year:
            why = ("tedy před koncem roku — chybí v nich vše, co přišlo potom "
                   "(poslední obchody, dividendy, konečné pozice)")
        else:
            why = ("hned po konci roku — IBKR v té době ještě nemusel mít "
                   "zaúčtované poslední dny")
        settled = _year_settled_at(tax_year)
        return (
            f"Výpisy roku {tax_year} ({which}) byly staženy {when}, {why}. "
            f"Než podle výsledku podáte přiznání, stáhněte rok {tax_year} z "
            f"IBKR znovu (nejdřív {settled.day}. {settled.month}. "
            f"{settled.year}) nebo nahrajte výpisy za celý rok."
        )

    @property
    def flex_config_path(self) -> Path:
        return self.data_dir / "ibkr_flex.json"

    def get_flex_config(self) -> FlexConfig:
        return load_flex_config(self.flex_config_path)

    def save_flex_settings(
        self,
        token: str,
        queries: Dict[str, str],
        first_year: Optional[str] = None,
    ) -> None:
        cfg = self.get_flex_config()
        if token.strip():
            cfg.token = token.strip()
        cfg.queries = {k: v.strip() for k, v in queries.items() if v.strip()}
        if first_year is not None:
            text = str(first_year).strip()
            cfg.first_year = int(text) if text.isdigit() else None
        save_flex_config(self.flex_config_path, cfg)

    def dataset_age_hours(self, tax_year: int) -> Optional[float]:
        """Hours since the newest dataset file for the year; None if absent."""
        year_dir = self.data_dir / str(tax_year)
        mtimes = [f.stat().st_mtime for f in year_dir.glob("*.csv")] if year_dir.is_dir() else []
        if not mtimes:
            return None
        return (time.time() - max(mtimes)) / 3600

    def should_auto_fetch(self, tax_year: int, max_age_hours: float = 12.0) -> bool:
        if not self.get_flex_config().configured:
            return False
        # A fetch in flight has not written the current year's files yet, so the
        # age still looks stale — auto-fetching again would stack a duplicate.
        if self.runner.find_active(self.FETCH_JOB_KIND) is not None:
            return False
        age = self.dataset_age_hours(tax_year)
        return age is None or age > max_age_hours

    def start_fetch_and_run(self, tax_year: int, fx_mode: str = "compare") -> Tuple[str, str]:
        """Download fresh YTD statements from IBKR, then recompute — one job.

        A fetch already in flight is handed back. This one runs for minutes
        (five statements, a 10 s anti-throttle pause between each, plus a
        historical bootstrap of every missing year), and until it writes into
        the current year's directory ``should_auto_fetch`` keeps saying yes —
        so every visit to /runs used to queue another whole fetch behind it.
        """
        if tax_year > self._today().year:
            # A year that has not begun: its folder would be filled with this
            # year's statements (audit E06).
            raise ValueError(f"Rok {tax_year} ještě nezačal — nelze ho stáhnout.")
        if not self.get_flex_config().configured:
            raise ValueError(
                "IBKR Flex Web Service není nastavená — vyplňte token a query ID "
                "na stránce Soubory."
            )
        running = self.runner.find_active(self.FETCH_JOB_KIND)
        if running is not None:
            return running.job_id, running.meta.get("run_id")
        run_id = self._new_run_id(tax_year)
        job_id = self.runner.submit(
            f"Stažení z IBKR + výpočet {tax_year} ({fx_mode})",
            self._fetch_and_run, run_id, tax_year, fx_mode,
            with_progress=True, kind=self.FETCH_JOB_KIND,
            meta={"run_id": run_id, "tax_year": tax_year},
        )
        return job_id, run_id

    def fetch_and_run_sync(self, tax_year: int, fx_mode: str = "compare") -> Dict[str, Any]:
        """Synchronous variant for MCP tools."""
        if not self.get_flex_config().configured:
            raise ValueError("IBKR Flex Web Service is not configured "
                             "(token + query IDs in data/webapp/ibkr_flex.json).")
        run_id = self._new_run_id(tax_year)
        return self.runner.run_sync(
            self._fetch_and_run, run_id, tax_year, fx_mode, timeout=900
        )

    def _fetch_and_run(
        self,
        run_id: str,
        tax_year: int,
        fx_mode: str,
        fetch=fetch_statement,
        pause=time.sleep,
        report=None,
    ) -> Dict[str, Any]:
        cfg = self.get_flex_config()
        say = report or (lambda **_kw: None)

        # Historical bootstrap FIRST (oldest year first): every missing
        # dataset year from first_year up to tax_year-1 is fetched via the
        # fd/td period override on the SAME queries — one calendar year per
        # request (365 days limits the window span, not how far back it
        # starts). Positions then arrive as the 31 Dec snapshot of the year.
        #
        # The work list is settled before the first request so the status can
        # show a real "3 / 12" — with five slots, a 10 s anti-throttle pause
        # between each and up to a minute of statement generation apiece, a
        # bootstrap of several years runs for many minutes.
        slots = [s for s in FLEX_SLOTS if cfg.queries.get(s)]
        today = self._today()
        # Older years are gap-filled per SLOT, not skipped per year. Skipping
        # any year that could already run meant a slot added to the config
        # later never arrived for it: statement_of_funds was configured long
        # after 2024 and 2025 had been computed, so the cash ledger the
        # currency FIFO needs was downloadable and never downloaded.
        #
        # A file that IS on disk is requested again in one case only: its
        # year has closed and the file was written before the year settled.
        # The queries are saved as Year to Date, so every download made while
        # a year runs stops at the day before it — and once the year is over
        # nothing fetched it again. The last days of December then never
        # reached the closed year, and its result still looked complete,
        # because the positions snapshot was exactly as old as the trades.
        # A statement written after the year settled is never downloaded over
        # here; only a download asked for THAT year replaces it (and keeps it).
        older: List[Tuple[int, List[str]]] = []
        unsettled: Dict[int, List[str]] = {}
        gap_fill_years = set(range(cfg.first_year, tax_year)) if cfg.first_year else set()
        # Without first_year no absent file is asked for — how far back IBKR
        # reaches is unknown. The year that has just closed is the exception:
        # its statements came from these very queries, so its too-early ones
        # are replaced. Anything older may be a hand upload IBKR cannot
        # deliver, and asking for it would fail on every single download.
        # Years before first_year are the user's own and are left alone.
        earliest = cfg.first_year or today.year - 1
        on_disk_years = {
            ds.year for ds in self.list_years()
            if earliest <= ds.year < tax_year
        }
        for year in sorted(gap_fill_years | on_disk_years):
            missing = [
                s for s in slots
                if year in gap_fill_years
                and not self._flex_statement_path(year, s).is_file()
            ]
            too_early = [
                s for s in slots
                if year < today.year
                and self._flex_statement_path(year, s).is_file()
                and _written_at(self._flex_statement_path(year, s))
                < _year_settled_at(year)
            ]
            wanted = [s for s in slots if s in missing or s in too_early]
            if wanted:
                older.append((year, wanted))
            if too_early:
                unsettled[year] = too_early
        # Each year's slice of the progress bar is as wide as its own gap
        # list. +1 for the engine run itself, which is the last step. Steps
        # are counted off a per-year base rather than incremented, so a year
        # IBKR cannot deliver still consumes its whole slice of the bar
        # instead of leaving the counter behind and jumping at the end.
        year_base: Dict[int, int] = {}
        running = 0
        for year, missing in older:
            year_base[year] = running
            running += len(missing)
        total_steps = running + len(slots) + 1
        done_steps = 0

        def _store(year: int, slot: str, content: bytes) -> None:
            try:
                check_statement(slot, content, columns=False)
            except ValueError as exc:
                # Not a statement at all: the file in place stays (W23).
                raise FlexFetchError(f"IBKR vrátil něco jiného než výpis: {exc}")
            target = self._flex_statement_path(year, slot)
            if target.is_file():
                # A statement is a tax input and whatever replaces it is only
                # as good as IBKR's answer was, so the old one stays. For the
                # running year one rolling copy is enough. A closed year's
                # statement may be the only copy of a hand upload: each one
                # replaced is kept, under the time it was replaced.
                suffix = ".bak"
                if year < today.year:
                    suffix = f".{datetime.now():%Y%m%d-%H%M%S}.bak"
                    serial = 1
                    while target.with_name(target.name + suffix).exists():
                        serial += 1
                        suffix = f".{datetime.now():%Y%m%d-%H%M%S}-{serial}.bak"
                shutil.copy2(target, target.with_name(target.name + suffix))
            target.write_bytes(content)

        def _download(year: int, base: int, year_slots: List[str],
                      delay_first: bool,
                      from_date: Optional[str] = None,
                      to_date: Optional[str] = None,
                      whole_or_nothing: bool = False) -> List[str]:
            """Fetch the slots of one year; returns the slots written.

            ``whole_or_nothing`` holds every statement back until the last
            one has arrived. It is for a year whose existing statements are
            being REPLACED: full-year trades beside December's positions
            would be a dataset that never existed at IBKR, and worse than
            the consistent older one it is meant to improve on.
            """
            nonlocal done_steps
            year_dir = self.data_dir / str(year)
            year_dir.mkdir(parents=True, exist_ok=True)
            done: List[str] = []
            held: List[Tuple[str, bytes]] = []
            for offset, slot in enumerate(year_slots):
                query_id = cfg.queries[slot]
                label = f"Stahuji z IBKR — {FLEX_SLOT_LABELS.get(slot, slot)} {year}"
                done_steps = base + offset
                if done or delay_first:
                    # IBKR throttles per-token bursts (error 1018) — space out
                    # consecutive statement downloads.
                    say(label=label, step=done_steps, total=total_steps,
                        detail=f"pauza {INTER_QUERY_DELAY_S:.0f} s, aby IBKR "
                               "neodmítl další dotaz…")
                    pause(INTER_QUERY_DELAY_S)
                logger.info(f"IBKR Flex: downloading {slot} for {year} (query {query_id})…")
                say(label=label, step=done_steps, total=total_steps, detail="")
                content = fetch(cfg.token, query_id,
                                from_date=from_date, to_date=to_date,
                                report=lambda detail: say(detail=detail))
                # Checked as it arrives, not when stored: a held set must fail
                # before any of it is written, or a closed year ends up with
                # new trades next to old cash (review of W23).
                try:
                    check_statement(slot, content, columns=False)
                except ValueError as exc:
                    raise FlexFetchError(f"IBKR vrátil něco jiného než výpis: {exc}")
                if whole_or_nothing:
                    held.append((slot, content))
                else:
                    _store(year, slot, content)
                done.append(slot)
                done_steps = base + offset + 1
            for slot, content in held:
                _store(year, slot, content)
            return done

        extra_notes: List[str] = []
        bootstrapped: List[int] = []
        refreshed: List[int] = []
        delay_next = False
        for year, wanted in older:
            too_early = unsettled.get(year, [])
            missing = [s for s in wanted if s not in too_early]
            # The statements being REPLACED go first and as one set; the
            # merely missing ones follow one by one, as they always did. Each
            # part fails on its own, so that neither can hold the other back
            # for ever: not a slot IBKR will not deliver for that year, and
            # not a refresh it refuses.
            base = year_base[year]
            for group, replacing in ((too_early, True), (missing, False)):
                if not group:
                    continue
                try:
                    done = _download(year, base, group,
                                     delay_first=delay_next,
                                     from_date=f"{year}0101",
                                     to_date=f"{year}1231",
                                     whole_or_nothing=replacing)
                except FlexFetchError as exc:
                    # A year IBKR cannot deliver must not sink the whole job.
                    logger.warning(
                        f"IBKR Flex: bootstrap of {year} failed: {exc}")
                    extra_notes.append(
                        f"Stažení uzavřeného roku {year} z IBKR selhalo: {exc} "
                        f"Jeho výpisy jsou z doby, kdy rok ještě běžel, a "
                        f"mohou být neúplné."
                        if replacing else
                        f"Doplnění roku {year} z IBKR selhalo: {exc}"
                    )
                    delay_next = True
                    done_steps = base + len(group)
                    say(step=done_steps, total=total_steps,
                        detail=f"rok {year} IBKR nedodal — pokračuji dál")
                else:
                    delay_next = delay_next or bool(done)
                    if done:
                        (refreshed if replacing else bootstrapped).append(year)
                        logger.info(
                            f"IBKR Flex: filled {', '.join(done)} for {year}."
                        )
                base += len(group)
        if bootstrapped:
            extra_notes.append(
                "Chybějící výpisy doplněny z IBKR (fd/td období přes "
                f"stávající queries): {', '.join(map(str, bootstrapped))}."
            )
        if refreshed:
            extra_notes.append(
                ("Výpisy uzavřeného roku " if len(refreshed) == 1
                 else "Výpisy uzavřených let ")
                + ", ".join(map(str, refreshed))
                + " staženy z IBKR znovu za celé období 1. 1.–31. 12.: "
                  "dosavadní byly z doby, kdy rok ještě běžel (zůstaly vedle "
                  "nových s příponou .bak)."
            )

        # A closed year is asked for by its calendar dates. The queries' saved
        # Year-to-Date period means the CURRENT year at IBKR, so without the
        # window a download requested for last year returned this year's rows
        # and wrote them over last year's statements.
        year_closed = tax_year < today.year
        fetched = _download(
            tax_year, running, slots, delay_first=delay_next,
            from_date=f"{tax_year}0101" if year_closed else None,
            to_date=f"{tax_year}1231" if year_closed else None,
            # A closed year's statements are a set; the running year's are
            # replaced one by one as before, each fresher than the last.
            whole_or_nothing=year_closed,
        )
        if not fetched:
            raise ValueError("Žádná query ID nejsou nastavená.")
        logger.info(f"IBKR Flex: fetched {', '.join(fetched)} for {tax_year}.")

        say(label=f"Počítám daň {tax_year}", step=total_steps - 1,
            total=total_steps,
            detail=f"stažené výpisy: {', '.join(FLEX_SLOT_LABELS.get(s, s) for s in fetched)}")
        meta = self._execute_run(run_id, tax_year, fx_mode, extra_notes=extra_notes)
        say(step=total_steps, detail="hotovo")
        meta["fetched_slots"] = fetched
        if bootstrapped:
            meta["bootstrapped_years"] = bootstrapped
        if refreshed:
            meta["refreshed_years"] = refreshed
        return meta

    # ------------------------------------------------------------------
    # Portfolio (end-of-year open FIFO lots + time-test deadlines)
    # ------------------------------------------------------------------

    # §4/1/u applies to securities; derivatives never pass the time test.
    _TIME_TEST_CATEGORIES = {"STOCK", "BOND", "INVESTMENT_FUND"}

    def _build_portfolio(
        self, processing, tax_year: int, account_ids: Optional[List[str]] = None,
        cz_converter=None,
    ) -> Dict[str, Any]:
        """Distill open FIFO lots into a JSON-safe portfolio snapshot.

        Valuation stays in the position's own currency (EOY mark price from the
        positions file). Cost basis is carried three ways: the engine's EUR
        figure, what was actually paid in the trade currency, and that amount in
        CZK at the acquisition-date ČNB rate — computed here, while a converter
        and the worker's decimal context are already at hand, rather than per
        request on the portfolio page.

        ``account_ids`` tags the snapshot for future multi-account filtering; a
        single-account run stamps every position with that account.
        """
        account_ids = account_ids or [DEFAULT_ACCOUNT]
        single_account = account_ids[0] if len(account_ids) == 1 else None
        cz_cfg = CzTaxConfig()
        if cz_converter is None:
            try:
                cz_converter = self._converter_factory()
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    f"Portfolio snapshot: no ČNB converter ({exc}) — lot costs "
                    "will carry no CZK figure. Everything else is unaffected."
                )
        positions = []
        for asset_id, ledger in (processing.fifo_ledgers_by_asset_id or {}).items():
            lots = getattr(ledger, "lots", [])
            short_lots = getattr(ledger, "short_lots", [])
            if not lots and not short_lots:
                continue
            asset = processing.asset_resolver.get_asset_by_id(asset_id)
            if asset is None:
                continue
            category = asset.asset_category.name if asset.asset_category else "UNKNOWN"
            time_test_applies = category in self._TIME_TEST_CATEGORIES

            lot_rows = []
            for lot in lots:
                # The lot carries the flag now — sniffing the id prefix would
                # miss a carried-over lot minted under a corporate-action id.
                estimated = bool(lot.acquisition_date_estimated)
                holding_estimated = bool(lot.holding_period_start_estimated)
                acq = parse_ibkr_date(lot.acquisition_date)
                hps = parse_ibkr_date(lot.holding_period_start or lot.acquisition_date)
                deadline = (
                    # Regime from the acquisition, period from the holding start.
                    time_test_deadline(
                        acquisition_date=acq, holding_period_start=hps, config=cz_cfg)
                    if (time_test_applies and acq and hps
                        and not estimated and not holding_estimated) else None
                )
                lot_rows.append({
                    "acquisition_date": lot.acquisition_date,
                    "holding_period_start": lot.holding_period_start or lot.acquisition_date,
                    "quantity": lot.quantity,
                    "unit_cost_eur": lot.unit_cost_basis_eur,
                    "total_cost_eur": lot.total_cost_basis_eur,
                    # What was actually paid, in the currency it was paid in.
                    # Display and audit only — the engine's figures are all EUR,
                    # and these are None wherever no single original amount
                    # exists (weighted average, taxable merger, capital
                    # repayment). Never feed them into a calculation.
                    "unit_cost_original": lot.unit_cost_original,
                    "total_cost_original": lot.total_cost_original,
                    "cost_currency": lot.cost_currency,
                    "total_cost_czk": self._lot_cost_czk(cz_converter, lot, acq),
                    "acquisition_estimated": estimated,
                    "holding_period_start_estimated": holding_estimated,
                    # exempt when disposed of strictly AFTER the deadline
                    "time_test_deadline": deadline,
                })

            short_rows = [{
                "opening_date": s.opening_date,
                "quantity": s.quantity_shorted,
                "unit_proceeds_eur": s.unit_sale_proceeds_eur,
                "total_proceeds_eur": s.total_sale_proceeds_eur,
            } for s in short_lots]

            positions.append({
                "symbol": asset.ibkr_symbol,
                "isin": getattr(asset, "ibkr_isin", None),
                "description": asset.description,
                "category": category,
                # Geography inputs, kept raw so the view can say where a
                # country came from: IBKR's own issuer code when the positions
                # query exports it, and the sub-category that tells an ADR
                # (whose ISIN is American whatever the issuer) from a share.
                "issuer_country": getattr(asset, "ibkr_issuer_country", None),
                "ibkr_sub": getattr(asset, "ibkr_sub_category_raw", None),
                "account": single_account,
                "time_test_applicable": time_test_applies,
                "quantity_long": sum((l.quantity for l in lots), Decimal(0)),
                "quantity_short": sum((s.quantity_shorted for s in short_lots), Decimal(0)),
                "total_cost_eur": sum((l.total_cost_basis_eur for l in lots), Decimal(0)),
                "eoy_quantity": asset.eoy_quantity,
                "eoy_market_price": asset.eoy_market_price,
                "eoy_currency": asset.eoy_mark_price_currency,
                "eoy_position_value": asset.eoy_position_value,
                # Option contract metadata (None for non-options) — powers the
                # dashboard expiry overview.
                "option_type": getattr(asset, "option_type", None),
                "strike_price": getattr(asset, "strike_price", None),
                "expiry_date": getattr(asset, "expiry_date", None),
                "multiplier": getattr(asset, "multiplier", None),
                "underlying_symbol": getattr(asset, "underlying_ibkr_symbol", None),
                "lots": lot_rows,
                "short_lots": short_rows,
            })

        positions.sort(key=lambda p: (p["symbol"] or ""))
        return {
            "tax_year": tax_year,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "account_ids": account_ids,
            "positions": positions,
        }

    def load_portfolio(self, run_id: str) -> Optional[Dict[str, Any]]:
        path = self.runs_dir / run_id / "portfolio.json"
        return load_json(path) if path.is_file() else None

    def options_overview(self, run_id: str, with_quotes: bool = True) -> Dict[str, Any]:
        """Open option contracts from a run's portfolio, with days-to-expiry
        and — when ``with_quotes`` — how far each one is in the money.

        Includes both long (bought) and short (written) contracts — writing
        options is exactly where the expiry matters most — so it reads the raw
        portfolio rather than the live valuation (which drops short-only rows).
        Sorted by expiry ascending (soonest first; undated last).

        ``days_to_expiry`` counts from the snapshot's reference date, not today:
        the FIFO book is a point-in-time snapshot at the tax-year end, so for a
        closed year an option that was alive on 31 Dec must not read as
        "expired" just because that date has since passed. Reference =
        ``min(today, 31 Dec of the tax year)`` — today for the live current
        year, the year-end for closed years. ``options`` is empty for old runs
        whose ``portfolio.json`` predates option metadata (re-run to populate).

        Quote lookups go through the runner: they need its decimal context for
        the moneyness arithmetic, and the fetch pool must not be scheduled from
        the worker it would otherwise block. Pass ``with_quotes=False`` for the
        cheap offline shape.

        **A closed year's book is never priced.** Its ``days_to_expiry`` is
        frozen at 31 December by design, so pairing it with today's spot would
        produce a live-looking verdict out of two unrelated moments: a contract
        expiring in January still reads "16 days left" in February, and a put
        closed or assigned months ago would be badged "hrozí přiřazení" —
        prompting action on a position that may not exist. The expiry list
        stays; the moneyness and risk columns stay empty.
        """
        pf = self.load_portfolio(run_id)
        if pf is None:
            return {"as_of": None, "tax_year": None, "options": [],
                    "historical": False}
        if not with_quotes:
            return self._compute_options_overview(pf, quotes={})
        rows = self._compute_options_overview(pf, quotes=None)
        if rows.get("historical"):
            for row in rows["options"]:          # keep the shape, leave it blank
                self._annotate_moneyness(row, {})
            return rows
        return self.runner.run_sync(self._price_options_overview, rows, timeout=120)

    def _price_options_overview(self, overview: Dict[str, Any]) -> Dict[str, Any]:
        """Second pass on the runner: one quote per distinct underlying."""
        wanted = {(r["underlying"], r["currency"] or "USD")
                  for r in overview["options"]
                  if r.get("underlying") and r.get("strike_price")}
        quotes = self._fetch_quote_map(sorted(wanted))
        for row in overview["options"]:
            self._annotate_moneyness(row, quotes)
        overview["quotes_ok"] = sum(1 for r in overview["options"]
                                    if r.get("underlying_price") is not None)
        overview["at_risk"] = sum(1 for r in overview["options"]
                                  if r.get("assignment_risk") in ("high", "elevated"))
        return overview

    @staticmethod
    def _annotate_moneyness(row: Dict[str, Any], quotes: Dict[Tuple[str, str], Any]) -> None:
        """Fill in the underlying price, moneyness and assignment risk.

        The underlying carries no currency of its own, so the contract's stands
        in — which is what picks the exchange suffix, and is right for the real
        book (a TUI option in EUR wants TUI1 on Xetra, a US option in USD wants
        the US listing).

        ``moneyness_pct`` is the intrinsic value as a share of the strike, so
        positive always means in the money whichever way the option points.
        Assignment risk is only ever set on a written leg: being long an
        in-the-money contract is the good case.
        """
        row.update({"underlying_price": None, "intrinsic_value": None,
                    "moneyness_pct": None, "in_the_money": None,
                    "assignment_risk": None})
        strike = row.get("strike_price")
        kind = row.get("option_type")
        if not strike or kind not in ("C", "P") or not row.get("underlying"):
            return
        quote = quotes.get((row["underlying"], row.get("currency") or "USD"))
        if quote is None:
            return

        strike_d = Decimal(str(strike))
        spot = Decimal(str(quote.price))
        row["underlying_price"] = spot
        edge = (spot - strike_d) if kind == "C" else (strike_d - spot)
        row["intrinsic_value"] = max(edge, Decimal(0))
        row["moneyness_pct"] = (edge / strike_d * 100) if strike_d else None
        row["in_the_money"] = edge > 0

        if row["net_quantity"] >= 0 or row.get("expired"):
            return                              # long leg, or already past it
        days = row.get("days_to_expiry")
        if edge <= 0:
            row["assignment_risk"] = "none"
        elif days is None:
            row["assignment_risk"] = "watch"
        elif days <= ASSIGNMENT_URGENT_DAYS:
            row["assignment_risk"] = "high"
        elif days <= ASSIGNMENT_NEAR_DAYS:
            row["assignment_risk"] = "elevated"
        else:
            row["assignment_risk"] = "watch"

    def _compute_options_overview(self, pf: Dict[str, Any],
                                  quotes: Optional[Dict[Tuple[str, str], Any]]
                                  ) -> Dict[str, Any]:
        today = date.today()
        tax_year = pf.get("tax_year")
        ref = today
        if tax_year:
            try:
                ref = min(today, date(int(tax_year), 12, 31))
            except (ValueError, TypeError):
                ref = today
        rows: List[Dict[str, Any]] = []
        for pos in pf.get("positions", []):
            if pos.get("category") != "OPTION":
                continue
            long_q = Decimal(str(pos.get("quantity_long") or 0))
            short_q = Decimal(str(pos.get("quantity_short") or 0))
            if long_q == 0 and short_q == 0:
                continue
            expiry = pos.get("expiry_date")
            days = None
            if expiry:
                try:
                    days = (date.fromisoformat(expiry) - ref).days
                except ValueError:
                    days = None
            net = long_q - short_q
            rows.append({
                "symbol": pos.get("symbol"),
                "description": pos.get("description"),
                "underlying": pos.get("underlying_symbol"),
                "option_type": pos.get("option_type"),
                "strike_price": pos.get("strike_price"),
                "multiplier": pos.get("multiplier"),
                "currency": pos.get("eoy_currency"),
                "expiry_date": expiry,
                "days_to_expiry": days,
                "expired": days is not None and days < 0,
                "quantity_long": long_q,
                "quantity_short": short_q,
                "net_quantity": net,
                # Contract counts are whole numbers — drop the FIFO tail zeros.
                "net_display": format(net.normalize(), "f"),
            })
        rows.sort(key=lambda r: (r["expiry_date"] is None, r["expiry_date"] or ""))
        if quotes is not None:
            for row in rows:
                self._annotate_moneyness(row, quotes)
        return {"as_of": ref.isoformat(), "tax_year": tax_year, "options": rows,
                # A closed year's book is a record of 31 December, not a live
                # position — see options_overview for why that bars pricing.
                "historical": ref < today}

    # ------------------------------------------------------------------
    # Live valuation (quotes + today's CZK), sale simulator, snapshots
    # ------------------------------------------------------------------

    # ---- positions-only refresh (no engine run) -----------------------

    def positions_csv_age_hours(self, tax_year: int) -> Optional[float]:
        """Hours since the positions statement was written; None if absent."""
        path = self.data_dir / str(tax_year) / self._FLEX_SLOT_FILES["positions"]
        if not path.is_file():
            return None
        return (time.time() - path.stat().st_mtime) / 3600

    def _positions_refresh_target(self, tax_year: Optional[int]) -> Tuple[int, str, str]:
        """Validate a positions refresh and return (year, token, query_id).

        Separate from the work so the caller can reject a misconfigured or
        wrong-year request *before* a job exists — an error card beats a job
        that fails on its first poll.
        """
        current = date.today().year
        if tax_year is not None and tax_year != current:
            raise ValueError(
                f"Pozice lze obnovit jen pro běžící rok ({current}). Dnešní "
                f"snapshot není stavem k 31. 12. {tax_year} — přepsal by "
                f"závěrečné pozice uzavřeného roku, ze kterých se počítá daň "
                f"i nabíhají loty roku {tax_year + 1}."
            )
        cfg = self.get_flex_config()
        query_id = cfg.queries.get("positions")
        if not cfg.token or not query_id:
            raise ValueError(
                "IBKR Flex Web Service není nastavená pro pozice — vyplňte "
                "token a query ID slotu „positions“ na stránce Soubory."
            )
        return current, cfg.token, query_id

    POSITIONS_JOB_KIND = "positions-refresh"
    FETCH_JOB_KIND = "ibkr-fetch"

    def active_job(self, kind: str):
        """The queued-or-running job of a kind, so a page can show its progress."""
        return self.runner.find_active(kind)

    def start_positions_refresh(self, tax_year: Optional[int] = None) -> str:
        """Queue the positions download and return its job id.

        A job rather than a blocking request: statement generation on IBKR's
        side is polled for up to a minute and the underlying quotes take
        seconds more, which is far too long for a click to sit with no
        feedback — and it would hold the single engine worker the whole time.

        A refresh already in flight is handed back instead of queueing a second
        one: the duplicate would re-download with no anti-throttle pause (a
        likely 1018 and 150 s of backoff) and its .bak would overwrite the
        pre-refresh statement with the copy the first download just made.
        """
        current, token, query_id = self._positions_refresh_target(tax_year)
        running = self.runner.find_active(self.POSITIONS_JOB_KIND)
        if running is not None:
            return running.job_id
        return self.runner.submit(
            f"Načtení pozic z IBKR ({current})",
            self._refresh_positions_job, current, token, query_id,
            with_progress=True, kind=self.POSITIONS_JOB_KIND,
        )

    def _refresh_positions_job(self, tax_year: int, token: str, query_id: str,
                               fetch=None, report=None) -> Dict[str, Any]:
        """Download the positions statement, then price the option rows.

        Runs ON the worker thread, so every step calls the plain helper
        directly: going through ``runner.run_sync`` from here would submit to
        the single-worker executor the job itself occupies and deadlock.
        """
        say = report or (lambda **_kw: None)
        say(label="Načítám pozice z IBKR", step=0, total=2)
        stats = self._download_positions(tax_year, token, query_id, fetch=fetch,
                                         report=lambda detail: say(detail=detail))
        say(label="Zjišťuji ceny podkladů", step=1, total=2, detail="")
        overview = self._price_options_overview(
            self.options_from_positions(tax_year, with_quotes=False))
        say(step=2, detail="hotovo")
        overview["downloaded_bytes"] = stats["bytes"]
        overview["refreshed_at"] = datetime.now().strftime("%H:%M:%S")
        return overview

    def refresh_positions_sync(self, tax_year: Optional[int] = None) -> Dict[str, Any]:
        """Download only the positions statement — no engine run.

        Positions is its own Flex slot and ``parse_positions_csv`` reads it
        standalone, so today's open contracts are one request away. Running the
        whole pipeline just to see whether a written put has gone in the money
        is slow and beside the point.

        **Only ever writes the current year's slot.** Today's holdings are not
        the 31 December state of a closed year, and that year's
        ``positions_end.csv`` is authoritative for three things at once: every
        re-run of the year reads it as the EOY input, the following year seeds
        its opening lots from it (there is no separate positions_start file),
        and its hash goes into the compute-cache fingerprint. Overwriting it
        with today's snapshot would corrupt all three silently — and the
        dashboard shows the newest run, which in filing season is the year just
        closed, so the button sat one click away from doing exactly that.

        On the runner so it cannot write the CSV from under a running engine.
        Kept for the MCP tools, which are synchronous by contract; the web GUI
        goes through ``start_positions_refresh`` to get progress.
        """
        current, token, query_id = self._positions_refresh_target(tax_year)
        return self.runner.run_sync(self._download_positions, current,
                                    token, query_id, timeout=300)

    def _download_positions(self, tax_year: int, token: str, query_id: str,
                            fetch=None, report=None) -> Dict[str, Any]:
        # Resolved at call time, not bound as a default: a default argument
        # freezes the module attribute at import and cannot be patched, which
        # is how a test ends up talking to the real IBKR endpoint.
        fetch = fetch or fetch_statement
        year_dir = self.data_dir / str(tax_year)
        year_dir.mkdir(parents=True, exist_ok=True)
        content = fetch(token, query_id, report=report)
        try:
            check_statement("positions", content, columns=False)
        except ValueError as exc:
            # An XML or HTML answer must not replace the positions (W23).
            raise FlexFetchError(f"IBKR vrátil něco jiného než výpis: {exc}")
        path = year_dir / self._FLEX_SLOT_FILES["positions"]
        # Keep the previous statement one step from the bin. The year guard
        # above makes the destructive case unreachable, but this file is a
        # canonical tax input whose only other copies are buried in old runs'
        # inputs/ dirs — cheap insurance against a short IBKR answer.
        if path.is_file():
            backup = path.with_name(path.name + ".bak")
            shutil.copy2(path, backup)
        path.write_bytes(content)
        logger.info(f"IBKR Flex: refreshed positions for {tax_year} "
                    f"({len(content)} bytes).")
        return {"tax_year": tax_year, "bytes": len(content)}

    def options_from_positions(self, tax_year: int,
                               with_quotes: bool = True) -> Dict[str, Any]:
        """Open option contracts straight from the positions statement.

        Independent of any engine run, so the table can be refreshed on its
        own. Two differences from ``options_overview`` worth knowing:

        * The statement reports ONE signed quantity per contract, so a
          simultaneous long and short in the same contract cannot be shown —
          only the net. Assignment risk only needs the net.
        * It exports neither Strike, Expiry nor Put/Call, so those are read
          back out of the contract key (``parse_option_key``).

        ``days_to_expiry`` counts from today, not a year-end: this file is a
        snapshot of right now, which is the whole reason to refresh it.
        """
        path = self.data_dir / str(tax_year) / self._FLEX_SLOT_FILES["positions"]
        if not path.is_file():
            return {"as_of": None, "tax_year": tax_year, "options": [],
                    "source": "positions_csv", "age_hours": None}
        records = parse_positions_csv(str(path))
        # SUMMARY rows are the position; LOT rows repeat it per acquisition and
        # would double every quantity. Fall back to whatever is there when a
        # query is configured lot-only.
        opts = [r for r in records if (r.asset_class or "").upper() == "OPT"]
        summary = [r for r in opts if (r.level_of_detail or "").upper() == "SUMMARY"]
        rows_src = summary or opts

        today = date.today()
        rows: List[Dict[str, Any]] = []
        for rec in rows_src:
            net = Decimal(str(rec.position or 0))
            if net == 0:
                continue
            key = parse_option_key(rec.symbol)
            expiry = rec.expiry or key["expiry_date"]
            days = None
            if expiry:
                try:
                    days = (date.fromisoformat(expiry) - today).days
                except ValueError:
                    days = None
            rows.append({
                "symbol": rec.symbol,
                "description": rec.description,
                "underlying": rec.underlying_symbol,
                "option_type": rec.put_call or key["option_type"],
                "strike_price": rec.strike if rec.strike is not None
                                else key["strike_price"],
                "multiplier": rec.multiplier,
                "currency": rec.currency_primary,
                "expiry_date": expiry,
                "days_to_expiry": days,
                "expired": days is not None and days < 0,
                "quantity_long": max(net, Decimal(0)),
                "quantity_short": max(-net, Decimal(0)),
                "net_quantity": net,
                "net_display": _qty_display(net),
            })
        rows.sort(key=lambda r: (r["expiry_date"] is None, r["expiry_date"] or ""))
        overview = {"as_of": today.isoformat(), "tax_year": tax_year,
                    "options": rows, "source": "positions_csv",
                    "age_hours": self.positions_csv_age_hours(tax_year)}
        if not with_quotes:
            return overview
        return self.runner.run_sync(self._price_options_overview, overview,
                                    timeout=120)

    def _lot_cost_czk(self, converter, lot, acquisition_date) -> Optional[Decimal]:
        """A lot's cost in CZK at the ČNB rate of its acquisition date.

        Converts **from the trade currency directly** when the lot knows it,
        which is the §10 treatment of a purchase expense (NSS 2 Afs 4/2019-35)
        and skips the EUR intermediate the rest of the engine is stuck with. A
        lot with no original amount — weighted average, taxable merger, capital
        repayment — falls back to EUR→CZK and inherits that detour; still the
        right order of magnitude, and better than no figure.

        Display only. The tax layer computes its own expense from the RGL and
        must not be re-plumbed through this.
        """
        if converter is None or acquisition_date is None:
            return None
        components = getattr(lot, "cost_components", None)
        if components:
            # A weighted-average lot blends money paid on several days: each
            # part converts at its own day's rate (audit W08).
            total = Decimal(0)
            for day, amount in components:
                part = self._to_czk(converter, amount, "EUR", parse_ibkr_date(day))
                if part is None:
                    return None
                total += part
            return total
        if lot.total_cost_original is not None and lot.cost_currency:
            return self._to_czk(converter, lot.total_cost_original,
                                lot.cost_currency, acquisition_date)
        return self._to_czk(converter, lot.total_cost_basis_eur, "EUR",
                            acquisition_date)

    def _cz_converter(self):
        """Daily-ČNB converter for 'today' valuations (network-backed cache)."""
        from src.countries.cz.fx_policy import CzCurrencyConverter
        from src.utils.fx_provider_factory import create_fx_provider

        cfg = CzTaxConfig()
        provider = create_fx_provider(
            cfg.fx_policy.source, cache_file_path=cfg.cnb_cache_file_path
        )
        return CzCurrencyConverter(provider, cfg.fx_policy)

    def _to_czk(self, converter, amount: Decimal, currency: str, on_date) -> Optional[Decimal]:
        if converter is None or amount is None:
            return None
        try:
            rec = converter.convert_to_czk(Decimal(str(amount)), currency, on_date)
            return rec.converted_amount_czk if rec else None
        except Exception:
            return None

    def get_live_portfolio(self, run_id: str) -> Optional[Dict[str, Any]]:
        """Portfolio snapshot augmented with live quotes + CZK valuation.

        Runs on the single-worker executor (shares FX caches with engine
        runs; worker has the decimal context)."""
        pf = self.load_portfolio(run_id)
        if pf is None:
            return None
        # Income rows answer for the country of any payer the positions
        # statement did not label — read here, where the run_id is known.
        meta = self.get_run(run_id) or {}
        mode = (meta.get("modes") or ["daily"])[0]
        return self.runner.run_sync(self._compute_live_portfolio, pf,
                                    self.event_countries(run_id, mode),
                                    self.cash_balances(run_id),
                                    timeout=120)

    def cash_balances(self, run_id: str) -> Optional[EndingBalances]:
        """Cash per currency at the close of the run's own Statement of Funds.

        Read from the ledger persisted WITH the run (``inputs/``), not from
        the dataset directory, so a re-run of an older year values the cash
        it actually had. ``None`` when the run has no ledger or the file
        carries no closing markers (a header-only upload, say): the card then
        says the cash is unknown instead of showing a zero that reads as
        "no margin".
        """
        path = self.runs_dir / run_id / "inputs" / "statement_of_funds.csv"
        if not path.is_file():
            return None
        closing = ending_balances(parse_statement_of_funds_csv(str(path)))
        return closing if closing.as_of is not None else None

    @staticmethod
    def _net_quantity(pos: Dict[str, Any]) -> Decimal:
        """Signed size of a holding: long lots minus written (short) ones.

        A written option is a liability — IBKR reports it as a negative
        ``PositionValue`` — so a short-only row belongs in the net worth just
        as much as a long one, with the opposite sign.
        """
        return (Decimal(str(pos.get("quantity_long") or 0))
                - Decimal(str(pos.get("quantity_short") or 0)))

    @staticmethod
    def _short_premium_eur(pos: Dict[str, Any]) -> Decimal:
        """Premium already received for the written lots.

        This is a short leg's cost side with the sign flipped — a credit, not
        an outlay — which is what makes ``value - cost`` the P/L for long and
        short legs alike: buying back cheaper than you sold is a gain.
        """
        return sum((Decimal(str(s.get("total_proceeds_eur") or 0))
                    for s in pos.get("short_lots") or []), Decimal(0))

    @staticmethod
    def _is_quotable(pos: Dict[str, Any]) -> bool:
        """Whether a live price exists for this instrument at all.

        Not for options: there is no option chain behind ``QuoteService``,
        only a last price per plain ticker, so a contract always falls back to
        its year-end mark.
        """
        return pos.get("category") != "OPTION"

    def _needs_quote(self, pos: Dict[str, Any]) -> bool:
        """Whether this row is worth an HTTP round trip — quotable and not flat.

        Both the prefetch and the valuation loop ask through here. They used to
        carry the same condition twice, and once they drifted apart a row would
        silently land on the EOY fallback with no way to tell.
        """
        return self._is_quotable(pos) and self._net_quantity(pos) != 0

    @staticmethod
    def _contract_size(pos: Dict[str, Any]) -> Optional[Decimal]:
        """Shares per unit held: 1 for stock, ``multiplier`` for an option.

        An option is quoted per underlying share but held in contracts of 100,
        and its FIFO cost is already per contract — so leaving this out puts
        the two legs 100x apart. ``None`` means an option whose run never
        recorded the multiplier: refuse it rather than publish a number that
        is 100x light (re-run the year to populate the metadata).
        """
        mult = pos.get("multiplier")
        if mult:
            return Decimal(str(mult))
        return None if pos.get("category") == "OPTION" else Decimal(1)

    def _fetch_quote_map(
        self, keys: List[Tuple[str, str]]
    ) -> Dict[Tuple[str, str], Any]:
        """Fetch these (symbol, currency) quotes concurrently.

        Values may be ``None`` — a missing quote is the caller's fallback case.
        Keyed by the pair because the currency is what picks the Yahoo exchange
        suffix; pass a deduplicated list and one symbol wanted twice costs one
        request.

        Its own pool, deliberately NOT ``self.runner``: callers already run ON
        the runner's single worker, so scheduling there would deadlock. Threads
        get the engine's decimal context through ``initializer``, the same way
        ``jobs.py`` arms its worker.
        """
        if not keys:
            return {}
        if len(keys) == 1:                      # no pool for a single symbol
            return {keys[0]: self.quotes.get_quote(*keys[0])}
        with ThreadPoolExecutor(max_workers=min(QUOTE_FETCH_WORKERS, len(keys)),
                                thread_name_prefix="quote",
                                initializer=setup_decimal_context) as pool:
            futures = {key: pool.submit(self.quotes.get_quote, *key) for key in keys}
        # .result() re-raises, so a broken quote service still surfaces here
        # rather than turning into a silent fallback.
        return {key: future.result() for key, future in futures.items()}

    def _fetch_quotes(self, pf: Dict[str, Any]) -> Dict[Tuple[str, str], Any]:
        """Live quote per holding worth one — see ``_needs_quote``."""
        wanted = {
            (pos.get("symbol") or "", pos.get("eoy_currency") or "USD")
            for pos in pf.get("positions", [])
            if self._needs_quote(pos)
        }
        return self._fetch_quote_map(sorted(wanted))

    @staticmethod
    def allocation_slices(positions: List[Dict[str, Any]],
                         limit: int = ALLOCATION_SLICES) -> Dict[str, Any]:
        """Doughnut slices: the biggest ``limit`` holdings plus one "ostatní".

        Chart.js normalises whatever it is handed to a full circle, so handing
        it a bare top-N drew the tail as if it did not exist and inflated every
        slice that survived — a real 5% holding rendered as 6-7% of the ring
        with nothing to say the picture was partial.

        Written positions are a liability, not a share of the portfolio, and a
        negative wedge renders broken; they are left out and counted, so the
        caller can disclose both what was folded and what was dropped.
        """
        priced = [(p.get("symbol") or "?", Decimal(str(p["value_czk"])))
                  for p in positions if p.get("value_czk") is not None]
        longs = sorted(((s, v) for s, v in priced if v > 0),
                       key=lambda sv: sv[1], reverse=True)
        shorts = [(s, v) for s, v in priced if v < 0]

        head, tail = longs[:limit], longs[limit:]
        slices = [{"label": s, "value": str(v)} for s, v in head]
        if tail:
            slices.append({
                "label": f"ostatní ({len(tail)})",
                "value": str(sum((v for _, v in tail), Decimal(0))),
            })
        return {
            "slices": slices,
            "folded": len(tail),
            "short_excluded": len(shorts),
            "short_value_czk": sum((v for _, v in shorts), Decimal(0)) or None,
        }

    @staticmethod
    def resolve_country(pos: Dict[str, Any],
                        event_countries: Dict[str, str]) -> Tuple[Optional[str], str]:
        """Issuer country of a holding, plus where the answer came from.

        Four layers, most trustworthy first:

        1. ``ibkr`` — IssuerCountryCode on the positions statement. Absent
           unless that Flex query exports the column.
        2. ``event`` — the country IBKR put on an income row for the same
           symbol this year. Covers every dividend payer, ADRs included.
        3. ``isin`` — the ISIN's country prefix. **Skipped for ADRs**, where it
           names the depositary's country: all five ADRs in the real book carry
           a US ISIN while none of the issuers is American. Labelled as derived
           so nobody mistakes it for IBKR's own answer.
        4. ``unknown`` — refused rather than guessed.
        """
        issuer = (pos.get("issuer_country") or "").strip().upper()
        if issuer:
            return issuer, "ibkr"
        from_event = (event_countries.get(pos.get("symbol") or "")
                      or "").strip().upper()
        if from_event:
            return from_event, "event"
        isin = (pos.get("isin") or "").strip().upper()
        is_adr = (pos.get("ibkr_sub") or "").strip().upper() == "ADR"
        if len(isin) >= 2 and isin[:2].isalpha() and not is_adr:
            return isin[:2], "isin"
        return None, "unknown"

    @classmethod
    def country_breakdown(cls, rows: List[Dict[str, Any]],
                          event_countries: Dict[str, str]) -> Dict[str, Any]:
        """Long-side split by issuer country, with each source counted.

        Same denominator as the other breakdowns — the long side, because a
        written contract is a liability rather than a share of what you own.
        Options are left out entirely: a contract's geography is the
        underlying's, and folding derivative notional into a country weight
        would overstate it.

        Annotates each row with ``country`` and ``country_source`` so the table
        can show the provenance next to the value.
        """
        by_country: Dict[str, Decimal] = {}
        sources: Dict[str, int] = {}
        total = Decimal(0)
        for r in rows:
            value = r.get("value_czk")
            if not value or value <= 0 or r.get("category") == "OPTION":
                continue
            country, source = cls.resolve_country(r, event_countries)
            r["country"], r["country_source"] = country, source
            label = country or "neznámé"
            by_country[label] = by_country.get(label, Decimal(0)) + value
            sources[source] = sources.get(source, 0) + 1
            total += value
        slices = [{"label": k, "value": str(v),
                   "pct": float(v / total * 100) if total else None}
                  for k, v in sorted(by_country.items(), key=lambda kv: kv[1],
                                     reverse=True)]
        return {"total_czk": total or None, "by_country": slices,
                "sources": sources}

    def event_countries(self, run_id: str, mode: str) -> Dict[str, str]:
        """symbol → country, from this year's income rows.

        IBKR sends IssuerCountryCode on dividend and interest rows, so a payer
        answers for itself even when the positions query exports no column.
        """
        result = self.load_result(run_id, mode) or {}
        out: Dict[str, str] = {}
        for it in result.get("items", []):
            symbol, country = it.get("asset_symbol"), it.get("source_country")
            if symbol and country and symbol not in out:
                out[symbol] = country
        return out

    @staticmethod
    def portfolio_breakdown(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Long-side split by asset class and by trading currency.

        The denominator is the LONG value alone. A written position is a
        liability, not a share of what you own, so counting it would push the
        weights past 100% — and the same reasoning already keeps it out of the
        allocation doughnut.

        Sets ``weight_pct`` on every row as a side effect, so the table can
        sort by it. Rows are mutated in place because they are the same dicts
        the caller is about to render.
        """
        long_total = sum((r["value_czk"] for r in rows
                          if r.get("value_czk") and r["value_czk"] > 0),
                         Decimal(0))
        by_category: Dict[str, Decimal] = {}
        by_currency: Dict[str, Decimal] = {}
        for r in rows:
            value = r.get("value_czk")
            if not value or value <= 0:
                r["weight_pct"] = None
                continue
            r["weight_pct"] = (value / long_total * 100) if long_total else None
            cat = r.get("category") or "?"
            cur = r.get("live_currency") or r.get("eoy_currency") or "?"
            by_category[cat] = by_category.get(cat, Decimal(0)) + value
            by_currency[cur] = by_currency.get(cur, Decimal(0)) + value

        def _slices(totals: Dict[str, Decimal]) -> List[Dict[str, Any]]:
            # value stays an exact string, pct is a float: it is a display
            # share, never summed back into money, and these slices go
            # through tojson into Chart.js, which has no Decimal.
            return [{"label": k, "value": str(v),
                     "pct": float(v / long_total * 100) if long_total else None}
                    for k, v in sorted(totals.items(), key=lambda kv: kv[1],
                                       reverse=True)]

        return {
            "total_czk": long_total or None,
            "by_category": _slices(by_category),
            "by_currency": _slices(by_currency),
        }

    def _compute_live_portfolio(
        self, pf: Dict[str, Any],
        event_countries: Optional[Dict[str, str]] = None,
        cash: Optional[EndingBalances] = None,
    ) -> Dict[str, Any]:
        from datetime import date as _date
        today = _date.today()
        converter = self._converter_factory()
        quotes = self._fetch_quotes(pf)
        quotes_ok = 0
        options_at_eoy = 0
        total_value_czk = Decimal(0)
        total_cost_czk = Decimal(0)
        rows = []
        for pos in pf.get("positions", []):
            qty = self._net_quantity(pos)
            if qty == 0:
                continue
            row = dict(pos)
            quote = None
            if self._needs_quote(pos):
                quote = quotes.get((pos.get("symbol") or "",
                                    pos.get("eoy_currency") or "USD"))
            size = self._contract_size(pos)
            if quote is not None:
                price, currency, price_source = quote.price, quote.currency, "live"
                quotes_ok += 1
            elif pos.get("eoy_market_price") and size is not None:
                price = Decimal(str(pos["eoy_market_price"]))
                currency = pos.get("eoy_currency") or "USD"
                price_source = "eoy"
                if pos.get("category") == "OPTION":
                    options_at_eoy += 1
            else:
                price, currency, price_source = None, None, "none"

            value_czk = cost_czk = unrealized = pct = None
            value_ccy = None
            if price is not None:
                value_ccy = qty * price * size
                value_czk = self._to_czk(converter, value_ccy, currency, today)
                cost_czk = self._to_czk(
                    converter,
                    Decimal(str(pos.get("total_cost_eur") or 0))
                    - self._short_premium_eur(pos),
                    "EUR", today,
                )
                if value_czk is not None and cost_czk is not None:
                    unrealized = value_czk - cost_czk
                    # abs(): a written leg's "cost" is the premium received, a
                    # credit, so a plain ratio would flip the sign of a win.
                    pct = (unrealized / abs(cost_czk) * 100) if cost_czk else None
                    total_value_czk += value_czk
                    total_cost_czk += cost_czk
            row.update({
                "net_quantity": qty,
                # Contract counts are whole numbers — drop the FIFO tail zeros.
                "net_display": format(qty.normalize(), "f"),
                "live_price": price, "live_currency": currency,
                "price_source": price_source, "value_ccy": value_ccy,
                "value_czk": value_czk, "cost_czk": cost_czk,
                "unrealized_czk": unrealized, "unrealized_pct": pct,
            })
            rows.append(row)

        rows.sort(key=lambda r: r.get("value_czk") or Decimal(0), reverse=True)
        breakdown = self.portfolio_breakdown(rows)     # also sets weight_pct
        breakdown["country"] = self.country_breakdown(rows, event_countries or {})

        # Cash is what turns the value of the positions into a net figure: on
        # a margin account the borrowed currencies sit here as negative
        # balances, and the positions alone overstate what is actually owned.
        # The balances are as of the statement close (not live), converted at
        # today's rate like everything else on the card.
        cash_czk: Optional[Decimal] = None
        cash_rows: List[Dict[str, Any]] = []
        unconverted: List[str] = []
        if cash is not None:
            cash_czk = Decimal(0)
            for currency, amount in cash.balances.items():
                if not amount:
                    continue        # spent down to 0: no exposure, needs no rate
                czk = self._to_czk(converter, amount, currency, today)
                if czk is None:
                    unconverted.append(currency)
                    continue
                cash_czk += czk
                cash_rows.append({"currency": currency, "amount": amount, "czk": czk})
            cash_rows.sort(key=lambda r: abs(r["czk"]), reverse=True)
            unconverted.sort()
        net_value_czk = (
            total_value_czk + cash_czk
            if cash_czk is not None and total_value_czk else None
        )
        result = {
            "breakdown": breakdown,
            "as_of": today.isoformat(),
            "tax_year": pf.get("tax_year"),
            "positions": rows,
            "quotes_ok": quotes_ok,
            "quotes_total": sum(1 for r in rows if r.get("category") != "OPTION"),
            # Options are absent from the ratio above because they are never
            # quotable; without this count the header would read "5/5 live"
            # while a book of contracts sits on year-end marks.
            "options_at_eoy": options_at_eoy,
            "total_value_czk": total_value_czk if total_value_czk else None,
            "total_cost_czk": total_cost_czk if total_cost_czk else None,
            "total_unrealized_czk": (total_value_czk - total_cost_czk) if total_value_czk else None,
            "cash_czk": cash_czk,
            "cash_as_of": cash.as_of.isoformat() if cash is not None and cash.as_of else None,
            "cash_by_currency": cash_rows,
            "cash_unconverted": unconverted,
            "cash_stale": [
                {"currency": c, "as_of": on.isoformat(), "amount": amount}
                for c, (on, amount) in sorted(cash.stale.items())
            ] if cash is not None else [],
            "net_value_czk": net_value_czk,
            # What the headline (and therefore the trend) means — see the
            # constants. A card without a cash ledger charts its own series.
            "formula_version": (VALUATION_FORMULA_VERSION if net_value_czk is not None
                                else POSITIONS_ONLY_FORMULA_VERSION),
        }
        # The one place where every position already carries a fresh quote.
        # Both entry points (/dashboard/valuation and the portfolio page) pass
        # through here, so opening either one arms the alerts.
        result["sell_targets"] = self._evaluate_sell_targets(rows, today)
        if result["total_value_czk"]:
            self._maybe_save_snapshot(pf.get("tax_year"), result)
        return result

    # -- sale simulator -------------------------------------------------

    def simulate_sale(
        self,
        run_id: str,
        symbol: str,
        quantity: Decimal,
        price: Optional[Decimal] = None,
        skip_quantity: Decimal = Decimal(0),
        reserved_by_date: Optional[Dict[str, Decimal]] = None,
        skip_order: str = "consumption",
    ) -> Dict[str, Any]:
        pf = self.load_portfolio(run_id)
        if pf is None:
            raise ValueError("Pro tento běh není portfolio k dispozici.")
        pos = next((p for p in pf.get("positions", []) if p.get("symbol") == symbol), None)
        if pos is None:
            raise ValueError(f"Pozice {symbol} v portfoliu není.")
        meta = self.get_run(run_id) or {}
        result = self.load_result(run_id, (meta.get("modes") or ["daily"])[0]) or {}
        return self.runner.run_sync(
            self._compute_simulation, pos, quantity, price, result, skip_quantity,
            pf.get("tax_year") or meta.get("tax_year"),
            meta.get("pairing_method") or "fifo",
            reserved_by_date or {},
            skip_order,
            timeout=120,
        )

    @staticmethod
    def _lots_without_reserved(lots: List[Dict[str, Any]],
                               reserved: Dict[str, Decimal]):
        """The lots less what other targets reserve, by acquisition date.

        Returns ``(lots, reserved_total)``; a lot reserved whole drops out, a
        part reservation leaves a copy with the rest of its quantity.
        """
        left = {k: Decimal(str(v)) for k, v in (reserved or {}).items() if v}
        out, taken = [], Decimal(0)
        for lot in lots:
            qty = Decimal(str(lot.get("quantity") or 0))
            want = left.get(lot.get("acquisition_date"), Decimal(0))
            if want > 0:
                take = min(qty, want)
                left[lot["acquisition_date"]] = want - take
                taken += take
                qty -= take
                if qty <= 0:
                    continue
                lot = dict(lot, quantity=str(qty))
            out.append(lot)
        return out, taken

    @staticmethod
    def _lots_after_skip(lots: List[Dict[str, Any]], skip: Decimal):
        """Drop the first ``skip`` shares in FIFO order.

        Lets a caller ask "what if I sell the LATER lots" — a sell zone pinned
        to a specific purchase, or a ladder rung whose predecessors already
        spoke for the older shares. Without it the simulator always starts at
        lot 0 and would price a different set of shares than the zone claims.
        Returns ``(pairs, actually_skipped)`` where pairs are
        ``(lot, available_quantity)``.
        """
        pairs, skipped = [], Decimal(0)
        for lot in lots:
            qty = Decimal(str(lot.get("quantity") or 0))
            if skip > 0:
                drop = min(qty, skip)
                skip -= drop
                skipped += drop
                qty -= drop
                if qty <= 0:
                    continue
            pairs.append((lot, qty))
        return pairs, skipped

    def _compute_simulation(
        self,
        pos: Dict[str, Any],
        quantity: Decimal,
        price: Optional[Decimal],
        result: Dict[str, Any],
        skip_quantity: Decimal = Decimal(0),
        run_year: Optional[int] = None,
        pairing_method: str = "fifo",
        reserved_by_date: Optional[Dict[str, Decimal]] = None,
        skip_order: str = "consumption",
    ) -> Dict[str, Any]:
        from datetime import date as _date, timedelta as _timedelta
        today = _date.today()
        # A sale simulated today belongs to this year. A run of a closed year
        # says nothing about this year's realised position, so none of its
        # figures may enter the estimate (audit W17).
        closed_year_run = run_year is not None and int(run_year) < today.year
        if closed_year_run:
            result = {}
        converter = self._converter_factory()
        currency = pos.get("eoy_currency") or "USD"

        size = self._contract_size(pos)
        if size is None:
            raise ValueError(
                "U tohoto kontraktu chybí velikost kontraktu (multiplier) — "
                "přepočítejte rok."
            )

        price_source = "manual"
        if price is None:
            quote = None
            if self._is_quotable(pos):
                quote = self.quotes.get_quote(pos.get("symbol") or "", currency)
            if quote is not None:
                price, currency, price_source = quote.price, quote.currency, "live"
            elif pos.get("eoy_market_price"):
                price = Decimal(str(pos["eoy_market_price"]))
                price_source = "eoy"
            else:
                raise ValueError("Cena není k dispozici — zadejte ji ručně.")

        # The run's pairing method decides which lots a sale consumes
        # (audit W16): LIFO the newest first; the weighted average prices
        # every unit at the average cost while the lots keep their dates for
        # the time test (FIFO identity, as in the engine). Optimal pairing
        # depends on the whole year's sales and is approximated by FIFO.
        # Option ledgers are always paired FIFO by the engine.
        method = (pairing_method or "fifo").lower()
        if pos.get("category") == "OPTION":
            method = "fifo"
        pairing_note = None
        lots, reserved_total = self._lots_without_reserved(
            pos.get("lots", []), reserved_by_date or {})
        # A skip counts shares that come FIRST in the order of consumption:
        # under LIFO those are the newest (cheaper rungs of a ladder took
        # them). Only "acquired_before" -- a rung pinned to a purchase --
        # skips the older lots whatever the method, and then sells its own.
        lifo_order = method == "lifo" and skip_order != "acquired_before"
        if lifo_order:
            lots = list(reversed(lots))
        lot_pairs, skipped = self._lots_after_skip(
            lots, Decimal(str(skip_quantity or 0)))
        average_unit_cost = None
        if method == "weighted_average":
            held = [(Decimal(str(l.get("quantity") or 0)), Decimal(str(l["unit_cost_eur"])))
                    for l in pos.get("lots", [])]
            total_qty = sum((q for q, _ in held), Decimal(0))
            if total_qty > 0:
                average_unit_cost = sum((q * c for q, c in held), Decimal(0)) / total_qty
        if method == "optimal":
            pairing_note = ("Výpočet páruje metodou optimal, která závisí na všech "
                            "prodejích roku — simulace ji přibližuje párováním FIFO.")
        available = max(
            Decimal(0),
            Decimal(str(pos.get("quantity_long") or 0)) - skipped - reserved_total)
        qty = min(Decimal(str(quantity)), available)
        if qty <= 0:
            raise ValueError("Počet kusů musí být kladný.")

        time_test_applies = bool(pos.get("time_test_applicable"))
        remaining = qty
        consumed = []
        exempt_gain = Decimal(0)
        taxable_gain = Decimal(0)
        estimated_involved = False
        latest_deadline = None
        for lot, lot_qty in lot_pairs:
            if remaining <= 0:
                break
            take = min(lot_qty, remaining)
            remaining -= take

            # ``size`` on the proceeds only: a lot's unit cost is already per
            # contract, the quoted price is per underlying share.
            proceeds_czk = self._to_czk(converter, take * price * size, currency, today)
            unit_cost_eur = (average_unit_cost if average_unit_cost is not None
                             else Decimal(str(lot["unit_cost_eur"])))
            cost_czk = self._to_czk(converter, take * unit_cost_eur, "EUR", today)
            gain = (proceeds_czk - cost_czk) if (proceeds_czk is not None and cost_czk is not None) else None

            deadline = lot.get("time_test_deadline")
            deadline_d = _date.fromisoformat(deadline) if deadline else None
            estimated = bool(lot.get("acquisition_estimated"))
            estimated_involved = estimated_involved or estimated
            # `is True` keeps the historical behaviour: an unknown deadline
            # (estimated acquisition) counts as NOT exempt here.
            exempt = _lot_is_exempt(lot, time_test_applies, today) is True
            if gain is not None:
                if exempt:
                    exempt_gain += gain
                else:
                    taxable_gain += gain
            if deadline_d is not None and not exempt:
                latest_deadline = max(latest_deadline or deadline_d, deadline_d)

            consumed.append({
                "acquisition_date": lot["acquisition_date"],
                "quantity": take,
                "unit_cost_eur": unit_cost_eur,
                "cost_czk": cost_czk,
                "proceeds_czk": proceeds_czk,
                "gain_czk": gain,
                "exempt": exempt,
                "estimated": estimated,
                "exempt_from": (
                    (deadline_d + _timedelta(days=1)).isoformat() if deadline_d else None
                ),
            })

        proceeds_total_czk = self._to_czk(converter, qty * price * size, currency, today)

        # 100k annual limit interplay: simulated proceeds add to this year's
        # already-realized eligible proceeds.
        limit_items = (result.get("sections", {})
                       .get("cz_10_summary", {}).get("line_items", {}))
        existing = Decimal(str(limit_items.get("annual_limit_eligible_proceeds_czk") or 0))
        threshold = Decimal(str(limit_items.get("annual_limit_threshold_czk") or 100000))
        combined = existing + (proceeds_total_czk or Decimal(0))
        # Not when some disposal of the year lacks its CZK proceeds: the
        # true total is unknown and the engine did not grant the limit (X02;
        # combined review of 2026-12, finding 5).
        undeterminable = bool(Decimal(str(
            limit_items.get("annual_limit_undeterminable") or 0)))
        under_limit = (time_test_applies and combined <= threshold
                       and not undeterminable)
        # Crossing the limit with this sale makes this year's sales exempt so
        # far by the limit taxable too; their gains are not in the run's
        # taxable figures, so the estimate below leaves them out -- and says so.
        # Only when the limit actually exempted something this year: proceeds
        # of sales exempt by the time test count towards it too, and crossing
        # the limit changes nothing for those (review of W14).
        limit_applied = bool(Decimal(str(limit_items.get("annual_limit_applied") or 0)))
        limit_crossed = (time_test_applies and limit_applied and existing > 0
                         and existing <= threshold < combined)

        # The tax this sale ADDS to the year (audit W14): the year's base with
        # the sale minus without it. The sale nets inside its own §10 kind with
        # what the year has realised (a loss this year absorbs a gain), the
        # kind floors at zero, and the rate follows the whole base (15 % up to
        # the threshold, 23 % above). IBKR income only, like the run.
        kind = "opt" if pos.get("category") in ("OPTION", "CFD") else "sec"
        lines10 = (result.get("sections", {}).get("cz_10_summary", {})
                   .get("line_items", {}))
        liability = (result.get("sections", {}).get("cz_tax_liability", {})
                     .get("line_items", {}))
        net_before = (Decimal(str(lines10.get(f"{kind}_taxable_gains_czk") or 0))
                      - Decimal(str(lines10.get(f"{kind}_taxable_losses_czk") or 0)))
        net_after = net_before + (Decimal(0) if under_limit else taxable_gain)
        base_before = Decimal(str(liability.get("combined_taxable_base_czk") or 0))
        base_after = max(Decimal(0), base_before - max(Decimal(0), net_before)
                         + max(Decimal(0), net_after))
        tax_config = CzTaxConfig()
        threshold_23 = tax_config.elevated_rate_threshold_for_year(today.year)

        def _tax_on(base: Decimal) -> Decimal:
            # Unrounded: the form rounds the whole base down to hundreds, but
            # the difference of two rounded bases would jump by 15 CZK steps
            # for one sale -- an estimate reads better without that noise.
            low = min(base, threshold_23)
            return (low * tax_config.base_tax_rate
                    + max(Decimal(0), base - threshold_23) * tax_config.elevated_tax_rate)

        tax = max(Decimal(0), _tax_on(base_after) - _tax_on(base_before)).quantize(
            Decimal("0.01"))

        return {
            "symbol": pos.get("symbol"),
            "description": pos.get("description"),
            "as_of": today.isoformat(),
            "quantity": qty,
            "available": available,
            "price": price,
            "currency": currency,
            "price_source": price_source,
            "proceeds_czk": proceeds_total_czk,
            "consumed": consumed,
            "exempt_gain_czk": exempt_gain,
            "taxable_gain_czk": taxable_gain,
            "estimated_involved": estimated_involved,
            "time_test_applicable": time_test_applies,
            "annual_limit": {
                "existing_czk": existing,
                "combined_czk": combined,
                "threshold_czk": threshold,
                "under_limit": under_limit,
                # The letter was renumbered and the engine cited the wrong one
                # until an advisor corrected it (limit = t, time test = u), so
                # it is never spelled out in a template — it comes from the
                # year-mapped table. A simulated sale happens today, so today's
                # year selects the designation.
                "citation": CzTaxConfig().paragraph_4_citation(
                    "annual_limit", today.year),
            },
            "estimated_tax_czk": tax,
            "limit_crossed": limit_crossed,
            "year_net_before_czk": net_before,
            "closed_year_run": closed_year_run,
            "pairing_method": method,
            "pairing_note": pairing_note,
            "wait_until": (
                (latest_deadline + _timedelta(days=1)).isoformat()
                if latest_deadline else None
            ),
        }

    # -- portfolio value snapshots (SQLite) ------------------------------

    def _snapshot_db(self):
        import sqlite3
        self.data_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.data_dir / "portfolio.db")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS snapshots ("
            " taken_at TEXT NOT NULL,"
            " tax_year INTEGER,"
            " total_value_czk TEXT NOT NULL,"
            " total_cost_czk TEXT,"
            " quotes_ok INTEGER)"
        )
        # Added later; rows written before it are NULL, which is what marks them
        # as computed by an unknown (older) formula.
        cols = {r[1] for r in conn.execute("PRAGMA table_info(snapshots)")}
        if "formula_version" not in cols:
            conn.execute("ALTER TABLE snapshots ADD COLUMN formula_version TEXT")
        return conn

    def _maybe_save_snapshot(self, tax_year, live: Dict[str, Any]) -> None:
        """At most one automatic snapshot per day AND per formula (manual saves
        unrestricted). Per formula, because each version is its own series:
        when the net-value formula rolled out, an older instance had already
        stored that day's positions-only point, and a plain per-day rule
        would have pushed the net line's first point to the next day."""
        try:
            today = datetime.now(timezone.utc).date().isoformat()
            with self._snapshot_db() as conn:
                # Per year too: each year's card has its own series, and the
                # first year opened that day used to take the day's slot from
                # the other (audit W18).
                row = conn.execute(
                    "SELECT COUNT(*) FROM snapshots WHERE substr(taken_at, 1, 10) = ?"
                    " AND formula_version = ? AND tax_year IS ?",
                    (today, live.get("formula_version") or VALUATION_FORMULA_VERSION,
                     tax_year),
                ).fetchone()
                if row[0] == 0:
                    self._insert_snapshot(conn, tax_year, live)
        except Exception as exc:
            logger.warning(f"Snapshot save failed: {exc}")

    def save_snapshot(self, run_id: str) -> None:
        live = self.get_live_portfolio(run_id)
        if live and live.get("total_value_czk"):
            with self._snapshot_db() as conn:
                self._insert_snapshot(conn, live.get("tax_year"), live)

    def _insert_snapshot(self, conn, tax_year, live: Dict[str, Any]) -> None:
        # ``total_value_czk`` holds the HEADLINE figure — the net value when
        # the cash ledger is known, the positions alone otherwise — and
        # ``formula_version`` says which. The column keeps its old name: the
        # rows already in every user's portfolio.db are v2 headlines.
        headline = live.get("net_value_czk")
        if headline is None:
            headline = live.get("total_value_czk")
        conn.execute(
            "INSERT INTO snapshots (taken_at, tax_year, total_value_czk,"
            " total_cost_czk, quotes_ok, formula_version)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                datetime.now(timezone.utc).isoformat(),
                tax_year,
                str(headline),
                str(live.get("total_cost_czk") or ""),
                live.get("quotes_ok") or 0,
                live.get("formula_version") or VALUATION_FORMULA_VERSION,
            ),
        )

    def snapshot_series(self, tax_year: Optional[int] = None,
                        limit: int = 365,
                        formula_version: Optional[str] = None,
                        ) -> Dict[str, Any]:
        """Net-worth points that are actually comparable, plus what was left out.

        ``formula_version`` is the one the card being drawn shows — pass the
        live result's own, so a positions-only card (no cash ledger) charts
        its positions-only history instead of an empty net-value line.
        ``None`` means the current (net-value) formula.

        Two things made one line out of three incompatible series:

        * **The book.** Rows carry the tax year whose run produced them, and
          ``_maybe_save_snapshot`` records whichever run's live view is opened
          first that day — so opening a 2025 result once put a row a third
          lower between rows of 2026 and the chart drew a crash that never
          happened.
        * **The formula.** Valuing option contracts at their multiplier and
          counting written legs moved the total by ~+11% overnight with nothing
          marking the step.

        So a series is one tax year at one formula version. Older rows are
        reported rather than silently dropped, so the page can say why its chart
        starts where it does.
        """
        formula_version = formula_version or VALUATION_FORMULA_VERSION
        try:
            with self._snapshot_db() as conn:
                if tax_year is None:
                    rows = conn.execute(
                        "SELECT taken_at, total_value_czk, tax_year, formula_version"
                        " FROM snapshots ORDER BY taken_at DESC LIMIT ?",
                        (limit,),
                    ).fetchall()
                    other_years = 0
                else:
                    # The year before the LIMIT (audit E01): taking the newest
                    # rows of all years first let a running year push a closed
                    # year's points out of its own chart.
                    rows = conn.execute(
                        "SELECT taken_at, total_value_czk, tax_year, formula_version"
                        " FROM snapshots WHERE tax_year IS ?"
                        " ORDER BY taken_at DESC LIMIT ?",
                        (tax_year, limit),
                    ).fetchall()
                    # What the chart leaves out: the other years' rows.
                    other_years = conn.execute(
                        "SELECT COUNT(*) FROM snapshots WHERE tax_year IS NOT ?",
                        (tax_year,),
                    ).fetchone()[0]
        except Exception:
            return {"points": [], "excluded_other_years": 0,
                    "excluded_older_formula": 0}

        points, older_formula = [], 0
        for taken_at, value, row_year, version in reversed(rows):
            if version != formula_version:
                older_formula += 1
                continue
            points.append({"taken_at": taken_at, "total_value_czk": value})
        return {"points": points, "excluded_other_years": other_years,
                "excluded_older_formula": older_formula}

    def list_snapshots(self, tax_year: Optional[int] = None,
                       limit: int = 365,
                       formula_version: Optional[str] = None,
                       ) -> List[Dict[str, Any]]:
        """Comparable points only — see ``snapshot_series`` for what that means."""
        return self.snapshot_series(tax_year, limit, formula_version)["points"]

    # ------------------------------------------------------------------
    # Asset classification (non-interactive cache editor)
    # ------------------------------------------------------------------
    #
    # The engine's interactive dialog blocks on input(); the web always runs
    # non-interactive over a pre-filled cache. These methods let the user
    # inspect and fill that cache (``cache/user_classifications.json``) BEFORE
    # a run, without triggering the non-interactive auto-default (UNKNOWN→STOCK
    # written straight to cache) that a full pipeline would.

    def _new_classifier(self):
        from src.classification.asset_classifier import AssetClassifier
        import src.config as app_config
        return AssetClassifier(cache_file_path=app_config.CLASSIFICATION_CACHE_FILE_PATH)

    def classification_choices(self) -> List[Dict[str, str]]:
        """Category choices for the web form, deduped by (category, fund_type).

        Values are ``CATEGORY:FUND_TYPE`` (enum names) so the cache written
        matches exactly what the CLI dialog would write; labels are Czech.
        """
        from src.classification.asset_classifier import AssetClassifier
        seen: set = set()
        choices: List[Dict[str, str]] = []
        for label, cat, ft in AssetClassifier.classification_options():
            value = f"{cat.name}:{ft.name}"
            if value in seen:
                continue
            seen.add(value)
            choices.append({"value": value, "label": CLASSIFY_LABELS_CZ.get(label, label)})
        return choices

    def _classification_from_choice(self, choice: str):
        """Validate a ``CATEGORY:FUND_TYPE`` choice against the shared options."""
        from src.classification.asset_classifier import AssetClassifier
        from src.domain.enums import AssetCategory, InvestmentFundType
        allowed = {f"{c.name}:{f.name}" for _, c, f in AssetClassifier.classification_options()}
        if choice not in allowed:
            raise ValueError(f"Neplatná klasifikace: {choice}")
        cat_name, ft_name = choice.split(":", 1)
        cat = AssetCategory[cat_name]
        ft = InvestmentFundType[ft_name] if cat == AssetCategory.INVESTMENT_FUND else InvestmentFundType.NONE
        return cat, ft

    def scan_unclassified_assets(self, tax_year: int) -> Dict[str, Any]:
        """Discover a year's assets WITHOUT side effects.

        Runs only the parser/discovery stages (never
        ``finalize_asset_classifications``), so it neither writes the cache nor
        auto-defaults UNKNOWN→STOCK. Returns assets the user still has to
        decide on (``pending``) and previously auto-defaulted ones worth a
        second look (``review``)."""
        return self.runner.run_sync(self._scan_unclassified, tax_year, timeout=300)

    def _scan_unclassified(self, tax_year: int) -> Dict[str, Any]:
        import tempfile
        from src.classification.asset_classifier import AssetClassifier  # noqa: F401
        from src.domain.assets import InvestmentFund
        from src.domain.enums import AssetCategory, InvestmentFundType
        from src.identification.asset_resolver import AssetResolver
        from src.parsers.parsing_orchestrator import ParsingOrchestrator

        classifier = self._new_classifier()
        resolver = AssetResolver(asset_classifier=classifier)
        orchestrator = ParsingOrchestrator(
            asset_resolver=resolver,
            asset_classifier=classifier,
            interactive_classification=False,
        )
        with tempfile.TemporaryDirectory() as tmp:
            inputs = self._prepare_inputs(Path(tmp), tax_year)
            orchestrator.load_all_raw_data(
                trades_file=str(inputs["trades"]),
                cash_transactions_file=str(inputs["cash"]),
                positions_start_file=str(inputs["positions_start"]),
                positions_end_file=str(inputs["positions_end"]),
                corporate_actions_file=str(inputs["corp_actions"]),
            )
            # Discovery only — deliberately NOT finalize_asset_classifications()
            # (that mutates the cache and auto-defaults UNKNOWN→STOCK).
            orchestrator.process_positions()
            orchestrator.discover_assets_from_transactions()
            resolver.link_derivatives()

        cache = classifier.classifications_cache
        pending: List[Dict[str, Any]] = []
        review: List[Dict[str, Any]] = []
        classified = 0
        for asset in resolver.assets_by_internal_id.values():
            try:
                key = asset.get_classification_key()
            except ValueError:
                continue  # no stable key — cannot be cached anyway
            fund_type = (
                asset.fund_type.name
                if isinstance(asset, InvestmentFund) and asset.fund_type
                else InvestmentFundType.NONE.name
            )
            row = {
                "key": key,
                "symbol": asset.ibkr_symbol,
                "isin": asset.ibkr_isin,
                "conid": asset.ibkr_conid,
                "description": asset.description,
                "ibkr_class": asset.ibkr_asset_class_raw,
                "ibkr_sub": asset.ibkr_sub_category_raw,
                "suggested_category": asset.asset_category.name,
                "suggested_value": f"{asset.asset_category.name}:{fund_type}",
                # The cases the interactive dialog would have prompted for.
                "needs_attention": (
                    classifier._is_potentially_special(asset)
                    or asset.asset_category == AssetCategory.UNKNOWN
                ),
            }
            cached = cache.get(key)
            if cached is None:
                pending.append(row)
            else:
                classified += 1
                notes = cached[2] or ""
                row["cached_value"] = f"{cached[0]}:{cached[1]}"
                row["cached_category"] = cached[0]
                row["cached_notes"] = notes
                # Only the genuinely-uncertain fallback (UNKNOWN→STOCK /
                # →CASH_BALANCE) warrants a second look. Confident heuristic
                # hits ("Auto-classified based on heuristics", e.g. STK→STOCK)
                # are trusted and stay out of the review list.
                if "Auto-defaulted" in notes:
                    review.append(row)

        # Surface funds / gold / crypto / FX pairs / unknowns first.
        pending.sort(key=lambda r: (not r["needs_attention"], r["symbol"] or ""))
        review.sort(key=lambda r: r["symbol"] or "")
        return {
            "tax_year": tax_year,
            "pending": pending,
            "review": review,
            "pending_attention": sum(1 for r in pending if r["needs_attention"]),
            "classified_count": classified,
        }

    def save_classification(self, key: str, choice: str, notes: str = "") -> None:
        if not key or not key.strip():
            raise ValueError("Chybí identifikátor aktiva.")
        cat, ft = self._classification_from_choice(choice)
        self.runner.run_sync(
            self._write_classification, key.strip(), cat.name, ft.name, notes or "",
            timeout=30,
        )

    def _write_classification(self, key: str, cat_name: str, ft_name: str, notes: str) -> None:
        with engine_file_lock():
            classifier = self._new_classifier()
            classifier.classifications_cache[key] = (cat_name, ft_name, notes)
            classifier.save_classifications()
        logger.info(f"Classification saved: {key} -> {cat_name}/{ft_name}")

    def delete_classification(self, key: str) -> None:
        self.runner.run_sync(self._delete_classification, key, timeout=30)

    def _delete_classification(self, key: str) -> None:
        with engine_file_lock():
            classifier = self._new_classifier()
            classifier.classifications_cache.pop(key, None)
            classifier.save_classifications()
        logger.info(f"Classification deleted: {key}")

    # ------------------------------------------------------------------
    # Sell-target ladder (prodejní zóny) — user state about the FUTURE, so it
    # lives next to the other user stores and must survive re-running the
    # pipeline. Keyed by symbol: portfolio.json persists no conid/asset_id and
    # isin is null for options, so symbol is the only reliable join key.
    # ------------------------------------------------------------------

    @property
    def sell_targets_path(self) -> Path:
        """Store location, derived from ``data_dir`` — deliberately NOT a
        module constant in settings.py: the ``service(tmp_path)`` fixture
        injects ``data_dir``, so tests get isolation for free. A settings
        constant would make them write the developer's real file (which is
        why the classification tests must monkeypatch their path)."""
        return self.data_dir / SELL_TARGETS_FILE

    @staticmethod
    def _empty_sell_targets() -> Dict[str, Any]:
        return {"version": SELL_TARGETS_VERSION, "updated_at": None, "targets": {}}

    def load_sell_targets(self) -> Dict[str, Any]:
        """Read the store. Never raises — a missing or corrupt file yields the
        empty store plus a warning, mirroring ``QuoteService._overrides``. A
        hand-edit typo must not take the whole page down."""
        path = self.sell_targets_path
        if not path.is_file():
            return self._empty_sell_targets()
        try:
            data = load_json(path)
        except Exception:  # noqa: BLE001 — corrupt store degrades, never 500s
            logger.warning(f"Unreadable sell-target store {path} — ignoring it.")
            return self._empty_sell_targets()
        if not isinstance(data, dict) or not isinstance(data.get("targets"), dict):
            logger.warning(f"Malformed sell-target store {path} — ignoring it.")
            return self._empty_sell_targets()
        data.setdefault("version", SELL_TARGETS_VERSION)
        data.setdefault("updated_at", None)
        return data

    @staticmethod
    def _sorted_zones(zones: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Ladder order is price-ascending, enforced on write. A sell ladder is
        monotone by construction, so an explicit order field could contradict
        price order and make "nearest unmet zone" ambiguous — editing a price
        IS the reorder."""
        def _key(z):
            try:
                return Decimal(str(z.get("price") or 0))
            except (InvalidOperation, ArithmeticError):
                return Decimal(0)
        return sorted(zones, key=_key)

    def list_sell_targets(self) -> List[Dict[str, Any]]:
        """UI-ordered view of the store: symbols A→Z, zones price-ascending.
        No live data — that join is the responsibility of the live pass."""
        store = self.load_sell_targets()
        rows = []
        for symbol, entry in sorted(store.get("targets", {}).items()):
            zones = self._sorted_zones(list(entry.get("zones") or []))
            rows.append({
                "symbol": symbol,
                "note": entry.get("note") or "",
                "isin": entry.get("isin"),
                "zones": zones,
                "open_zones": [z for z in zones if not z.get("done_at")],
            })
        return rows

    @staticmethod
    def _optional_quantity(quantity: Any) -> Optional[str]:
        """Quantity is OPTIONAL — the price is what a sell zone is about.

        The user's own sheet admits its share counts are unreliable, so a
        blank or unparseable quantity must never cost him the price. ``None``
        means "unspecified"; downstream that reads as the whole holding.
        """
        raw = str(quantity or "").strip()
        if not raw:
            return None
        qty = _parse_decimal_cz(raw, "počet kusů")
        if qty <= 0:
            raise ValueError("Počet kusů musí být kladný.")
        return str(qty)

    @staticmethod
    def _optional_lot_date(value: Any) -> Optional[str]:
        """Validate an acquisition date used to pin a zone to a purchase.

        Keyed on the DATE alone, not on a lot id: portfolio.json persists no
        lot identity, and "the batch I bought on the dip in February" is how
        the user thinks about it. Same-day fills are aggregated, which is the
        right answer when IBKR split one purchase across several executions.
        """
        raw = str(value or "").strip()
        if not raw:
            return None
        try:
            return date.fromisoformat(raw).isoformat()
        except ValueError:
            raise ValueError(f"Datum nákupu není platné: {raw!r}.") from None

    def save_sell_zone(self, symbol: str, price: Any, quantity: Any = None,
                       zone_id: Optional[str] = None, note: str = "",
                       currency: Optional[str] = None,
                       isin: Optional[str] = None,
                       lot_acquired: Any = None) -> str:
        """Upsert one rung of a symbol's ladder. Returns the zone id.

        Validates on the caller's thread, then hands the write to the worker
        (same shape as ``save_classification``). ``zone_id=None`` creates.
        """
        sym = (symbol or "").strip()
        if not sym:
            raise ValueError("Chybí symbol titulu.")
        if len(sym) > 40:
            raise ValueError("Symbol je příliš dlouhý (max 40 znaků).")
        # No .upper(): option keys carry spaces and case. No membership check
        # against the run either — a target may precede the purchase.
        price_d = _parse_decimal_cz(price, "cílová cena")
        if price_d <= 0:
            raise ValueError("Cílová cena musí být kladné číslo.")
        qty_s = self._optional_quantity(quantity)
        lot_s = self._optional_lot_date(lot_acquired)
        zid = zone_id or uuid.uuid4().hex[:8]
        self.runner.run_sync(
            self._write_sell_zone, sym, str(price_d), qty_s, zid,
            (note or "").strip(), (currency or "").strip().upper() or None,
            (isin or "").strip() or None, lot_s,
            timeout=30,
        )
        return zid

    def _write_sell_zone(self, symbol: str, price: str, quantity: Optional[str],
                         zone_id: str, note: str, currency: Optional[str],
                         isin: Optional[str], lot_acquired: Optional[str] = None
                         ) -> None:
        def _mutate(store: Dict[str, Any]) -> None:
            targets = store["targets"]
            if symbol not in targets and len(targets) >= MAX_TARGET_SYMBOLS:
                raise ValueError(f"Maximálně {MAX_TARGET_SYMBOLS} titulů.")
            entry = targets.setdefault(symbol, {"note": "", "isin": isin, "zones": []})
            if isin and not entry.get("isin"):
                entry["isin"] = isin
            zones = entry.setdefault("zones", [])
            existing = next((z for z in zones if z.get("id") == zone_id), None)
            for other in zones:
                if other is existing:
                    continue
                if str(other.get("price")) == price:
                    raise ValueError(
                        f"Zóna s cenou {price} u {symbol} už existuje."
                    )
            if existing is None and len(zones) >= MAX_ZONES_PER_SYMBOL:
                raise ValueError(f"Maximálně {MAX_ZONES_PER_SYMBOL} zón na titul.")
            if existing is None:
                zones.append({
                    "id": zone_id, "price": price, "quantity": quantity,
                    "currency": currency, "note": note,
                    "lot_acquired": lot_acquired,
                    "created_at": _utc_now_iso(),
                    # Alert state is three timestamps, never a status string —
                    # a hand-edit then cannot invent an inconsistent state.
                    "reached_at": None, "reached_price": None,
                    "acknowledged_at": None, "done_at": None,
                })
            else:
                existing.update({"price": price, "quantity": quantity,
                                 "note": note, "lot_acquired": lot_acquired})
                if currency:
                    existing["currency"] = currency

            entry["zones"] = self._sorted_zones(zones)

        self._write_sell_targets(_mutate)
        logger.info(f"Sell zone saved: {symbol} @ {price} × {quantity}")

    def delete_sell_zone(self, symbol: str, zone_id: str) -> None:
        self.runner.run_sync(self._delete_sell_zone, symbol, zone_id, timeout=30)

    def _delete_sell_zone(self, symbol: str, zone_id: str) -> None:
        def _mutate(store: Dict[str, Any]) -> None:
            entry = store["targets"].get(symbol)
            if not entry:
                return
            entry["zones"] = [z for z in entry.get("zones", [])
                              if z.get("id") != zone_id]
            if not entry["zones"]:
                store["targets"].pop(symbol, None)

        self._write_sell_targets(_mutate)
        logger.info(f"Sell zone deleted: {symbol}/{zone_id}")

    def delete_sell_target(self, symbol: str) -> None:
        self.runner.run_sync(self._delete_sell_target, symbol, timeout=30)

    def _delete_sell_target(self, symbol: str) -> None:
        self._write_sell_targets(lambda s: s["targets"].pop(symbol, None))
        logger.info(f"Sell target deleted: {symbol}")

    _ZONE_ACTIONS = ("acknowledge", "done", "undone", "rearm")

    def set_zone_state(self, symbol: str, zone_id: str, action: str) -> None:
        """Advance a zone through pending → reached → acknowledged → done.

        One method (and one route) instead of four near-identical endpoints.
        ``rearm`` clears the reached latch so the zone can fire again.
        """
        if action not in self._ZONE_ACTIONS:
            raise ValueError(f"Neznámá akce: {action}.")
        self.runner.run_sync(self._set_zone_state, symbol, zone_id, action, timeout=30)

    def _set_zone_state(self, symbol: str, zone_id: str, action: str) -> None:
        def _mutate(store: Dict[str, Any]) -> None:
            entry = store["targets"].get(symbol) or {}
            zone = next((z for z in entry.get("zones", [])
                         if z.get("id") == zone_id), None)
            if zone is None:
                raise ValueError(f"Zóna {zone_id} u {symbol} neexistuje.")
            now = _utc_now_iso()
            if action == "acknowledge":
                zone["acknowledged_at"] = now
            elif action == "done":
                zone["done_at"] = now
                zone.setdefault("acknowledged_at", None)
                zone["acknowledged_at"] = zone["acknowledged_at"] or now
            elif action == "undone":
                zone["done_at"] = None
            elif action == "rearm":
                zone["reached_at"] = None
                zone["reached_price"] = None
                zone["acknowledged_at"] = None

        self._write_sell_targets(_mutate)
        logger.info(f"Sell zone {action}: {symbol}/{zone_id}")

    # ---- alerts ---------------------------------------------------------

    @staticmethod
    def _zone_is_alerting(zone: Dict[str, Any]) -> bool:
        """Reached, and the user has neither dismissed it nor sold."""
        return bool(zone.get("reached_at") and not zone.get("acknowledged_at")
                    and not zone.get("done_at"))

    def sell_alert_count(self) -> int:
        """Number of zones waiting to be acknowledged.

        Store read only — no quotes, no run load, so the nav badge on every
        page costs a single small file read. It therefore reflects the last
        EVALUATION, not a fresh price check; that is the honest consequence of
        having no background poller.
        """
        try:
            store = self.load_sell_targets()
        except Exception:  # noqa: BLE001 — a badge must never break a page
            return 0
        return sum(
            1
            for entry in store.get("targets", {}).values()
            for zone in entry.get("zones", [])
            if self._zone_is_alerting(zone)
        )

    def _evaluate_sell_targets(self, rows: List[Dict[str, Any]],
                               today: date) -> Optional[Dict[str, Any]]:
        """Latch zones whose live price has reached the target.

        WORKER-THREAD ONLY. This runs inside ``_compute_live_portfolio``,
        which is already executing on the single-worker JobRunner — calling
        ``runner.run_sync`` from here would deadlock until the 120 s timeout.
        The write goes straight through ``_write_sell_targets``.

        Deliberately cheap: a price comparison and, at most, one file write.
        The rich join (lots, time test, proceeds) belongs to
        ``sell_targets_overview`` and only runs on the /targets page.
        """
        try:
            if not self.sell_targets_path.is_file():
                return None            # feature unused → cost is one stat()
            store = self.load_sell_targets()
            targets = store.get("targets") or {}
            if not targets:
                return None

            by_symbol = {r.get("symbol"): r for r in rows}
            dirty = False
            alerts: List[Dict[str, Any]] = []
            now = _utc_now_iso()

            for symbol, entry in targets.items():
                pos = by_symbol.get(symbol)
                # Only a genuine live quote may fire an alert. An EOY mark
                # would make every closed-year run scream permanently, and a
                # position we no longer hold is a watchlist, not a trigger.
                live_ok = bool(pos and pos.get("price_source") == "live"
                               and pos.get("category") != "OPTION")
                live_price = Decimal(str(pos["live_price"])) if live_ok and pos.get("live_price") else None
                live_currency = (pos or {}).get("live_currency")

                for zone in entry.get("zones", []):
                    if zone.get("done_at"):
                        continue
                    if (live_price is not None
                            and not (zone.get("currency") and live_currency
                                     and zone["currency"] != live_currency)
                            and live_price >= Decimal(str(zone["price"]))
                            and not zone.get("reached_at")):
                        zone["reached_at"] = now
                        zone["reached_price"] = str(live_price)
                        dirty = True
                    if self._zone_is_alerting(zone):
                        alerts.append({
                            "symbol": symbol, "zone_id": zone["id"],
                            "price": zone["price"],
                            "currency": zone.get("currency") or live_currency,
                            "quantity": zone.get("quantity"),
                            "reached_at": zone["reached_at"],
                            "reached_price": zone.get("reached_price"),
                            "description": (pos or {}).get("description"),
                        })

            if dirty:
                self._write_sell_targets(lambda s: s.update({"targets": targets}))
            alerts.sort(key=lambda a: a["reached_at"] or "", reverse=True)
            return {"alert_count": len(alerts), "alerts": alerts}
        except Exception:  # noqa: BLE001 — never break the net-worth card
            logger.warning("Sell-target evaluation failed", exc_info=True)
            return None

    # ---- live overview -------------------------------------------------

    @staticmethod
    def group_lots_by_date(pos: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Open lots of a position, aggregated per acquisition date.

        Same-day fills become one purchase, which is how a human refers to a
        lot ("what I bought on the dip on 6 February"). Ordered oldest-first,
        i.e. the order FIFO would consume them in.
        """
        buckets: Dict[str, Dict[str, Any]] = {}
        for lot in (pos or {}).get("lots", []):
            key = lot.get("acquisition_date") or ""
            qty = Decimal(str(lot.get("quantity") or 0))
            if qty <= 0:
                continue
            b = buckets.setdefault(key, {
                "acquired": key or None, "quantity": Decimal(0),
                "cost_eur": Decimal(0), "time_test_deadline": None,
                "estimated": False,
                # Merged same-day fills share a currency in practice; a bucket
                # that somehow mixes two drops the original rather than adding
                # unlike amounts together.
                "cost_original": Decimal(0), "cost_currency": None,
                "cost_czk": Decimal(0), "original_known": True,
            })
            b["quantity"] += qty
            b["cost_eur"] += qty * Decimal(str(lot.get("unit_cost_eur") or 0))
            original = lot.get("total_cost_original")
            currency = lot.get("cost_currency")
            if original is None or not currency:
                b["original_known"] = False
            elif b["cost_currency"] in (None, currency):
                b["cost_currency"] = currency
                b["cost_original"] += Decimal(str(original))
            else:
                b["original_known"] = False
            czk = lot.get("total_cost_czk")
            if czk is None:
                b["cost_czk"] = None
            elif b["cost_czk"] is not None:
                b["cost_czk"] += Decimal(str(czk))
            b["estimated"] = b["estimated"] or bool(lot.get("acquisition_estimated"))
            deadline = lot.get("time_test_deadline")
            if deadline:
                # Conservative: the latest deadline of the merged fills.
                current = b["time_test_deadline"]
                b["time_test_deadline"] = max(current, deadline) if current else deadline
            else:
                b["time_test_deadline"] = b["time_test_deadline"]
        out = []
        for b in buckets.values():
            b["unit_cost_eur"] = (b["cost_eur"] / b["quantity"]) if b["quantity"] else None
            if not b["original_known"] or not b["quantity"]:
                b["unit_cost_original"] = None
                b["cost_currency"] = None
            else:
                b["unit_cost_original"] = b["cost_original"] / b["quantity"]
            out.append(b)
        out.sort(key=lambda b: b["acquired"] or "")
        return out

    def position_lots(self, run_id: str, symbol: str) -> List[Dict[str, Any]]:
        """Lot buckets of one holding — feeds the zone editor's lot picker."""
        pf = self.load_portfolio(run_id) or {}
        pos = next((p for p in pf.get("positions", []) if p.get("symbol") == symbol), None)
        if pos is None:
            return []
        today = date.today()
        applies = bool(pos.get("time_test_applicable"))
        out = []
        for b in self.group_lots_by_date(pos):
            exempt = _lot_is_exempt({"time_test_deadline": b["time_test_deadline"]},
                                    applies, today)
            out.append({**b, "exempt": exempt})
        return out

    def sell_targets_overview(self, run_id: Optional[str] = None) -> Dict[str, Any]:
        """Sell zones joined with live prices, lots and the §4/1/u time test.

        Runs on the request thread (``get_live_portfolio`` does its own
        ``run_sync``), so it must NOT be called from inside the live-portfolio
        worker — that would nest ``run_sync`` on a single-worker pool and hang.
        """
        if run_id is None:
            latest = (self.dashboard_overview() or {}).get("latest") or {}
            run_id = latest.get("run_id")
        # Live valuation FIRST: it is what latches newly reached zones, so
        # reading the store before it would render a stale ladder.
        live = self.get_live_portfolio(run_id) if run_id else None
        targets = self.list_sell_targets()
        by_symbol = {p["symbol"]: p for p in (live or {}).get("positions", [])}
        today = date.today()
        converter = self._converter_factory()

        rows = [self._build_target_row(t, by_symbol.get(t["symbol"]), today, converter)
                for t in targets]
        rows.sort(key=lambda r: (
            r["next_zone"]["distance_pct"] if r.get("next_zone")
            and r["next_zone"].get("distance_pct") is not None else Decimal("9999")
        ))
        return {
            "run_id": run_id, "as_of": (live or {}).get("as_of") or today.isoformat(),
            "tax_year": (live or {}).get("tax_year"),
            "rows": rows,
            "reached_count": sum(r["reached_open"] for r in rows),
            "alerts": ((live or {}).get("sell_targets") or {}).get("alerts") or [],
            "quotes_ok": (live or {}).get("quotes_ok"),
            "quotes_total": (live or {}).get("quotes_total"),
        }

    def _build_target_row(self, target: Dict[str, Any], pos: Optional[Dict[str, Any]],
                          today: date, converter) -> Dict[str, Any]:
        symbol = target["symbol"]
        live_price = pos.get("live_price") if pos else None
        live_price = Decimal(str(live_price)) if live_price is not None else None
        live_currency = (pos or {}).get("live_currency")
        price_source = (pos or {}).get("price_source") or "none"
        held = Decimal(str((pos or {}).get("quantity_long") or 0))
        is_option = (pos or {}).get("category") == "OPTION"

        if pos is None:
            status = "not_held"
        elif is_option:
            status = "option"          # options are never quoted
        elif live_price is None or live_price <= 0:
            status = "no_price"
        else:
            status = "ok"

        # A FIFO cursor over the lot buckets so a ladder cannot sell the same
        # shares twice: zone 2 gets what zone 1 left behind. Lot-pinned zones
        # take their own purchase out of the pool first.
        pool = [dict(b) for b in self.group_lots_by_date(pos)]
        applies = bool((pos or {}).get("time_test_applicable"))
        open_zones = [z for z in target["zones"] if not z.get("done_at")]
        # Three passes, in decreasing order of how firmly a rung is committed:
        #   1. pinned to a purchase  → reserves that lot before anyone else
        #   2. explicit quantity     → consumes the remaining pool FIFO
        #   3. neither               → reports what is LEFT without consuming
        # Pass 3 must not consume: two rungs that both say "sell everything"
        # are an unfinished plan, not a claim on disjoint shares, and letting
        # the first one eat the position left the next showing a bogus 0 ks.
        pinned = [z for z in open_zones if z.get("lot_acquired")]
        sized = [z for z in open_zones if not z.get("lot_acquired") and z.get("quantity")]
        unsized = [z for z in open_zones
                   if not z.get("lot_acquired") and not z.get("quantity")]

        # None for an option the run never gave a multiplier: the zone views
        # then report no money rather than a figure 100x light.
        size = self._contract_size(pos) if pos else Decimal(1)

        views: Dict[str, Dict[str, Any]] = {}
        for zone in pinned + sized:
            views[zone["id"]] = self._zone_view(
                zone, pool, applies, today, live_price, live_currency,
                converter, consume=True, size=size)
        for zone in unsized:
            views[zone["id"]] = self._zone_view(
                zone, pool, applies, today, live_price, live_currency,
                converter, consume=False, size=size)
        for zone in target["zones"]:
            if zone.get("done_at"):
                views[zone["id"]] = self._zone_view(
                    zone, [], applies, today, live_price, live_currency,
                    converter, consume=False, size=size)

        zone_views = [views[z["id"]] for z in target["zones"]]
        open_views = [v for v in zone_views if not v["done_at"]]
        unreached = [v for v in open_views if not v["reached"]]
        next_zone = min(
            (v for v in unreached if v["distance_pct"] is not None),
            key=lambda v: v["distance_pct"], default=None)
        if next_zone is None and unreached:
            next_zone = unreached[0]
        if next_zone is not None:
            next_zone["is_next"] = True

        return {
            "symbol": symbol, "note": target.get("note") or "",
            "description": (pos or {}).get("description"),
            "status": status, "in_portfolio": pos is not None,
            "held_quantity": held if pos else None,
            "live_price": live_price, "live_currency": live_currency,
            "price_source": price_source,
            "zones": zone_views, "open_zones": open_views, "next_zone": next_zone,
            "reached_open": sum(1 for v in open_views if v["reached"]),
            # What the plan ASKS for, from committed rungs only (a lot or an
            # explicit count). Summing `sellable` instead would hide
            # over-allocation, because the cursor already clamps it to what is
            # left; "sell everything" rungs are excluded so an unfinished plan
            # cannot fire a bogus warning.
            "planned_quantity": sum((v["wanted"] for v in open_views
                                     if v["consumes"]), Decimal(0)),
            "over_allocated": bool(
                pos and sum((v["wanted"] for v in open_views
                             if v["consumes"]), Decimal(0)) > held),
            # Whole-plan totals across every open rung. The table's price,
            # distance, quantity, proceeds and gain columns all describe the
            # NEXT rung — these are what the ladder adds up to, shown alongside
            # once a symbol has more than one rung open. Reporting a plan total
            # in a row of next-rung columns is how the proceeds column came to
            # sit next to a quantity it did not belong to.
            "proceeds_czk": sum((v["proceeds_czk"] for v in open_views
                                 if v["proceeds_czk"] is not None), Decimal(0)) or None,
            "plan_gain_czk": sum((v["gain_czk"] for v in open_views
                                  if v["gain_czk"] is not None), Decimal(0)) or None,
            "open_zone_count": len(open_views),
        }

    def _zone_view(self, zone: Dict[str, Any], pool: List[Dict[str, Any]],
                   applies: bool, today: date, live_price: Optional[Decimal],
                   live_currency: Optional[str], converter,
                   consume: bool = True,
                   size: Optional[Decimal] = Decimal(1)) -> Dict[str, Any]:
        """One rung of the ladder, priced.

        ``size`` is shares per unit held — 1 for stock, the multiplier for an
        option. The zone price is quoted per underlying share while a lot's cost
        is already per contract, so omitting it puts the two legs 100x apart,
        the same trap ``_compute_simulation`` guards. Passing **None** means the
        multiplier is unknown (an option from a run that never recorded one);
        money figures then come back ``None`` rather than 100x light. The
        default is the stock case, for direct callers.
        """
        price = Decimal(str(zone["price"]))
        pinned_to = zone.get("lot_acquired")

        # How many shares this rung is about: an explicit count, else the
        # pinned lot's size, else whatever the ladder has not spoken for.
        if zone.get("quantity"):
            wanted = Decimal(str(zone["quantity"]))
        elif pinned_to:
            wanted = sum((b["quantity"] for b in pool
                          if b["acquired"] == pinned_to), Decimal(0))
        else:
            wanted = sum((b["quantity"] for b in pool), Decimal(0))

        take_from = ([b for b in pool if b["acquired"] == pinned_to] if pinned_to
                     else list(pool))
        remaining = wanted
        consumed, exempt_qty, unknown_qty = Decimal(0), Decimal(0), Decimal(0)
        wait_until = None
        # Cost of exactly the shares this rung takes, so the gain is measured on
        # the same lots the rung claims — not on the position average.
        cost_eur, cost_known = Decimal(0), True
        for bucket in take_from:
            if remaining <= 0:
                break
            take = min(bucket["quantity"], remaining)
            if take <= 0:
                continue
            if consume:
                bucket["quantity"] -= take      # the cursor: later rungs see less
            remaining -= take
            consumed += take
            unit_cost = bucket.get("unit_cost_eur")
            if unit_cost is None:
                cost_known = False              # one blind lot voids the gain
            else:
                cost_eur += take * Decimal(str(unit_cost))
            state = _lot_is_exempt({"time_test_deadline": bucket["time_test_deadline"]},
                                   applies, today)
            if state is True:
                exempt_qty += take
            elif state is None:
                unknown_qty += take             # estimated date — never guess
            else:
                deadline = bucket["time_test_deadline"]
                if deadline:
                    wait_until = max(wait_until or deadline, deadline)

        distance_pct = None
        currency_mismatch = bool(zone.get("currency") and live_currency
                                 and zone["currency"] != live_currency)
        if live_price and live_price > 0 and not currency_mismatch:
            distance_pct = (price - live_price) / live_price * Decimal(100)

        proceeds_ccy = (consumed * price * size
                        if consumed and size is not None else None)
        proceeds_czk = (self._to_czk(converter, proceeds_ccy,
                                     zone.get("currency") or live_currency or "USD", today)
                        if proceeds_ccy else None)
        # Same two conversions `_compute_simulation` performs, so the row and
        # the "Daň?" card can never disagree about the same shares: proceeds
        # from the trading currency, cost from the pipeline's EUR basis, both at
        # today's rate. NOT the tax treatment of a real disposal, which converts
        # the cost at its own acquisition date (§10, NSS 2 Afs 4/2019-35) —
        # a plan is an estimate, and the two figures must at least match.
        cost_czk = (self._to_czk(converter, cost_eur, "EUR", today)
                    if cost_known and consumed and size is not None else None)
        gain_czk = (proceeds_czk - cost_czk
                    if proceeds_czk is not None and cost_czk is not None else None)
        return {
            **zone,
            "price_d": price,
            "sellable": consumed,
            "wanted": wanted,
            "consumes": consume,
            "unspecified": not consume,
            "short_of_plan": bool(consume and consumed < wanted),
            "lot_missing": bool(pinned_to and consumed == 0),
            "distance_pct": distance_pct,
            "currency_mismatch": currency_mismatch,
            "reached": bool(live_price and live_price >= price and not currency_mismatch),
            "exempt_quantity": exempt_qty,
            "unknown_quantity": unknown_qty,
            "taxable_quantity": consumed - exempt_qty - unknown_qty,
            "exempt_from": (date.fromisoformat(wait_until) + timedelta(days=1)).isoformat()
                           if wait_until else None,
            "days_remaining": ((date.fromisoformat(wait_until) - today).days + 1)
                              if wait_until else None,
            "proceeds_ccy": proceeds_ccy,
            "proceeds_czk": proceeds_czk,
            "cost_czk": cost_czk,
            "gain_czk": gain_czk,
            "is_next": False,
        }

    def zone_tax_impact(self, run_id: Optional[str], symbol: str,
                        zone_id: str) -> Dict[str, Any]:
        """What selling this rung at its target price would mean, tax-wise.

        On demand only — one click, one simulation. Never for every row on
        page load: each call builds a fresh ČNB converter (which loads a
        ~267 kB cache and may hit the network) and takes a turn on the
        single-worker executor, so 25 of them would queue behind any running
        pipeline.

        The zone decides both the size and WHICH shares: a pinned rung skips
        everything acquired earlier, an ordinary rung skips what the cheaper
        committed rungs already spoke for. Returns the ``simulate_sale``
        payload plus the zone context the template needs.
        """
        if not run_id:
            raise ValueError("Zatím není žádný výpočet — spusť ho na stránce Výpočty.")
        overview_row = next(
            (r for r in self.sell_targets_overview(run_id)["rows"]
             if r["symbol"] == symbol), None)
        if overview_row is None:
            raise ValueError(f"Titul {symbol} v plánu není.")
        zone = next((z for z in overview_row["zones"] if z["id"] == zone_id), None)
        if zone is None:
            raise ValueError("Zóna neexistuje.")
        if not overview_row["in_portfolio"]:
            raise ValueError(f"{symbol} není mezi otevřenými pozicemi — nelze simulovat.")

        qty = zone["sellable"]
        if qty <= 0:
            raise ValueError(
                "Na tuhle zónu nezbývají žádné kusy — dřívější zóny žebříku je "
                "už rozebraly, nebo navázaný nákup v portfoliu není."
            )

        skip = Decimal(0)
        pf = self.load_portfolio(run_id) or {}
        pos = next((p for p in pf.get("positions", []) if p.get("symbol") == symbol), None)
        buckets = self.group_lots_by_date(pos)
        if zone.get("lot_acquired"):
            skip = sum((b["quantity"] for b in buckets
                        if (b["acquired"] or "") < zone["lot_acquired"]), Decimal(0))
        else:
            skip = sum(
                (z["sellable"] for z in overview_row["open_zones"]
                 if z["consumes"] and not z.get("lot_acquired")
                 and Decimal(str(z["price"])) < Decimal(str(zone["price"]))),
                Decimal(0),
            )
        # The lots pinned rungs reserve are not this rung's to sell (audit
        # W10): the overview reserves them, so the simulation must too.
        reserved: Dict[str, Decimal] = {}
        if not zone.get("lot_acquired"):
            for z in overview_row["open_zones"]:
                if (z.get("id") != zone_id and z.get("consumes")
                        and z.get("lot_acquired")):
                    reserved[z["lot_acquired"]] = (reserved.get(z["lot_acquired"], Decimal(0))
                                                   + Decimal(str(z["sellable"])))
        sim = self.simulate_sale(run_id, symbol, quantity=qty,
                                 price=Decimal(str(zone["price"])),
                                 skip_quantity=skip, reserved_by_date=reserved,
                                 skip_order=("acquired_before" if zone.get("lot_acquired")
                                             else "consumption"))
        return {"sim": sim, "zone": zone, "symbol": symbol,
                "skip_quantity": skip,
                "pairing_method": (self.get_run(run_id) or {}).get("pairing_method")}

    # ---- spreadsheet import -------------------------------------------

    # Header keywords, matched against _norm_text of the header cell.
    _HDR_SYMBOL = ("titul", "symbol", "ticker", "nazev", "akcie", "instrument")
    _HDR_PRICE = ("cena", "zona", "sell", "target", "cil")
    _HDR_QTY = ("ks", "kus", "pocet", "mnozstvi", "quantity", "qty")

    @staticmethod
    def _sellable_positions(pf: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Non-option positions of a run — the universe a pasted name may
        resolve to. Options are excluded: their key embeds expiry and strike,
        so a ladder on one goes stale with the contract."""
        return [p for p in (pf or {}).get("positions", [])
                if p.get("category") != "OPTION"]

    def resolve_target_symbol(self, value: str,
                              positions: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Map a pasted cell to an IBKR symbol.

        His sheet's "Titul" column holds company NAMES, often truncated by the
        column width ("Franklin FTSE Korea UCITS ET"), so an exact symbol match
        is the exception, not the rule. Ladder of strategies, most trustworthy
        first; anything not clearly resolved comes back with ``symbol=None``
        and candidates for the user to pick in the preview.
        """
        raw = (value or "").strip()
        out = {"symbol": None, "how": "", "candidates": []}
        if not raw:
            out["how"] = "prázdné"
            return out

        by_symbol = {p["symbol"]: p for p in positions}
        if raw in by_symbol:
            return {"symbol": raw, "how": "symbol", "candidates": []}
        for sym in by_symbol:
            if sym.lower() == raw.lower():
                return {"symbol": sym, "how": "symbol", "candidates": []}

        needle = _norm_text(raw)
        if not needle:
            out["how"] = "prázdné"
            return out

        exact = [p["symbol"] for p in positions
                 if _norm_text(p.get("description")) == needle]
        if len(exact) == 1:
            return {"symbol": exact[0], "how": "název", "candidates": []}

        # Prefix both ways: the sheet value may be truncated, or it may carry
        # a suffix the description lacks ("Evolution AB (publ)" vs "EVOLUTION AB").
        # At a word boundary only (audit W12): "a" is no prefix of "apple
        # inc", and taking it as one picked a title silently, skipping the
        # similarity thresholds below.
        def _word_prefix(longer: str, shorter: str) -> bool:
            return longer.startswith(shorter) and (
                len(longer) == len(shorter) or not longer[len(shorter)].isalnum())

        prefix = []
        for p in positions:
            desc = _norm_text(p.get("description"))
            if desc and (_word_prefix(desc, needle) or _word_prefix(needle, desc)):
                prefix.append(p["symbol"])
        if len(prefix) == 1:
            return {"symbol": prefix[0], "how": "částečný název", "candidates": []}
        if len(prefix) > 1:
            return {"symbol": None, "how": "víc shod", "candidates": sorted(prefix)}

        scored = sorted(
            ((SequenceMatcher(None, needle, _norm_text(p.get("description"))).ratio(),
              p["symbol"]) for p in positions),
            key=lambda t: (-t[0], t[1]),
        )
        if scored:
            best_score, best_sym = scored[0]
            runner_up = scored[1][0] if len(scored) > 1 else 0.0
            if best_score >= _MATCH_THRESHOLD and (best_score - runner_up) >= _MATCH_MARGIN:
                return {"symbol": best_sym, "how": f"podobnost {best_score:.0%}",
                        "candidates": []}
            out["candidates"] = [s for _, s in scored[:5]]
            out["how"] = f"nejisté (nejblíž {best_sym}, {best_score:.0%})"
        else:
            out["how"] = "žádné pozice k porovnání"
        return out

    def parse_sell_targets(self, text: str,
                           positions: Optional[List[Dict[str, Any]]] = None
                           ) -> Dict[str, Any]:
        """Parse a pasted sheet into rows. Pure — never writes.

        Returns ``{"rows": [...], "skipped": [...], "header_used": bool}``.
        Every row carries what was understood so the preview can show it and
        the user can correct the symbol before anything is stored.
        """
        positions = positions if positions is not None else []
        lines = [ln for ln in (text or "").splitlines() if ln.strip()]
        if len(lines) > MAX_IMPORT_LINES:
            raise ValueError(
                f"Příliš mnoho řádků ({len(lines)}), maximum je {MAX_IMPORT_LINES}."
            )

        rows: List[Dict[str, Any]] = []
        skipped: List[Dict[str, Any]] = []
        cols: Optional[Dict[str, int]] = None

        first = _split_import_line(lines[0]) if lines else []
        if first and self._looks_like_header(first):
            cols = self._map_header(first)
            lines = lines[1:]

        for offset, line in enumerate(lines, start=2 if cols else 1):
            fields = _split_import_line(line)
            try:
                raw_symbol, raw_price, raw_qty = self._pick_fields(fields, cols)
                price = _parse_decimal_cz(raw_price, "cílová cena")
                if price <= 0:
                    raise ValueError("Cílová cena musí být kladné číslo.")
            except ValueError as exc:
                # Only a missing/broken PRICE loses the row — that is the one
                # thing a sell zone cannot do without.
                skipped.append({"line": offset, "raw": line.strip(), "error": str(exc)})
                continue
            try:
                qty = self._optional_quantity(raw_qty)
                qty_note = ""
            except ValueError:
                # Share counts in the source sheet are known to be unreliable;
                # keep the price and flag the quantity rather than dropping it.
                qty, qty_note = None, f"počet kusů nepřečten ({raw_qty.strip()[:20]})"
            match = self.resolve_target_symbol(raw_symbol, positions)
            rows.append({
                "line": offset, "raw_symbol": raw_symbol.strip(),
                "symbol": match["symbol"], "match": match["how"],
                "candidates": match["candidates"],
                "price": str(price), "quantity": qty, "quantity_note": qty_note,
            })
        return {"rows": rows, "skipped": skipped, "header_used": cols is not None}

    def _looks_like_header(self, fields: List[str]) -> bool:
        """A header row names columns and carries no parseable number."""
        joined = " ".join(_norm_text(f) for f in fields)
        if not self._header_matches(joined, self._HDR_SYMBOL + self._HDR_PRICE):
            return False
        for f in fields:
            try:
                _parse_decimal_cz(f, "x")
                return False       # a number ⇒ this is data, not a header
            except ValueError:
                continue
        return True

    @staticmethod
    def _header_matches(name: str, keywords) -> bool:
        """Token-prefix match: a keyword must start a word of the header.

        Prefix rather than equality so Czech case endings still hit ("Kusů" →
        "kusu" matches "kus"); anchored to a word start rather than a bare
        substring so "ks" cannot fire inside an unrelated word.
        """
        return any(tok.startswith(k) for tok in name.split() for k in keywords)

    def _map_header(self, fields: List[str]) -> Dict[str, int]:
        cols: Dict[str, int] = {}
        for idx, field in enumerate(fields):
            name = _norm_text(field)
            if not name:
                continue
            # "% k prodejní zóně" is a computed column — never let it win the
            # price slot just because it mentions the zone.
            is_pct = "%" in field or name.startswith("procent")
            if "symbol" not in cols and self._header_matches(name, self._HDR_SYMBOL):
                cols["symbol"] = idx
            elif (not is_pct and "price" not in cols
                    and self._header_matches(name, self._HDR_PRICE)):
                cols["price"] = idx
            elif "quantity" not in cols and self._header_matches(name, self._HDR_QTY):
                cols["quantity"] = idx
        return cols

    @staticmethod
    def _pick_fields(fields: List[str], cols: Optional[Dict[str, int]]):
        def at(i):
            return fields[i] if 0 <= i < len(fields) else ""
        if cols:
            # Quantity is optional: a sheet with only names and prices is a
            # perfectly good sell plan.
            missing = [n for n in ("symbol", "price") if n not in cols]
            if missing:
                raise ValueError(
                    "V hlavičce chybí sloupec: " + ", ".join(missing) + "."
                )
            return (at(cols["symbol"]), at(cols["price"]),
                    at(cols["quantity"]) if "quantity" in cols else "")
        if len(fields) < 2:
            raise ValueError("Řádek musí mít aspoň 2 sloupce: symbol a cenu.")
        return fields[0], fields[1], fields[2] if len(fields) > 2 else ""

    def import_sell_targets(self, rows: List[Dict[str, Any]],
                            replace: bool = False) -> Dict[str, Any]:
        """Write reviewed rows into the store.

        Takes the rows the user CONFIRMED in the preview, not raw text — so
        what gets written is exactly what was on screen, with no re-parse in
        between. Per symbol the paste replaces the OPEN zones and keeps the
        ones already marked sold; otherwise re-importing the sheet would
        duplicate every rung. ``replace=True`` wipes the store first.
        """
        clean: List[Dict[str, Any]] = []
        for row in rows:
            symbol = (row.get("symbol") or "").strip()
            if not symbol:
                continue
            price = _parse_decimal_cz(row.get("price"), "cílová cena")
            if price <= 0:
                raise ValueError(f"Neplatná cílová cena u {symbol}.")
            clean.append({"symbol": symbol, "price": str(price),
                          "quantity": self._optional_quantity(row.get("quantity")),
                          "note": (row.get("note") or "").strip()})
        if not clean:
            raise ValueError("Není co importovat — vyber aspoň jeden řádek.")

        self.runner.run_sync(self._write_import, clean, bool(replace), timeout=60)
        return {"imported": len(clean),
                "symbols": sorted({r["symbol"] for r in clean})}

    def _write_import(self, rows: List[Dict[str, Any]], replace: bool) -> None:
        def _mutate(store: Dict[str, Any]) -> None:
            if replace:
                store["targets"] = {}
            targets = store["targets"]
            touched = {r["symbol"] for r in rows}
            for symbol in touched:
                entry = targets.setdefault(symbol, {"note": "", "isin": None, "zones": []})
                # Keep sold rungs — they are history, not plan.
                entry["zones"] = [z for z in entry.get("zones", []) if z.get("done_at")]
            for r in rows:
                entry = targets[r["symbol"]]
                if len(entry["zones"]) >= MAX_ZONES_PER_SYMBOL:
                    continue
                if any(str(z.get("price")) == r["price"] for z in entry["zones"]):
                    continue
                entry["zones"].append({
                    "id": uuid.uuid4().hex[:8], "price": r["price"],
                    "quantity": r["quantity"], "currency": None, "note": r["note"],
                    "created_at": _utc_now_iso(), "reached_at": None,
                    "reached_price": None, "acknowledged_at": None, "done_at": None,
                })
            for symbol in touched:
                targets[symbol]["zones"] = self._sorted_zones(targets[symbol]["zones"])
                if not targets[symbol]["zones"]:
                    targets.pop(symbol, None)

        self._write_sell_targets(_mutate)
        logger.info(f"Sell targets imported: {len(rows)} zones")

    def _write_sell_targets(self, mutator) -> None:
        """Read-modify-write under a DEDICATED lock.

        Not the global ``engine_file_lock()``: that one exists because the
        pipeline reads ``user_classifications.json``. Nothing but this feature
        touches the sell-target store, so sharing the engine lock would make
        saving a zone block behind a multi-minute run — and block the run.
        """
        with engine_file_lock(lock_file=self.data_dir / SELL_TARGETS_LOCK):
            _set_aside_if_unreadable(self.sell_targets_path, "targets")
            store = self.load_sell_targets()
            mutator(store)
            store["version"] = SELL_TARGETS_VERSION
            store["updated_at"] = _utc_now_iso()
            self.sell_targets_path.parent.mkdir(parents=True, exist_ok=True)
            dump_json(store, self.sell_targets_path)

    # ------------------------------------------------------------------
    # Reading persisted runs
    # ------------------------------------------------------------------

    def get_job(self, job_id: str) -> Optional[JobState]:
        return self.runner.get(job_id)

    def list_runs(self, limit: Optional[int] = 20) -> List[Dict[str, Any]]:
        """Persisted runs, newest first. ``limit=None`` returns every run.

        The cap is for LISTS shown to a person. A lookup that filters by year
        or fingerprint must pass ``None``: the running year is recomputed
        almost daily, so the newest hundred runs soon all belong to it and a
        capped lookup stops seeing the closed years at all.
        """
        metas = self._raw_run_metas()
        # A run handed back by the compute cache counts as the newest from
        # then on (audit W09): otherwise a later what-if run of the same year
        # stays "latest", and MCP tools without run_id read it instead of the
        # run just returned.
        metas.sort(key=lambda m: max(m.get("last_used_at") or "",
                                     m.get("created_at") or ""), reverse=True)
        cache: Dict[str, Any] = {}  # the registry, read once for the listing
        return [self._flag_stale_run(m, cache) for m in metas[:limit]]

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        meta_path = self.runs_dir / run_id / "meta.json"
        if not meta_path.is_file():
            return None
        return self._flag_stale_run(load_json(meta_path))

    def _flag_stale_run(self, meta: Dict[str, Any],
                        cache: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Mark, as it is read, a stored run whose figures are not current.

        A run stays the newest of its year until someone recomputes it, so
        the dashboard card, the results pages and the MCP year tools go on
        serving it. Two things make it stale without touching it, and both
        are decided on every read and never stored:

        * its year was still open when it was computed
          (``_flag_run_from_an_open_year``);
        * it was computed by an older version of the calculation. The
          fingerprint version is bumped whenever the same statements can
          give different figures — a corrected rule, corrected rates — and
          that bump only stops the compute cache from handing the run back.
          It does not stop anything from showing it.
        """
        meta = self._flag_run_from_an_open_year(meta)
        if meta.get("fingerprint_version") != _FINGERPRINT_VERSION:
            year = meta.get("tax_year")
            meta["computed_by_older_version"] = True
            meta["notes"] = list(meta.get("notes") or []) + [
                "Tento výpočet vznikl ve starší verzi programu — od té doby se "
                "změnil výpočet nebo kurzy, ze kterých vychází. Než čísla "
                f"použijete, rok {year} přepočítejte."
            ]
        return self._flag_filed_and_history(meta, cache)

    def _flag_filed_and_history(self, meta: Dict[str, Any],
                                cache: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Filed-year flags, decided on every read and never stored.

        * ``filed`` -- the registry names this run as the one its year was
          filed from (``filed_mode``: with which FX mode);
        * ``can_mark_filed`` -- its year is closed, so it can be marked;
        * ``pairing_history_changed`` -- the earlier years are now marked
          differently from when this run was computed, so its opening lots
          would come out differently.
        """
        year = meta.get("tax_year")
        if not isinstance(year, int):
            return meta
        # A listing passes one cache for all its runs: the registry is read
        # once and each year's history worked out once, not per stored run.
        cache = cache if cache is not None else {}
        if "registry" not in cache:
            cache["registry"] = self.load_filed_years().get("years", {})
        registry = cache["registry"]
        entry = registry.get(str(year))
        meta["filed"] = bool(isinstance(entry, dict)
                             and entry.get("run_id") == meta.get("run_id"))
        if meta["filed"]:
            meta["filed_mode"] = entry.get("fx_mode")
        meta["can_mark_filed"] = year < self._today().year
        stored_fp = meta.get("prior_year_pairing_fingerprint")
        if stored_fp is not None:
            # The normalised fingerprint: only years filed non-FIFO and stored
            # plans count, so an older dataset year added later (taken as
            # FIFO, like an absent one) does not read as a changed marking.
            fingerprints = cache.setdefault("history_fingerprints", {})
            if year not in fingerprints:
                history, _methods, _assumed = self._pairing_history(year, registry)
                fingerprints[year] = history.fingerprint()
            if stored_fp != fingerprints[year]:
                meta["pairing_history_changed"] = True
                meta["notes"] = list(meta.get("notes") or []) + [
                    "Od tohoto výpočtu se změnilo označení podaných dřívějších let "
                    f"(metoda párování) — loty k 1. 1. {year} by teď vyšly jinak. "
                    f"Rok {year} přepočítejte."
                ]
        return meta

    def _flag_run_from_an_open_year(self, meta: Dict[str, Any]) -> Dict[str, Any]:
        """Mark, as it is read, a closed year's run computed before the year settled.

        Such a run stays the newest of its year until someone recomputes it,
        so the dashboard card and the MCP year tools serve it all through
        filing season — and it was written when there was nothing to warn
        about. Its own age is proof enough: no run made before a year
        settled can contain the year's last days. Decided on every read and
        never stored, since it becomes true by the calendar alone.
        """
        year, created = meta.get("tax_year"), meta.get("created_at")
        if not isinstance(year, int) or not created or year >= self._today().year:
            return meta
        if meta.get("unsettled_statements_from"):
            return meta  # already says so, with the statements named
        try:
            made = datetime.fromisoformat(created).astimezone().replace(tzinfo=None)
        except ValueError:
            return meta
        if made >= _year_settled_at(year):
            return meta
        meta["computed_before_year_settled"] = True
        meta["notes"] = [
            f"Tento výpočet je z {made.day}. {made.month}. {made.year} — z doby, "
            f"kdy rok {year} ještě nebyl uzavřený, takže v něm chybí vše, co "
            f"přišlo potom. Stáhněte výpisy z IBKR a rok {year} přepočítejte, "
            f"než podle něj podáte přiznání."
        ] + list(meta.get("notes") or [])
        return meta

    def latest_run_id(self, tax_year: int) -> Optional[str]:
        for meta in self.list_runs(limit=None):
            if meta.get("tax_year") == tax_year:
                return meta.get("run_id")
        return None

    def dashboard_overview(self) -> Dict[str, Any]:
        """Home-page summary: current-year run + newest run per year.

        ``latest`` drives the live net-worth + options card, so it tracks the
        highest (most current) tax year rather than the most recently executed
        run — re-running a closed year to tweak a filing must not flip the "net
        worth today" view back to that year's 31 Dec snapshot. Grouped by
        account so a second account later is a data change, not a UI rewrite.
        """
        runs = self.list_runs(limit=None)  # newest first; every year's runs
        per_year: Dict[int, Dict[str, Any]] = {}
        accounts: set = set()
        for meta in runs:
            year = meta.get("tax_year")
            if year is not None and year not in per_year:
                per_year[year] = meta  # newest run of that year (runs are newest first)
            for acc in (meta.get("account_ids") or []):
                accounts.add(acc)
        # Newest run of the highest tax year; fall back to newest run overall
        # when a run carries no tax year.
        latest = per_year[max(per_year)] if per_year else (runs[0] if runs else None)
        return {
            "has_runs": bool(runs),
            "latest": latest,
            "year_cards": [per_year[y] for y in sorted(per_year, reverse=True)],
            "accounts": sorted(accounts),
        }

    def get_dashboard_valuation(self) -> Optional[Dict[str, Any]]:
        """Live CZK valuation of the latest run for the net-worth card.

        Returns None when there is no run yet or quoting/valuation yields
        nothing. Later this will aggregate the latest run per account.
        """
        overview = self.dashboard_overview()
        latest = overview.get("latest")
        if not latest:
            return None
        run_id = latest.get("run_id")
        live = self.get_live_portfolio(run_id)
        if live is None:
            return None
        return {"run_id": run_id, "meta": latest, "live": live}

    def run_pipeline_sync(
        self, tax_year: int, fx_mode: str = "compare", pairing_method: str = "fifo",
        force: bool = False,
    ) -> Dict[str, Any]:
        """Run the full pipeline synchronously (MCP tools wait for the result).

        Reuses an identical past run when ``force`` is False — unchanged data
        returns instantly instead of recomputing.
        """
        if fx_mode not in FX_MODES:
            raise ValueError(f"Neznámý kurzový režim: {fx_mode}")
        if pairing_method not in PAIRING_METHODS:
            raise ValueError(f"Neznámá párovací metoda: {pairing_method}")
        _reject_optimal_with_compare(pairing_method, fx_mode)
        if not force:
            cached = self.find_cached_run(tax_year, fx_mode, pairing_method)
            if cached:
                self._mark_run_used(cached)
                meta = self.get_run(cached)
                if meta is not None:
                    return meta
        run_id = self._new_run_id(tax_year)
        return self.runner.run_sync(
            self._execute_run, run_id, tax_year, fx_mode, None, None, None, pairing_method,
            timeout=600,
        )

    # (key, section in the persisted items, label) — the §10 sections that
    # carry a realised gain/loss. Income sections (§8) carry none.
    _REALIZED_CATEGORIES = (
        ("securities", "CZ_10_SECURITIES", "Cenné papíry"),
        ("options", "CZ_10_OPTIONS", "Opce"),
        ("currency", "CZ_10_CURRENCY", "Měnové konverze"),
    )

    def realized_summary(self, run_id: str, mode: str) -> Optional[Dict[str, Any]]:
        """Every realised gain and loss of the year, exempt items included.

        An information figure for the owner — "how did the year go" — shown
        next to the tax figures, which it deliberately is NOT: the §10 lines
        leave out time-test-exempt and under-limit disposals and net per
        category; this adds them all back and says how much of it is exempt.
        Read from the persisted result, so cached and older runs show it
        without a recompute, and per FX mode, because a CZK gain depends on
        the rate used. Single source for the results page AND the MCP
        ``get_tax_summary`` tool.

        Sums the exact legs and rounds once, like the engine's own §10 lines,
        so the totals agree with them to the heller. Items without a figure
        (pending review, failed FX) are counted, never summed as zero; §8
        income rows carry no gain/loss and are not "unpriced".
        """
        result = self.load_result(run_id, mode)
        if result is None:
            return None
        cents = Decimal("0.01")

        def q(value: Decimal) -> Decimal:
            return value.quantize(cents, rounding=ROUND_HALF_UP)

        cats: Dict[str, Dict[str, Any]] = {
            key: {"key": key, "label": label, "gains": Decimal(0),
                  "losses": Decimal(0), "count": 0, "unpriced_count": 0}
            for key, _, label in self._REALIZED_CATEGORIES
        }
        by_section = {section: key for key, section, _ in self._REALIZED_CATEGORIES}
        exempt = Decimal(0)
        for it in result.get("items", []):
            key = by_section.get(it.get("section"))
            if key is None:
                continue
            cat = cats[key]
            raw = it.get("gain_loss_czk")
            if raw is None:
                cat["unpriced_count"] += 1
                continue
            gain = Decimal(str(raw))
            cat["count"] += 1
            if gain >= 0:
                cat["gains"] += gain
            else:
                cat["losses"] += gain
            if it.get("is_exempt") or it.get("exempt_due_to_annual_limit"):
                exempt += gain

        gains = sum((c["gains"] for c in cats.values()), Decimal(0))
        losses = sum((c["losses"] for c in cats.values()), Decimal(0))
        count = sum(c["count"] for c in cats.values())
        unpriced = sum(c["unpriced_count"] for c in cats.values())
        return {
            "has_items": (count + unpriced) > 0,
            "gains_czk": q(gains),
            "losses_czk": q(losses),
            "net_czk": q(gains + losses),
            "exempt_czk": q(exempt),
            "count": count,
            "unpriced_count": unpriced,
            "by_category": [
                {"key": c["key"], "label": c["label"],
                 "gains_czk": q(c["gains"]), "losses_czk": q(c["losses"]),
                 "net_czk": q(c["gains"] + c["losses"]),
                 "count": c["count"], "unpriced_count": c["unpriced_count"]}
                for c in cats.values()
            ],
        }

    def dividend_summary(self, run_id: str, mode: str) -> Optional[Dict[str, Any]]:
        """Per-asset and per-month dividend aggregation from a persisted run.

        Single source for the web dividends page AND the MCP tool."""
        result = self.load_result(run_id, mode)
        if result is None:
            return None
        by_asset: Dict[str, Dict[str, Any]] = {}
        by_month: Dict[str, Decimal] = {}
        total_czk = Decimal(0)
        total_wht = Decimal(0)
        total_creditable = Decimal(0)
        total_excess = Decimal(0)
        for it in result.get("items", []):
            if it.get("item_type") not in ("DIVIDEND", "FUND_DISTRIBUTION"):
                continue
            # A payment in lieu charged to a short seller is not §8 income
            # (audit X25); the page must add up to the §8 section.
            if it.get("income_kind") == "payment_in_lieu_debit":
                continue
            sym = it.get("asset_symbol") or "?"
            a = by_asset.setdefault(sym, {
                "symbol": sym, "description": it.get("asset_description"),
                "country": it.get("source_country"), "count": 0,
                "gross_czk": Decimal(0), "wht_czk": Decimal(0),
                "creditable_czk": Decimal(0), "excess_czk": Decimal(0),
                "cap_rate": None, "cap_defaulted": False,
            })
            # The FTC record the engine already attached to the item: how much
            # of the withholding the treaty lets Czechia credit, and what was
            # taken above that rate. Nothing here is recomputed.
            ftc = it.get("ftc") or {}
            a["creditable_czk"] += Decimal(ftc.get("actual_creditable_czk") or 0)
            a["excess_czk"] += Decimal(ftc.get("non_creditable_czk") or 0)
            if ftc.get("configured_cap_rate") is not None:
                a["cap_rate"] = Decimal(ftc["configured_cap_rate"])
                # A defaulted rate must not be shown as "the treaty rate": the
                # default equals several real caps, so the number alone hides
                # whether anyone verified it — and where the real treaty is
                # lower, the credit taken here is too high.
                a["cap_defaulted"] = bool(ftc.get("cap_rate_defaulted"))
            total_creditable += Decimal(ftc.get("actual_creditable_czk") or 0)
            total_excess += Decimal(ftc.get("non_creditable_czk") or 0)
            # Backfill: setdefault only looks at the first payment of the year,
            # so a January payout that carried no country left the symbol blank
            # for all twelve months.
            if not a["country"] and it.get("source_country"):
                a["country"] = it["source_country"]
            gross = Decimal(it.get("amount_czk") or 0)
            wht = Decimal(it.get("wht_total_czk") or 0)
            a["count"] += 1
            a["gross_czk"] += gross
            a["wht_czk"] += wht
            total_czk += gross
            total_wht += wht
            month = (it.get("event_date") or "")[:7]
            by_month[month] = by_month.get(month, Decimal(0)) + gross
        TWO = Decimal("0.01")
        for a in by_asset.values():
            gross = a["gross_czk"]
            # Effective rate over the whole year for this payer, not per
            # payment: several payouts can be withheld at different rates and
            # what matters for a refund claim is the aggregate.
            a["effective_rate"] = (a["wht_czk"] / gross) if gross else None
            # Over-withheld: the source state took more than the treaty allows,
            # so the difference is reclaimable there and never creditable here.
            a["over_treaty"] = bool(
                a["cap_rate"] is not None and a["effective_rate"] is not None
                and a["effective_rate"] > a["cap_rate"] + TREATY_RATE_TOLERANCE
            )
            for key in ("gross_czk", "wht_czk", "creditable_czk", "excess_czk"):
                a[key] = a[key].quantize(TWO)
        return {
            "assets": sorted(by_asset.values(), key=lambda a: a["gross_czk"], reverse=True),
            "months": [(m, v.quantize(TWO)) for m, v in sorted(by_month.items())],
            "total_gross_czk": total_czk.quantize(TWO),
            "total_wht_czk": total_wht.quantize(TWO),
            "total_creditable_czk": total_creditable.quantize(TWO),
            "total_excess_czk": total_excess.quantize(TWO),
        }

    def time_test_overview(self, run_id: str, symbol: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Per-lot §4/1/u countdown computed from the persisted portfolio."""
        from datetime import date as _date, timedelta as _timedelta
        pf = self.load_portfolio(run_id)
        if pf is None:
            return None
        today = _date.today()
        positions = []
        for pos in pf.get("positions", []):
            if symbol and pos.get("symbol") != symbol:
                continue
            lots = []
            for lot in pos.get("lots", []):
                deadline = lot.get("time_test_deadline")
                entry = {
                    "acquisition_date": lot.get("acquisition_date"),
                    "quantity": lot.get("quantity"),
                    "acquisition_estimated": bool(lot.get("acquisition_estimated")),
                }
                if not pos.get("time_test_applicable"):
                    entry["status"] = "not_applicable_derivative"
                elif deadline is None:
                    entry["status"] = "unknown_verify_manually"
                else:
                    d = _date.fromisoformat(deadline)
                    entry["exempt_from"] = (d + _timedelta(days=1)).isoformat()
                    days = (d - today).days + 1
                    entry["days_remaining"] = max(days, 0)
                    entry["status"] = "exempt_now" if days <= 0 else "running"
                lots.append(entry)
            positions.append({
                "symbol": pos.get("symbol"),
                "description": pos.get("description"),
                "category": pos.get("category"),
                "quantity_long": pos.get("quantity_long"),
                "time_test_applicable": pos.get("time_test_applicable"),
                "lots": lots,
            })
        return {"as_of": today.isoformat(), "tax_year": pf.get("tax_year"),
                "positions": positions}

    def disposal_summary(
        self, run_id: str, mode: str, symbol: Optional[str] = None,
        include_lots: bool = False, sort: str = DEFAULT_DISPOSAL_SORT,
        category: Optional[str] = None, date_from: Optional[str] = None,
        date_to: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Realized §10 disposals from a persisted run.

        Per-symbol aggregation always; per-lot pairing rows (which acquisition
        each sale consumed) when ``symbol`` is given or ``include_lots`` is
        True — kept opt-in so a busy year doesn't flood the MCP client.

        Single source for the web page AND the MCP tool. ``symbol`` matches
        the exact asset symbol and the options written on that underlying
        (see ``symbol_matches``); ``category`` and the date window come from
        ``item_matches``. The per-lot rows always show exact symbols.

        Raises ``ValueError`` on a malformed date bound rather than returning an
        empty result that reads like "you sold nothing then".
        """
        # Validated BEFORE the run is loaded: a bad bound is the caller's error
        # and should say so whether or not the run exists.
        date_from, date_to = parse_date_window(date_from, date_to)
        result = self.load_result(run_id, mode)
        if result is None:
            return None
        TWO = Decimal("0.01")
        want = (symbol or "").strip().upper()

        by_symbol: Dict[str, Dict[str, Any]] = {}
        lots: List[Dict[str, Any]] = []
        totals = {
            "count": 0, "proceeds_czk": Decimal(0), "cost_basis_czk": Decimal(0),
            "gain_loss_czk": Decimal(0), "taxable_gain_loss_czk": Decimal(0),
            "exempt_gain_loss_czk": Decimal(0), "fx_failed_count": 0,
        }

        def _q2(value) -> Optional[Decimal]:
            return None if value is None else Decimal(value).quantize(TWO)

        for it in result.get("items", []):
            if it.get("item_type") not in DISPOSAL_ITEM_TYPES:
                continue
            sym = it.get("asset_symbol") or "?"
            if not symbol_matches(sym, it.get("asset_category"),
                                  it.get("asset_description"), want):
                continue
            if not item_matches(it, category=category, date_from=date_from,
                                date_to=date_to):
                continue
            gain = Decimal(it.get("gain_loss_czk") or 0)
            proceeds = Decimal(it.get("proceeds_czk") or 0)
            cost = Decimal(it.get("cost_basis_czk") or 0)
            # A null CZK leg means the FX conversion FAILED (item_builder
            # contract) — the money is unknown, not zero. Sums below coerce
            # nulls to 0, so flag every affected item loudly.
            fx_failed = bool(it.get("fx_conversion_failed")) or any(
                it.get(k) is None for k in
                ("proceeds_czk", "cost_basis_czk", "gain_loss_czk"))
            a = by_symbol.setdefault(sym, {
                "symbol": sym, "description": it.get("asset_description"),
                "category": it.get("asset_category"), "count": 0,
                "quantity_sold": Decimal(0), "proceeds_czk": Decimal(0),
                "cost_basis_czk": Decimal(0), "gain_loss_czk": Decimal(0),
                "taxable_gain_loss_czk": Decimal(0),
                "exempt_gain_loss_czk": Decimal(0), "fx_failed_count": 0,
                "first_sale": it.get("event_date"),
                "last_sale": it.get("event_date"),
            })
            if fx_failed:
                a["fx_failed_count"] += 1
                totals["fx_failed_count"] += 1
            a["count"] += 1
            a["quantity_sold"] += Decimal(it.get("quantity") or 0)
            a["proceeds_czk"] += proceeds
            a["cost_basis_czk"] += cost
            a["gain_loss_czk"] += gain
            totals["count"] += 1
            totals["proceeds_czk"] += proceeds
            totals["cost_basis_czk"] += cost
            totals["gain_loss_czk"] += gain
            if it.get("is_exempt"):
                a["exempt_gain_loss_czk"] += gain
                totals["exempt_gain_loss_czk"] += gain
            elif it.get("is_taxable"):
                a["taxable_gain_loss_czk"] += gain
                totals["taxable_gain_loss_czk"] += gain
            d = it.get("event_date")
            if d:
                a["first_sale"] = min(a["first_sale"] or d, d)
                a["last_sale"] = max(a["last_sale"] or d, d)
            if want or include_lots:
                lots.append({
                    "symbol": sym, "item_type": it.get("item_type"),
                    "sale_date": it.get("event_date"),
                    "acquisition_date": it.get("acquisition_date"),
                    "holding_period_days": it.get("holding_period_days"),
                    "quantity": it.get("quantity"),
                    "quantity_display": _qty_display(it.get("quantity")),
                    "proceeds_czk": _q2(it.get("proceeds_czk")),
                    "cost_basis_czk": _q2(it.get("cost_basis_czk")),
                    "gain_loss_czk": _q2(it.get("gain_loss_czk")),
                    "is_taxable": it.get("is_taxable"),
                    "is_exempt": it.get("is_exempt"),
                    "exemption_reason": it.get("exemption_reason"),
                    "tax_review_status": it.get("tax_review_status"),
                })

        for a in by_symbol.values():
            for key in ("proceeds_czk", "cost_basis_czk", "gain_loss_czk",
                        "taxable_gain_loss_czk", "exempt_gain_loss_czk"):
                a[key] = a[key].quantize(TWO)
            # FIFO quantities carry eight tail zeros. format() rather than
            # plain normalize(), which turns Decimal("100") into "1E+2".
            a["quantity_display"] = _qty_display(a["quantity_sold"])
        for key in ("proceeds_czk", "cost_basis_czk", "gain_loss_czk",
                    "taxable_gain_loss_czk", "exempt_gain_loss_czk"):
            totals[key] = totals[key].quantize(TWO)

        sort_key, descending = DISPOSAL_SORTS.get(
            sort, DISPOSAL_SORTS[DEFAULT_DISPOSAL_SORT])
        out: Dict[str, Any] = {
            "symbol_filter": symbol, "totals": totals, "sort": sort,
            "filters": {"symbol": symbol or None, "category": category or None,
                        "date_from": date_from or None, "date_to": date_to or None},
            "by_symbol": sorted(by_symbol.values(), key=sort_key,
                                reverse=descending),
            "lots": sorted(lots, key=lambda l: (l["sale_date"] or "",
                                                l["symbol"])),
            "note": ("Gross per-item aggregation; the §10 taxable netting "
                     "(cross-symbol loss offset, annual limit) is in "
                     "get_tax_summary → cz_10_summary."),
        }
        if not lots and not (want or include_lots):
            out["lot_detail"] = ("Pass symbol=... or include_lots=true for "
                                 "per-lot pairing rows.")
        if totals["fx_failed_count"]:
            out["fx_warning"] = (
                f"WARNING: {totals['fx_failed_count']} disposal(s) have a "
                f"failed FX→CZK conversion — their null money legs count as 0 "
                f"in these sums, so the affected gains are UNKNOWN, not zero. "
                f"See per-lot rows / get_pending_review_items."
            )
        return out

    # Headline liability lines diffed by compare_runs (order = display order).
    _COMPARE_LIABILITY_KEYS = (
        "taxable_dividends_czk", "taxable_interest_czk",
        "taxable_securities_net_czk", "taxable_options_net_czk",
        "taxable_currency_net_czk", "combined_taxable_base_czk", "gross_czech_tax_czk",
        "final_creditable_ftc_czk", "final_czech_tax_after_credit_czk",
    )

    def compare_runs(
        self, run_id_a: str, run_id_b: str, mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Diff two persisted runs: headline liability lines plus per-symbol
        realized-gain deltas decomposed into proceeds vs cost-basis legs.

        Built for pairing-method / FX-mode what-ifs (FIFO vs LIFO runs of the
        same year). All deltas are ``b − a``. Raises ValueError on unknown
        run ids or when the runs share no FX mode.
        """
        meta_a = self.get_run(run_id_a)
        if meta_a is None:
            raise ValueError(f"Run '{run_id_a}' not found — list_datasets shows recent run ids.")
        meta_b = self.get_run(run_id_b)
        if meta_b is None:
            raise ValueError(f"Run '{run_id_b}' not found — list_datasets shows recent run ids.")
        modes_a = meta_a.get("modes") or ["daily"]
        modes_b = meta_b.get("modes") or ["daily"]
        if mode is None:
            shared = [m for m in modes_a if m in modes_b]
            if not shared:
                raise ValueError(
                    f"No shared FX mode: {run_id_a} has {modes_a}, "
                    f"{run_id_b} has {modes_b}."
                )
            mode = "daily" if "daily" in shared else shared[0]
        elif mode not in modes_a or mode not in modes_b:
            raise ValueError(
                f"FX mode '{mode}' not available in both runs: {run_id_a} "
                f"has {modes_a}, {run_id_b} has {modes_b}. Omit fx_mode to "
                f"compare on a mode both runs share."
            )
        result_a = self.load_result(run_id_a, mode)
        if result_a is None:
            raise ValueError(
                f"Run '{run_id_a}' has no '{mode}' result file (meta lists "
                f"modes {modes_a}) — re-run run_pipeline."
            )
        result_b = self.load_result(run_id_b, mode)
        if result_b is None:
            raise ValueError(
                f"Run '{run_id_b}' has no '{mode}' result file (meta lists "
                f"modes {modes_b}) — re-run run_pipeline."
            )
        TWO = Decimal("0.01")

        def _delta(b: Decimal, a: Decimal) -> Decimal:
            d = (b - a).quantize(TWO)
            return d if d else Decimal("0.00")  # normalize -0.00

        def _brief(meta: Dict[str, Any]) -> Dict[str, Any]:
            return {k: meta.get(k) for k in
                    ("run_id", "tax_year", "fx_mode", "pairing_method",
                     "created_at", "summary")}

        def _liability(result: Dict[str, Any]) -> Dict[str, Any]:
            return ((result.get("sections") or {})
                    .get("cz_tax_liability", {}).get("line_items", {}))

        li_a, li_b = _liability(result_a), _liability(result_b)
        liability = []
        for key in self._COMPARE_LIABILITY_KEYS:
            va, vb = li_a.get(key), li_b.get(key)
            if va is None and vb is None:
                continue
            da = Decimal(va) if va is not None else Decimal(0)
            db = Decimal(vb) if vb is not None else Decimal(0)
            liability.append({"line": key, "a": va, "b": vb,
                              "delta": _delta(db, da)})

        def _gains(result: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
            agg: Dict[str, Dict[str, Any]] = {}
            for it in result.get("items", []):
                if it.get("item_type") not in DISPOSAL_ITEM_TYPES:
                    continue
                sym = it.get("asset_symbol") or "?"
                a = agg.setdefault(sym, {
                    "count": 0, "proceeds_czk": Decimal(0),
                    "cost_basis_czk": Decimal(0), "gain_loss_czk": Decimal(0),
                    "taxable_gain_loss_czk": Decimal(0), "fx_failed": 0,
                })
                gain = Decimal(it.get("gain_loss_czk") or 0)
                a["count"] += 1
                a["proceeds_czk"] += Decimal(it.get("proceeds_czk") or 0)
                a["cost_basis_czk"] += Decimal(it.get("cost_basis_czk") or 0)
                a["gain_loss_czk"] += gain
                if it.get("is_taxable") and not it.get("is_exempt"):
                    a["taxable_gain_loss_czk"] += gain
                if bool(it.get("fx_conversion_failed")) or any(
                        it.get(k) is None for k in
                        ("proceeds_czk", "cost_basis_czk", "gain_loss_czk")):
                    a["fx_failed"] += 1
            return agg

        gains_a, gains_b = _gains(result_a), _gains(result_b)
        ZERO_ROW = {"count": 0, "proceeds_czk": Decimal(0),
                    "cost_basis_czk": Decimal(0), "gain_loss_czk": Decimal(0),
                    "taxable_gain_loss_czk": Decimal(0), "fx_failed": 0}
        changed, unchanged = [], []
        for sym in sorted(set(gains_a) | set(gains_b)):
            ra = gains_a.get(sym, ZERO_ROW)
            rb = gains_b.get(sym, ZERO_ROW)
            # Quantize the endpoints first and derive the delta from them so
            # gain_b − gain_a always equals gain_delta exactly in the output.
            # Deltas come from the RAW sums, so the decomposition is exact:
            # raw gain ≡ raw proceeds − raw cost per item, hence
            # gain_delta == proceeds_delta − cost_delta after rounding.
            # The displayed gain_b is then derived from gain_a + the delta
            # (rather than rounded independently) so the row's other identity,
            # gain_b − gain_a == gain_delta, holds too. Rounding all three
            # endpoints independently cannot satisfy both at once, and a
            # haléř gap in either reads as an arithmetic error.
            gain_delta = _delta(rb["gain_loss_czk"], ra["gain_loss_czk"])
            proceeds_delta = _delta(rb["proceeds_czk"], ra["proceeds_czk"])
            cost_delta = _delta(rb["cost_basis_czk"], ra["cost_basis_czk"])
            gain_a_q = ra["gain_loss_czk"].quantize(TWO)
            gain_b_q = gain_a_q + gain_delta
            # The gross figures can be pairing-invariant while the §4/1/u
            # exemption flips (a different lot fails the time test) — the
            # taxable split must participate in the changed/unchanged call.
            # From raw sums like the gain, so an all-taxable symbol never
            # shows the two deltas disagreeing by a haléř.
            taxable_delta = _delta(rb["taxable_gain_loss_czk"],
                                   ra["taxable_gain_loss_czk"])
            fx_a, fx_b = ra["fx_failed"], rb["fx_failed"]
            if (gain_delta == 0 and proceeds_delta == 0 and cost_delta == 0
                    and taxable_delta == 0 and fx_a == fx_b):
                unchanged.append(sym)
                continue
            row = {
                "symbol": sym,
                "gain_a_czk": gain_a_q,
                "gain_b_czk": gain_b_q,
                "gain_delta_czk": gain_delta,
                "taxable_gain_delta_czk": taxable_delta,
                "proceeds_delta_czk": proceeds_delta,
                "cost_basis_delta_czk": cost_delta,
                "count_a": ra["count"], "count_b": rb["count"],
            }
            if fx_a or fx_b:
                row["fx_failed_a"] = fx_a
                row["fx_failed_b"] = fx_b
            changed.append(row)
        changed.sort(key=lambda r: max(abs(r["gain_delta_czk"]),
                                       abs(r["taxable_gain_delta_czk"])),
                     reverse=True)

        notes = ["All deltas are b − a."]
        fx_total = (sum(r["fx_failed"] for r in gains_a.values())
                    + sum(r["fx_failed"] for r in gains_b.values()))
        if fx_total:
            notes.append(
                "Some items have failed FX→CZK conversions (null money legs "
                "counted as 0) — deltas on symbols flagged fx_failed_a/b may "
                "reflect FX-rate coverage, not the settings change."
            )
        if meta_a.get("tax_year") != meta_b.get("tax_year"):
            notes.append(
                f"Runs cover different tax years ({meta_a.get('tax_year')} vs "
                f"{meta_b.get('tax_year')}) — per-symbol deltas compare "
                f"different periods."
            )
        # The fingerprint mixes dataset content with the requested fx mode and
        # pairing method — only when those settings match does a fingerprint
        # difference imply the *data* changed. Without these guards the note
        # would fire on every FIFO-vs-LIFO comparison, i.e. the headline use
        # case. (meta fx_mode is the EFFECTIVE mode, so a compare→daily
        # downgrade can still leave a false positive — erring loud is fine.)
        if (meta_a.get("input_fingerprint") and meta_b.get("input_fingerprint")
                and meta_a.get("tax_year") == meta_b.get("tax_year")
                and meta_a.get("fx_mode") == meta_b.get("fx_mode")
                and meta_a.get("pairing_method") == meta_b.get("pairing_method")
                and meta_a["input_fingerprint"] != meta_b["input_fingerprint"]):
            notes.append("Input data changed between the runs — deltas may "
                         "reflect new statements, not settings.")
        return {
            "mode": mode,
            "runs": {"a": _brief(meta_a), "b": _brief(meta_b)},
            "liability": liability,
            "by_symbol": changed,
            "unchanged_symbols": unchanged,
            "notes": notes,
        }

    def load_result(self, run_id: str, mode: str) -> Optional[Dict[str, Any]]:
        path = self.runs_dir / run_id / f"result.{mode}.json"
        return load_json(path) if path.is_file() else None

    def load_form(self, run_id: str, mode: str) -> Optional[Dict[str, Any]]:
        path = self.runs_dir / run_id / f"form.{mode}.json"
        return load_json(path) if path.is_file() else None

    def export_path(self, run_id: str, mode: str, fmt: str) -> Optional[Path]:
        if fmt not in ("json", "xlsx", "pdf"):
            return None
        path = self.runs_dir / run_id / f"result.{mode}.{fmt}"
        return path if path.is_file() else None
