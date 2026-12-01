# src/parsers/raw_models.py
from typing import Any, ClassVar, FrozenSet, Optional, Union, get_args, get_origin
from decimal import Decimal
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from src.utils.type_utils import safe_decimal, parse_ibkr_date, parse_ibkr_datetime

class RawBaseRecord(BaseModel):
    model_config = ConfigDict(extra='ignore', populate_by_name=True)

    # Wildcard coercion for every Decimal-typed field. This intentionally
    # replicates the pydantic-v1 wildcard validator semantics: an empty CSV
    # cell (or a None from a short csv row) on a Decimal field becomes
    # Decimal("0.0"), NOT None — dropping this would silently change parsed
    # amounts. Per-field validators in subclasses still run as well; both
    # orders converge to the same value because safe_decimal passes Decimals
    # through unchanged.
    # Decimal fields where an empty cell means "not reported", not zero: the
    # caller falls back to another source for them (audit X19).
    _blank_decimal_is_none: ClassVar[FrozenSet[str]] = frozenset()

    @field_validator('*', mode='before')
    @classmethod
    def parse_all_decimals(cls, v: Any, info: ValidationInfo) -> Any:
        ann = cls.model_fields[info.field_name].annotation
        if ann is Decimal or (get_origin(ann) is Union and Decimal in get_args(ann)):
            if (info.field_name in cls._blank_decimal_is_none
                    and (v is None or str(v).strip() == "")):
                return None
            return safe_decimal(v, default=Decimal("0.0"))  # Default to 0 if unparsable
        return v


