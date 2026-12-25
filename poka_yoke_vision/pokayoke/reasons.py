"""One place that turns any result into plain words: what is wrong, why the station thinks so, what to do.
Used by the operator screen, the phone screen, the order log, the result files and Ops Hub, so they all say
the same thing. A check that isn't a PASS always has at least one reason."""
from __future__ import annotations


def reason(code: str, what: str, why: str, do: str, item: str = "", part_number: str = "", roi=None) -> dict:
    return {"code": code, "what": what, "why": why, "do": do, "item": item, "part_number": part_number, "roi": roi}


def one_line(r: dict) -> str:
    return f"{r['what']}. {r['why']} {r['do']}".strip()


def summary(reasons: list[dict], limit: int = 0) -> str:
    rows = reasons[:limit] if limit else reasons
    more = f" (+{len(reasons) - limit} more)" if limit and len(reasons) > limit else ""
    return "; ".join(r["what"] for r in rows) + more


def detail(reasons: list[dict]) -> str:
    return "\n".join(one_line(r) for r in reasons)


NOT_CHECKED = reason(
    "NOT_CHECKED", "Nothing was checked", "The check was stopped before the camera had a clear picture of the board.",
    "Press Re-check board and wait for the parts list to appear before you confirm.")


def camera(why: str) -> dict:
    return reason("CAMERA", "No camera picture", why, "Nothing is passed while the camera is out. Once the picture is "
                                                      "back, the check carries on by itself.")
