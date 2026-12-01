"""Running total of OpenAI spend across every extraction run, kept in a
small plain-text file (credit_used.txt at the project root by default) so
the total survives process restarts and is shared between api.py and
db_worker.py.

Deleting the file resets the count to zero -- the next run creates it fresh
starting from that run's own cost. Leaving it in place keeps adding each
run's cost on top of whatever is already there.

Several processes (api.py, possibly several db_worker.py instances) can
update this at the same time; a file lock keeps a concurrent read-modify-
write from losing an update.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from filelock import FileLock

_DEFAULT_PATH = Path(__file__).resolve().parents[1] / "credit_used.txt"
LEDGER_PATH = Path(os.environ.get("CREDIT_LEDGER_PATH", str(_DEFAULT_PATH)))

_USD_RE = re.compile(r"USD:\s*\$?\s*([\d.]+)", re.IGNORECASE)
_INR_RE = re.compile(r"INR:\s*(?:Rs\.?|₹)?\s*([\d.]+)", re.IGNORECASE)


def _read_totals(path: Path) -> tuple[float, float]:
    """(0.0, 0.0) when the file is missing, unreadable, or was deleted --
    that IS the "start counting from zero again" reset the file name's
    whole purpose relies on, so no error is raised for it."""
    try:
        text = path.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return 0.0, 0.0
    usd_match = _USD_RE.search(text)
    inr_match = _INR_RE.search(text)
    usd = float(usd_match.group(1)) if usd_match else 0.0
    inr = float(inr_match.group(1)) if inr_match else 0.0
    return usd, inr


def _write_totals(path: Path, usd: float, inr: float) -> None:
    path.write_text(f"USD: ${usd:.6f}\nINR: Rs.{inr:.4f}\n", encoding="utf-8")


def record_usage(cost_usd: float | None, cost_inr: float | None) -> tuple[float, float]:
    """Adds this run's cost onto the running total in LEDGER_PATH and
    returns the new (usd_total, inr_total). Safe to call with (0, 0) or
    (None, None) -- a run that spent nothing still makes sure the ledger
    file exists, showing 0.00 rather than not existing at all."""
    cost_usd = float(cost_usd or 0.0)
    cost_inr = float(cost_inr or 0.0)

    LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(LEDGER_PATH) + ".lock", timeout=30)
    with lock:
        usd_total, inr_total = _read_totals(LEDGER_PATH)
        usd_total += cost_usd
        inr_total += cost_inr
        _write_totals(LEDGER_PATH, usd_total, inr_total)
    return usd_total, inr_total


def current_totals() -> tuple[float, float]:
    """Read-only peek at the running totals, without adding anything."""
    lock = FileLock(str(LEDGER_PATH) + ".lock", timeout=30)
    with lock:
        return _read_totals(LEDGER_PATH)