class RawTradeRecord(RawBaseRecord):
    # An empty TradeMoney or Proceeds cell is "not reported": the gross amount
    # then comes from the other column or from quantity × price × multiplier,
    # instead of silently being 0 (audit X19).
    _blank_decimal_is_none: ClassVar[FrozenSet[str]] = frozenset({"trade_money", "proceeds"})

    # Fields are named to match typical IBKR Flex Query CSV headers for trades
    # Using Field(alias=...) if CSV headers have spaces or special characters
    client_account_id: Optional[str] = Field(None, alias="ClientAccountID")
    account_alias: Optional[str] = Field(None, alias="AccountAlias")
    model: Optional[str] = Field(None, alias="Model")
    currency_primary: str = Field(alias="CurrencyPrimary") # Renamed from Currency to CurrencyPrimary per PRD
    asset_class: str = Field(alias="AssetClass")
    sub_category: Optional[str] = Field(None, alias="SubCategory")
    symbol: str = Field(alias="Symbol")
    description: str = Field(alias="Description")
    conid: Optional[str] = Field(None, alias="Conid")
    security_id: Optional[str] = Field(None, alias="SecurityID") # Often ISIN
    security_id_type: Optional[str] = Field(None, alias="SecurityIDType") # e.g. "ISIN"
    cusip: Optional[str] = Field(None, alias="Cusip")
    isin: Optional[str] = Field(None, alias="ISIN") # Explicit ISIN field
    listing_exchange: Optional[str] = Field(None, alias="ListingExchange")
    underlying_conid: Optional[str] = Field(None, alias="UnderlyingConid")
    underlying_symbol: Optional[str] = Field(None, alias="UnderlyingSymbol")
    underlying_security_id: Optional[str] = Field(None, alias="UnderlyingSecurityID")
    underlying_listing_exchange: Optional[str] = Field(None, alias="UnderlyingListingExchange")
    issuer: Optional[str] = Field(None, alias="Issuer")
    multiplier: Optional[Decimal] = Field(None, alias="Multiplier")
    strike: Optional[Decimal] = Field(None, alias="Strike")
    expiry: Optional[str] = Field(None, alias="Expiry") # Kept as str, parsed by AssetResolver/Orchestrator
    put_call: Optional[str] = Field(None, alias="Put/Call") # 'P' or 'C'
    trade_id: Optional[str] = Field(None, alias="TradeID")
    report_date: Optional[str] = Field(None, alias="ReportDate") # Kept as str - Ensure this is optional if not always present
    trade_date: str = Field(alias="TradeDate") # Kept as str
    trade_time: Optional[str] = Field(None, alias="TradeTime") # Kept as str
    settle_date_target: Optional[str] = Field(None, alias="SettleDateTarget") # Kept as str
    transaction_type: Optional[str] = Field(None, alias="TransactionType")
    exchange: Optional[str] = Field(None, alias="Exchange")
    quantity: Decimal = Field(alias="Quantity") # Can be positive (buy) or negative (sell)
    trade_price: Decimal = Field(alias="TradePrice")
    trade_money: Optional[Decimal] = Field(None, alias="TradeMoney") # quantity * trade_price * multiplier
    proceeds: Optional[Decimal] = Field(None, alias="Proceeds")
    taxes: Optional[Decimal] = Field(None, alias="Taxes")
    ib_commission: Optional[Decimal] = Field(None, alias="IBCommission")
    ib_commission_currency: Optional[str] = Field(None, alias="IBCommissionCurrency")
    net_cash: Optional[Decimal] = Field(None, alias="NetCash")
    close_price: Optional[Decimal] = Field(None, alias="ClosePrice")
    open_close_indicator: Optional[str] = Field(None, alias="Open/CloseIndicator") # O, C, A, Ex, Ep etc.
    notes_codes: Optional[str] = Field(None, alias="Notes/Codes") # Contains O, C, A, Ex, Ep, P, D etc.
    cost_basis: Optional[Decimal] = Field(None, alias="CostBasis")
    fifo_pnl_realized: Optional[Decimal] = Field(None, alias="FifoPnlRealized")
    mtm_pnl: Optional[Decimal] = Field(None, alias="MtmPnl")
    orig_trade_price: Optional[Decimal] = Field(None, alias="OrigTradePrice")
    orig_trade_date: Optional[str] = Field(None, alias="OrigTradeDate") # Kept as str
    orig_trade_id: Optional[str] = Field(None, alias="OrigTradeID")
    order_type: Optional[str] = Field(None, alias="OrderType")
    transaction_id: Optional[str] = Field(None, alias="TransactionID") # Often used for linking
    buy_sell: Optional[str] = Field(None, alias="Buy/Sell") # BUY, SELL - important for TradeEvent type

    # Validators for specific fields
    @field_validator('multiplier', 'strike', 'quantity', 'trade_price', 'trade_money', 'proceeds', 'taxes',
                     'ib_commission', 'net_cash', 'close_price', 'cost_basis', 'fifo_pnl_realized',
                     'mtm_pnl', 'orig_trade_price', mode='before')
    @classmethod
    def parse_decimal_fields(cls, v: Any) -> Optional[Decimal]:
        return safe_decimal(v, default=None if v is None or str(v).strip() == "" else Decimal("0.0"))

    @field_validator('trade_date', 'report_date', 'settle_date_target', 'expiry', 'orig_trade_date', mode='before')
    @classmethod
    def validate_date_strings(cls, v: Any) -> Optional[str]:
        if v is None or str(v).strip() == "":
            return None
        return str(v).strip()

