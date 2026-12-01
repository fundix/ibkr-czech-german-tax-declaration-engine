# src/parsers/cash_transactions_parser.py
from typing import List, Optional

from .csv_rows import parse_rows
from .raw_models import RawCashTransactionRecord


def parse_cash_transactions_csv(file_path: str, encoding='utf-8-sig',
         issues: Optional[List[str]] = None) -> List[RawCashTransactionRecord]:
    """Every valid row; rejected rows go to the log and to *issues* (V27)."""
    return parse_rows(file_path, RawCashTransactionRecord, "Cash transaction", encoding=encoding,
                      issues=issues)
