"""Work / sales order barcodes, e.g. W234566 (work order) or S98993 (sales order), and launch model text."""
from __future__ import annotations

import re

DEFAULT_TYPES = {"W": "Work order", "S": "Sales order"}
DEFAULT_PATTERN = r"^[A-Z]\d{4,10}$"


def parse_order(code: str, types: dict | None = None, pattern: str | None = None) -> dict:
    """Return {order_ref, order_type, order_label} or raise ValueError saying why the code was refused."""
    types = types or DEFAULT_TYPES
    ref = re.sub(r"\s+", "", (code or "")).upper()
    ref = re.sub(r"^\][A-Z]\d", "", ref)               # scanner symbology prefix, e.g. ]C1
    if not ref:
        raise ValueError("No order scanned. Scan the work or sales order barcode.")
    # an order on its own, or with text after a separator ("W274882 +additions"); never digits taken out of
    # the middle of a longer part or model code
    m = re.match(r"([A-Z]\d{4,10})(?![A-Z0-9-])", ref)
    if m:
        ref = m.group(1)
    allowed = " or ".join(f"{k} + numbers = {v.lower()}" for k, v in types.items())
    if not re.fullmatch(pattern or DEFAULT_PATTERN, ref) or ref[0] not in types:
        raise ValueError(f"'{(code or '').strip()[:40]}' is not a valid order number ({allowed}). "
                         f"Scan the order barcode, not a part or model label.")
    label = types[ref[0]]
    return {"order_ref": ref, "order_type": label.upper().replace(" ", "_"), "order_label": label}


def clean_model(text: str, no_model_values: list[str] | None = None) -> str:
    """Model text from a launch link; '' when it's a placeholder such as 'No WO entered'."""
    t = re.sub(r"\s+", " ", (text or "")).strip()[:80]
    return "" if t.lower() in {v.lower() for v in (no_model_values or [])} else t