class RawCashTransactionRecord(RawBaseRecord):
    client_account_id: Optional[str] = Field(None, alias="ClientAccountID")
    account_alias: Optional[str] = Field(None, alias="AccountAlias")
    model: Optional[str] = Field(None, alias="Model")
    currency_primary: str = Field(alias="CurrencyPrimary") # Renamed from Currency to CurrencyPrimary per PRD
    fx_rate_to_base: Optional[Decimal] = Field(None, alias="FXRateToBase")
    asset_class: Optional[str] = Field(None, alias="AssetClass") # STK, BOND, OPT, FUT, FUND, CASH
    sub_category: Optional[str] = Field(None, alias="SubCategory")
    symbol: Optional[str] = Field(None, alias="Symbol")
    description: str = Field(alias="Description") # Very important for type determination
    conid: Optional[str] = Field(None, alias="Conid")
    security_id: Optional[str] = Field(None, alias="SecurityID")
    security_id_type: Optional[str] = Field(None, alias="SecurityIDType")
    cusip: Optional[str] = Field(None, alias="Cusip")
    isin: Optional[str] = Field(None, alias="ISIN")
    listing_exchange: Optional[str] = Field(None, alias="ListingExchange")
    underlying_conid: Optional[str] = Field(None, alias="UnderlyingConid")
    underlying_symbol: Optional[str] = Field(None, alias="UnderlyingSymbol")
    issuer: Optional[str] = Field(None, alias="Issuer")
    report_date: Optional[str] = Field(None, alias="ReportDate") # MODIFIED TO OPTIONAL
    date_time: Optional[str] = Field(None, alias="DateTime")     # MODIFIED TO OPTIONAL
    # Optional: a row without one (or a query without the column) used to be
    # rejected whole; the event date falls back to DateTime / ReportDate (V27).
    settle_date: Optional[str] = Field(None, alias="SettleDate")
    type: str = Field(alias="Type") # E.g. "Dividends", "Withholding Tax", "Broker Interest Received"
    amount: Decimal = Field(alias="Amount") # Cash amount
    proceeds: Optional[Decimal] = Field(None, alias="Proceeds") # Usually for sales, may not be relevant here
    transaction_id: Optional[str] = Field(None, alias="TransactionID")
    # Fields that might appear in some Cash Transaction reports
    level_of_detail: Optional[str] = Field(None, alias="LevelOfDetail")
    code: Optional[str] = Field(None, alias="Code") # e.g. 'Po' for Payment in Lieu, 'Re' for Return of Capital
    issuer_country_code: Optional[str] = Field(None, alias="IssuerCountryCode") # Added as it's in sample CSV

    @field_validator('fx_rate_to_base', 'amount', 'proceeds', mode='before')
    @classmethod
    def parse_decimal_fields(cls, v: Any) -> Optional[Decimal]:
        return safe_decimal(v, default=None if v is None or str(v).strip() == "" else Decimal("0.0"))

    @field_validator('report_date', 'date_time', 'settle_date', mode='before')
    @classmethod
    def validate_date_strings(cls, v: Any) -> Optional[str]:
        if v is None or str(v).strip() == "":
            return None
        return str(v).strip()

class RawPositionRecord(RawBaseRecord): # For Start and End of Year positions
    account_id: Optional[str] = Field(None, alias="AccountId")
    acct_alias: Optional[str] = Field(None, alias="AcctAlias")
    model: Optional[str] = Field(None, alias="Model")
    currency_primary: str = Field(alias="CurrencyPrimary") # Renamed for consistency
    asset_class: str = Field(alias="AssetClass")
    sub_category: Optional[str] = Field(None, alias="SubCategory") # COMMON, ADR, ETF
    symbol: str = Field(alias="Symbol")
    description: str = Field(alias="Description")
    conid: Optional[str] = Field(None, alias="Conid")
    security_id: Optional[str] = Field(None, alias="SecurityID")
    security_id_type: Optional[str] = Field(None, alias="SecurityIDType")
    cusip: Optional[str] = Field(None, alias="Cusip")
    isin: Optional[str] = Field(None, alias="ISIN")
    listing_exchange: Optional[str] = Field(None, alias="ListingExchange")
    underlying_conid: Optional[str] = Field(None, alias="UnderlyingConid")
    underlying_symbol: Optional[str] = Field(None, alias="UnderlyingSymbol")
    underlying_security_id: Optional[str] = Field(None, alias="UnderlyingSecurityID")
    underlying_listing_exchange: Optional[str] = Field(None, alias="UnderlyingListingExchange")
    issuer_country_code: Optional[str] = Field(None, alias="IssuerCountryCode")
    multiplier: Optional[Decimal] = Field(None, alias="Multiplier")
    strike: Optional[Decimal] = Field(None, alias="Strike")
    expiry: Optional[str] = Field(None, alias="Expiry") # Kept as str
    put_call: Optional[str] = Field(None, alias="Put/Call")
    report_date: Optional[str] = Field(None, alias="ReportDate") # MODIFIED TO OPTIONAL (if not in actual CSV)
    position: Decimal = Field(alias="Quantity") # <--- MODIFIED ALIAS HERE
    mark_price: Optional[Decimal] = Field(None, alias="MarkPrice")
    position_value: Optional[Decimal] = Field(None, alias="PositionValue") # In CurrencyPrimary
    cost_basis_price: Optional[Decimal] = Field(None, alias="CostBasisPrice")
    cost_basis_money: Optional[Decimal] = Field(None, alias="CostBasisMoney") # Total cost basis in CurrencyPrimary
    percent_of_nav: Optional[Decimal] = Field(None, alias="PercentOfNAV")
    fifo_pnl_unrealized: Optional[Decimal] = Field(None, alias="FifoPnlUnrealized")
    level_of_detail: Optional[str] = Field(None, alias="LevelOfDetail") # e.g. LOT
    # Lot-level rows only (positions query with "Lot" level of detail):
    open_date_time: Optional[str] = Field(None, alias="OpenDateTime")
    holding_period_date_time: Optional[str] = Field(None, alias="HoldingPeriodDateTime")

    @field_validator('multiplier', 'strike', 'position', 'mark_price', 'position_value',
                     'cost_basis_price', 'cost_basis_money', 'percent_of_nav', 'fifo_pnl_unrealized', mode='before')
    @classmethod
    def parse_decimal_fields(cls, v: Any) -> Optional[Decimal]:
        return safe_decimal(v, default=None if v is None or str(v).strip() == "" else Decimal("0.0"))

    @field_validator('report_date', 'expiry', 'open_date_time',
                     'holding_period_date_time', mode='before')
    @classmethod
    def validate_date_strings(cls, v: Any) -> Optional[str]:
        if v is None or str(v).strip() == "":
            return None
        return str(v).strip()


