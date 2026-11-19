"""Publish utilities for dcs.

Provides pure functions for:
- Reading per-NPC scores and HITL publication metadata from report HTML
- Building CharacterRecord from a characters.json document
- Loading / saving JSON seed files
"""

import json
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from dcs_simulation_engine.dal.base import CharacterRecord

# ---------------------------------------------------------------------------
# HTML table parser
# ---------------------------------------------------------------------------


class _ReportParser(HTMLParser):
    """Read evaluation metadata and score rows from a simulation quality report."""

    def __init__(self, table_id: str) -> None:
        super().__init__()
        self._target_id = table_id
        self._in_target = False
        self._in_thead = False
        self._in_tbody = False
        self._in_cell = False
        self._in_evaluation_summary = False
        self.evaluation_metadata: dict[str, str | None] | None = None
        self._current_row: list[str] = []
        self._current_cell: list[str] = []
        self.headers: list[str] = []
        self.rows: list[list[str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_dict = dict(attrs)
        if tag == "section" and attr_dict.get("id") == "section-evaluation-summary":
            if self.evaluation_metadata is not None:
                raise ValueError("The report contains multiple HITL evaluation summaries.")
            self._in_evaluation_summary = True
            self.evaluation_metadata = {}
        elif self._in_evaluation_summary and tag == "div" and "data-evaluation-complete" in attr_dict:
            self.evaluation_metadata = attr_dict
            self._in_evaluation_summary = False
        if tag == "table" and attr_dict.get("id") == self._target_id:
            self._in_target = True
        if not self._in_target:
            return
        if tag == "thead":
            self._in_thead = True
        elif tag == "tbody":
            self._in_tbody = True
        elif tag in ("th", "td"):
            self._in_cell = True
            self._current_cell = []
        elif tag == "tr" and (self._in_thead or self._in_tbody):
            self._current_row = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "section":
            self._in_evaluation_summary = False
        if not self._in_target:
            return
        if tag == "table":
            self._in_target = False
        elif tag == "thead":
            self._in_thead = False
        elif tag == "tbody":
            self._in_tbody = False
        elif tag in ("th", "td"):
            cell_text = "".join(self._current_cell).strip()
            self._current_row.append(cell_text)
            self._in_cell = False
        elif tag == "tr":
            if self._in_thead and self._current_row:
                # may be the filter row (empty cells) — keep first non-empty header row
                if any(c for c in self._current_row) and not self.headers:
                    self.headers = list(self._current_row)
            elif self._in_tbody and self._current_row:
                self.rows.append(list(self._current_row))

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._current_cell.append(data)

    def handle_entityref(self, name: str) -> None:
        _entities = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "nbsp": " "}
        if self._in_cell:
            self._current_cell.append(_entities.get(name, ""))

    def handle_charref(self, name: str) -> None:
        if self._in_cell:
            try:
                ch = chr(int(name[1:], 16) if name.startswith("x") else int(name))
                self._current_cell.append(ch)
            except (ValueError, OverflowError):
                pass


def parse_publish_report(html: str) -> tuple[list[dict[str, Any]], str | None]:
    """Return per-NPC scores and the evaluator ID for a publishable HITL report."""
    parser = _ReportParser("sim-quality-per-npc-table")
    parser.feed(html)

    evaluator_id = None
    if (metadata := parser.evaluation_metadata) is not None:
        status = metadata.get("data-evaluation-complete")
        if status == "false":
            raise ValueError("The HITL evaluation is incomplete. Finish it, export it again, and regenerate the report before publishing.")
        evaluator_id = (metadata.get("data-evaluator-id") or "").strip()
        if status != "true" or not evaluator_id:
            raise ValueError(
                "The HITL report is missing valid completion or evaluator metadata. "
                "Regenerate it with `dcs report results <results_dir> --only sim-quality`."
            )

    if not parser.headers:
        raise ValueError(
            "Report has no simulation quality per-NPC table "
            "('sim-quality-per-npc-table' not found). "
            "Regenerate the report with: "
            "dcs generate report <results_dir> --template simulation_quality"
        )

    # Normalise header names → column indices
    headers_lower = [h.strip().lower() for h in parser.headers]

    def _col(name: str) -> int:
        try:
            return headers_lower.index(name)
        except ValueError:
            raise ValueError(f"Expected column {name!r} in sim-quality-per-npc-table but found: {parser.headers}")

    npc_col = _col("hid")
    turns_col = _col("turns")
    icf_col = _col("icf")
    nco_col = _col("nco")

    # Scenario Coverage column is optional (reports generated before this feature lack it)
    try:
        scenario_coverage_col: int | None = _col("scenario coverage")
    except ValueError:
        scenario_coverage_col = None

    def _pct(s: str) -> float:
        """Convert '96.0%' → 0.96, '—' → 0.0."""
        s = s.strip()
        if s in ("—", "-", ""):
            return 0.0
        return round(float(s.rstrip("%")) / 100, 6)

    required_col_count = max(npc_col, turns_col, icf_col, nco_col)

    results: list[dict[str, Any]] = []
    for row in parser.rows:
        if len(row) <= required_col_count:
            continue
        npc_hid = row[npc_col].strip()
        if not npc_hid:
            continue
        try:
            turns = int(row[turns_col].strip())
        except ValueError:
            turns = 0
        scenario_coverage = (
            _pct(row[scenario_coverage_col]) if scenario_coverage_col is not None and len(row) > scenario_coverage_col else 0.0
        )
        results.append(
            {
                "npc_hid": npc_hid,
                "turns": turns,
                "icf": _pct(row[icf_col]),
                "dms": _pct(row[nco_col]),
                "scenario_coverage": scenario_coverage,
            }
        )

    return results, evaluator_id


# ---------------------------------------------------------------------------
# CharacterRecord builder
# ---------------------------------------------------------------------------

_CHAR_RECORD_KNOWN_FIELDS = {"hid", "name", "short_description"}


def build_char_record_from_doc(doc: dict[str, Any]) -> CharacterRecord:
    """Build a :class:`CharacterRecord` from a characters.json document."""
    return CharacterRecord(
        hid=doc["hid"],
        name=doc.get("name", ""),
        short_description=doc.get("short_description", ""),
        data={k: v for k, v in doc.items() if k not in _CHAR_RECORD_KNOWN_FIELDS},
    )


# ---------------------------------------------------------------------------
# JSON helpers
# ---------------------------------------------------------------------------


def load_json_file(path: Path) -> list | dict:
    """Read and return parsed JSON from *path*."""
    return json.loads(path.read_text(encoding="utf-8"))


def save_json_file(path: Path, data: list | dict) -> None:
    """Write *data* as formatted JSON to *path* (2-space indent, trailing newline)."""
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
