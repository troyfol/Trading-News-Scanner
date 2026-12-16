"""The LLM queue: one folder, two programs.

Morning Scanner (TNS) puts tickers in with a button; Trade Scanner Client
takes them out, fetches what was asked for, and hands the finished sheets to
the LLM. A request is one small JSON file, so any other program can add one:

    inbox/    waiting         {"ticker": "ABCD", "at": "...", "blocks": {...}}
    done/     answered, kept for a week
    sheets/   the finished sheets as text, one file per batch, newest last
    menu.json what can be asked for (written by Trade Scanner Client)
    listener.json  when somebody last looked

The folder is ``%LOCALAPPDATA%\\TradeScannerShared\\llm_queue``; set
``TRADE_SCANNER_QUEUE_DIR`` to use another one.

This file is kept BYTE-IDENTICAL in both projects. Change one, copy it to the
other.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

ENV_VAR = "TRADE_SCANNER_QUEUE_DIR"
LEVELS = ("off", "brief", "standard", "full")
# The parts of a ticker sheet, in its order: the detail each starts with, a
# name, and what it holds.
BLOCKS = {
    "dilution": ("full", "Dilution", "Risk, what can be sold now, warrants, cash, offerings, and who holds them"),
    "catalyst": ("standard", "Catalyst", "Headlines, Finviz's line on the move, and SEC filings around the session"),
    "earnings": ("standard", "Earnings", "Past quarters: surprises, growth, and the pattern in them"),
    "move": ("standard", "Past moves", "Big moves of the past two years and how each turned out: the close, the days after, stock sold into it, the news"),
    "base": ("standard", "The base", "How old the highs are that it clears, the width of the base, and the moves on past reports"),
    "insiders": ("off", "Insiders", "Insider buys and sales"),
    "financials": ("off", "Financials", "Sales, margins, debt and valuation"),
    "etfs": ("off", "Leveraged ETFs", "Single-stock ETFs on the ticker"),
}
ALIVE = 20                  # seconds a listener counts as listening after its last sign
STALE_HOURS = 12            # older requests belong to another session
KEEP_DAYS = 7
_TICKER = re.compile(r"[A-Z]{1,5}(?:-[A-Z]{1,2})?")


def queue_dir() -> Path:
    env = os.environ.get(ENV_VAR, "").strip()
    if env:
        return Path(env)
    base = os.environ.get("LOCALAPPDATA", "").strip()
    return (Path(base) if base else Path.home() / ".local" / "share") / "TradeScannerShared" / "llm_queue"


def default_blocks() -> dict:
    return {k: v[0] for k, v in BLOCKS.items()}


def _write(path: Path, obj) -> None:
    """Appears whole or not at all: the reader may look at any moment."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    for n in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:         # being read at this instant
            time.sleep(0.02 * (n + 1))
    os.replace(tmp, path)


def _read(path: Path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


# ── putting in ────────────────────────────────────────────────────────────

def put(ticker: str, blocks: dict | None = None, also=(), note: str = "", sender: str = "") -> Path:
    """Adds a request. ValueError if it isn't a ticker, OSError if the folder
    can't be written."""
    t = str(ticker or "").strip().upper().replace(".", "-").replace("/", "-")
    if not _TICKER.fullmatch(t):
        raise ValueError(f"{ticker!r} is not a ticker")
    now = datetime.now().astimezone()
    path = queue_dir() / "inbox" / f"{now:%Y%m%d-%H%M%S-%f}_{t}.json"
    _write(path, {"version": 1, "ticker": t, "at": now.isoformat(timespec="seconds"), "from": str(sender)[:40],
                  "blocks": {k: v for k, v in (blocks or {}).items() if k in BLOCKS and v in LEVELS},
                  "also": [str(a)[:60] for a in also][:40], "note": str(note)[:300]})
    return path


def sent_today(ticker: str) -> str | None:
    """When the ticker was last sent today, e.g. "9:47", or None. Read from the
    requests themselves, so a restart or another program makes no difference."""
    t = str(ticker or "").strip().upper().replace(".", "-").replace("/", "-")
    today, last = f"{datetime.now():%Y%m%d}", ""
    for folder in ("inbox", "done"):
        try:
            names = os.listdir(queue_dir() / folder)
        except OSError:
            continue
        for n in names:
            if n.startswith(today + "-") and n.endswith(f"_{t}.json"):
                last = max(last, n[9:13])
    return f"{int(last[:2])}:{last[2:]}" if len(last) == 4 and last.isdigit() else None


def listening() -> bool:
    """Is an LLM waiting for requests, or working on one, right now?"""
    seen = _read(queue_dir() / "listener.json")
    try:
        return bool(seen) and 0 <= time.time() - float(seen["at"]) < (float(seen.get("for") or 0) or ALIVE)
    except (KeyError, TypeError, ValueError):
        return False


def menu() -> dict:
    """``{"groups": {group: {"about", "metrics": {name: about}}}}`` for the
    extra metrics, or {} until Trade Scanner Client has run once."""
    return _read(queue_dir() / "menu.json") or {}


# ── taking out ────────────────────────────────────────────────────────────

def waiting() -> int:
    try:
        return sum(p.suffix == ".json" for p in (queue_dir() / "inbox").iterdir())
    except OSError:
        return 0


def pending() -> tuple:
    """``(requests, stale)``, oldest first; each has its ``path``. Damaged
    files count as stale."""
    good, old = [], []
    try:
        files = sorted(p for p in (queue_dir() / "inbox").iterdir() if p.suffix == ".json")
    except OSError:
        return [], []
    for p in files:
        r = _read(p)
        t = str((r or {}).get("ticker") or "").upper()
        try:
            age = time.time() - p.stat().st_mtime
        except OSError:
            continue
        if r is None and age < 5:
            continue                    # still being written by another program
        (good if _TICKER.fullmatch(t) and age < STALE_HOURS * 3600 else old).append({**(r or {}), "ticker": t, "path": p})
    return good, old


def finish(requests: list) -> None:
    folder = queue_dir() / "done"
    folder.mkdir(parents=True, exist_ok=True)
    for r in requests:
        try:
            os.replace(r["path"], folder / r["path"].name)
        except OSError:
            pass
    for old in (folder, queue_dir() / "sheets"):
        try:
            for p in old.iterdir():
                if time.time() - p.stat().st_mtime > KEEP_DAYS * 86400:
                    p.unlink()
        except OSError:
            pass


def sign_of_life(seconds: float = 0) -> None:
    """``seconds``: how long the next sign may take, e.g. while a report is
    being written."""
    try:
        _write(queue_dir() / "listener.json", {"at": time.time(), "for": seconds, "pid": os.getpid()})
    except OSError:
        pass


def publish_menu(groups: dict) -> None:
    try:
        _write(queue_dir() / "menu.json", {"groups": groups})
    except OSError:
        pass