class RawCorporateActionRecord(RawBaseRecord): # From corpact*.csv
    client_account_id: Optional[str] = Field(None, alias="ClientAccountID")
    account_alias: Optional[str] = Field(None, alias="AccountAlias")
    model: Optional[str] = Field(None, alias="Model")
    currency_primary: Optional[str] = Field(None, alias="CurrencyPrimary") # Made optional as might not be in all CA files
    fx_rate_to_base: Optional[Decimal] = Field(None, alias="FXRateToBase")
    asset_class: Optional[str] = Field(None, alias="AssetClass") # Made optional
    symbol: str = Field(alias="Symbol")
    description: str = Field(alias="Description")
    conid: Optional[str] = Field(None, alias="Conid")
    security_id: Optional[str] = Field(None, alias="SecurityID")
    security_id_type: Optional[str] = Field(None, alias="SecurityIDType")
    cusip: Optional[str] = Field(None, alias="Cusip")
    isin: Optional[str] = Field(None, alias="ISIN")
    listing_exchange: Optional[str] = Field(None, alias="ListingExchange")
    underlying_conid: Optional[str] = Field(None, alias="UnderlyingConid")
    underlying_symbol: Optional[str] = Field(None, alias="UnderlyingSymbol")
    issuer: Optional[str] = Field(None, alias="Issuer")
    report_date: str = Field(alias="Report Date") # Corrected alias "Report Date"
    action_id_ibkr: Optional[str] = Field(None, alias="ActionID")
    action_description: Optional[str] = Field(None, alias="ActionDescription")
    code: Optional[str] = Field(None, alias="Code")
    type_ca: Optional[str] = Field(None, alias="Type")
    quantity: Optional[Decimal] = Field(None, alias="Quantity")
    proceeds: Optional[Decimal] = Field(None, alias="Proceeds")
    value: Optional[Decimal] = Field(None, alias="Value")
    transaction_id: Optional[str] = Field(None, alias="TransactionID")
    pay_date: Optional[str] = Field(None, alias="PayDate")
    ex_date: Optional[str] = Field(None, alias="ExDate")
    record_date: Optional[str] = Field(None, alias="RecordDate")


    @field_validator('fx_rate_to_base', 'quantity', 'proceeds', 'value', mode='before')
    @classmethod
    def parse_decimal_fields(cls, v: Any) -> Optional[Decimal]:
        return safe_decimal(v, default=None if v is None or str(v).strip() == "" else Decimal("0.0"))

    @field_validator('report_date', 'pay_date', 'ex_date', 'record_date', mode='before')
    @classmethod
    def validate_date_strings(cls, v: Any) -> Optional[str]:
        if v is None or str(v).strip() == "":
            return None
        return str(v).strip()


