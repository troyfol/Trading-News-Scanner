"""The shared ETF library: one folder, two programs.

Morning Scanner (TNS) and Trade Scanner Client both read and refresh the same
two files here, so an update made in either one serves both:

    single_stock_etfs.json   stock -> leveraged / inverse ETFs that track it
    etf_holdings.json        fund  -> its top holdings

The folder is ``%LOCALAPPDATA%\\TradeScannerShared\\etf_library``. Set the
``TRADE_SCANNER_ETF_DIR`` environment variable to use another one; both
programs honour it.

etf_library.py, etf_map.py, etf_holdings.py and etf_scraper.py are kept
BYTE-IDENTICAL in both projects. Change one, copy it to the other.
"""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable, Optional

ENV_VAR = "TRADE_SCANNER_ETF_DIR"
LOCK_NAME = "refresh.lock"


class LibraryBusy(RuntimeError):
    """Another program (or window) is refreshing the library right now."""


def library_dir() -> Path:
    env = os.environ.get(ENV_VAR, "").strip()
    if env:
        return Path(env)
    base = os.environ.get("LOCALAPPDATA", "").strip()
    return (Path(base) if base else Path.home() / ".local" / "share"
            ) / "TradeScannerShared" / "etf_library"


def default_path(name: str, fallback_dir: Path) -> Path:
    """Where ``name`` lives: the shared library, or ``fallback_dir`` (beside
    the program) on a machine where the shared folder can't be created."""
    folder = library_dir()
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        folder = Path(fallback_dir)
    return folder / name


def refreshed_at(path: Path) -> Optional[str]:
    """The map's refresh date (ISO, UTC), "" if it has none, or None when
    the file is missing or damaged."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    return str(data.get("refreshed_at") or "")


def adopt_newest(target: Path, candidates: Iterable[Path]) -> bool:
    """Put the newest of ``candidates`` at ``target`` if it beats what is
    there. This is how a program's own older file moves into the library,
    how a newer map shipped with an update arrives, and how a damaged file
    heals. Never replaces a newer map with an older one."""
    target = Path(target)
    best, best_at = None, refreshed_at(target)
    for c in candidates:
        c = Path(c)
        if c == target:
            continue
        at = refreshed_at(c)
        if at is not None and (best_at is None or at > best_at):
            best, best_at = c, at
    if best is None:
        return False
    tmp = target.with_name("%s.%s.tmp" % (target.name, os.urandom(6).hex()))
    try:
        with refresh_lock(target.parent):
            tmp.write_bytes(best.read_bytes())
            os.replace(tmp, target)
        return True
    except (OSError, LibraryBusy):      # not now; the next start tries again
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


@contextmanager
def refresh_lock(folder: Optional[Path] = None):
    """Held for a whole refresh, across programs. Raises LibraryBusy at once
    if someone else has it. Windows drops the lock when its holder ends,
    however it ends, so a crash can't leave the library locked."""
    folder = Path(folder) if folder else library_dir()
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / LOCK_NAME, "a+b") as f:
        f.seek(0)
        try:
            _lock(f)
        except OSError:
            raise LibraryBusy("the ETF library is being refreshed by another "
                              "program or window") from None
        try:
            yield
        finally:
            f.seek(0)
            _unlock(f)


if os.name == "nt":
    import msvcrt

    def _lock(f):
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock(f):
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock(f):
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(f):
        fcntl.flock(f, fcntl.LOCK_UN)
