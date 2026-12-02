# src/countries/cz/review_flags.py
"""
Which sections of a CZ result block filing.

Every section that makes the figures unfit to file says so in its note with
the same marker ("REVIEW REQUIRED — DO NOT FILE: …"): a cash ledger that does
not replay, items or trades without an amount, a year-end positions mismatch,
corporate actions or option events the engine could not apply. The review
page lists those notes; this module lets the exports and the run summary
count them too (audit W19/X21) without a second list of section keys to keep
in step.
"""
from __future__ import annotations

from typing import Any, List, Mapping

DO_NOT_FILE_MARKER = "DO NOT FILE"


def _notes(section: Any) -> List[str]:
    if isinstance(section, Mapping):
        return list(section.get("notes") or [])
    return list(getattr(section, "notes", None) or [])


def do_not_file_sections(sections: Mapping[str, Any]) -> List[str]:
    """Keys of the sections whose note blocks filing, in result order.

    Accepts ``TaxResultSection`` objects or their exported dict form.
    """
    return [
        key for key, section in sections.items()
        if any(DO_NOT_FILE_MARKER in note for note in _notes(section))
    ]
