"""
oui.py — IEEE OUI manufacturer lookup
Loads oui.csv at startup and resolves the first 3 bytes of a MAC address
to an organisation name. Falls back to 'Unknown' gracefully.
"""

import csv
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

OUI_PATH   = Path(__file__).parent / "oui.csv"
_oui_table: dict = {}


def load() -> None:
    """Parse oui.csv into an in-memory dict. Call once at startup."""
    global _oui_table
    if not OUI_PATH.exists():
        logger.warning(
            "oui.csv not found — manufacturer lookup disabled. "
            "Run: wget -O oui.csv https://standards-oui.ieee.org/oui/oui.csv"
        )
        return

    count = 0
    with open(OUI_PATH, newline="", encoding="utf-8", errors="replace") as f:
        reader = csv.DictReader(f)
        for row in reader:
            assignment = row.get("Assignment", "").strip().upper()
            org        = row.get("Organization Name", "").strip()
            if len(assignment) == 6 and org:
                _oui_table[assignment] = org
                count += 1

    logger.info(f"OUI database loaded — {count:,} entries")


def lookup(mac: str) -> str:
    """Return manufacturer name for a MAC address, or 'Unknown'."""
    if not mac or not _oui_table:
        return "Unknown"
    normalized = mac.upper().replace(":", "").replace("-", "").replace(".", "")
    return _oui_table.get(normalized[:6], "Unknown")
