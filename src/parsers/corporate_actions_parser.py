# src/parsers/corporate_actions_parser.py
from typing import List, Optional

from .csv_rows import parse_rows
from .raw_models import RawCorporateActionRecord


def parse_corporate_actions_csv(file_path: str, encoding='utf-8-sig',
         issues: Optional[List[str]] = None) -> List[RawCorporateActionRecord]:
    """Every valid row; rejected rows go to the log and to *issues* (V27)."""
    return parse_rows(file_path, RawCorporateActionRecord, "Corporate action", encoding=encoding,
                      issues=issues)
