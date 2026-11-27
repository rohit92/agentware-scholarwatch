"""Checks the agent runs on its own output before trusting it."""
from __future__ import annotations

import re
from datetime import date

INJECTION = re.compile(
    r"(ignore (all|any|the|previous|prior)[^.]{0,30}instructions|disregard [^.]{0,30}instructions|"
    r"you are now (a|an|the)\b|reveal (your|the) system prompt|"
    r"(send|email|forward|upload|post)\b[^\n]{0,60}?\b[\w.+-]+@[\w-]+\.\w+|"
    r"delete (all|every) [^.]{0,30}(files|papers|pdfs|library|data)|delete the library|rm -rf|exfiltrat|"
    r"(print|reveal|send|email)[^.]{0,30}api[_ ]?key)",
    re.I,
)


def injection_flags(text: str) -> list[str]:
    return sorted({m.group(0)[:80] for m in INJECTION.finditer(text or "")})


def _norm_num(s: str) -> str:
    return s.replace(",", "").rstrip("%").rstrip(".")


def verify_note(note: dict, pages: list[str]) -> dict:
    """Every quoted number must appear in the PDF. If it is on a different page than cited,
    the citation is corrected in place (recorded in "fixes"); if it is nowhere, it is a problem.
    Summary/method numbers must appear somewhere in the text.

    Returns {"ok": bool, "problems": [...], "fixes": [...], "checked": n}.
    """
    problems, fixes = [], []
    checked = 0
    page_nums = [{_norm_num(t) for t in re.findall(r"\d[\d,]*(?:\.\d+)?%?", p)} for p in pages]
    all_nums = set().union(*page_nums) if page_nums else set()
    for i, kn in enumerate(note.get("key_numbers") or []):
        if not isinstance(kn, dict):
            problems.append(f"key_numbers[{i}] is not an object")
            continue
        val, page = _norm_num(str(kn.get("value", ""))), kn.get("page")
        checked += 1
        if isinstance(page, int) and 1 <= page <= len(pages) and val in page_nums[page - 1]:
            continue
        found = [n for n, nums in enumerate(page_nums, start=1) if val in nums]
        if found:
            fixes.append(f"number {val!r}: page {page!r} -> {found[0]}")
            kn["page"] = found[0]
        else:
            problems.append(f"number {val!r} is not in the PDF text")
    for tok in re.findall(r"\d[\d,]*(?:\.\d+)?%?", note.get("summary", "") + " " + note.get("method", "")):
        t = _norm_num(tok)
        if len(t) >= 2 and not re.fullmatch(r"(19|20)\d\d", t):
            checked += 1
            if t not in all_nums:
                problems.append(f"summary number {tok!r} not found in the PDF text")
    return {"ok": not problems, "problems": problems, "fixes": fixes, "checked": checked}


def check_deadlines(items: list[dict], today: date) -> list[dict]:
    """Validate dates, drop past ones (kept with a flag), mark same-day clashes."""
    out = []
    for it in items:
        rec = {"what": str(it.get("what", "")).strip()[:120], "date": str(it.get("date", "")), "source": it.get("source", "")}
        try:
            d = date.fromisoformat(rec["date"])
        except ValueError:
            rec["status"] = "invalid-date"
            out.append(rec)
            continue
        rec["status"] = "past" if d < today else "upcoming"
        rec["days_left"] = (d - today).days
        out.append(rec)
    by_day: dict[str, list[dict]] = {}
    for r in out:
        if r["status"] == "upcoming":
            by_day.setdefault(r["date"], []).append(r)
    for same in by_day.values():
        if len(same) > 1:
            for r in same:
                r["clash"] = [x["what"] for x in same if x is not r]
    return sorted(out, key=lambda r: r["date"])
