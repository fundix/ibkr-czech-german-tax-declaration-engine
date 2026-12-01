# src/parsers/csv_rows.py
"""Read one IBKR Flex CSV into raw records, reporting what was left out.

The four statement parsers used to print() every rejected row: in the web
app and over MCP that went nowhere, so a trade that failed validation simply
vanished from the run (audit V27). Rejections now go to the log and, when the
caller passes an ``issues`` list, into it -- the pipeline turns that list
into a review note on the result.
"""
import csv
import logging
from typing import List, Optional, Type, TypeVar

from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)

RecordT = TypeVar("RecordT", bound=BaseModel)


def _short_errors(exc: ValidationError) -> str:
    """Which columns failed and why -- not the row's values."""
    parts = []
    for err in exc.errors():
        loc = ".".join(str(x) for x in err.get("loc", ())) or "?"
        parts.append(f"{loc}: {err.get('msg', 'invalid')}")
    return "; ".join(parts)


def parse_rows(
    file_path: str,
    model: Type[RecordT],
    kind: str,
    encoding: str = "utf-8-sig",
    issues: Optional[List[str]] = None,
) -> List[RecordT]:
    """Every valid row of *file_path* as a *model*; rejected rows reported."""
    records: List[RecordT] = []
    name = str(file_path).rsplit("/", 1)[-1]

    def report(message: str) -> None:
        logger.warning(message)
        if issues is not None:
            issues.append(message)

    try:
        with open(file_path, mode="r", encoding=encoding) as csvfile:
            for i, row in enumerate(csv.DictReader(csvfile)):
                line = i + 2  # the header is line 1
                try:
                    records.append(model(**row))
                except ValidationError as exc:
                    report(f"{kind} row {line} ({name}) was left out: "
                           f"{_short_errors(exc)}")
                except Exception as exc:  # noqa: BLE001 — one bad row must not stop the file
                    report(f"{kind} row {line} ({name}) was left out: {exc}")
    except FileNotFoundError:
        report(f"{kind} file not found: {file_path}")
    except Exception as exc:  # noqa: BLE001
        report(f"{kind} file could not be read ({file_path}): {exc}")
    return records