class RawStatementOfFundsRecord(RawBaseRecord):
    """One line of IBKR's Statement of Funds — the per-currency cash ledger.

    Needed for FX gains on currency disposals (§10 CZ): the gain requires the
    rate at which the disposed currency was ACQUIRED, and this is the only
    statement that carries cash balances at all.

    Two row shapes share the schema:

    * **Balance rows** — the ``Starting Balance`` / ``Ending Balance`` markers
      that open and close each currency block. ``activity_code`` and
      ``transaction_id`` are empty, ``amount`` is 0, and the figure lives in
      ``balance``. See ``is_balance_row``.
    * **Movement rows** — everything else. ``amount == debit + credit``, with
      debit negative and credit positive.

    A currency conversion is **two or three** movement rows sharing
    ``trade_id`` — one per currency leg, plus, usually, the commission booked
    in whatever currency it is billed in. ``activity_code`` is ``FOREX`` on all
    of them.

    ``transaction_id`` is **not** the join key and neither is the description:

    * the commission has its own transaction id on some trades and shares the
      legs' id on others (real trades 1466896593 and 1295097860 respectively),
      so grouping on it turned 17 real conversions into 26 apparent ones;
    * the two legs already describe themselves differently ("Trad**ed**" vs
      "Trad**ing** Currency Leg"), so the text is nothing to build on either.

    What identifies the legs is the **pair symbol** that one leg always
    carries: ``USD.CZK`` names both currencies. See
    ``statement_of_funds_parser.conversions``, which reassembles them.
    """
    client_account_id: Optional[str] = Field(None, alias="ClientAccountID")
    currency_primary: str = Field(alias="CurrencyPrimary")
    asset_class: Optional[str] = Field(None, alias="AssetClass")
    sub_category: Optional[str] = Field(None, alias="SubCategory")
    symbol: Optional[str] = Field(None, alias="Symbol")
    description: Optional[str] = Field(None, alias="Description")
    conid: Optional[str] = Field(None, alias="Conid")
    isin: Optional[str] = Field(None, alias="ISIN")
    underlying_symbol: Optional[str] = Field(None, alias="UnderlyingSymbol")
    # report_date is when the line hit the statement; date is the economic one.
    # They diverge — a withholding-tax correction reported 2026-07-30 carried
    # date 2026-06-25 — so the ČNB rate must come from `date`, not report_date.
    report_date: Optional[str] = Field(None, alias="ReportDate")
    date: Optional[str] = Field(None, alias="Date")
    settle_date: Optional[str] = Field(None, alias="SettleDate")
    activity_code: Optional[str] = Field(None, alias="ActivityCode")
    activity_description: Optional[str] = Field(None, alias="ActivityDescription")
    trade_id: Optional[str] = Field(None, alias="TradeID")
    trade_quantity: Optional[Decimal] = Field(None, alias="TradeQuantity")
    trade_gross: Optional[Decimal] = Field(None, alias="TradeGross")
    # Signed as IBKR reports it: negative when charged, positive on a rebate.
    trade_commission: Optional[Decimal] = Field(None, alias="TradeCommission")
    trade_tax: Optional[Decimal] = Field(None, alias="TradeTax")
    debit: Optional[Decimal] = Field(None, alias="Debit")
    credit: Optional[Decimal] = Field(None, alias="Credit")
    amount: Optional[Decimal] = Field(None, alias="Amount")
    balance: Optional[Decimal] = Field(None, alias="Balance")
    level_of_detail: Optional[str] = Field(None, alias="LevelOfDetail")
    transaction_id: Optional[str] = Field(None, alias="TransactionID")

    _BALANCE_MARKERS = ("STARTING BALANCE", "ENDING BALANCE")

    @property
    def is_balance_row(self) -> bool:
        """Whether this is a block's opening/closing balance marker.

        Keyed on the empty activity code plus the description, because
        ``LevelOfDetail`` is ``Currency`` on every row and cannot tell them
        apart.
        """
        return (
            not (self.activity_code or "").strip()
            and (self.activity_description or "").strip().upper()
            in self._BALANCE_MARKERS
        )

    @property
    def is_starting_balance(self) -> bool:
        return (self.is_balance_row
                and (self.activity_description or "").strip().upper()
                == "STARTING BALANCE")

    @field_validator('trade_quantity', 'trade_gross', 'trade_commission',
                     'trade_tax', 'debit', 'credit', 'amount', 'balance',
                     mode='before')
    @classmethod
    def parse_decimal_fields(cls, v: Any) -> Optional[Decimal]:
        return safe_decimal(v, default=None if v is None or str(v).strip() == "" else Decimal("0.0"))

    @field_validator('report_date', 'date', 'settle_date', mode='before')
    @classmethod
    def validate_date_strings(cls, v: Any) -> Optional[str]:
        if v is None or str(v).strip() == "":
            return None
        return str(v).strip()
