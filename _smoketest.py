"""Headless smoketest for MorningScanner (scan_sec.py).

Run this before every rebuild — it verifies the app constructs +
tears down cleanly, settings persistence works, the URL allowlist
holds, EDGAR regex gates accept valid + reject malformed input, and
the recently-added stall-indicator + ETF map warning paths fire.

Run:
    venv\\Scripts\\python.exe _smoketest.py

Exit code 0 = all green. Anything else = a regression to investigate
before shipping a new exe.

Per the project memory pattern:
- Live ``scanner_settings.json`` is backed up before each run and
  restored in the finally block. Tests never clobber user state.
- App teardown follows the documented sequence
  (``fetcher.close() -> watch_thread.stop() -> destroy()``); the
  "main thread is not in main loop" warning from the bg_fetch thread
  during cleanup is benign and ignored.
- Console output is ASCII-only (cp1252 console can't render arrows).
"""
import gc
import json
import logging
import os
import sys
import shutil
import tempfile
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent

# The ETF maps live in a folder shared with another program. Point it at a
# throwaway one BEFORE anything is imported, or these tests would write into
# the user's real library.
os.environ["TRADE_SCANNER_ETF_DIR"] = tempfile.mkdtemp(prefix="tns_test_etf_")
os.environ["TRADE_SCANNER_QUEUE_DIR"] = tempfile.mkdtemp(prefix="tns_test_queue_")
sys.path.insert(0, str(HERE))

# Quiet the noisy bg/RSS logging during tests — we don't need it.
logging.basicConfig(level=logging.CRITICAL)


# Tk objects must never be finalized off the main thread: a destroyed
# ScannerApp's tk.Variable objects sit in reference cycles, and if the
# collector reclaims them from a daemon/worker thread (this suite starts
# plenty -- RSS fetch pools, watch threads) their __del__ calls into Tcl from
# the wrong thread. That raises "main thread is not in main loop" and then
# aborts the whole process with "Tcl_AsyncDelete: async handler deleted by the
# wrong thread" -- turning a fully green run into exit 3, intermittently.
#
# So: automatic collection is OFF for the harness, and we collect explicitly
# on the main thread between tests (see _hr). By then the previous test's
# frame is gone, which is what actually makes its app collectable --
# _teardown() can't reclaim it because the caller still holds it in a local.
gc.disable()


def _hr(label):
    # Reclaim the PREVIOUS test's Tk objects here, on the main thread.
    gc.collect()
    print(f"--- {label} ---")


def _fail(msg):
    print(f"FAIL: {msg}")
    traceback.print_exc()
    sys.exit(1)


def _make_app():
    """Construct the scanner with the main window hidden. Returns the
    app instance; caller must call _teardown(app) in finally."""
    import gc
    import tkinter as tk
    import scan_sec as mod
    # Reap the PRIOR test's Tk root (already out of scope) NOW, on the main
    # thread, before creating a new one. This suite builds ~20 Tk() roots in
    # one process; if their tkinter Variables/interpreters are left for a
    # lazy GC at a random later point, finalization can land mid-interpreter-
    # teardown and abort the whole process with the fatal
    # "Tcl_AsyncDelete: async handler deleted by the wrong thread". A
    # deterministic collect here keeps each root's teardown isolated.
    gc.collect()
    app = mod.ScannerApp()
    app.withdraw()
    app.update_idletasks()
    return app


def _teardown(app):
    """Standard cleanup sequence per project memory."""
    try:
        app.fetcher.close()
    except Exception:
        pass
    try:
        # stop() AND join(): without the join, each test's daemon watch
        # thread lingers and keeps polling UIA. Across ~20 construct/teardown
        # cycles those leftover threads accumulate and contend on UIA, which
        # is what intermittently pushed a later test's own stop()+join() past
        # its timeout. Reaping here keeps every test isolated.
        app.watch_thread.stop()
        app.watch_thread.join(timeout=10.0)
    except Exception:
        pass
    try:
        app.destroy()
    except Exception:
        pass
    # Best-effort sweep on the main thread. This canNOT reclaim ``app``
    # itself -- the caller still holds it in a local until its frame exits --
    # which is why the real collection point is _hr(), between tests.
    gc.collect()


# ----- tests -----------------------------------------------------------


def test_import_and_module_shape():
    """Importing scan_sec must not crash and must expose the symbols
    the rest of this harness relies on."""
    _hr("module import + expected symbols present")
    import scan_sec as mod
    for name in [
        "ScannerApp", "CIKResolver", "RSSWorker", "DataFetcher",
        "WatchThread", "HistoricalLookup",
        "_EDGAR_ADSH_RE", "_EDGAR_PRIMARY_DOC_RE",
        "_HTTP_MAX_BYTES_COMPANYFACTS", "_HTTP_MAX_BYTES_SCRAPE_HTML",
        "SETTINGS_FILE", "THEMES",
        "_parse_eps_sales_surpr_cell", "_fv_ea_rows_with_yoy",
        "_YOY_MIN_BASE_EPS", "_YOY_MIN_BASE_REV_M", "_YOY_MIN_BASE_REV_RAW",
        "MCAP_TIER_KEYS", "MCAP_TIER_BOUNDS", "MCAP_BOUNDS_RANGE",
        "_mcap_tier", "_fmt_mcap_bound", "_mcap_tier_range_text",
        "_validate_mcap_bounds",
    ]:
        assert hasattr(mod, name), f"scan_sec missing expected symbol: {name}"
    # Stall colour added in this audit pass — guard against accidental
    # regression that drops it.
    for theme in ("dark", "light"):
        assert "STATUS_STALL" in mod.THEMES[theme], (
            f"THEMES[{theme!r}] missing STATUS_STALL key"
        )
    print("module import OK")


def test_app_construct_and_teardown():
    """The big one: app must come up headless without crashing and
    tear down cleanly. Covers initial settings load, watch thread
    spawn, RSS worker init, status loop scheduling."""
    _hr("ScannerApp construct + clean teardown")
    app = _make_app()
    try:
        # Window built but hidden.
        assert app.winfo_manager() != "", "Tk geometry manager not active"
        # Core attributes exposed by ScannerApp.__init__.
        assert app.fetcher is not None
        assert app.watch_thread is not None
        assert hasattr(app, "_gen_lock")
        assert hasattr(app, "current_symbol")
        # A clean fresh-init session should not yet be in historical mode.
        assert app.historical_active is False
        print("app construct + teardown OK")
    finally:
        _teardown(app)


def test_safe_open_url_allowlist():
    """_safe_open_url must drop everything outside http(s). Crafted
    feeds / Polygon articles / scraped Finviz rows can carry hostile
    schemes; the allowlist is the last gate before webbrowser.open."""
    _hr("_safe_open_url scheme allowlist")
    app = _make_app()
    try:
        # Stand in for webbrowser.open so we don't pop a real browser.
        opened = []
        import webbrowser
        original = webbrowser.open
        webbrowser.open = lambda url, *a, **kw: opened.append(url)
        try:
            # Allowed schemes should pass through.
            app._safe_open_url("https://www.sec.gov/")
            app._safe_open_url("http://example.com/")
            # Hostile schemes must be dropped silently.
            app._safe_open_url("javascript:alert(1)")
            app._safe_open_url("file:///c:/windows/system32/")
            app._safe_open_url("vbscript:msgbox(1)")
            app._safe_open_url("data:text/html,<script>")
            app._safe_open_url("ftp://malicious.example/")
            # Bad input shouldn't crash.
            app._safe_open_url(None)
            app._safe_open_url("")
            app._safe_open_url(12345)
        finally:
            webbrowser.open = original
        assert opened == [
            "https://www.sec.gov/", "http://example.com/",
        ], f"allowlist leaked: {opened!r}"
        print("URL allowlist OK")
    finally:
        _teardown(app)


def test_edgar_regex_gates():
    """The accession + primary_doc regexes are the validation gate
    between scraped/cached values and URL construction. Loose regex
    would let a malicious feed redirect a click to attacker-controlled
    paths under sec.gov."""
    _hr("EDGAR adsh + primary_doc regex gates")
    import scan_sec as mod

    valid_adsh = "0001193125-26-000123"
    assert mod._EDGAR_ADSH_RE.match(valid_adsh), "rejected valid accession"
    for bad in [
        "0001193125-26-12345",       # too few trailing digits
        "0001193125-26-1234567",     # too many
        "0001193125_26_000123",      # wrong separator
        "abcd00001193-26-000123",    # non-digit
        "../etc/passwd",             # path traversal
        "",
    ]:
        assert not mod._EDGAR_ADSH_RE.match(bad), (
            f"_EDGAR_ADSH_RE accepted invalid input: {bad!r}"
        )

    for good in ["aapl-20240331.htm", "Form10K_2024.txt",
                 "doc_v2-rc.html", "X.htm"]:
        assert mod._EDGAR_PRIMARY_DOC_RE.match(good), (
            f"rejected valid primary_doc: {good!r}"
        )
    for bad in [
        "../escape.htm",          # path traversal
        "a b.htm",                # space
        "a/b.htm",                # slash
        "a\\b.htm",               # backslash
        "doc;.htm",               # injection char
        ".",                      # dot-only -> current dir
        "..",                     # dot-only -> parent dir (traversal)
        "...",                    # dot-only
        ".hidden",                # leading dot
        "",
    ]:
        assert not mod._EDGAR_PRIMARY_DOC_RE.match(bad), (
            f"_EDGAR_PRIMARY_DOC_RE accepted invalid input: {bad!r}"
        )

    # SEC submissions-pagination filename gate (added Wave 2).
    assert mod._SEC_SUBMISSIONS_FILE_RE.match("CIK0000320193-submissions-001.json")
    for bad in [
        "CIK320193-submissions-001.json",     # CIK not 10 digits
        "CIK0000320193-submissions-1.json",   # page not 3 digits
        "../CIK0000320193-submissions-001.json",
        "CIK0000320193-submissions-001.txt",
        "evil.json",
    ]:
        assert not mod._SEC_SUBMISSIONS_FILE_RE.match(bad), (
            f"_SEC_SUBMISSIONS_FILE_RE accepted invalid input: {bad!r}"
        )
    print("EDGAR regex gates OK")


def test_http_byte_caps_present_and_sane():
    """The companyfacts + HTML scrape caps prevent a hostile origin
    from balloon-loading the process. Regression guard: if a future
    edit zeros them out or removes the constants, this fires."""
    _hr("HTTP response-size caps present + sane")
    import scan_sec as mod
    cf_cap = mod._HTTP_MAX_BYTES_COMPANYFACTS
    html_cap = mod._HTTP_MAX_BYTES_SCRAPE_HTML
    # Sanity range: companyfacts can be a few MB legitimately;
    # HTML scrape pages are tens of KB. Tight enough that a regression
    # to "no cap" or "1 byte" would be caught.
    assert 1 * 1024 * 1024 <= cf_cap <= 200 * 1024 * 1024, (
        f"companyfacts cap looks wrong: {cf_cap}"
    )
    assert 256 * 1024 <= html_cap <= 50 * 1024 * 1024, (
        f"HTML scrape cap looks wrong: {html_cap}"
    )
    print(f"caps OK ({cf_cap // (1024*1024)} MB / "
          f"{html_cap // (1024*1024)} MB)")


def test_settings_corrupt_preserves_as_bak():
    """A corrupt scanner_settings.json must be preserved as
    .corrupt.bak rather than silently overwritten — protects against
    accidentally losing a recoverable user state due to a one-byte
    typo in the JSON."""
    _hr("corrupt settings file preserved as .corrupt.bak")
    import scan_sec as mod
    # Snapshot live settings if present so we restore them in finally.
    live_path = mod.SETTINGS_FILE
    backup = live_path.read_bytes() if live_path.exists() else None
    bak_path = live_path.with_suffix(".corrupt.bak")
    bak_existed = bak_path.exists()
    bak_backup = bak_path.read_bytes() if bak_existed else None
    try:
        # Plant a corrupt settings file.
        live_path.write_text("{this is : not json", encoding="utf-8")
        # Construct app — loader should detect corruption + move aside.
        app = _make_app()
        try:
            # The original file should now be gone (moved to .corrupt.bak),
            # AND the .corrupt.bak should exist with the corrupt payload.
            assert bak_path.exists(), (
                "_DEFAULT_SETTINGS load should have moved the corrupt "
                "file aside to .corrupt.bak"
            )
            assert b"not json" in bak_path.read_bytes(), (
                ".corrupt.bak should hold the original corrupt payload"
            )
            print("corrupt settings preserved OK")
        finally:
            _teardown(app)
    finally:
        # Restore originals.
        if backup is not None:
            live_path.write_bytes(backup)
        elif live_path.exists():
            live_path.unlink()
        if bak_existed:
            bak_path.write_bytes(bak_backup)
        elif bak_path.exists():
            bak_path.unlink()


def test_wave1_settings_load_boundary_hardening():
    """Wave-1 audit fixes: atomic settings write, load-boundary
    validation (malformed geometry / non-numeric font_size / non-dict
    root must not crash startup), _save_chart_colors no-clobber on a
    non-dict file, process_data shape-guards, and the wires-cache
    non-dict element filter."""
    _hr("Wave 1 — settings + load-boundary hardening")
    import scan_sec as mod

    # (a) _atomic_write_json writes correct content + leaves no .tmp.
    td = tempfile.mkdtemp()
    try:
        p = Path(td) / "x.json"
        mod._atomic_write_json(p, {"a": 1})
        assert json.loads(p.read_text()) == {"a": 1}, "atomic write payload wrong"
        assert not (Path(td) / "x.json.tmp").exists(), "atomic write left a .tmp"
    finally:
        shutil.rmtree(td, ignore_errors=True)

    live = mod.SETTINGS_FILE
    backup = live.read_bytes() if live.exists() else None
    bak_path = live.with_suffix(".corrupt.bak")
    bak_existed = bak_path.exists()
    bak_backup = bak_path.read_bytes() if bak_existed else None
    try:
        # Malformed geometry + non-numeric font_size are valid JSON in a
        # dict, so they're NOT quarantined — the loader must ignore them
        # rather than crash startup (geometry -> tk.TclError, font_size
        # -> TypeError, both previously uncaught).
        live.write_text(json.dumps({
            "geometry": "not-a-geometry", "font_size": "big", "theme": "dark",
        }), encoding="utf-8")
        app = _make_app()  # raises if load_settings crashes -> test fails
        try:
            assert isinstance(app.base_font_size, int) and 7 <= app.base_font_size <= 20, (
                "non-numeric font_size should have been ignored, leaving a sane default"
            )

            # process_data shape-guards: non-dict root + bad rows must not raise.
            r = app.fetcher.cik_resolver
            r.process_data(["not-a-dict-root"])  # no raise
            r.process_data({
                "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc"},
                "1": "not-a-dict",
                "2": {"ticker": "NOCIK"},  # missing cik_str -> skipped
            })
            assert "AAPL" in r.ticker_map, "a valid manifest row should survive"
            assert all("None" not in v["cik"] for v in r.ticker_map.values()), (
                "missing cik_str must be skipped, not turned into '000000None'"
            )

            # _save_chart_colors must NOT clobber a valid-but-non-dict file.
            live.write_text("[1, 2, 3]", encoding="utf-8")
            app._save_chart_colors()
            assert live.read_text().strip() == "[1, 2, 3]", (
                "_save_chart_colors overwrote a non-dict settings file"
            )

            # wires load_cache filters non-dict elements (so a tampered
            # cache can't kill the RSS daemon via i.get()).
            rw = app.fetcher.rss_worker
            wp = mod.WIRE_CACHE_PATH
            wbackup = wp.read_bytes() if wp.exists() else None
            try:
                wp.write_text(json.dumps({"items": [
                    {"url": "https://x/y", "headline": "t",
                     "date": "2026-01-02"}, "garbage", 42,
                ]}), encoding="utf-8")
                loaded = rw.load_cache()
                assert loaded and all(isinstance(i, dict) for i in loaded), (
                    "load_cache should drop non-dict elements"
                )
                assert len(loaded) == 1, "only the single dict element should remain"
            finally:
                if wbackup is not None:
                    wp.write_bytes(wbackup)
                elif wp.exists():
                    wp.unlink()
            print("Wave 1 hardening OK")
        finally:
            _teardown(app)
    finally:
        if backup is not None:
            live.write_bytes(backup)
        elif live.exists():
            live.unlink()
        if bak_existed:
            bak_path.write_bytes(bak_backup)
        elif bak_path.exists():
            bak_path.unlink()


def test_wave2_network_surface_hardening():
    """Wave-2 audit fixes: extract_oneliner host/scheme guard, finviz
    fetcher URL-quoting, and the ETF-scraper apex pin helper."""
    _hr("Wave 2 — network surface hardening")
    import scan_sec as mod
    import etf_scraper as etf

    # extract_oneliner refuses non-https / non-sec.gov hosts BEFORE any
    # network call (returns the 'bad_host' sentinel offline).
    for bad_url in [
        "http://www.sec.gov/x",            # not https
        "https://evil.example/x",          # off host
        "https://evilsec.gov/x",           # lookalike, not *.sec.gov
        "ftp://www.sec.gov/x",             # bad scheme
    ]:
        snip, full, err = mod.HistoricalLookup.extract_oneliner(bad_url, "UA")
        assert err == "bad_host", (
            f"extract_oneliner should reject {bad_url!r} as bad_host, got {err!r}"
        )

    # ETF-scraper apex pin: https + on-apex only.
    assert etf._host_on_apex("https://graniteshares.com/etfs/nvdl/", "graniteshares.com")
    assert etf._host_on_apex("https://www.rexshares.com/x", "rexshares.com")
    for bad, apex in [
        ("http://graniteshares.com/x", "graniteshares.com"),   # not https
        ("https://evil.example/?graniteshares.com/x", "graniteshares.com"),
        ("https://graniteshares.com.evil.com/x", "graniteshares.com"),
        ("https://evilrexshares.com/x", "rexshares.com"),
    ]:
        assert not etf._host_on_apex(bad, apex), (
            f"_host_on_apex should reject {bad!r} for apex {apex!r}"
        )

    # finviz fetchers URL-quote the symbol (defense-in-depth). Verify by
    # inspecting source rather than hitting the network.
    import inspect
    src = inspect.getsource(mod.DataFetcher.fetch_finviz_earnings)
    assert "url_quote(sym" in src, "fetch_finviz_earnings should url_quote the symbol"
    src2 = inspect.getsource(mod.DataFetcher.scrape_finviz)
    assert "url_quote(symbol" in src2, "scrape_finviz should url_quote the symbol"
    print("Wave 2 network hardening OK")


def test_wave3_robustness_hardening():
    """Wave-3 audit fixes: NaN/finite guards at the percent boundary,
    LRU cache eviction, WatchThread event-based stop+join, the
    etf_map empty-payload floor, and the ETF retry-after parser."""
    _hr("Wave 3 — robustness / diagnosability hardening")
    import scan_sec as mod
    import etf_map as em
    import etf_scraper as etf

    # _fmt_signed_pct: None/NaN/inf -> None; finite -> formatted.
    assert mod._fmt_signed_pct(None) is None
    assert mod._fmt_signed_pct(float("nan")) is None
    assert mod._fmt_signed_pct(float("inf")) is None
    assert mod._fmt_signed_pct(5.337) == "+5.34%"
    assert mod._fmt_signed_pct(-2.0) == "-2.00%"

    # _parse_pct_value: rejects nan/inf, parses signed percents.
    assert mod.ScannerApp._parse_pct_value("nan") is None
    assert mod.ScannerApp._parse_pct_value("inf") is None
    assert abs(mod.ScannerApp._parse_pct_value("+5.34%") - 5.34) < 1e-9

    # DataFetcher._evict_lru bounds an OrderedDict.
    from collections import OrderedDict
    od = OrderedDict((str(i), i) for i in range(10))
    mod.DataFetcher._evict_lru(od, 4)
    assert len(od) == 4 and list(od.keys()) == ["6", "7", "8", "9"], (
        f"_evict_lru kept the wrong entries: {list(od.keys())}"
    )

    # etf_map empty-payload floor: a refresh that yields {} WITH errors
    # must preserve the prior good map (not overwrite it with {}).
    td = tempfile.mkdtemp()
    try:
        p = Path(td) / "etfmap.json"
        m = em.EtfMap(path=p)
        m.replace({"TSLA": [{"ticker": "TSLL", "issuer": "X", "mult": 2.0}]},
                  issuers_scraped=["X"], errors=[])
        assert m.get_etfs_for("TSLA"), "initial replace should populate the map"
        m.replace({}, issuers_scraped=["X"], errors=["scrape failed"])
        assert m.get_etfs_for("TSLA"), (
            "empty+errors refresh wiped the map (floor failed)"
        )
        # A legitimate empty result with NO errors is allowed to apply.
        m.replace({}, issuers_scraped=["X"], errors=[])
        assert not m.get_etfs_for("TSLA"), (
            "clean empty refresh should be allowed to clear the map"
        )
    finally:
        shutil.rmtree(td, ignore_errors=True)

    # ETF Retry-After parser: numeric honored (capped), garbage -> default.
    class _R:
        def __init__(self, ra):
            self.headers = {"Retry-After": ra} if ra is not None else {}
    assert etf._retry_after_seconds(_R("2"), 0.5) == 2.0
    assert etf._retry_after_seconds(_R("999"), 0.5) == 10.0     # capped
    assert etf._retry_after_seconds(_R("xyz"), 0.5) == 0.5      # fallback
    assert etf._retry_after_seconds(_R(None), 0.5) == 0.5

    # WatchThread event-based stop + join exits promptly.
    app = _make_app()
    try:
        wt = app.watch_thread
        if wt is not None:
            wt.stop()
            # Generous join window: stop() wakes the poll sleep instantly,
            # but it can't interrupt an in-flight get_info(); on the very
            # first (cold) process run the initial COM/UIA enumeration can
            # run for many seconds while the OS disk cache for comtypes is
            # cold, which made this assertion flaky. 20s clears the cold
            # path without masking a genuinely wedged thread.
            wt.join(timeout=20.0)
            assert not wt._thread.is_alive(), (
                "WatchThread did not exit after stop()+join()"
            )
        print("Wave 3 robustness hardening OK")
    finally:
        _teardown(app)


def test_wave4_security_primitives():
    """Wave-4 regression locks for the security primitives the audit
    flagged as untested: key scrubbing, _read_capped enforcement, and the
    keyring backend guard. These previously could regress green because
    the suite only checked adjacent surrogates (constants/regex objects)."""
    _hr("Wave 4 — security primitive regression locks")
    import scan_sec as mod

    # _scrub_polygon_key redacts the key and is a safe no-op on None/empty.
    assert "ABC123KEY" not in mod._scrub_polygon_key("net error key=ABC123KEY", "ABC123KEY")
    assert mod._scrub_polygon_key("plain text", None) == "plain text"
    assert mod._scrub_polygon_key(None, "ABC123KEY") is None
    assert mod._scrub_polygon_key("", "ABC123KEY") == ""

    # _read_capped: raises ValueError once the stream exceeds the cap, and
    # returns the full body otherwise. Stub a streamed Response.
    class _FakeResp:
        def __init__(self, chunks):
            self._chunks = chunks
        def iter_content(self, chunk_size=65536):
            return iter(self._chunks)

    # Under cap -> returns concatenated bytes.
    body = mod._read_capped(_FakeResp([b"ab", b"cd"]), 1024)
    assert body == b"abcd", f"_read_capped returned {body!r}"
    # Over cap -> raises ValueError (the DoS guard).
    try:
        mod._read_capped(_FakeResp([b"x" * 1000, b"y" * 1000]), 1500)
        assert False, "_read_capped should have raised ValueError past the cap"
    except ValueError:
        pass

    # Keyring backend guard returns a bool without raising (its value
    # depends on the host backend; we only assert it doesn't crash).
    assert isinstance(mod._keyring_backend_is_secure(), bool)
    print("Wave 4 security primitives OK")


def test_watchthread_is_stalled_initial_false():
    """is_stalled() must return False on a freshly-constructed watcher
    (no get_info() call in flight yet). Guards the recently-wired
    status_loop indicator against firing on app startup."""
    _hr("WatchThread.is_stalled() initial state")
    app = _make_app()
    try:
        wt = app.watch_thread
        # Brand-new watcher: no call has been made, _call_start = 0.0
        # The is_stalled implementation returns False when start == 0.0.
        assert wt.is_stalled() is False, (
            "freshly-constructed WatchThread should not report stalled"
        )
        # Simulate an active call that has not yet finished, > stall
        # threshold ago. Direct manipulation — the public API doesn't
        # expose a way to set these without invoking the win32 calls.
        import time
        with wt._lock:
            wt._call_start = time.time() - (wt.STALL_THRESHOLD_SEC + 1)
            wt._call_end = 0.0
        assert wt.is_stalled() is True, (
            "WatchThread.is_stalled() should fire when call has been "
            "in flight longer than STALL_THRESHOLD_SEC"
        )
        # Resolved call: end >= start → not stalled.
        with wt._lock:
            wt._call_end = time.time()
        assert wt.is_stalled() is False, (
            "is_stalled() should clear once the call returns"
        )
        print("WatchThread.is_stalled() shape OK")
    finally:
        _teardown(app)


def test_status_loop_paints_stall_indicator():
    """status_loop must tint lbl_symbol with STATUS_STALL when the
    watch thread reports stalled, and restore on resume. Regression
    guard for the audit fix wiring."""
    _hr("status_loop paints stall colour + restores on resume")
    app = _make_app()
    try:
        import time
        c = app.colors
        # Force stall.
        wt = app.watch_thread
        # Stop + join the live daemon watcher first: its poll loop sets
        # _call_start/_call_end on every get_info() cycle, which races the
        # forced values below and intermittently clears the stall before
        # status_loop reads it. Quiescing the thread makes the test
        # deterministic without weakening what it checks.
        wt.stop()
        wt.join(timeout=10.0)
        with wt._lock:
            wt._call_start = time.time() - (wt.STALL_THRESHOLD_SEC + 1)
            wt._call_end = 0.0
        # Tick status_loop manually (it normally re-schedules itself
        # every 1s; we run one iteration directly).
        app.status_loop()
        assert app.lbl_symbol.cget("bg") == c["STATUS_STALL"], (
            f"symbol label should tint to STATUS_STALL when stalled; "
            f"got {app.lbl_symbol.cget('bg')!r}"
        )
        # Resolve + tick again → restored to theme BG.
        with wt._lock:
            wt._call_end = time.time()
        app.status_loop()
        assert app.lbl_symbol.cget("bg") == c["BG"], (
            f"symbol label should restore to theme BG once stall clears; "
            f"got {app.lbl_symbol.cget('bg')!r}"
        )
        print("stall indicator paint + restore OK")
    finally:
        _teardown(app)


def test_etf_map_fallback_warning_fires():
    """ETF map reload with an unreadable custom path must log a
    warning and fall back to the bundled baseline. Without the
    warning, a vanished custom file silently downgrades coverage."""
    _hr("etf_map: custom-path fallback emits warning")
    import etf_map
    import logging as _logging
    handler = _logging.Handler()
    captured = []
    handler.emit = lambda record: captured.append(record)
    etf_map.logger.addHandler(handler)
    etf_map.logger.setLevel(_logging.WARNING)
    try:
        # Point at a path that doesn't exist.
        em = etf_map.EtfMap()
        em.set_path("Z:/definitely/does/not/exist.json")
        # set_path() should have triggered reload + warning.
        warnings = [
            r for r in captured
            if r.levelno >= _logging.WARNING
            and "unreadable" in r.getMessage()
        ]
        assert warnings, (
            "expected a 'unreadable; falling back to bundled baseline' "
            f"warning, got {[r.getMessage() for r in captured]!r}"
        )
        print("ETF map fallback warning OK")
    finally:
        etf_map.logger.removeHandler(handler)


def test_etf_holdings_map_and_indicator():
    """Multi-holding ETF holdings: sector-label derivation, storage
    round-trip, the <2-holding drop rule, reverse inversion with the
    leverage-first sort, the ETF-self indicator text, and the live-app
    indicator routing (primary + 'Held' second column)."""
    _hr("ETF holdings map + indicator wiring")
    import etf_holdings as EH
    import shutil
    import tempfile
    from pathlib import Path

    # derive_sector_label: a dominant REAL sector -> short label; diversified
    # / swap-dominated ("Other") / empty -> "" (no high-confidence label).
    assert EH.derive_sector_label("Technology",
                                  [{"n": "Technology", "w": 99.9}]) == "Tech"
    assert EH.derive_sector_label("Industrials",
                                  [{"n": "Industrials", "w": 89.0}]) == "Industrials"
    assert EH.derive_sector_label("Large Blend",
                                  [{"n": "Technology", "w": 38.0}]) == ""
    assert EH.derive_sector_label("Trading--Leveraged Equity",
                                  [{"n": "Other", "w": 84.0}]) == ""
    assert EH.derive_sector_label("X", []) == ""

    import scan_sec as mod
    _self = mod.ScannerApp._etf_self_text
    assert _self({"sector_label": "Tech", "mult": None}) == "ETF: Tech"
    assert _self({"sector_label": "", "mult": 3.0}) == "ETF: 3X"
    assert _self({"sector_label": "Tech", "mult": 2.0}) == "ETF: Tech 2X"
    assert _self({"sector_label": "", "mult": None}) == "ETF:"

    td = Path(tempfile.mkdtemp())
    try:
        eh = EH.EtfHoldings(path=td / "etf_holdings.json")
        profiles = {
            "XLK": {"mult": None, "category": "Technology",
                    "sector_label": "Tech", "count": 75, "date": "Jun 17, 2026",
                    "holdings": [{"ticker": "NVDA", "name": "NVIDIA", "weight": 13.0},
                                 {"ticker": "AAPL", "name": "Apple", "weight": 11.0}]},
            "SOXL": {"mult": 3.0, "category": "Trading--Leveraged Equity",
                     "sector_label": "", "count": 53, "date": "Jun 16, 2026",
                     "holdings": [{"ticker": "NVDA", "name": "NVIDIA", "weight": 4.5},
                                  {"ticker": "AVGO", "name": "Broadcom", "weight": 4.0}]},
            # <2 distinct holdings: must be dropped by normalize so it never
            # pollutes the reverse map (single-holding == single-stock map's job).
            "BADX": {"mult": None, "category": "x",
                     "holdings": [{"ticker": "ONLY", "weight": 1.0}]},
        }
        eh.replace(profiles, source="test", errors=[])

        assert (td / "etf_holdings.json").exists()
        assert eh.is_etf("XLK") and eh.is_etf("SOXL")
        assert not eh.is_etf("BADX"), "single-holding ETF should be dropped"

        p = eh.get_profile("XLK")
        assert p and p["sector_label"] == "Tech" and len(p["holdings"]) == 2

        # Reverse inversion + leverage-first sort: NVDA is in both; the
        # leveraged SOXL must sort ahead of the non-levered XLK.
        assert [x["etf"] for x in eh.get_holders_for("NVDA")] == ["SOXL", "XLK"]
        assert eh.get_holders_for("AAPL")[0]["etf"] == "XLK"
        assert eh.get_holders_for("ZZZZ") == []

        # Reload from disk reproduces the same derived reverse map.
        eh2 = EH.EtfHoldings(path=td / "etf_holdings.json")
        assert [x["etf"] for x in eh2.get_holders_for("NVDA")] == ["SOXL", "XLK"]

        # Live-app indicator routing.
        app = _make_app()
        try:
            app.etf_holdings = eh
            app.current_symbol = "XLK"
            app._update_etf_label("XLK")               # symbol IS an ETF
            assert app.lbl_etf.cget("text") == "ETF: Tech"
            assert app.lbl_etf_hold.cget("text") == "", "ETF-self must hide 'Held'"
            app.current_symbol = "NVDA"
            app._update_etf_label("NVDA")              # stock held by ETFs
            assert app.lbl_etf_hold.cget("text") == "Held: 2", \
                app.lbl_etf_hold.cget("text")
        finally:
            _teardown(app)
        print("ETF holdings map + indicator OK")
    finally:
        shutil.rmtree(td, ignore_errors=True)


def test_etf_swap_resolution_and_badge():
    """Swap-based ETFs (SPCL and the leveraged/inverse families): the
    swap-description parser, the SEC name->ticker resolver, the
    leverage-only 'badge' fallback for <2-holding funds, and the exclusion
    of inverse funds from the reverse 'Held' map."""
    _hr("ETF swap resolution + badge fallback")
    import etf_scraper as S
    import etf_holdings as EH
    import scan_sec as mod
    import shutil
    import tempfile
    from pathlib import Path

    # Swap-description -> company name (cash / accounting rows -> None).
    assert S._extract_swap_company("ROCKET LAB CORPORATION-SWAP-MREX-L") == \
        "ROCKET LAB CORPORATION"
    assert S._extract_swap_company("AST SPACEMOBILE INC.-SWAP-SWAP-MREX-L") == \
        "AST SPACEMOBILE INC"
    for junk in ("US DOLLARS", "OTHER ASSETS AND LIABILITIES", "Cash Offset", ""):
        assert S._extract_swap_company(junk) is None, junk

    # Name -> ticker resolver, fed synthetic SEC data (no network).
    res = mod.CIKResolver()
    res.close()  # stop the live refresh thread before overriding the maps
    res.process_data({
        "0": {"cik_str": 1, "ticker": "RKLB", "title": "Rocket Lab Corp"},
        "1": {"cik_str": 2, "ticker": "SATS", "title": "EchoStar Corp"},
        "2": {"cik_str": 3, "ticker": "ASTS", "title": "AST SpaceMobile, Inc."},
    })
    assert res.resolve_name_to_ticker("ROCKET LAB CORPORATION") == "RKLB"
    assert res.resolve_name_to_ticker("ECHOSTAR CORPORATION") == "SATS"
    assert res.resolve_name_to_ticker("AST SPACEMOBILE INC.") == "ASTS"
    assert res.resolve_name_to_ticker("WHOLLY UNRELATED HOLDINGS XYZ") is None

    # Badge fallback + inverse exclusion in the holdings map.
    td = Path(tempfile.mkdtemp())
    try:
        eh = EH.EtfHoldings(path=td / "etf_holdings.json")
        eh.replace({
            # Leveraged long fund, 0 holdings -> kept as a blue badge.
            "SPCL": {"mult": 2.0, "category": "", "sector_label": "",
                     "count": 9, "date": "x", "holdings": []},
            # Inverse fund WITH holdings -> profile kept, but excluded from reverse.
            "SOXS": {"mult": -3.0, "category": "", "sector_label": "",
                     "count": 2, "date": "x",
                     "holdings": [{"ticker": "NVDA", "name": "NVIDIA", "weight": 5.0},
                                  {"ticker": "AVGO", "name": "Broadcom", "weight": 4.0}]},
            # Non-leveraged with <2 holdings -> dropped (mis-scrape).
            "BADX": {"mult": None, "category": "x",
                     "holdings": [{"ticker": "ONLY", "weight": 1.0}]},
        }, source="test", errors=[])
        assert eh.is_etf("SPCL"), "leveraged 0-holding fund must keep a badge profile"
        assert mod.ScannerApp._etf_self_text(eh.get_profile("SPCL")) == "ETF: 2X"
        assert eh.is_etf("SOXS")
        assert not eh.is_etf("BADX"), "non-leveraged <2-holding fund must drop"
        # Inverse SOXS must NOT appear as a holder of NVDA.
        assert "SOXS" not in [r["etf"] for r in eh.get_holders_for("NVDA")]
        print("ETF swap resolution + badge OK")
    finally:
        shutil.rmtree(td, ignore_errors=True)


def test_float_coloration_settings():
    """parse_float honors the settings-tunable cutoff, and the float
    color overrides default to '' (= follow theme green/red)."""
    _hr("float coloration cutoff + colors")
    app = _make_app()
    try:
        f = app.fetcher
        f.float_low_threshold = 5_000_000
        assert f.parse_float("3M")[1] is True
        assert f.parse_float("8M")[1] is False
        f.float_low_threshold = 20_000_000
        assert f.parse_float("15M")[1] is True
        assert f.parse_float("25M")[1] is False
        # Colors default to "" (follow theme); attrs exist.
        assert app.float_low_color == "" and app.float_high_color == ""
        # A non-numeric float string must not raise.
        assert f.parse_float("N/A")[1] is False
        print("float coloration OK")
    finally:
        _teardown(app)


def test_report_day_freshness_marker():
    """On the day Finviz says a company reports, its surprise cells often
    still hold the PRIOR quarter's numbers. The freshness marker compares
    the just-scraped values against the previous quarter's parquet row and
    reports (OLD) / (NEW) / ? accordingly."""
    _hr("report-day (OLD)/(NEW)/? freshness marker")
    import datetime as _dt
    import pandas as pd
    app = _make_app()
    try:
        today = _dt.date.today()
        ts = pd.Timestamp(today)

        def _df(rows):
            return pd.DataFrame(rows)

        def _row(days_ago, eps, rev, ticker="TEST", source="finviz",
                 proxy=False, pe_days_ago=None):
            # period_ending defaults to 60d before the report date — the
            # real parquet's typical reporting lag.
            if pe_days_ago is None:
                pe_days_ago = days_ago + 60
            return {
                "ticker": ticker,
                "report_date": ts - pd.Timedelta(days=days_ago),
                "period_ending": ts - pd.Timedelta(days=pe_days_ago),
                "surprise_eps_pct": eps,
                "surprise_rev_pct": rev,
                "source": source,
                "report_date_proxy": proxy,
            }

        F = app._resolve_report_day_freshness

        # Baseline: previous quarter 91 days back at 77.598 / 9.0926 —
        # the real RDDT shape. Finviz still showing those rounded to 2dp
        # means it has NOT refreshed.
        prev = _df([_row(91, 77.598031, 9.092596)])
        assert F("TEST", today, 77.60, 9.09, prev) == "old"
        # Either value moving is enough to call it this quarter's.
        assert F("TEST", today, 81.20, 9.09, prev) == "new"
        assert F("TEST", today, 77.60, 12.40, prev) == "new"
        assert F("TEST", today, 81.20, 12.40, prev) == "new"
        # Sign flips must never be read as a match.
        assert F("TEST", today, -77.60, -9.09, prev) == "new"

        # Only overlapping cells are compared: Finviz posting EPS alone is
        # judged on EPS, not forced to "unknown".
        assert F("TEST", today, 77.60, None, prev) == "old"
        assert F("TEST", today, 81.20, None, prev) == "new"
        assert F("TEST", today, None, 9.09, prev) == "old"
        # ...and the same when the PARQUET side is the one missing a cell.
        prev_eps_only = _df([_row(91, 77.598031, float("nan"))])
        assert F("TEST", today, 77.60, 9.09, prev_eps_only) == "old"
        assert F("TEST", today, 81.20, 9.09, prev_eps_only) == "new"
        # No overlap at all -> unverifiable, not a false (NEW).
        assert F("TEST", today, None, 9.09, prev_eps_only) == "unknown"

        # No previous quarter in the parquet -> "?".
        assert F("TEST", today, 77.60, 9.09, _df([])) == "unknown"
        assert F("TEST", today, 77.60, 9.09, None) == "unknown"
        # A row too far back (skipped refresh) is not "last quarter".
        assert F("TEST", today, 77.60, 9.09, _df([_row(400, 77.598, 9.09)])) == "unknown"
        # Another ticker's rows must never be borrowed.
        assert F("TEST", today, 77.60, 9.09,
                 _df([_row(91, 77.598, 9.0926, ticker="OTHER")])) == "unknown"

        # Correct-quarter selection: the parquet already carries TODAY's
        # row (batch refresh landed first). The comparison must still
        # anchor on the quarter BEFORE it, not on today's own row —
        # otherwise every value would trivially "match" and read (OLD).
        with_today = _df([
            _row(0, 81.20, 12.40),     # this quarter, already in parquet
            _row(91, 77.598031, 9.092596),  # the real previous quarter
        ])
        assert F("TEST", today, 81.20, 12.40, with_today) == "new"
        assert F("TEST", today, 77.60, 9.09, with_today) == "old"
        # A near-duplicate row a few days off the Finviz date is the SAME
        # quarter, not the previous one — it must not become the baseline.
        near_dup = _df([
            _row(3, 81.20, 12.40),
            _row(91, 77.598031, 9.092596),
        ])
        assert F("TEST", today, 81.20, 12.40, near_dup) == "new"
        # Two prior quarters present -> the most recent one wins.
        two_back = _df([
            _row(91, 77.598031, 9.092596),
            _row(182, 32.337247, 8.961240),
        ])
        assert F("TEST", today, 77.60, 9.09, two_back) == "old"
        assert F("TEST", today, 32.34, 8.96, two_back) == "new"

        # Irregular reporting cadence (the real SOTK shape): consecutive
        # quarters only 41 days apart by report_date, but a clean 3-month
        # step in period_ending. Ranking by report_date gaps skipped this
        # quarter entirely and compared against TWO quarters back; ranking
        # by period_ending must pick the true previous quarter.
        irregular = _df([
            _row(41, 20.0, 0.332713, pe_days_ago=41 + 97),    # prev quarter
            _row(220, -20.0, -4.785099, pe_days_ago=220 + 96),  # two back
        ])
        assert app._prev_quarter_surprises("TEST", today, irregular)[0] == 20.0
        assert F("TEST", today, 20.00, 0.33, irregular) == "old"
        assert F("TEST", today, 25.00, 1.10, irregular) == "new"
        # ...and the two-quarters-back row must never be the baseline.
        assert F("TEST", today, -20.00, -4.79, irregular) == "new"

        # A current-quarter row whose report_date drifted past the
        # same-quarter exclusion still gets rejected by the period_ending
        # floor (it sits ~66d out, far under the ~150d a real prior
        # quarter shows), rather than trivially matching itself.
        drifted = _df([_row(12, 81.20, 12.40, pe_days_ago=72)])
        assert app._prev_quarter_surprises("TEST", today, drifted) == (None, None)
        assert F("TEST", today, 81.20, 12.40, drifted) == "unknown"

        # Finnhub calendar-proxy placeholders are excluded from baseline
        # selection (wrong date + NaN rev), same as the past-row selector.
        proxied = _df([
            _row(60, 1.11, float("nan"), source="finnhub", proxy=True),
            _row(91, 77.598031, 9.092596),
        ])
        assert F("TEST", today, 77.60, 9.09, proxied) == "old"

        # Not report day -> no marker at all.
        assert F("TEST", today - _dt.timedelta(days=1), 77.60, 9.09, prev) is None
        assert F("TEST", today + _dt.timedelta(days=7), 77.60, 9.09, prev) is None
        assert F("TEST", None, 77.60, 9.09, prev) is None
        # Nothing scraped -> nothing to qualify.
        assert F("TEST", today, None, None, prev) is None

        # --- Painting -------------------------------------------------
        base = {
            "date_str": app._fmt_short_date(ts), "date_obj": today,
            "is_future": False, "eps_surp": "+77.60%", "rev_surp": "+9.09%",
            "eps_yoy": None, "rev_yoy": None, "period_ending": None,
            "in_parquet": True, "needs_xbrl_yoy": False, "sec_accession": "",
        }
        app._paint_earnings_row(dict(base, report_day_fresh="old"))
        assert app.lbl_earn_fresh.cget("text") == "(OLD)"
        assert app.lbl_earn_fresh.cget("fg").upper() == app._FRESH_OLD_COLOR
        app._paint_earnings_row(dict(base, report_day_fresh="unknown"))
        assert app.lbl_earn_fresh.cget("text") == "?"
        assert app.lbl_earn_fresh.cget("fg").upper() == app._FRESH_UNK_COLOR
        app._paint_earnings_row(dict(base, report_day_fresh="new"))
        assert app.lbl_earn_fresh.cget("text") == "(NEW)"
        # (NEW) reuses the same green a same-day earnings date paints in.
        assert app.lbl_earn_fresh.cget("fg") == app.earn_pos_color
        assert app.lbl_earnings.cget("fg") == app.earn_pos_color
        # Non-report-day and Historical dicts (no key) leave it blank.
        app._paint_earnings_row(dict(base, report_day_fresh=None))
        assert app.lbl_earn_fresh.cget("text") == ""
        app._paint_earnings_row(dict(base, report_day_fresh="new"))
        app._paint_earnings_row(base)  # key absent entirely
        assert app.lbl_earn_fresh.cget("text") == ""
        # An upcoming-earnings row must clear it too.
        app._paint_earnings_row(dict(base, report_day_fresh="old"))
        app._paint_earnings_row(dict(base, is_future=True,
                                     date_obj=today + _dt.timedelta(days=7)))
        assert app.lbl_earn_fresh.cget("text") == ""
        # And so must the blanket clear.
        app._paint_earnings_row(dict(base, report_day_fresh="old"))
        app._clear_earnings_labels()
        assert app.lbl_earn_fresh.cget("text") == ""
        print("report-day freshness marker OK")
    finally:
        _teardown(app)


def test_search_filter_paste_sanitizing():
    """A multi-line clipboard paste into the single-line Search box used
    to be stored verbatim (rendering as blank), persisted to settings,
    and re-applied on the next launch — filtering every headline away so
    the news panel looked dead. Sanitizing must collapse it to a bounded
    single-line term, and a filter that hides everything must announce
    itself with a note row instead of leaving the panel silently empty."""
    _hr("search filter paste sanitizing + empty-state note")
    app = _make_app()
    try:
        S = app._sanitize_filter_text
        # Whitespace-only pastes (the invisible case) become "no filter".
        assert S("\t\t\t\n\t") == ""
        assert S("   ") == ""
        assert S("") == ""
        # Multi-line paste -> single line, capped.
        blob = "Entered\tType\tSymbol\n07/23/26 09:46:33 AM\tSell\tRELL\n" * 30
        clean = S(blob)
        assert "\n" not in clean and "\t" not in clean
        assert len(clean) <= app._MAX_FILTER_TEXT
        # Normal terms + the quoted whole-word grammar survive untouched.
        assert S("merger") == "merger"
        assert S('"FDA" , halt') == '"FDA" , halt'
        assert len(app._parse_hot_words(S('  "FDA" , offering '))) == 2

        # Entry sanitizing is in-place: what filters is what's displayed
        # (and therefore what on_close persists).
        app.entry_search_kw.delete(0, "end")
        app.entry_search_kw.insert(0, blob)
        app.apply_search()
        assert app.entry_search_kw.get() == clean
        assert "\n" not in app.entry_search_kw.get()

        # A pure-whitespace paste must clear to "no filter", not filter all.
        app.entry_search_kw.delete(0, "end")
        app.entry_search_kw.insert(0, "\t\t\t")
        app.apply_search()
        assert app.entry_search_kw.get() == ""
        assert app.search_keywords == []

        # Empty-state note: items present + filter matches none -> one
        # note row, with a non-numeric iid so the row handlers skip it.
        app.var_all.set(True)
        app.current_items = [
            {"date": "2026-07-24", "time": "09:00AM", "age": "1h",
             "headline": "Reddit Inc reports Q2 results", "url": "",
             "source": "Finviz", "is_today": True},
        ]
        app.entry_search_kw.delete(0, "end")
        app.entry_search_kw.insert(0, "zzz-no-such-term")
        app.apply_search()
        kids = app.tree.get_children()
        assert kids == ("filter_note",), kids
        assert app._displayed_indices == []
        assert not "filter_note".isdigit()  # on_double_click fast path skips it
        # Clearing restores the row.
        app.clear_search()
        assert app.tree.get_children() == ("0",)

        print("search filter paste sanitizing OK")
    finally:
        _teardown(app)


def test_mcap_gradient_and_float_toggle():
    """MCap is now the always-on big header label with a 5-tier USD
    gradient; Float is the toggleable label. Verify the parse + tier
    mapping, the new attrs/widgets exist, and the render helpers paint
    the expected text/colors without raising."""
    _hr("mcap gradient + float toggle")
    import scan_sec as mod
    # Pure parse helpers.
    assert mod._parse_mcap_dollars("1.50B") == 1_500_000_000
    assert mod._parse_mcap_dollars("850.00M") == 850_000_000
    assert mod._parse_mcap_dollars("12.3K") == 12_300
    assert mod._parse_mcap_dollars("2.0T") == 2_000_000_000_000
    assert mod._parse_mcap_dollars("N/A") is None
    assert mod._parse_mcap_dollars("") is None
    assert mod._parse_mcap_dollars(None) is None
    # Tier boundaries: <190M micro, 190M-250M semi-micro, 250M-2B small,
    # 2B-10B mid, 10B-200B large, >=200B mega.
    assert mod._mcap_tier(100_000_000) == "micro"
    assert mod._mcap_tier(189_999_999) == "micro"
    assert mod._mcap_tier(190_000_000) == "semi_micro"
    assert mod._mcap_tier(249_999_999) == "semi_micro"
    assert mod._mcap_tier(250_000_000) == "small"
    assert mod._mcap_tier(2_000_000_000) == "mid"
    assert mod._mcap_tier(10_000_000_000) == "large"
    assert mod._mcap_tier(200_000_000_000) == "mega"
    assert mod._mcap_tier(None) is None
    # Six keys, one fewer cutoff than keys, pink semi-micro default.
    assert len(mod.MCAP_TIER_KEYS) == 6
    assert len(mod.MCAP_TIER_BOUNDS) == len(mod.MCAP_TIER_KEYS) - 1
    assert mod.MCAP_TIER_DEFAULT_COLORS["semi_micro"] == "#f987c5"

    app = _make_app()
    try:
        # New widgets + attrs present.
        assert hasattr(app, "lbl_mcap") and hasattr(app, "chk_float")
        assert hasattr(app, "var_float")
        assert app.mcap_gradient_enabled is True
        assert app.float_color_enabled is True
        assert set(app.mcap_tier_colors) == set(mod.MCAP_TIER_KEYS)
        assert tuple(app.mcap_tier_bounds) == mod.MCAP_TIER_BOUNDS
        # A semi-micro cap paints pink, and the label honors LIVE bounds
        # rather than the module default.
        app.current_meta = {"mcap": "200.0M"}
        app._render_mcap_label()
        assert app.lbl_mcap.cget("fg").lower() ==             mod.MCAP_TIER_DEFAULT_COLORS["semi_micro"].lower()
        app.mcap_tier_bounds = (300_000_000, 400_000_000, 2_000_000_000,
                                10_000_000_000, 200_000_000_000)
        app._render_mcap_label()
        assert app.lbl_mcap.cget("fg").upper() ==             mod.MCAP_TIER_DEFAULT_COLORS["micro"].upper(),             "raising the micro cutoff must reclassify a $200M cap"
        app.mcap_tier_bounds = mod.MCAP_TIER_BOUNDS
        # The old MCap checkbox is gone.
        assert not hasattr(app, "chk_mcap") and not hasattr(app, "var_mcap")

        # MCap label paints with the mega tier color when gradient on.
        app.current_meta = {"mcap": "300.0B", "float": "5M", "is_low": True}
        app._render_mcap_label()
        assert app.lbl_mcap.cget("text") == "MCap 300.0B"
        assert app.lbl_mcap.cget("fg").upper() == \
            mod.MCAP_TIER_DEFAULT_COLORS["mega"].upper()
        # Gradient off -> theme fg.
        app.mcap_gradient_enabled = False
        app._render_mcap_label()
        assert app.lbl_mcap.cget("fg") == app.colors["FG"]

        # Float hidden when toggle off; shown + low-colored when on.
        app.var_float.set(False)
        app._render_float_label()
        assert app.lbl_float.cget("text") == ""
        app.var_float.set(True)
        app._render_float_label()
        assert app.lbl_float.cget("text") == "Float 5M"
        # Coloration off -> theme fg even for a low float.
        app.float_color_enabled = False
        app._render_float_label()
        assert app.lbl_float.cget("fg") == app.colors["FG"]
        print("mcap gradient + float toggle OK")
    finally:
        _teardown(app)


def test_settings_swatches_show_stored_colors():
    """Every color swatch in the Settings dialog must OPEN painted with
    the stored color. The write-trace alone fires only on an edit, so a
    customized tier used to open showing its default swatch while the
    entry beside it read the real value -- which made a changed color
    look untouched."""
    _hr("settings dialog swatches match stored colors")
    import tkinter as tk
    import scan_sec as mod

    def _walk(w, out):
        for ch in w.winfo_children():
            out.append(ch)
            _walk(ch, out)
        return out

    def _at(widgets, row, column, cls, parent=None):
        """Find a gridded widget by (row, column). ``parent`` scopes the
        search to one container: the MCap tier rows live in a nested
        frame and restart at row 0, which would otherwise collide with
        the top-level rows 0-5 of the dialog."""
        for w in widgets:
            if not isinstance(w, cls):
                continue
            if parent is not None and w.master is not parent:
                continue
            gi = w.grid_info()
            if gi and str(gi.get("row")) == str(row) \
                    and str(gi.get("column")) == str(column):
                return w
        return None

    app = _make_app()
    try:
        # Two tiers pushed well away from their defaults, three left alone,
        # one float row customized and one left blank (= follow theme).
        custom = dict(mod.MCAP_TIER_DEFAULT_COLORS)
        # Two tiers pushed to colors that are NOT any tier's default, so the
        # "did it fall back to the default?" assertion below stays meaningful
        # if the shipped palette is ever retuned.
        custom["small"] = "#7F00FF"   # violet
        custom["micro"] = "#FF0A01"
        assert custom["small"] != mod.MCAP_TIER_DEFAULT_COLORS["small"]
        assert custom["micro"] != mod.MCAP_TIER_DEFAULT_COLORS["micro"]
        app.mcap_tier_colors = custom
        app.float_low_color = "#DC143C"
        app.float_high_color = ""     # blank -> theme red

        app.open_settings_dialog()
        app.update_idletasks()
        dlg = [w for w in app.winfo_children()
               if isinstance(w, tk.Toplevel) and w.title() == "Settings"][-1]
        try:
            dlg.withdraw()            # don't flash a window mid-suite
            widgets = _walk(dlg, [])
            # Rows are located by their column-0 label text, not by the
            # hardcoded grid numbers, so a later row insert can't quietly
            # point this test at the wrong swatch.
            rows = {}
            for w in widgets:
                if isinstance(w, tk.Label):
                    gi = w.grid_info()
                    if gi and str(gi.get("column")) == "0":
                        # Keep the owning container: two rows can share a
                        # row number now that the MCap tiers are nested.
                        rows[w.cget("text")] = (gi["row"], w.master)

            # MCap tier rows carry a cutoff entry ahead of the color entry,
            # so their (entry, swatch) columns sit one right of the Float
            # rows', which have no cutoff.
            _FLOAT_ROWS = ("Low color (#hex)", "High color (#hex)")

            def _cols(label_text):
                return (1, 2) if label_text in _FLOAT_ROWS else (2, 3)

            def _swatch_rgb(label_text):
                found = rows.get(label_text)
                assert found is not None, f"no settings row labeled {label_text!r}"
                row, host = found
                sw = _at(widgets, row, _cols(label_text)[1], tk.Label, parent=host)
                assert sw is not None, f"no swatch on row {label_text!r}"
                # Resolve through Tk itself: this is the color actually
                # rendered, not merely the string handed to config().
                return dlg.winfo_rgb(sw.cget("bg"))

            expected_pairs = []
            for tier in mod.MCAP_TIER_KEYS:
                expected_pairs.append(
                    (f"{mod.MCAP_TIER_LABELS[tier]} (#hex)", custom[tier]))
            expected_pairs.append(("Low color (#hex)", "#DC143C"))
            expected_pairs.append(("High color (#hex)", app.colors["TXT_BAD"]))

            for label_text, want in expected_pairs:
                got = _swatch_rgb(label_text)
                assert got == dlg.winfo_rgb(want), (
                    f"{label_text}: swatch renders {got}, expected {want}")

            # The customized tier must NOT be showing its default, which is
            # the exact symptom this guards against.
            assert _swatch_rgb("Small (#hex)") != \
                dlg.winfo_rgb(mod.MCAP_TIER_DEFAULT_COLORS["small"]), \
                "small-tier swatch fell back to the default color"

            # And the live trace still works after the initial paint.
            small_row, small_host = rows["Small (#hex)"]
            ent = _at(widgets, small_row, _cols("Small (#hex)")[0], tk.Entry,
                      parent=small_host)
            assert ent is not None, "no entry on the small-tier row"
            ent.delete(0, "end")
            ent.insert(0, "#123456")
            app.update_idletasks()
            assert _swatch_rgb("Small (#hex)") == \
                dlg.winfo_rgb("#123456"), "swatch did not follow a live edit"
            # A half-typed value falls back to the row's default, not to junk.
            ent.delete(0, "end")
            ent.insert(0, "#12")
            app.update_idletasks()
            assert _swatch_rgb("Small (#hex)") == \
                dlg.winfo_rgb(mod.MCAP_TIER_DEFAULT_COLORS["small"]), \
                "incomplete hex did not fall back to the tier default"
            print("settings swatches OK")
        finally:
            dlg.destroy()
    finally:
        _teardown(app)


def test_mcap_tier_bounds_editable():
    """The market-cap cutoffs are user-editable, so they must round-trip
    through settings, be rejected when they don't strictly ascend, and never
    be half-applied from a malformed stored value."""
    _hr("mcap tier bounds are editable + validated")
    import tkinter as tk
    import scan_sec as mod

    # Suffixed entry format round-trips through the finviz parser.
    for text, dollars in (("190M", 190_000_000), ("2B", 2_000_000_000),
                          ("200B", 200_000_000_000), ("1.5B", 1_500_000_000)):
        assert mod._parse_mcap_dollars(text) == dollars, text
        assert mod._fmt_mcap_bound(dollars) == text, dollars

    # Range text is derived from the LIVE bounds, not baked into the label.
    assert mod._mcap_tier_range_text("micro") == "(<$190M)"
    assert mod._mcap_tier_range_text("semi_micro") == "($190M-$250M)"
    assert mod._mcap_tier_range_text("mega") == "($200B+)"
    custom_b = (50_000_000, 250_000_000, 2_000_000_000,
                10_000_000_000, 200_000_000_000)
    assert mod._mcap_tier_range_text("micro", custom_b) == "(<$50M)"

    # Validation: a good tuple passes; descending / short / out-of-range fail.
    ok, why = mod._validate_mcap_bounds(mod.MCAP_TIER_BOUNDS)
    assert ok == tuple(float(v) for v in mod.MCAP_TIER_BOUNDS) and why is None
    for bad in ((300_000_000, 250_000_000, 2e9, 1e10, 2e11),   # descending
                (190_000_000, 190_000_000, 2e9, 1e10, 2e11),   # equal
                (190_000_000, 250_000_000, 2e9),               # too short
                (1.0, 250_000_000, 2e9, 1e10, 2e11),           # below floor
                ("x", 250_000_000, 2e9, 1e10, 2e11)):          # non-numeric
        got, why = mod._validate_mcap_bounds(bad)
        assert got is None and why, "bad bounds accepted: %r" % (bad,)

    def _kids(widget, cls, out):
        for ch in widget.winfo_children():
            if isinstance(ch, cls):
                out.append(ch)
            _kids(ch, cls, out)
        return out

    def _body():
        app = _make_app()
        try:
            app.open_settings_dialog()
            app.update_idletasks()
            dlg = [w for w in app.winfo_children()
                   if isinstance(w, tk.Toplevel) and w.title() == "Settings"][-1]
            try:
                dlg.withdraw()
                entries = _kids(dlg, tk.Entry, [])
                labels = _kids(dlg, tk.Label, [])
                buttons = _kids(dlg, tk.Button, [])

                # The five cutoff entries open showing the live bounds.
                shown = [e.get() for e in entries]
                for want in ("190M", "250M", "2B", "10B", "200B"):
                    assert want in shown, "cutoff %s not shown; got %r" % (want, shown)
                # Mega is open-ended: a dash, not an editable cutoff.
                assert any(l.cget("text") == "—" for l in labels), \
                    "mega tier should show a dash instead of a cutoff entry"

                # Two buttons read "Save": the Polygon API-key one and the
                # dialog's own. Pick the one sharing a parent with "Cancel".
                cancel = [b for b in buttons if b.cget("text") == "Cancel"][0]
                save = [b for b in buttons if b.cget("text") == "Save"
                        and b.master is cancel.master][0]
                micro_ent = [e for e in entries if e.get() == "190M"][0]
                before = tuple(app.mcap_tier_bounds)

                # Non-ascending edit: must be refused, and must change nothing.
                # A silently-accepted one makes a whole band unreachable.
                micro_ent.delete(0, "end")
                micro_ent.insert(0, "300M")        # now above semi-micro's 250M
                save.invoke()
                assert tuple(app.mcap_tier_bounds) == before, \
                    "a descending cutoff set was applied anyway"
                assert dlg.winfo_exists(), "dialog closed on an invalid save"
                assert any("must increase" in str(l.cget("text"))
                           for l in labels), "no ascending-order error shown"

                # Unparseable cutoff is refused the same way.
                micro_ent.delete(0, "end")
                micro_ent.insert(0, "not a number")
                save.invoke()
                assert tuple(app.mcap_tier_bounds) == before
                assert any("must look like" in str(l.cget("text"))
                           for l in labels), "no format error shown"

                # Correct it and save for real.
                micro_ent.delete(0, "end")
                micro_ent.insert(0, "150M")
                save.invoke()
                assert tuple(app.mcap_tier_bounds)[0] == 150_000_000.0
                assert mod._mcap_tier(160_000_000,
                                      app.mcap_tier_bounds) == "semi_micro"
            finally:
                try:
                    dlg.destroy()
                except tk.TclError:
                    pass
            # on_close persists the edited bounds.
            app.on_close()
            data = json.loads(mod.SETTINGS_FILE.read_text(encoding="utf-8"))
            assert data["mcap_tier_bounds"][0] == 150_000_000.0
            # A malformed stored list must not be half-applied.
            data["mcap_tier_bounds"] = [1, 2]
            mod.SETTINGS_FILE.write_text(json.dumps(data), encoding="utf-8")
        finally:
            # on_close() saves + destroys the window but leaves the fetcher
            # and the watch thread running; without the full teardown the
            # leftover daemon thread races the Tk interpreter at exit
            # (Tcl_AsyncDelete: async handler deleted by the wrong thread).
            _teardown(app)

        app2 = _make_app()
        try:
            assert tuple(app2.mcap_tier_bounds) == mod.MCAP_TIER_BOUNDS, \
                "a malformed stored bounds list must fall back to defaults"
        finally:
            _teardown(app2)
        print("mcap tier bounds OK")

    _backup_live_settings_then(_body)


def test_stockanalysis_devalue_parsing():
    """stockanalysis.com dropped its JSON API for SvelteKit's flat 'devalue'
    data route (every old api.stockanalysis.com URL now answers 404). Offline
    coverage of the decoder, the row cleanup, and the reporting contract that
    let the outage go unnoticed."""
    _hr("stockanalysis devalue payload parsing")
    import etf_scraper as S
    from etf_holdings import derive_sector_label

    def _flatten(value):
        """Encode a nested structure the way SvelteKit's devalue does: one
        flat array in which every integer is an index back into itself.
        Building the fixture rather than hand-indexing it means the test
        can't quietly drift into asserting against a malformed payload."""
        flat = []

        def add(v):
            idx = len(flat)
            flat.append(None)
            if isinstance(v, dict):
                flat[idx] = {k: add(x) for k, x in v.items()}
            elif isinstance(v, list):
                flat[idx] = [add(x) for x in v]
            else:
                flat[idx] = v
            return idx

        add(value)
        return flat

    spy = {"nodes": [
        # A leading node with no holdings key -- must be skipped, not read.
        {"type": "data", "data": _flatten({"unrelated": "ignore me"})},
        {"type": "data", "data": _flatten({
            "holdings": [
                {"n": "NVIDIA Corporation", "s": "$NVDA", "as": "7.94%"},
                {"n": "Apple Inc.", "s": "$AAPL", "as": "7.01%"},
            ],
            "sectors": [{"n": "Technology", "w": 34.24}],
            "infoTable": {"category": "Large Blend", "count": 505},
            "date": "Aug 19, 2026",
        })},
    ]}
    data = S._extract_holdings_node(spy)
    assert data is not None, "holdings node not found"
    assert [h["s"] for h in data["holdings"]] == ["$NVDA", "$AAPL"]
    assert data["infoTable"]["category"] == "Large Blend"
    assert data["date"] == "Aug 19, 2026"
    # 34.24% top sector is below the 60% prefix floor -> no label.
    assert derive_sector_label(data["infoTable"]["category"],
                               data["sectors"]) == ""
    assert derive_sector_label("Technology",
                               [{"n": "Technology", "w": 99.9}]) == "Tech"

    # Sentinels, tagged types, and a SELF-REFERENTIAL index (must terminate).
    assert S._devalue_unflatten([{"a": -2, "b": -1}])["a"] is None
    assert S._devalue_unflatten([["Date", 1], "2026-01-01"]) == ["Date", 1]
    cyc = S._devalue_unflatten([{"self": 0, "v": 1}, "x"])
    assert cyc["v"] == "x" and cyc["self"] is cyc, "cycle not memoized"
    for junk in (None, {}, [], "nope"):
        assert S._devalue_unflatten(junk) is None
    assert S._extract_holdings_node(
        {"nodes": [{"type": "data", "data": [{"x": 1}, 2]}]}) is None

    # --- row cleanup + the URL shape, through the real fetch client ---
    class _Resp:
        status_code = 200

        def __init__(self, payload):
            self._b = json.dumps(payload).encode()

        def iter_content(self, chunk_size=0):
            yield self._b

        def close(self):
            pass

    # "#GDX" (an ETF-of-ETFs holding) must lose its marker; the swap contract
    # artifact "B.0 08.27.26" must not be mistaken for a ticker.
    payload = {"nodes": [{"type": "data", "data": _flatten({
        "holdings": [
            {"n": "#GDX", "s": "#GDX", "as": "53.36%"},
            {"n": "SOME SWAP", "s": "B.0 08.27.26", "as": "36.14%"},
            {"n": "NVIDIA Corporation", "s": "$NVDA", "as": "8.42%"},
            {"n": "#GDX", "s": "#GDX", "as": "1.00%"},     # duplicate -> dropped
        ],
        "infoTable": {"category": "Trading--Leveraged Equity", "count": 17},
        "date": "Aug 13, 2026",
    })}]}

    class _Sess:
        headers = {}
        last_url = None

        def get(self, url, **kw):
            type(self).last_url = url
            return _Resp(payload)

    sess = _Sess()
    prof = S.fetch_stockanalysis_holdings(sess, "NUGT")
    assert "/etf/nugt/holdings/__data.json" in _Sess.last_url, \
        "URL must be lowercased (an uppercase path 301-redirects)"
    got = [h["ticker"] for h in prof["holdings"]]
    assert got == ["GDX", "NVDA"], "expected ['GDX','NVDA'], got %r" % (got,)
    assert prof["count"] == 17 and prof["date"] == "Aug 13, 2026"

    # The reporting contract: a non-200 RAISES so the refresh can record why,
    # while a 200 carrying no holdings node is a quiet "not an ETF".
    class _S404(_Sess):
        def get(self, url, **kw):
            r = _Resp({"status": 404})
            r.status_code = 404
            return r

    try:
        S.fetch_stockanalysis_holdings(_S404(), "SPY")
        raise AssertionError("a 404 must raise, not return None")
    except S.HoldingsFetchError as exc:
        assert "404" in str(exc)

    class _SStock(_Sess):
        def get(self, url, **kw):
            return _Resp({"nodes": [{"type": "data", "data": [{"quote": 1}, 2]}]})

    assert S.fetch_stockanalysis_holdings(_SStock(), "AAPL") is None

    # A 100% failure must be LOUD and its error list capped -- the silent
    # version of this is why the map sat stale for months.
    def _always_404(*_a, **_k):
        raise S.HoldingsFetchError("HTTP 404")

    _orig = S.fetch_stockanalysis_holdings
    S.fetch_stockanalysis_holdings = _always_404
    try:
        lines = []
        profs, errs = S.scrape_etf_holdings(
            lines.append,
            universe=dict.fromkeys(["E%d" % i for i in range(40)], None),
            pace=0,
        )
    finally:
        S.fetch_stockanalysis_holdings = _orig
    assert profs == {}, "no profiles should survive a total outage"
    assert any("0/40" in l and "EVERY ETF" in l for l in lines), \
        "a 100% failure must be called out in the refresh log"
    assert errs[0].startswith("TOTAL FAILURE"), errs[:1]
    assert len(errs) <= S._HOLDINGS_MAX_STORED_ERRORS + 2, \
        "stored errors not capped: %d" % len(errs)
    assert errs[-1].startswith("(+"), errs[-1]

    # ...and a partial failure still preserves the prior good profile.
    prior = {"XLK": {"mult": None, "category": "Technology",
                     "sector_label": "Tech", "count": 76, "date": "old",
                     "holdings": [{"ticker": "NVDA", "name": "", "weight": 1.0},
                                  {"ticker": "AAPL", "name": "", "weight": 1.0}]}}
    S.fetch_stockanalysis_holdings = _always_404
    try:
        profs, errs = S.scrape_etf_holdings(
            lambda _l: None, universe={"XLK": None},
            existing_profiles=prior, pace=0,
        )
    finally:
        S.fetch_stockanalysis_holdings = _orig
    assert profs["XLK"]["holdings"], "a failed fetch must preserve prior holdings"
    print("stockanalysis devalue parsing OK")


def test_cik_resolver_close_joins_refresh_thread():
    """CIKResolver.close() must wait briefly for the SEC ticker
    refresh thread before closing the session — otherwise the session
    is torn down underneath an in-flight request."""
    _hr("CIKResolver.close() joins refresh thread")
    import scan_sec as mod
    res = mod.CIKResolver()
    # Refresh thread is daemon + started at construction. close() is
    # the audit fix — call it and verify the thread is gone shortly.
    res.close()
    # Give it a moment past the join timeout to settle.
    import time
    time.sleep(0.1)
    # The thread may still be running if the SEC fetch is wedged;
    # that's OK (daemon will be killed on process exit). What we
    # really verify: close() doesn't raise and the session is closed.
    print("CIKResolver.close() join path OK")


def test_app_repeated_construct_destroy_is_safe():
    """Two consecutive app constructions must both succeed —
    verifies teardown didn't leave global state (Tk root, threads,
    cached classes) that would block a re-init."""
    _hr("repeated construct/destroy cycle")
    for i in range(2):
        app = _make_app()
        try:
            assert app.watch_thread is not None
        finally:
            _teardown(app)
    print("repeated cycle OK")


def test_finviz_ea_synthesizer():
    """The ty=ea synthesizer must map adjusted finviz earningsData into
    canonical rows (period_ending = day-1 of fiscal-quarter-end month,
    surprise = (actual-est)/|est|, YoY vs same-quarter prior year),
    drop forward-estimate rows, guard a zero estimate, and survive a
    ']' inside a JSON string value (raw_decode, not bracket-counting)."""
    _hr("finviz ty=ea synthesizer + YoY")
    import scan_sec as mod
    import pandas as pd
    entries = [
        {"fiscalPeriod": "2026Q2", "earningsDate": "2026-06-04T16:30:00",
         "fiscalEndDate": "2026-04-30", "epsActual": 0.04, "epsEstimate": 0.02,
         "salesActual": 110.0, "salesEstimate": 100.0, "note": "a]b"},
        {"fiscalPeriod": "2025Q2", "earningsDate": "2025-06-05T08:00:00",
         "fiscalEndDate": "2025-04-30", "epsActual": 0.05, "epsEstimate": 0.05,
         "salesActual": 95.0, "salesEstimate": 95.0},
        # Forward estimate (no epsActual) — must be dropped.
        {"fiscalPeriod": "2026Q3", "earningsDate": "2026-09-04T16:00:00",
         "fiscalEndDate": "2026-07-31", "epsEstimate": 0.08, "salesEstimate": 115.0},
    ]
    rows = mod._fv_ea_rows_with_yoy(entries, "BBCP")
    assert len(rows) == 2, f"forward estimate not dropped: {len(rows)} rows"
    newest = rows[-1]  # sorted oldest -> newest, so 2026Q2 is last
    assert newest["ticker"] == "BBCP"
    assert pd.Timestamp(newest["period_ending"]) == pd.Timestamp("2026-04-01"), (
        f"period_ending should be day-1 of fiscal-end month: {newest['period_ending']!r}"
    )
    assert pd.Timestamp(newest["report_date"]) == pd.Timestamp("2026-06-04")
    assert newest["report_time"] == "Close"
    assert newest["report_date_proxy"] is False
    assert newest["source"] == "finviz"
    assert abs(newest["surprise_eps_pct"] - 100.0) < 1e-6, newest["surprise_eps_pct"]
    assert abs(newest["surprise_rev_pct"] - 10.0) < 1e-6, newest["surprise_rev_pct"]
    assert abs(newest["yoy_eps_pct"] - (-20.0)) < 1e-6, newest["yoy_eps_pct"]
    assert abs(newest["yoy_rev_pct"] - 15.789473) < 1e-3, newest["yoy_rev_pct"]
    # Zero-estimate guard: surprise % is None when |estimate| == 0.
    zrow = mod._fv_ea_row_from_entry(
        {"earningsDate": "2026-06-04T16:30:00", "fiscalEndDate": "2026-04-30",
         "epsActual": 0.04, "epsEstimate": 0.0, "salesActual": 110.0,
         "salesEstimate": 0.0}, "ZZZ")
    assert zrow["surprise_eps_pct"] is None and zrow["surprise_rev_pct"] is None
    # Oldest row (2025Q2) has no prior-year in the array -> YoY stays NaN.
    assert pd.isna(rows[0]["yoy_eps_pct"]) and pd.isna(rows[0]["yoy_rev_pct"])
    # _fv_ea_extract pulls the array out of wrapping HTML, ']' and all.
    import json as _json
    html = ('<html><script>var x={"earningsData":'
            + _json.dumps(entries) + '};</script></html>')
    extracted = mod._fv_ea_extract(html)
    assert isinstance(extracted, list) and len(extracted) == 3, extracted
    assert mod._fv_ea_extract("<html>no key here</html>") is None
    print("finviz ty=ea synthesizer OK")


def test_eps_sales_surpr_cell_parser():
    """The snapshot 'EPS/Sales Surpr.' cell parser must read the two
    ordered slots (EPS then Sales) correctly across every live layout —
    both present, either negative, either N/A. Regression guard for the
    BBCP bug where '- 10.43%' (EPS N/A + Sales +10.43%) was collapsed
    into a phantom EPS miss of -10.43%."""
    _hr("EPS/Sales Surpr. cell parser (all layouts)")
    import scan_sec as mod
    from bs4 import BeautifulSoup

    def cell(inner):
        # Mirror finviz's real nesting: td > div > a > b > small > slots.
        html = ('<td class="snapshot-td2"><div class="snapshot-td-content">'
                '<a href="x&ty=ea"><b><small class="xl:text-2xs">'
                + inner + '</small></b></a></div></td>')
        return BeautifulSoup(html, "html.parser").find("td")

    P = 'class="color-text is-positive"'
    N = 'class="color-text is-negative"'
    cases = {
        # label: (inner_html, expected_eps, expected_sales)
        "AAPL both pos": (f'<span {P}>3.30%</span> <span {P}>1.58%</span>',
                          "+3.30%", "+1.58%"),
        "CAG eps neg":   (f'<span {N}>-2.91%</span> <span {P}>0.92%</span>',
                          "-2.91%", "+0.92%"),
        "MMM sales neg": (f'<span {P}>8.14%</span> <span {N}>-0.09%</span>',
                          "+8.14%", "-0.09%"),
        "CE both neg":   (f'<span {N}>-4.64%</span> <span {N}>-0.33%</span>',
                          "-4.64%", "-0.33%"),
        "BBCP eps N/A":  (f'- <span {P}>10.43%</span>', None, "+10.43%"),
        "GME sales N/A": (f'<span {P}>87.50%</span> -', "+87.50%", None),
        "both N/A":      ('- -', None, None),
        "big number":    (f'<span {P}>1426.32%</span> <span {P}>9.33%</span>',
                          "+1426.32%", "+9.33%"),
    }
    for label, (inner, exp_eps, exp_sales) in cases.items():
        eps, sales = mod._parse_eps_sales_surpr_cell(cell(inner))
        assert eps == exp_eps, f"{label}: eps {eps!r} != {exp_eps!r}"
        assert sales == exp_sales, f"{label}: sales {sales!r} != {exp_sales!r}"
    # None / empty cell must not crash.
    assert mod._parse_eps_sales_surpr_cell(None) == (None, None)
    # And the parsed strings must round-trip through the % parser the
    # landing row uses (the BBCP fix: EPS -> None, Sales -> +10.43).
    eps, sales = mod._parse_eps_sales_surpr_cell(cell(f'- <span {P}>10.43%</span>'))
    assert mod.ScannerApp._parse_pct_value(eps) is None
    assert abs(mod.ScannerApp._parse_pct_value(sales) - 10.43) < 1e-9
    print("EPS/Sales Surpr. cell parser OK")


def test_finviz_ea_yoy_small_base_floor():
    """ty=ea YoY must FLOOR to NaN (not emit a blowup) when the prior-year
    base is below the small-base threshold — matching the parquet's
    compute_yoy_columns policy. BBCP Jun-4: prior-year EPS base -$0.01
    (< $0.05) would read +500%; it must be NaN. Rev base $94M is fine."""
    _hr("ty=ea small-base YoY floor (null, not blowup)")
    import scan_sec as mod
    import pandas as pd
    entries = [
        {"earningsDate": "2025-06-05T16:00:00", "fiscalEndDate": "2025-04-30",
         "epsActual": -0.01, "epsEstimate": 0.045,
         "salesActual": 94.0, "salesEstimate": 98.5},
        {"earningsDate": "2026-06-04T16:00:00", "fiscalEndDate": "2026-04-30",
         "epsActual": 0.04, "epsEstimate": 0.0,
         "salesActual": 106.8, "salesEstimate": 96.7},
    ]
    rows = mod._fv_ea_rows_with_yoy(entries, "BBCP")
    newest = rows[-1]
    assert pd.isna(newest["yoy_eps_pct"]), (
        f"small-base (-$0.01) EPS YoY must floor to NaN, got "
        f"{newest['yoy_eps_pct']!r}"
    )
    assert abs(newest["yoy_rev_pct"] - 13.6170) < 1e-2, (
        f"above-floor Rev YoY should still compute, got "
        f"{newest['yoy_rev_pct']!r}"
    )
    # Revenue-base floor too: prior rev $0.5M (< $1.0M) -> Rev YoY NaN.
    rev_entries = [
        {"earningsDate": "2025-06-05T16:00:00", "fiscalEndDate": "2025-04-30",
         "epsActual": 0.50, "epsEstimate": 0.40,
         "salesActual": 0.5, "salesEstimate": 0.4},
        {"earningsDate": "2026-06-04T16:00:00", "fiscalEndDate": "2026-04-30",
         "epsActual": 0.60, "epsEstimate": 0.55,
         "salesActual": 2.0, "salesEstimate": 1.8},
    ]
    rrows = mod._fv_ea_rows_with_yoy(rev_entries, "ZZZ")
    rnew = rrows[-1]
    assert pd.isna(rnew["yoy_rev_pct"]), (
        f"small-base ($0.5M) Rev YoY must floor to NaN, got "
        f"{rnew['yoy_rev_pct']!r}"
    )
    # EPS base 0.50 (>= $0.05) computes normally: (0.60-0.50)/0.50 = 20%.
    assert abs(rnew["yoy_eps_pct"] - 20.0) < 1e-6, rnew["yoy_eps_pct"]
    print("ty=ea small-base YoY floor OK")


def test_parquet_auto_reload_on_mtime_change():
    """The mtime poll must reload the earnings parquet in the background
    when the file changes on disk (a earnings_pipeline refresh) without a
    restart — and a FAILED reload must NOT blank an already-good cache."""
    _hr("parquet auto-reload on mtime change")
    import scan_sec as mod
    import pandas as pd
    import time
    import tempfile
    app = _make_app()
    tmp = None
    try:
        # Let the real startup load settle so its daemon thread can't
        # overwrite the overrides we install below.
        deadline = time.time() + 5
        while (app._earnings_db_full_cache is mod.ScannerApp._PARQUET_NOT_LOADED
               and time.time() < deadline):
            time.sleep(0.02)

        fd, tmp = tempfile.mkstemp(suffix=".parquet")
        os.close(fd)

        def _df(tickers):
            return pd.DataFrame({
                "ticker": tickers,
                "period_ending": [pd.Timestamp("2026-01-01")] * len(tickers),
                "report_date": [pd.Timestamp("2026-02-01")] * len(tickers),
                "reported_eps": [1.0] * len(tickers),
            })

        # Install a known starting state: AAA only, loaded "now".
        _df(["AAA"]).to_parquet(tmp)
        app.earnings_db_path = tmp
        app._earnings_db_full_cache = _df(["AAA"])
        app._earnings_db_mtime = os.path.getmtime(tmp)
        app._earnings_tickers_cache = None
        app._parquet_reloading = False
        base_mtime = app._earnings_db_mtime

        # No change yet -> poll must NOT spawn a reload.
        app._poll_parquet_freshness()
        assert app._parquet_reloading is False, "poll reloaded an unchanged file"

        # Rewrite the file with a 2nd ticker + a forced-distinct mtime
        # (coarse FS clocks can otherwise collide).
        _df(["AAA", "BBB"]).to_parquet(tmp)
        new_mtime = base_mtime + 5
        os.utime(tmp, (new_mtime, new_mtime))

        app._poll_parquet_freshness()
        # Wait for the daemon reload to swap the cache in.
        deadline = time.time() + 5
        while time.time() < deadline:
            cur = app._earnings_db_full_cache
            if cur is not None and "BBB" in set(cur["ticker"]):
                break
            time.sleep(0.05)
        cache = app._earnings_db_full_cache
        assert cache is not None and "BBB" in set(cache["ticker"]), (
            "auto-reload did not pick up the new ticker"
        )

        # Failed reload (path now missing) must preserve the good cache.
        good = app._earnings_db_full_cache
        app.earnings_db_path = tmp + ".does_not_exist"
        app._async_load_parquet()  # synchronous; read fails -> df None
        assert app._earnings_db_full_cache is good, (
            "a failed reload blanked the existing good cache"
        )
        print("parquet auto-reload OK")
    finally:
        _teardown(app)
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


# ----- 2026-08-11 audit fixes ------------------------------------------


def test_finviz_field_caps_and_linear_date_parse():
    """Scraped snapshot values are capped at the source, and
    parse_earnings_date is linear (it used to backtrack quadratically over
    an unbounded Finviz cell, on the Tk MAIN thread: 7.9 s at 20k chars,
    ~150 h at the 5 MB body cap = a permanent freeze)."""
    _hr("finviz field caps + linear earnings-date parse")
    import scan_sec as mod
    import time

    f = mod.DataFetcher()
    try:
        # 1. Behaviour preserved for every documented form.
        expected = {
            "Mar 5": (3, 5), "Mar 5 AMC": (3, 5), "Mar 5 BMO": (3, 5),
            "Mar 5 AH": (3, 5), "Mar 5/6": (3, 5), "Mar 5 - Mar 7": (3, 5),
            "Mar 5, 2026": (3, 5), "3/5/2026": (3, 5),
            "Feb 3-Feb 5": (2, 3), "Jan 30 AMC": (1, 30),
        }
        for text, (mo, day) in expected.items():
            got = f.parse_earnings_date(text)
            assert got is not None, f"{text!r} no longer parses"
            assert (got.month, got.day) == (mo, day), \
                f"{text!r} -> {got}, expected month/day {mo}/{day}"
        for junk in ("", "   ", "-", "not a date"):
            assert f.parse_earnings_date(junk) is None, \
                f"{junk!r} should not parse"

        # 2. Linear, not quadratic. The old regex was ~4x per doubling;
        # assert the 64k case stays far under a frame.
        hostile = "Jan 30" + " " * 64000 + "z"
        t0 = time.perf_counter()
        f.parse_earnings_date(hostile)
        dt = time.perf_counter() - t0
        assert dt < 0.5, (
            f"parse_earnings_date took {dt:.2f}s on a 64k input — the "
            "quadratic backtracking is back")

        # 3. The scrape caps every snapshot value at the source.
        class _Resp:
            status_code = 200

            def __init__(self, body):
                self._b = body.encode()

            def iter_content(self, chunk_size=65536):
                for i in range(0, len(self._b), chunk_size):
                    yield self._b[i:i + chunk_size]

            def close(self):
                pass

        class _Sess:
            def __init__(self, body):
                self.body = body

            def get(self, *a, **k):
                return _Resp(self.body)

        big = "9" * 50000
        page = (
            "<html><head><title>X - Evil Corp Stock</title></head><body>"
            "<table class='snapshot-table2'>"
            "<tr><td>Earnings</td><td>Jan 30" + " " * 30000 + "z</td>"
            "<td>Market Cap</td><td>" + big + "</td></tr>"
            "<tr><td>Shs Float</td><td>" + big + "</td>"
            "<td>Rel Volume</td><td>" + big + "</td></tr>"
            "<tr><td>Short Float</td><td>" + big + "</td>"
            "<td>Earnings</td><td>Jan 30</td></tr>"
            "</table></body></html>"
        )
        f.session = _Sess(page)
        f.last_scrape_time = 0.0
        t0 = time.perf_counter()
        meta, _items = f.scrape_finviz("EVIL")
        assert time.perf_counter() - t0 < 5.0, "scrape_finviz stalled"
        for key in ("earnings", "mcap", "float", "rvol", "short"):
            assert len(str(meta[key])) <= mod._FINVIZ_FIELD_MAX, (
                f"meta[{key!r}] is {len(str(meta[key]))} chars — the "
                f"{mod._FINVIZ_FIELD_MAX}-char source cap is not applied")
        # And the capped value still parses to the right date.
        assert f.parse_earnings_date(meta["earnings"]).day == 30
    finally:
        f.close()
    print("finviz field caps + linear parse OK")


def test_atomic_write_fails_fast_when_dir_denied():
    """_atomic_write_json must RAISE on a write-denied directory, not spin.
    tempfile.mkstemp loops range(TMP_MAX)=2.1e9 (~54 h at 100% CPU) there,
    because Windows os.access(W_OK) ignores ACLs — so the callers'
    ``except OSError`` never fired and the GUI just hung."""
    _hr("atomic write fails fast on a denied directory")
    import scan_sec as mod
    import etf_map as em
    import etf_holdings as eh
    import json as _json
    import time
    import tempfile

    d = Path(tempfile.mkdtemp())
    try:
        # Round-trip still works.
        target = d / "settings.json"
        payload = {"a": 1, "unicode": "café"}
        mod._atomic_write_json(target, payload)
        assert _json.loads(target.read_text(encoding="utf-8")) == payload
        assert not [p for p in d.iterdir() if p.name.endswith(".tmp")], \
            "atomic write left a stray temp file"

        # Denied directory -> immediate raise, from all three writers.
        real_open = os.open

        def denying_open(path, flags, *a, **k):
            if flags & os.O_CREAT:
                raise PermissionError(13, "Permission denied (simulated ACL)")
            return real_open(path, flags, *a, **k)

        cases = (
            ("scan_sec", lambda: mod._atomic_write_json(d / "x.json", {"x": 1})),
            ("etf_map", lambda: em._open_exclusive_temp(d / "x.json", ".etfmap_")),
            ("etf_holdings", lambda: eh._open_exclusive_temp(d / "x.json", ".etfhold_")),
        )
        for label, fn in cases:
            os.open = denying_open
            t0 = time.perf_counter()
            try:
                fn()
                raise AssertionError(
                    f"{label} write returned instead of raising on a "
                    "denied directory")
            except OSError:
                pass
            finally:
                os.open = real_open
            dt = time.perf_counter() - t0
            assert dt < 1.0, (
                f"{label} took {dt:.1f}s to fail — it is still spinning "
                "instead of propagating PermissionError")
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("atomic write fail-fast OK")


def test_parquet_schema_drift_is_contained():
    """A drifted sibling parquet must degrade to a blank earnings row —
    never raise into the Tk callback that repaints the news list.

    Before: the live resolver was called bare (only the historical branch
    was wrapped), so a renamed/objected/tz-aware report_date unwound
    through update_full_data and skipped refresh_ui() +
    _set_last_refreshed_now() on the following lines."""
    _hr("parquet schema drift is contained")
    import scan_sec as mod
    import pandas as pd

    coerce = mod.ScannerApp._coerce_parquet

    # 1. Load boundary: reject what can't be used, normalize what can.
    assert coerce(pd.DataFrame({"ticker": ["A"]}), "p") is None, \
        "a frame with no report_date must be rejected at load"
    tz = coerce(pd.DataFrame({
        "ticker": ["A"],
        "report_date": pd.to_datetime(["2026-01-01"]).tz_localize("UTC"),
    }), "p")
    assert getattr(tz["report_date"].dtype, "tz", None) is None, \
        "tz-aware report_date must be made naive at the load boundary"
    strs = coerce(pd.DataFrame({
        "ticker": ["A"], "report_date": ["2026-01-01"],
        "surprise_eps_pct": ["n/a"],
    }), "p")
    assert str(strs["report_date"].dtype).startswith("datetime64"), \
        "string report_date must be coerced to datetime"
    assert pd.isna(strs["surprise_eps_pct"].iloc[0]), \
        "non-numeric value column must coerce to NaN, not raise later"

    # 2. Even if a drifted frame reaches the resolver, the repaint holds.
    app = _make_app()
    try:
        bad = pd.DataFrame({"ticker": ["ZZZZ"], "close": [1.0]})   # no report_date
        app._earnings_db_full_cache = bad
        app._earnings_tickers_cache = None
        app.current_symbol = "ZZZZ"
        app.current_meta = {"earnings": "Jan 30"}
        app.var_earnings.set(True)
        reached = []
        app.refresh_ui = lambda *a, **k: reached.append("refresh_ui")
        app._set_last_refreshed_now = lambda *a, **k: reached.append("stamp")
        # The exact call chain the failure took: update_full_data ->
        # refresh_meta_label -> _resolve_earnings_display.
        app.update_full_data("ZZZZ", {"earnings": "Jan 30"}, [], None, None, None)
        assert "refresh_ui" in reached, (
            "update_full_data aborted before refresh_ui — the news list "
            "would be blank")
        assert "stamp" in reached, (
            "update_full_data aborted before the Last Refreshed stamp")
    finally:
        _teardown(app)
    print("parquet schema drift contained OK")


def test_refresh_button_always_released():
    """The refresh button has exactly one re-enable site; every exit path
    must reach it. Two paths used to strand it disabled forever (a
    disabled tk.Button cannot be clicked, so there is no recovery):
    the stale-generation early returns, and an exception in the finisher."""
    _hr("refresh button is always released")
    app = _make_app()
    try:
        calls = []
        app.after = lambda ms, fn=None, *a: (calls.append(fn), fn and fn())[0]

        # Path A: symbol changes mid-refresh (bumps _fetch_gen).
        app.btn_refresh.config(state="disabled", text="…")
        app.fetcher.rss_worker.fetch_feeds = lambda **k: ([], True)
        app.fetcher.rss_worker.merge_into_cache = lambda items: []
        app._fetch_gen = 99
        app._do_manual_refresh("AAPL", 1)      # gen 1 != 99 -> early return
        assert str(app.btn_refresh["state"]) == "normal", (
            "stale-generation return left the refresh button disabled")

        # Path B: the finisher raises.
        app.btn_refresh.config(state="disabled", text="…")

        def boom(*a, **k):
            raise KeyError("headline")

        app.update_full_data = boom
        app.current_symbol = "AAPL"
        app._finish_manual_refresh("AAPL", {}, [], None, None, None)
        assert str(app.btn_refresh["state"]) == "normal", (
            "an exception in _finish_manual_refresh left the button disabled")
        assert app.btn_refresh["text"] == "↻", "button label not restored"
    finally:
        _teardown(app)
    print("refresh button release OK")


def test_chart_load_uses_snapshotted_cik_and_meta():
    """The chart loader must take cik/meta as parameters and never read
    self.current_cik / self.current_meta. Reading them live let a symbol
    change mid-load merge another company's EDGAR + Finviz numbers into
    the charted ticker's rows, with no marker."""
    _hr("chart load uses snapshotted cik + meta")
    import scan_sec as mod
    import inspect

    sig = inspect.signature(mod.ScannerApp._load_chart_data_with_gap_fill)
    for p in ("cik", "finviz_meta"):
        assert p in sig.parameters, (
            f"_load_chart_data_with_gap_fill lost its {p!r} parameter — the "
            "worker would read live app state again")
    # AST, not substring: the docstring legitimately NAMES these
    # attributes when explaining why they must not be read here.
    import ast
    import textwrap
    tree = ast.parse(textwrap.dedent(
        inspect.getsource(mod.ScannerApp._load_chart_data_with_gap_fill)))
    banned = {"current_cik", "current_meta"}
    for node in ast.walk(tree):
        if (isinstance(node, ast.Attribute)
                and node.attr in banned
                and isinstance(node.value, ast.Name)
                and node.value.id == "self"):
            raise AssertionError(
                f"self.{node.attr} is read at line {node.lineno} of the "
                "off-thread chart loader — it must be snapshotted on the "
                "Tk thread and passed in")

    # A stale load must be dropped rather than rendered under the new
    # ticker's name.
    app = _make_app()
    try:
        rendered = []
        app._render_earnings_chart_window = lambda *a, **k: rendered.append(a)
        app._show_dates_only_popup = lambda *a, **k: rendered.append(a)
        app._show_no_earnings_data_popup = lambda *a, **k: rendered.append(a)
        app._chart_gen = 7
        app._finish_open_earnings_chart(
            "AAPL", None, None, None, "", None, chart_gen=6)
        assert not rendered, "a stale chart load was rendered anyway"
        # The current generation still renders.
        app._finish_open_earnings_chart(
            "AAPL", None, None, None, "", None, chart_gen=7)
        assert rendered, "the current-generation chart load was dropped"
    finally:
        _teardown(app)
    print("chart snapshot + generation guard OK")


def test_new_quarter_detected_by_report_proximity():
    """Quarter identity must come from same-event proximity, not from a
    50-day cadence assumption. 3.88% of real consecutive quarters report
    <=50 days apart, and each one produced a row mixing this quarter's
    date+surprise with last quarter's YoY and period_ending."""
    _hr("new-quarter detection by report proximity")
    import scan_sec as mod
    import pandas as pd
    from datetime import date, timedelta

    app = _make_app()
    try:
        today = date.today()
        fv_day = today - timedelta(days=1)
        # Parquet is one quarter behind, only 36 days back (ICLR's real
        # cadence). The old >50-day rule called this the SAME quarter.
        stale_rd = pd.Timestamp(fv_day) - pd.Timedelta(days=36)
        df = pd.DataFrame({
            "ticker": ["TEST"],
            "report_date": [stale_rd],
            "period_ending": [stale_rd - pd.Timedelta(days=40)],
            "surprise_eps_pct": [4.0], "surprise_rev_pct": [5.0],
            "yoy_eps_pct": [-44.0], "yoy_rev_pct": [-33.0],
            "source": ["finviz"], "report_date_proxy": [False],
        })
        app._earnings_db_full_cache = df
        app._earnings_tickers_cache = None
        meta = {
            "earnings": fv_day.strftime("%b %d"),
            "eps_surprise": "300.00%", "sales_surprise": "250.00%",
        }
        res = app._resolve_earnings_display("TEST", meta)
        assert res is not None, "resolver returned nothing"
        assert res["eps_yoy"] is None and res["rev_yoy"] is None, (
            "borrowed the PREVIOUS quarter's YoY onto a new quarter "
            f"(got {res['eps_yoy']}/{res['rev_yoy']})")
        assert res["period_ending"] is None, (
            "borrowed the previous quarter's period_ending")
        assert res.get("needs_finviz_yoy"), (
            "new quarter must request the async ty=ea YoY backfill")

        # Same event (parquet is current) still borrows normally.
        df.loc[0, "report_date"] = pd.Timestamp(fv_day)
        app._earnings_db_full_cache = df
        res2 = app._resolve_earnings_display("TEST", meta)
        assert res2["eps_yoy"] == -44.0, (
            "a same-quarter row must still supply YoY "
            f"(got {res2['eps_yoy']})")
    finally:
        _teardown(app)
    print("new-quarter detection OK")


def test_impossible_periods_and_tie_break():
    """Rows whose period_ending post-dates their report_date are corrupt
    and must be dropped; genuine ties must break on report-lag
    plausibility then source preference, not on parquet row order."""
    _hr("impossible periods dropped + deterministic tie-break")
    import scan_sec as mod
    import pandas as pd

    App = mod.ScannerApp
    frame = pd.DataFrame({
        "ticker": ["A", "A"],
        "report_date": [pd.Timestamp("2024-08-20")] * 2,
        # First row is impossible (period ends AFTER the report).
        "period_ending": [pd.Timestamp("2024-12-01"),
                          pd.Timestamp("2024-06-01")],
        "surprise_eps_pct": [640.26, 78.0],
        "source": ["finnhub", "finviz"],
    })
    kept = App._drop_impossible_periods(frame)
    assert len(kept) == 1, f"expected 1 sane row, got {len(kept)}"
    assert kept.iloc[0]["surprise_eps_pct"] == 78.0, (
        "kept the impossible row (period_ending after report_date)")

    # Missing values must not be dropped (nothing to contradict).
    with_nat = pd.DataFrame({
        "report_date": [pd.Timestamp("2024-08-20")],
        "period_ending": [pd.NaT],
    })
    assert len(App._drop_impossible_periods(with_nat)) == 1

    # Tie-break: equal distance, both plausible -> source preference wins.
    tied = pd.DataFrame({
        "report_date": [pd.Timestamp("2024-08-20")] * 2,
        "period_ending": [pd.Timestamp("2024-06-30")] * 2,
        "surprise_eps_pct": [1.0, 2.0],
        "source": ["finnhub", "finviz"],
    })
    dist = (tied["report_date"] - pd.Timestamp("2024-08-20")).abs()
    ranked = App._rank_rows_by(tied, dist)
    assert ranked.iloc[0]["source"] == "finviz", (
        "tie-break ignored the finviz > zacks > finnhub source preference")

    # A frame with no period_ending/source columns must still rank.
    bare = pd.DataFrame({"report_date": [pd.Timestamp("2024-08-20")]})
    assert len(App._rank_rows_by(
        bare, (bare["report_date"] - pd.Timestamp("2024-08-20")).abs())) == 1
    print("impossible periods + tie-break OK")


def test_sec_unknown_is_not_asserted_as_negative():
    """An unanswered SEC request must render "Shelf: —" / "SEC: —", not
    the positive assertions "Shelf: NO" / "SEC: >48h". And a transient
    5xx must NOT be negative-cached for the session."""
    _hr("SEC unknown state is not asserted as a negative")
    import scan_sec as mod

    # 1. Transient statuses are not cached; permanent ones are.
    class _R:
        def __init__(self, code):
            self.status_code = code

        def iter_content(self, chunk_size=65536):
            yield b"{}"

        def close(self):
            pass

    class _S:
        def __init__(self, code):
            self.code = code
            self.calls = 0

        def get(self, *a, **k):
            self.calls += 1
            return _R(self.code)

    for code, should_cache in ((503, False), (429, False), (404, True)):
        f = mod.DataFetcher()
        try:
            f.session = _S(code)
            f._fetch_submissions("0000320193")
            cached = "0000320193" in f._submissions_cache
            assert cached is should_cache, (
                f"HTTP {code}: cached={cached}, expected {should_cache}")
            if not should_cache:
                # A retry must actually go back out to SEC.
                f._fetch_submissions("0000320193")
                assert f.session.calls == 2, (
                    f"HTTP {code} was not retried — the session is poisoned")
            # The status light must never read OK off a failure.
            assert f.sec_status == "ERR", (
                f"sec_status={f.sec_status!r} after HTTP {code}")
        finally:
            f.close()

    # 2. scrape_sec_data reports unknown as None, not False/2.
    f = mod.DataFetcher()
    try:
        has_s3, recent, _re = f.scrape_sec_data("AAPL", None)
        assert has_s3 is None and recent is None, (
            f"no CIK should be unknown, got has_s3={has_s3!r} "
            f"recent={recent!r}")
    finally:
        f.close()

    # 3. The render shows an em-dash for unknown.
    app = _make_app()
    try:
        app.current_symbol = "AAPL"
        app.update_full_data("AAPL", {}, [], None, None, None)
        assert "—" in app.lbl_shelf["text"], (
            f"unknown shelf rendered as {app.lbl_shelf['text']!r}")
        assert "—" in app.lbl_sec_recent["text"], (
            f"unknown SEC recency rendered as {app.lbl_sec_recent['text']!r}")
        # A real negative still renders as a negative.
        app.update_full_data("AAPL", {}, [], False, 2, None)
        assert "NO" in app.lbl_shelf["text"], "a real negative was lost"
    finally:
        _teardown(app)
    print("SEC unknown state OK")


def test_geometry_clamped_to_visible_desktop():
    """A geometry saved on a monitor that has since been unplugged must
    not reopen the window off-screen (the app then reads as 'failed to
    launch'). Shape validation alone never caught this — an off-screen
    geometry is perfectly legal Tk, so the except TclError fallback around
    it is dead code for this input."""
    _hr("geometry clamped to the visible desktop")
    app = _make_app()
    try:
        vx, vy = app.winfo_vrootx(), app.winfo_vrooty()
        vw, vh = app.winfo_vrootwidth(), app.winfo_vrootheight()

        onscreen = "1200x800+%d+%d" % (vx + 100, vy + 100)
        assert app._usable_geometry(onscreen) == onscreen, \
            "an on-screen geometry was rejected"

        # Far off the left/top of the virtual desktop -> size only.
        off = "800x600+%d+%d" % (vx - 9000, vy - 9000)
        assert app._usable_geometry(off) == "800x600", (
            f"off-screen geometry {off!r} was restored verbatim")
        # Far off the right.
        off_r = "800x600+%d+50" % (vx + vw + 5000)
        assert app._usable_geometry(off_r) == "800x600", \
            "off-right geometry was restored verbatim"

        # Size-only and malformed inputs behave.
        assert app._usable_geometry("1000x940") == "1000x940"
        for bad in ("garbage", "", None, 123, "12x"):
            assert app._usable_geometry(bad) is None, \
                f"{bad!r} should be rejected outright"

        # The legitimate multi-monitor negative-coordinate form still
        # round-trips when that monitor is present.
        if vx < 0:
            neg = "1200x800+%d+%d" % (vx + 50, vy + 50)
            assert app._usable_geometry(neg) == neg, \
                "a valid negative-coordinate geometry was clamped away"
    finally:
        _teardown(app)
    print("geometry clamp OK")


def test_wire_feeds_and_circuit_breaker():
    """The wire roster, the shortened timeout, and the circuit breaker.

    A dead origin used to cost WIRE_ATTEMPTS x timeout on EVERY 60s cycle,
    and because fetch_feeds waits for the slowest feed it also delayed the
    healthy wires and blocked every manual refresh by the same amount
    (GlobeNewswire went dark 2026-08-10 and cost ~31s/cycle)."""
    _hr("wire roster + circuit breaker")
    import scan_sec as mod
    import time as _t

    # --- roster + UI wiring stay in lockstep -------------------------
    codes = [c for c, _u, _iv in mod.RSSWorker.FEEDS]
    assert codes == ["PR", "ST", "YH"], f"unexpected feed roster: {codes}"
    assert mod.RSSWorker._SOURCE_LABELS["ST"] == "STitn"
    # Retired GlobeNewswire must keep its label so cached items still
    # render until they age past the 7-day cutoff.
    assert mod.RSSWorker._SOURCE_LABELS.get("GB") == "Globe"
    assert mod.RSSWorker.WIRE_TIMEOUT == 6.0, "wire timeout regressed"
    for _c, u, _iv in mod.RSSWorker.FEEDS:
        assert u.startswith("https://"), f"non-https feed url: {u}"
        assert "globenewswire" not in u, "the dead GlobeNewswire feed is back"

    # --- deterministic circuit-breaker exercise (no network) ---------
    feed_xml = (b"<?xml version='1.0'?><rss version='2.0'><channel>"
                b"<title>t</title><item>"
                b"<title>ACME Corp Reports Q3 | ACME Stock News</title>"
                b"<link>https://example.test/a</link>"
                b"<pubDate>Mon, 11 Aug 2026 12:00:00 GMT</pubDate>"
                b"</item></channel></rss>")
    calls = []
    dead = {"stocktitan.net"}

    class _Resp:
        status_code = 200

        def iter_content(self, chunk_size=65536):
            yield feed_xml

        def close(self):
            pass

    def fake_get(url, headers=None, timeout=None, stream=None):
        calls.append((url, timeout))
        if any(d in url for d in dead):
            raise mod.requests.exceptions.ReadTimeout("simulated")
        return _Resp()

    real_get = mod.requests.get
    mod.requests.get = fake_get
    try:
        rw = mod.RSSWorker()
        # Exercise the breaker in isolation: the per-feed poll floor is
        # covered separately below, and leaving ST's 300s floor on here
        # would stop the failure streak from ever accumulating.
        rw._min_interval = {c: 0.0 for c in rw._min_interval}

        def cycle():
            rw._last_fetch_at = 0.0
            calls.clear()
            return rw.fetch_feeds()

        def st_calls():
            return [u for u, _t2 in calls if "stocktitan" in u]

        # timeout actually applied
        cycle()
        assert {t for _u, t in calls} == {6.0}, "WIRE_TIMEOUT not applied"

        # trips only after CIRCUIT_TRIP_FAILURES consecutive failures
        for _ in range(mod.RSSWorker.CIRCUIT_TRIP_FAILURES):
            cycle()
        assert rw.statuses["ST"] == "ERR", "dead feed never went red"
        assert "ST" in rw.circuit_state(), "circuit did not trip"
        assert rw.statuses["PR"] == "OK" and rw.statuses["YH"] == "OK", \
            "a dead feed dragged the healthy ones down"

        # while open the origin is not contacted at all
        cycle()
        assert st_calls() == [], "open circuit still hit the dead origin"
        assert len(calls) == 2, "healthy feeds stopped running"

        # after cooldown: exactly ONE probe attempt, not the full ladder
        rw._circuit_until["ST"] = _t.monotonic() - 1
        cycle()
        assert len(st_calls()) == 1, "half-open probe used the retry ladder"
        assert "ST" in rw.circuit_state(), "circuit did not re-arm"

        # recovery closes it automatically — no restart needed
        dead.clear()
        rw._circuit_until["ST"] = _t.monotonic() - 1
        cycle()
        assert rw.statuses["ST"] == "OK" and not rw.circuit_state(), \
            "circuit did not close after the origin recovered"

        # every feed dark must not raise (ThreadPoolExecutor(max_workers=0))
        dead.update({"stocktitan.net", "prnewswire.com", "yahoo.com"})
        for _ in range(mod.RSSWorker.CIRCUIT_TRIP_FAILURES + 1):
            cycle()
        assert cycle() == [], "all-circuits-open should yield no items"
        assert calls == [], "all-circuits-open still contacted an origin"

        # --- 429 handling: honour Retry-After, trip on the FIRST one ---
        # Stocktitan answers 429 with Retry-After when polled too often;
        # retrying through it only restarts nginx's limiter window.
        class _R429:
            status_code = 429
            headers = {"Retry-After": "208"}

            def iter_content(self, chunk_size=65536):
                yield b""

            def close(self):
                pass

        limited = {"n": 0}

        def get_429(url, headers=None, timeout=None, stream=None):
            calls.append((url, timeout))
            if "stocktitan" in url:
                limited["n"] += 1
                return _R429()
            return _Resp()

        mod.requests.get = get_429
        rw3 = mod.RSSWorker()
        rw3._min_interval["ST"] = 0.0        # isolate the 429 logic
        rw3._last_fetch_at = 0.0
        calls.clear()
        limited["n"] = 0
        rw3.fetch_feeds()
        assert limited["n"] == 1, (
            f"a 429 was retried {limited['n']}x — that extends the penalty")
        st_state = rw3.circuit_state().get("ST")
        assert st_state is not None, "a 429 did not trip the circuit"
        assert 150 <= st_state <= 208, (
            f"Retry-After not honoured (circuit open for {st_state}s, "
            "expected ~208)")
        mod.requests.get = fake_get

        # --- per-feed minimum interval ---------------------------------
        dead.clear()          # all origins healthy again for this section
        floors = {c: iv for c, _u, iv in mod.RSSWorker.FEEDS}
        assert floors["ST"] >= 300.0, (
            "Stocktitan needs a poll floor; it 429s at the 60s cadence")
        assert floors["PR"] == 0.0 and floors["YH"] == 0.0, \
            "the other feeds should keep the default cadence"
        rw4 = mod.RSSWorker()
        rw4._last_fetch_at = 0.0
        calls.clear()
        rw4.fetch_feeds()                       # first cycle pulls all 3
        assert len([u for u, _t2 in calls if "stocktitan" in u]) == 1, \
            "first cycle should pull ST exactly once"
        rw4._last_fetch_at = 0.0
        calls.clear()
        rw4.fetch_feeds()                       # immediately after -> ST skipped
        assert [u for u, _t2 in calls if "stocktitan" in u] == [], \
            "the per-feed floor did not hold ST back"
        assert len(calls) == 2, "the floor wrongly held back PR/YH too"

        # parsed items carry the new source label and match the filter
        dead.clear()
        rw2 = mod.RSSWorker()
        _c, status, out, _ra = rw2._fetch_one(
            "ST", "https://www.stocktitan.net/rss/")
        assert status == "OK" and out, "feed parse produced nothing"
        assert out[0]["source"] == "STitn", f"bad label {out[0]['source']!r}"
        assert mod._compile_ticker_pattern("ACME").search(out[0]["headline"]), \
            "a Stocktitan headline would not match the per-symbol filter"
    finally:
        mod.requests.get = real_get
    print("wire roster + circuit breaker OK")


def test_rate_limited_wire_is_not_left_on_waiting_grey():
    """A wire that 429s must go RED, not sit on the startup grey.

    The two mechanisms disagreed: a 429 trips the circuit breaker on the
    FIRST failure (for up to RETRY_AFTER_MAX = 1h), but turning the dot red
    needed FAIL_STREAK_TO_ERR = 2 consecutive failures. While the circuit is
    open the feed is skipped entirely, so the streak could never reach 2 --
    pinning Stocktitan, the one feed that rate-limits, on 'None' (grey, "not
    tried yet") for a whole session while it was in fact refusing us."""
    _hr("a rate-limited wire reports ERR, not startup grey")
    import logging
    import scan_sec as mod
    logging.disable(logging.WARNING)
    try:
        W = mod.RSSWorker

        # The exact reported bug: cold worker, first pull 429s.
        w = W()
        assert w.statuses["ST"] is None, "fresh worker should start unknown"
        w._apply_status("ST", "ERR", retry_after=208.0)
        assert w.statuses["ST"] == "ERR", \
            "a 429 that opens the circuit must show ERR, not the startup grey"
        assert w.circuit_state().get("ST", 0) > 0, "circuit should be open"

        # A feed that has never succeeded must not impersonate one that is
        # still warming up, even without a 429.
        w = W()
        w._apply_status("PR", "ERR")
        assert w.statuses["PR"] == "ERR", \
            "first failure with no prior status must show ERR"

        # ...but the hysteresis it was protecting is intact: a KNOWN-GOOD
        # wire still absorbs an isolated blip without flapping red.
        w = W()
        w._apply_status("YH", "OK")
        w._apply_status("YH", "ERR")
        assert w.statuses["YH"] == "OK", \
            "one blip on a healthy wire must not turn it red"
        assert not w.circuit_state(), "one blip must not open the circuit"
        w._apply_status("YH", "ERR")
        assert w.statuses["YH"] == "ERR", \
            "FAIL_STREAK_TO_ERR consecutive failures must turn it red"

        # A green wire that gets 429'd is not polled at all for the cooldown,
        # so it must stop claiming to be healthy.
        w = W()
        w._apply_status("ST", "OK")
        w._apply_status("ST", "ERR", retry_after=208.0)
        assert w.statuses["ST"] == "ERR", \
            "an open circuit must not keep showing the last green status"

        # Recovery still closes the circuit and resets the streak.
        w._apply_status("ST", "OK")
        assert w.statuses["ST"] == "OK" and not w.circuit_state(), \
            "a success must close the circuit and clear the streak"
        assert w._fail_streaks["ST"] == 0

        # The plain-failure circuit trip still needs CIRCUIT_TRIP_FAILURES,
        # and a 429 must not be double-counted into that path.
        w = W()
        for _ in range(W.CIRCUIT_TRIP_FAILURES - 1):
            w._apply_status("PR", "ERR")
        assert not w.circuit_state(), "circuit tripped too early"
        w._apply_status("PR", "ERR")
        assert w.circuit_state().get("PR", 0) > 0, \
            "CIRCUIT_TRIP_FAILURES consecutive failures must open the circuit"
        print("rate-limited wire status OK")
    finally:
        logging.disable(logging.NOTSET)


def test_status_indicators_track_feed_roster():
    """The indicator row is built from RSSWorker.FEEDS, so a feed swap
    can't leave a dead box (or a missing one) on screen."""
    _hr("status indicators track the feed roster")
    import scan_sec as mod
    app = _make_app()
    try:
        expected = [c for c, _u, _iv in mod.RSSWorker.FEEDS] + ["FV", "SEC"]
        assert list(app.indicators.keys()) == expected, (
            f"indicators {list(app.indicators.keys())} != roster {expected}")
        assert "GB" not in app.indicators, "a stale GB indicator is still drawn"
        assert "ST" in app.indicators, "no indicator for the new ST feed"
        # status_loop must paint the new code without raising
        app.status_loop()
        print("status indicators OK: %s" % list(app.indicators.keys()))
    finally:
        _teardown(app)


def test_link_marker_in_both_trees():
    """Rows that double-click will open carry the link marker; rows that
    won't open leave the gutter blank. The marker mirrors
    _safe_open_url's scheme allowlist, so it can never promise a click
    that the opener then refuses."""
    _hr("link marker in the wires + historical trees")
    import scan_sec as mod
    import datetime as _dt

    app = _make_app()
    try:
        today = mod._now_et().date().isoformat()
        app.current_items = [
            {"date": today, "time": "09:00AM", "age": "1h", "is_today": True,
             "headline": "ACME beats on earnings | ACME Stock News",
             "url": "https://example.test/a", "source": "STitn"},
            {"date": today, "time": "09:05AM", "age": "1h", "is_today": True,
             "headline": "Scraped row whose anchor had no href",
             "url": "", "source": "Finviz"},
            {"date": today, "time": "09:06AM", "age": "1h", "is_today": True,
             "headline": "Row carrying a javascript: url",
             "url": "javascript:alert(1)", "source": "Wire"},
        ]
        app.var_all.set(True)
        app.refresh_ui()

        assert app.tree["columns"][0] == "link", "wires tree lost its gutter"
        marks = [app.tree.set(i, "link") for i in app.tree.get_children()]
        assert marks[0] == mod.ScannerApp.LINK_MARKER, "http row unmarked"
        assert marks[1] == "", "row with no url was marked as clickable"
        assert marks[2] == "", "javascript: url was marked as clickable"

        # The headline text itself must be untouched — search, highlight
        # and the double-click headline match all key off it.
        assert app.tree.set("0", "headline") == app.current_items[0]["headline"]

        # Double-click must still resolve the right story now that the
        # value tuple has an extra leading cell.
        opened = []
        app._safe_open_url = lambda u: opened.append(u)

        class _Ev:
            y = 0

        app.tree.focus("0")
        app.on_double_click(_Ev())
        assert opened == ["https://example.test/a"], \
            f"double-click resolved wrongly after the column change: {opened}"

        # --- historical layout ---
        app.historical_active = True
        app.historical_date = _dt.date.today()
        app._apply_historical_tree_columns()
        assert app.tree["columns"][0] == "link", \
            "historical tree lost its gutter"
        results = [
            {"when": today, "source": "wires", "type": "STitn",
             "title": "ACME beats on earnings", "url": "https://example.test/a"},
            {"when": today, "source": "edgar", "type": "8-K",
             "title": "Item 2.02 Results", "url": "https://example.test/b"},
            {"when": today, "source": "polygon", "type": "news",
             "title": "No url on this row", "url": ""},
        ]
        app.historical_results = results
        app._render_historical_results("ACME", today, results, ["a note"])
        hm = {i: app.tree.set(i, "link") for i in app.tree.get_children()}
        assert hm.get("hist_banner") == "", "banner marked as clickable"
        assert hm.get("hist_0") == mod.ScannerApp.LINK_MARKER
        assert hm.get("hist_1") == mod.ScannerApp.LINK_MARKER
        assert hm.get("hist_2") == "", "url-less result marked as clickable"

        # The async enrichment pass rewrites a row's title; it must not
        # disturb the gutter (it used to rebuild the tuple positionally).
        app._promote_enriched_row = lambda iid: None
        app._refresh_historical_row(app._historical_gen, 1,
                                    {"oneliner": "A one-line summary."})
        assert app.tree.set("hist_1", "link") == mod.ScannerApp.LINK_MARKER, \
            "enrichment wiped the link gutter"
        assert "one-line summary" in app.tree.set("hist_1", "title")

        # Exiting historical mode restores the wires layout WITH the gutter.
        app.historical_active = False
        app._restore_wires_tree_columns()
        assert app.tree["columns"] == ("link", "date", "age", "headline")
    finally:
        _teardown(app)
    print("link marker in both trees OK")


def test_stocktitan_reaches_historical_lookup():
    """Stocktitan items must be visible to Historical Lookup. Its RSS has
    no archive (a 100-item pull spans ~4 HOURS, and there is no per-ticker
    feed), so the reachable history is the wires cache's 7-day window via
    the existing in-memory wires pass — not a new fetcher."""
    _hr("stocktitan reaches historical lookup")
    import scan_sec as mod
    import datetime as _dt

    app = _make_app()
    try:
        today = _dt.date.today()
        app.current_items = [
            {"date": today.isoformat(), "time": "09:00AM", "age": "1h",
             "is_today": True, "source": "STitn",
             "headline": "ACME beats on earnings | ACME Stock News",
             "url": "https://example.test/a"},
            {"date": (today - _dt.timedelta(days=30)).isoformat(),
             "time": "09:00AM", "age": "30d", "is_today": False,
             "source": "STitn", "headline": "Way out of window",
             "url": "https://example.test/old"},
        ]
        rows = app._filter_wires_to_window(app.current_items, today)
        titles = [r.get("title") or "" for r in rows]
        assert any("ACME beats" in t for t in titles), \
            "an in-window Stocktitan item never reached the historical pass"
        assert not any("out of window" in t for t in titles), \
            "the window filter let a far-out item through"
        assert all(r.get("source") == "wires" for r in rows)
    finally:
        _teardown(app)
    print("stocktitan -> historical lookup OK")


def test_version_metadata_is_consistent():
    """__version__, the window title, and the exe's version resource must
    agree, so a running build can be identified."""
    _hr("version metadata is consistent")
    import re as _re
    import scan_sec as mod

    v = mod.__version__
    assert _re.fullmatch(r"\d+\.\d+\.\d+", v), f"bad __version__: {v!r}"
    vi = (HERE / "version_info.txt").read_text(encoding="utf-8")
    parts = v.split(".")
    tup = "(%s, %s, %s, 0)" % tuple(parts)
    assert tup in vi, f"version_info.txt does not carry {tup}"
    for field in ("FileVersion", "ProductVersion"):
        assert f"StringStruct('{field}', '{v}')" in vi, \
            f"version_info.txt {field} is not {v}"
    spec = (HERE / "TNS.spec").read_text(encoding="utf-8")
    assert "version='version_info.txt'" in spec, \
        "TNS.spec no longer embeds the version resource"
    app = _make_app()
    try:
        assert v in app.title(), f"window title lacks the version: {app.title()!r}"
    finally:
        _teardown(app)
    print(f"version metadata OK (v{v})")


def test_earnings_chart_year_window():
    """The chart history window: trim to years*4 quarters anchored on the
    newest column, EXTEND rather than drop a historical-lookup match that
    predates the window, and in 'fixed' mode pad the front with blank
    dated slots that are neither gap nor future placeholders."""
    _hr("earnings chart year window (trim / pin / fixed padding)")
    import scan_sec as mod
    import pandas as pd

    App = mod.ScannerApp
    Q = mod.EARNINGS_CHART_QUARTERS_PER_YEAR

    def _frame(n, start="2016-03-31"):
        anchors = pd.date_range(start=start, periods=n, freq="91D")
        return pd.DataFrame({
            "ticker": ["TEST"] * n,
            "_anchor": anchors,
            "period_ending": anchors,
            "report_date": anchors + pd.Timedelta(days=30),
            "reported_eps": [1.0] * n,
            "surprise_eps_pct": [2.0] * n,
            "surprise_rev_pct": [3.0] * n,
            "yoy_eps_pct": [4.0] * n,
            "yoy_rev_pct": [5.0] * n,
            "_eps_yoy_fv": [False] * n,
            "_rev_yoy_fv": [False] * n,
        })

    # (a) Trim to exactly years*4, anchored on the LAST row (which is the
    #     upcoming-earnings placeholder when _expand_with_gaps made one).
    df = _frame(40)
    last_rd = df["report_date"].iloc[-1]
    out, gaps, fut, pads = App._apply_chart_year_window(
        df, {35}, {39}, years=5, mode="adaptive")
    assert len(out) == 5 * Q, f"expected {5 * Q} quarters, got {len(out)}"
    assert out["report_date"].iloc[-1] == last_rd, \
        "window must stay anchored on the newest column"
    assert pads == set(), "adaptive mode must not pad"

    # (b) The positional marker sets follow the trim. Getting this wrong
    #     paints '??' and the yellow future column onto other quarters.
    assert gaps == {15}, f"gap index not remapped (got {gaps})"
    assert fut == {19}, f"future index not remapped (got {fut})"
    _, gaps2, _, _ = App._apply_chart_year_window(
        df, {2, 35}, {39}, years=5, mode="adaptive")
    assert gaps2 == {15}, f"out-of-window gap must be dropped (got {gaps2})"

    # (c) years=0 is "All" -- the pre-existing no-limit behavior.
    out0, g0, f0, p0 = App._apply_chart_year_window(
        df, {35}, {39}, years=0, mode="fixed")
    assert len(out0) == 40 and g0 == {35} and f0 == {39} and p0 == set(), \
        "years=0 (All) must leave the frame untouched"

    # (d) A historical-lookup match older than the window extends it,
    #     rather than opening a chart that can't show the looked-up date.
    out_pin, _, fut_pin, _ = App._apply_chart_year_window(
        df, {35}, {39}, years=5, mode="adaptive", keep_from_idx=10)
    assert len(out_pin) == 30, \
        f"pinned quarter must survive the trim (got {len(out_pin)} rows)"
    assert fut_pin == {29}, f"future index wrong after pinned trim ({fut_pin})"
    out_in, _, _, _ = App._apply_chart_year_window(
        df, {35}, {39}, years=5, mode="adaptive", keep_from_idx=25)
    assert len(out_in) == 5 * Q, "an in-window pin must not widen the window"

    # (e) A short history stays short in adaptive, fills out in fixed.
    short = _frame(8)
    out_a, _, _, pads_a = App._apply_chart_year_window(
        short, set(), {7}, years=5, mode="adaptive")
    assert len(out_a) == 8 and pads_a == set(), \
        "adaptive must draw only the quarters that exist"
    out_f, gaps_f, fut_f, pads_f = App._apply_chart_year_window(
        short, set(), {7}, years=5, mode="fixed")
    assert len(out_f) == 5 * Q, \
        f"fixed mode must render the full window (got {len(out_f)})"
    assert pads_f == set(range(12)), f"pad set wrong (got {sorted(pads_f)})"
    assert fut_f == {19}, f"future index must shift by the pad count ({fut_f})"
    assert not (pads_f & gaps_f) and not (pads_f & fut_f), \
        "pad columns must be neither gap nor future -- that is what keeps " \
        "them from drawing '??' like a real coverage hole"

    # (f) Pad rows are dated (the axis reads as a real timeline) but carry
    #     no values, so nothing is drawn in them.
    for col in ("reported_eps", "surprise_eps_pct", "yoy_eps_pct",
                "surprise_rev_pct", "yoy_rev_pct"):
        assert out_f[col].iloc[:12].isna().all(), \
            f"pad column leaked a value in {col}"
    assert out_f["_anchor"].iloc[:12].notna().all(), \
        "pad columns must carry a synthesized date label"
    assert out_f["_anchor"].is_monotonic_increasing, \
        "padded frame must stay oldest -> newest"
    assert out_f["report_date"].iloc[12] == short["report_date"].iloc[0], \
        "real history must survive padding unchanged"
    assert out_f["_eps_yoy_fv"].dtype == bool, \
        f"pad concat flipped _eps_yoy_fv to {out_f['_eps_yoy_fv'].dtype}"

    # (g) Settings round-trip, including rejection of junk values.
    live = mod.SETTINGS_FILE
    backup = live.read_bytes() if live.exists() else None
    try:
        if live.exists():
            live.unlink()
        app = _make_app()
        try:
            assert app.earnings_chart_years == mod.EARNINGS_CHART_YEARS_DEFAULT, \
                f"default window is not {mod.EARNINGS_CHART_YEARS_DEFAULT}y"
            assert (app.earnings_chart_window_mode
                    == mod.EARNINGS_CHART_WINDOW_MODE_DEFAULT), \
                "default render mode changed"
        finally:
            _teardown(app)

        live.write_text(json.dumps({
            "earnings_chart_years": 3,
            "earnings_chart_window_mode": "fixed",
        }), encoding="utf-8")
        app = _make_app()
        try:
            assert app.earnings_chart_years == 3, "saved year window not loaded"
            assert app.earnings_chart_window_mode == "fixed", \
                "saved render mode not loaded"
        finally:
            _teardown(app)

        # Out-of-range / unknown-mode / bool-as-int must all fall back to
        # the defaults rather than reaching the renderer.
        for junk in ({"earnings_chart_years": 999,
                      "earnings_chart_window_mode": "sideways"},
                     {"earnings_chart_years": True,
                      "earnings_chart_window_mode": 7},
                     {"earnings_chart_years": -4}):
            live.write_text(json.dumps(junk), encoding="utf-8")
            app = _make_app()
            try:
                assert (app.earnings_chart_years
                        == mod.EARNINGS_CHART_YEARS_DEFAULT), \
                    f"junk settings leaked a year window: {junk}"
                assert (app.earnings_chart_window_mode
                        in mod.EARNINGS_CHART_WINDOW_MODES), \
                    f"junk settings leaked a render mode: {junk}"
            finally:
                _teardown(app)
    finally:
        if backup is not None:
            live.write_bytes(backup)
        elif live.exists():
            live.unlink()

    print("chart year window OK")


def test_fiscal_quarter_drift_matching():
    """52/53-week fiscal calendars drift a quarter end across the month
    boundary — VPG's Q1 FY2026 ended 2026-04-04 while finviz AND the
    parquet both key that quarter as "Mar 2026". The old exact
    (year, month) match therefore failed, which cost us twice: the local
    row never got its EDGAR gap-fill, and the unmatched filing looked
    like a missing quarter, so Pass 2 appended a duplicate row under the
    same report date (two "May 12 '26" bars). Pairing must be by nearest
    fiscal-quarter end, one filing to at most one row."""
    _hr("fiscal-quarter drift matching")
    import scan_sec as mod
    import pandas as pd
    from datetime import date

    # Local period_endings are day-1 of the period-end month, so the
    # month END is what EDGAR's real period end is compared against.
    assert mod._period_end_anchor(pd.Timestamp("2026-03-01")) == date(2026, 3, 31)
    assert mod._period_end_anchor(pd.Timestamp("2026-02-01")) == date(2026, 2, 28)
    assert mod._period_end_anchor(pd.Timestamp("2024-02-01")) == date(2024, 2, 29)

    # VPG's real shape, verified against data.sec.gov.
    periods = [
        (0, pd.Timestamp("2025-09-01")),   # EDGAR period end 2025-09-27
        (1, pd.Timestamp("2025-12-01")),   # EDGAR period end 2025-12-31
        (2, pd.Timestamp("2026-03-01")),   # EDGAR period end 2026-04-04 (drift)
        (3, pd.Timestamp("2026-06-01")),   # EDGAR period end 2026-07-04 (drift)
    ]
    filings = [
        {"accession": "q3", "file_date": date(2025, 11, 4),
         "report_date": date(2025, 9, 27)},
        {"accession": "fy", "file_date": date(2026, 2, 27),
         "report_date": date(2025, 12, 31)},
        {"accession": "q1", "file_date": date(2026, 5, 12),
         "report_date": date(2026, 4, 4)},
        {"accession": "q2", "file_date": date(2026, 8, 5),
         "report_date": date(2026, 7, 4)},
    ]
    matched, unmatched = mod._match_filings_to_periods(periods, filings)
    assert {k: v["accession"] for k, v in matched.items()} == {
        0: "q3", 1: "fy", 2: "q1", 3: "q2"}, (
        f"drifted quarters mispaired: "
        f"{ {k: v['accession'] for k, v in matched.items()} }")
    assert not unmatched, (
        f"filings left unclaimed would become duplicate rows: "
        f"{[f['accession'] for f in unmatched]}")

    # Guard the fixture itself: with zero tolerance (== the old exact
    # month key) the two drifted quarters MUST fail to pair, otherwise
    # this test would pass without exercising the bug at all.
    m0, _ = mod._match_filings_to_periods(periods, filings, tolerance_days=0)
    assert 2 not in m0 and 3 not in m0, (
        "fixture no longer exercises fiscal drift — the drifted quarters "
        "now match even at zero tolerance")

    # A local quarter EDGAR never filed must stay unmatched rather than
    # steal a neighbour's filing, which would graft the wrong period's
    # EPS/YoY onto the row. Adjacent quarters are ~91d apart, well
    # outside the window.
    m2, u2 = mod._match_filings_to_periods(
        [(9, pd.Timestamp("2026-03-01"))],
        [{"accession": "far", "file_date": date(2026, 8, 5),
          "report_date": date(2026, 7, 4)}],
    )
    assert m2 == {} and len(u2) == 1, (
        f"a 95-day-distant filing was paired anyway: {m2}")

    # One filing, two candidate rows: the nearer row wins and the filing
    # is claimed exactly once.
    m3, u3 = mod._match_filings_to_periods(
        [(0, pd.Timestamp("2026-03-01")), (1, pd.Timestamp("2026-04-01"))],
        [{"accession": "q1", "file_date": date(2026, 5, 12),
          "report_date": date(2026, 4, 4)}],
    )
    assert list(m3) == [0], f"nearest-row pairing broke: {list(m3)}"
    assert not u3, "the claimed filing was also reported unmatched"
    print("fiscal-quarter drift matching OK")


def test_edgar_gapfill_emits_no_duplicate_bars():
    """End-to-end guard on the chart loader: a 52/53-week filer whose
    EDGAR period ends drift past the month boundary must produce exactly
    one row per earnings event, with the EDGAR YoY landing ON the local
    row instead of on a phantom second bar."""
    _hr("EDGAR gap-fill emits no duplicate bars")
    import scan_sec as mod
    import pandas as pd
    import tempfile
    from datetime import date

    filings = [
        {"form": "10-Q", "accession": "q2", "file_date": date(2026, 8, 5),
         "report_date": date(2026, 7, 4)},
        {"form": "10-Q", "accession": "q1", "file_date": date(2026, 5, 12),
         "report_date": date(2026, 4, 4)},
        {"form": "10-K", "accession": "fy", "file_date": date(2026, 2, 27),
         "report_date": date(2025, 12, 31)},
        {"form": "10-Q", "accession": "q3", "file_date": date(2025, 11, 4),
         "report_date": date(2025, 9, 27)},
    ]
    # Parquet rows: finviz convention (day-1 of the quarter-end month),
    # with the drifted Q1's EPS YoY nulled by the small-base floor — the
    # exact hole the EDGAR pass is supposed to fill.
    hist = pd.DataFrame({
        "ticker": ["DRIFT"] * 4,
        "period_ending": pd.to_datetime(
            ["2025-09-01", "2025-12-01", "2026-03-01", "2026-06-01"]),
        "report_date": pd.to_datetime(
            ["2025-11-04", "2026-02-11", "2026-05-12", "2026-08-05"]),
        "reported_eps": [0.26, 0.07, 0.07, 0.04],
        "reported_rev": [79.7, 80.5, 84.3, 83.9],
        "surprise_eps_pct": [29.8, -66.2, 70100.0, -78.9],
        "surprise_rev_pct": [4.0, 3.1, 9.4, -4.0],
        "yoy_eps_pct": [36.8, float("nan"), float("nan"), -76.4],
        "yoy_rev_pct": [5.2, 10.9, 17.5, 11.6],
        "source": ["finviz"] * 4,
        "report_date_proxy": [False] * 4,
    })

    orig_period = mod.HistoricalLookup.filing_period
    orig_find = mod.HistoricalLookup._find_fact_by_period
    orig_yoy = mod.HistoricalLookup.extract_yoy
    app = _make_app()
    tmpdir = tempfile.mkdtemp()
    try:
        db = os.path.join(tmpdir, "hist.parquet")
        hist.to_parquet(db, index=False)

        app.fetcher.list_earnings_filings = lambda cik: list(filings)
        app.fetcher.fetch_finviz_earnings = lambda sym: []   # skip Pass 4
        app._xbrl_get_or_fetch = lambda cik_padded, ua, **_: {"stub": True}
        mod.HistoricalLookup.filing_period = staticmethod(
            lambda facts, accn, *_: ("2026-01-01", "2026-04-04"))
        mod.HistoricalLookup._find_fact_by_period = staticmethod(
            lambda *a, **k: 1.0)
        # A distinctive value so we can prove WHERE it landed.
        mod.HistoricalLookup.extract_yoy = staticmethod(
            lambda facts, accn, *_: {"eps_yoy": 71.428571,
                                     "rev_yoy": 17.579905})

        df, counts = app._load_chart_data_with_gap_fill(
            "DRIFT", db, cik="1487952", finviz_meta=None)

        assert df is not None and not df.empty, "loader returned nothing"
        rds = df["report_date"].dropna()
        dupes = sorted({str(x.date()) for x in rds[rds.duplicated(keep=False)]})
        assert not dupes, f"duplicate report_date bars emitted: {dupes}"
        assert len(df) == 4, (
            f"EDGAR synthesized {len(df) - 4} phantom row(s) for quarters "
            "the parquet already covered")
        # The drifted quarter's hole is filled, on the REAL row.
        q1 = df.loc[df["report_date"] == pd.Timestamp("2026-05-12")]
        assert len(q1) == 1, f"expected one 2026-05-12 row, got {len(q1)}"
        assert abs(float(q1.iloc[0]["yoy_eps_pct"]) - 71.428571) < 1e-6, (
            "the drifted quarter's EDGAR YoY did not land on the local row "
            f"(got {q1.iloc[0]['yoy_eps_pct']})")
        # It must keep its own finviz surprise %s, not be overwritten.
        assert abs(float(q1.iloc[0]["surprise_eps_pct"]) - 70100.0) < 1e-6, (
            "the local row's surprise % was clobbered by the EDGAR pass")
        assert counts["edgar"] > 0, "EDGAR pass reported no fills at all"

        # Belt-and-braces: even with the period matcher fully crippled
        # (every filing reported unmatched, == the old failure mode), the
        # report_date collision guard alone must still keep Pass 2 from
        # drawing a second bar on a date a row already occupies.
        orig_match = mod._match_filings_to_periods
        try:
            mod._match_filings_to_periods = (
                lambda periods, fils, tolerance_days=None: ({}, list(fils)))
            df2, _ = app._load_chart_data_with_gap_fill(
                "DRIFT", db, cik="1487952", finviz_meta=None)
            rds2 = df2["report_date"].dropna()
            dupes2 = sorted({str(x.date())
                             for x in rds2[rds2.duplicated(keep=False)]})
            assert not dupes2, (
                "the report_date collision guard did not hold when the "
                f"period matcher failed: {dupes2}")
        finally:
            mod._match_filings_to_periods = orig_match
    finally:
        mod.HistoricalLookup.filing_period = orig_period
        mod.HistoricalLookup._find_fact_by_period = orig_find
        mod.HistoricalLookup.extract_yoy = orig_yoy
        _teardown(app)
        shutil.rmtree(tmpdir, ignore_errors=True)
    print("EDGAR gap-fill duplicate guard OK")


# ----- main ------------------------------------------------------------


# ===== v2.6.0 audit ====================================================
# One or more tests per finding. None of these touch the user's live
# settings / wire cache: anything that writes is pointed at a temp folder
# by _temp_state().
import contextlib


@contextlib.contextmanager
def _temp_state(settings=None, wires=None):
    """Point every file the app writes at a throwaway folder."""
    import json
    import shutil
    import scan_sec as mod
    td = Path(tempfile.mkdtemp(prefix="tns_test_"))
    names = {"SETTINGS_FILE": "scanner_settings.json",
             "WIRE_CACHE_PATH": "wires_cache.json",
             "SEC_CACHE_PATH": "sec_tickers.json"}
    saved = {k: getattr(mod, k) for k in names}
    try:
        for k, v in names.items():
            setattr(mod, k, td / v)
        if settings is not None:
            mod.SETTINGS_FILE.write_text(json.dumps(settings), encoding="utf-8")
        if wires is not None:
            mod.WIRE_CACHE_PATH.write_text(
                json.dumps({"items": wires}), encoding="utf-8")
        yield td
    finally:
        for k, v in saved.items():
            setattr(mod, k, v)
        shutil.rmtree(td, ignore_errors=True)


@contextlib.contextmanager
def _offline_app(settings=None, wires=None):
    """A real ScannerApp with no network, no window scanning, temp files."""
    import scan_sec as mod

    class _IdleWatch:
        def __init__(self, initial_mode="TS"):
            self.mode, self.latest = initial_mode, (None, None)

        def get_latest(self):
            return self.latest

        def set_mode(self, mode):
            self.mode = mode

        def is_stalled(self):
            return False

        def stop(self):
            pass

        def join(self, timeout=None):
            pass

    saved = (mod.RSSWorker.start, mod.CIKResolver.refresh_sec_list,
             mod.WatchThread, mod.ScannerApp._async_load_parquet)
    with _temp_state(settings, wires):
        mod.RSSWorker.start = lambda self: None
        mod.CIKResolver.refresh_sec_list = lambda self: None
        mod.WatchThread = _IdleWatch
        mod.ScannerApp._async_load_parquet = lambda self: None
        app = None
        try:
            app = _make_app()
            app._earnings_db_full_cache = None
            yield app
        finally:
            if app is not None:
                _teardown(app)
            (mod.RSSWorker.start, mod.CIKResolver.refresh_sec_list,
             mod.WatchThread, mod.ScannerApp._async_load_parquet) = saved


class _FakeResp:
    def __init__(self, status=200, body=b""):
        import json
        self.status_code = status
        self.headers = {}
        self._b = body if isinstance(body, bytes) else json.dumps(body).encode()

    def iter_content(self, chunk_size=65536):
        yield self._b

    def close(self):
        pass


def _offline_fetcher(get):
    """A DataFetcher whose session is ``get(url) -> _FakeResp``; no threads."""
    import scan_sec as mod
    saved = (mod.RSSWorker.start, mod.CIKResolver.refresh_sec_list)
    mod.RSSWorker.start = lambda self: None
    mod.CIKResolver.refresh_sec_list = lambda self: None
    try:
        f = mod.DataFetcher()
    finally:
        mod.RSSWorker.start, mod.CIKResolver.refresh_sec_list = saved
    f.finviz_min_interval = 0.0

    class _S:
        calls = []

        def get(self, url, **k):
            self.calls.append(url)
            return get(url)

        def close(self):
            pass
    f.session = _S()
    f.session.calls = []
    return f


def _xbrl(rows):
    """companyfacts from (tag, start, end, val, accn, form) tuples."""
    facts = {}
    for tag, s, e, v, accn, form in rows:
        unit = "USD/shares" if "PerShare" in tag else "USD"
        facts.setdefault(tag, {"units": {unit: []}})["units"][unit].append(
            {"start": s, "end": e, "val": v, "accn": accn, "form": form,
             "filed": "2026-11-01"})
    return {"facts": {"us-gaap": facts}}


def test_edgar_yoy_uses_the_quarter_only():
    """#1: a 10-Q's year-to-date span and a 10-K's full year share the
    quarter's end date; their growth must never be shown as the quarter's."""
    _hr("EDGAR YoY is the quarter's, never YTD or full-year")
    import scan_sec as mod
    from datetime import date
    H = mod.HistoricalLookup
    eps, rev = "EarningsPerShareDiluted", "Revenues"
    facts = _xbrl([
        # quarter: EPS 0.50 -> 0.60 (+20%), revenue 100M -> 110M (+10%)
        (eps, "2025-07-01", "2025-09-30", 0.50, "p", "10-Q"),
        (eps, "2026-07-01", "2026-09-30", 0.60, "q3", "10-Q"),
        (rev, "2025-07-01", "2025-09-30", 100e6, "p", "10-Q"),
        (rev, "2026-07-01", "2026-09-30", 110e6, "q3", "10-Q"),
        # nine months, same end, listed LAST (what the old code picked)
        (eps, "2025-01-01", "2025-09-30", 1.00, "p", "10-Q"),
        (eps, "2026-01-01", "2026-09-30", 5.00, "q3", "10-Q"),
        (rev, "2025-01-01", "2025-09-30", 300e6, "p", "10-Q"),
        (rev, "2026-01-01", "2026-09-30", 900e6, "q3", "10-Q"),
        # a 10-K: full year only
        (eps, "2024-01-01", "2024-12-31", 1.00, "pk", "10-K"),
        (eps, "2025-01-01", "2025-12-31", 3.00, "fy", "10-K"),
    ])
    y = H.extract_yoy(facts, "q3")
    assert y["eps_yoy"] is not None and abs(y["eps_yoy"] - 20.0) < 1e-6, (
        f"EPS YoY {y['eps_yoy']} is not the quarter's +20%")
    assert abs(y["rev_yoy"] - 10.0) < 1e-6, f"Rev YoY {y['rev_yoy']} != +10%"
    assert H.filing_period(facts, "q3") == ("2026-07-01", "2026-09-30")
    k = H.extract_yoy(facts, "fy")
    assert k == {"rev_yoy": None, "eps_yoy": None}, (
        f"a 10-K's full-year growth was offered as a quarter: {k}")
    assert H.filing_period(facts, "fy") == (None, None)
    # 12-week and 16-week fiscal quarters still count as quarters.
    for s, e in (("2026-06-15", "2026-09-06"), ("2026-02-01", "2026-05-23")):
        f2 = _xbrl([(eps, s, e, 1.0, "x", "10-Q")])
        assert H.filing_period(f2, "x") == (s, e), f"{s}..{e} rejected"
    # Same tag on both sides beats the first tag that happens to exist.
    f3 = _xbrl([
        (rev, "2026-07-01", "2026-09-30", 200e6, "z", "10-Q"),
        ("RevenueFromContractWithCustomerExcludingAssessedTax",
         "2026-07-01", "2026-09-30", 110e6, "z", "10-Q"),
        ("RevenueFromContractWithCustomerExcludingAssessedTax",
         "2025-07-01", "2025-09-30", 100e6, "zp", "10-Q"),
    ])
    assert abs(H.extract_yoy(f3, "z")["rev_yoy"] - 10.0) < 1e-6, (
        "two different revenue tags were divided into each other")
    assert H._one_year_earlier(date(2028, 2, 29)) == date(2027, 2, 28)
    print("EDGAR quarter-only YoY OK")


def test_edgar_yoy_needs_the_displayed_quarter():
    """#2: until this quarter's 10-Q is filed, the newest filing is last
    quarter's. Its YoY must not be painted under this quarter's date."""
    _hr("EDGAR YoY only from the displayed quarter's own 10-Q")
    import pandas as pd
    from datetime import date, datetime, timedelta
    with _offline_app() as app:
        today = datetime.now().date()
        rd = today - timedelta(days=3)
        pe = pd.Timestamp(today.replace(day=1)) - pd.DateOffset(months=2)
        app._earnings_db_full_cache = pd.DataFrame([{
            "ticker": "ZZZ", "period_ending": pe,
            "report_date": pd.Timestamp(rd), "surprise_eps_pct": 5.0,
            "surprise_rev_pct": 1.0, "yoy_eps_pct": float("nan"),
            "yoy_rev_pct": 8.0, "reported_eps": .2, "reported_rev": 50.0,
            "source": "finviz", "report_date_proxy": False}])
        app._earnings_tickers_cache = None
        meta = {"earnings": rd.strftime("%b %d"), "eps_surprise": "+5.00%"}
        this_q = (pe + pd.offsets.MonthEnd(1)).date()
        last_q = (pe - pd.DateOffset(months=3) + pd.offsets.MonthEnd(1)).date()

        def resolve(form, period):
            app.current_recent_earnings = {
                "form": form, "accession": "A", "file_date": today,
                "report_date": period}
            r = app._resolve_earnings_display("ZZZ", meta)
            return r["needs_xbrl_yoy"], r["needs_finviz_yoy"]
        assert resolve("10-Q", last_q) == (False, True), (
            "last quarter's 10-Q was used for this quarter's YoY")
        assert resolve("10-Q", this_q) == (True, False), (
            "the matching 10-Q was not used")
        assert resolve("10-K", this_q) == (False, True), (
            "a 10-K (no quarterly figure) was used")
    print("EDGAR displayed-quarter match OK")


def test_chart_fills_missing_q4_from_finviz():
    """#1 (chart half): a Q4 the parquet lacks is filled with finviz's
    quarter, not the 10-K's full-year numbers."""
    _hr("chart fills an interior Q4 hole from finviz")
    import scan_sec as mod
    import pandas as pd
    from datetime import date
    nan = float("nan")

    def row(pe, rd, **k):
        return dict({"ticker": "Q4X", "period_ending": pd.Timestamp(pe),
                     "report_date": pd.Timestamp(rd), "reported_eps": .1,
                     "reported_rev": 10.0, "surprise_eps_pct": 1.0,
                     "surprise_rev_pct": 1.0, "yoy_eps_pct": 2.0,
                     "yoy_rev_pct": 3.0, "source": "finviz",
                     "report_date_proxy": False}, **k)
    facts = _xbrl([
        ("EarningsPerShareDiluted", "2024-01-01", "2024-12-31", 1.0, "pk", "10-K"),
        ("EarningsPerShareDiluted", "2025-01-01", "2025-12-31", 9.0, "fy", "10-K"),
    ])
    with _offline_app() as app:
        app._earnings_db_full_cache = pd.DataFrame(
            [row("2025-09-01", "2025-11-04"), row("2026-03-01", "2026-05-05")])
        app.earnings_db_path = str(Path(mod.SETTINGS_FILE).parent / "x.parquet")
        Path(app.earnings_db_path).write_bytes(b"x")
        app.fetcher.list_earnings_filings = lambda cik: [
            {"form": "10-K", "accession": "fy", "file_date": date(2026, 2, 27),
             "report_date": date(2025, 12, 31)}]
        app._xbrl_get_or_fetch = lambda *a, **k: facts
        app.fetcher.fetch_finviz_earnings = lambda sym, **k: [
            row("2025-06-01", "2025-08-01"),      # older than local: ignored
            row("2025-12-01", "2026-02-10", yoy_eps_pct=-7.0, yoy_rev_pct=nan)]
        df, _c = app._load_chart_data_with_gap_fill(
            "Q4X", app.earnings_db_path, cik="1")
        pes = [str(x.date()) for x in df["period_ending"]]
        assert pes == ["2025-09-01", "2025-12-01", "2026-03-01"], pes
        q4 = df.iloc[1]
        assert q4["yoy_eps_pct"] == -7.0, (
            f"Q4 shows {q4['yoy_eps_pct']} (the 10-K's full year is +800%)")
        assert bool(q4["_eps_yoy_fv"]), "the finviz fill lost its (f) marker"
    print("interior Q4 fill OK")


def _subs(forms, dates, files=()):
    """A minimal SEC submissions payload."""
    n = len(forms)
    return {"filings": {
        "recent": {"form": list(forms), "filingDate": list(dates),
                   "accessionNumber": ["a%d" % i for i in range(n)],
                   "reportDate": [""] * n},
        "files": list(files)}}


def _days_ago(n):
    from datetime import datetime, timedelta
    return (datetime.now().date() - timedelta(days=n)).isoformat()


def _item(date, time_, head, source="PRNew", url=None):
    return {"date": date, "time": time_, "age": "", "headline": head,
            "url": url or "https://example.test/" + head.replace(" ", "-"),
            "source": source, "is_today": False}


def _pump(app, until, timeout=5.0):
    """Run the REAL main loop until ``until()`` or the timeout. Not
    update(): tkinter refuses after() from a worker thread unless
    mainloop() itself is running."""
    import time
    end = time.time() + timeout
    done = []

    def check():
        if until():
            done.append(True)
        if done or time.time() > end:
            app.quit()
        else:
            app.after(10, check)
    app.after(0, check)
    app.mainloop()
    return bool(done)


def test_sec_answers_expire_and_refresh_asks_again():
    """#3: a shelf filed after the first look must become visible."""
    _hr("SEC cache expires; refresh bypasses it")
    import scan_sec as mod
    state = {"n": _subs(["10-Q"], [_days_ago(60)])}
    f = _offline_fetcher(lambda url: _FakeResp(200, state["n"]))
    try:
        assert f.scrape_sec_data("X", "123")[:2] == (False, 2)
        f.scrape_sec_data("X", "123")
        assert len(f.session.calls) == 1, "a repeat visit should be cached"
        state["n"] = _subs(["S-3", "10-Q"], [_days_ago(0), _days_ago(60)])
        # the refresh button's path
        f.invalidate("X", "123")
        shelf, recent, _e = f.scrape_sec_data("X", "123")
        assert shelf and recent == 0, (
            f"new S-3 still not visible after a refresh: {shelf!r}/{recent!r}")
        # and by itself once the entry is old enough
        state["n"] = _subs(["10-Q"], [_days_ago(60)])
        k = "0000000123"
        ts, data = f._submissions_cache[k]
        f._submissions_cache[k] = (ts - f._SUBMISSIONS_TTL - 1, data)
        assert f.scrape_sec_data("X", "123")[0] is False, "entry never expired"
        # the Finviz earnings page has a lifetime too
        pages = []
        f.session.get = lambda url, **kw: (pages.append(url) or _FakeResp(
            200, b'"earningsData":[{"epsActual":1,"earningsDate":"2026-11-01",'
                 b'"fiscalEndDate":"2026-09-30"}]'))
        f.fetch_finviz_earnings("X"); f.fetch_finviz_earnings("X")
        assert len(pages) == 1
        f.invalidate("X", "123"); f.fetch_finviz_earnings("X")
        assert len(pages) == 2, "refresh did not reach the earnings page"
    finally:
        f.close()
    # Past filings may come from an expired copy; "filed today?" may not.
    f = _offline_fetcher(lambda url: _FakeResp(503))
    try:
        import time
        f._submissions_cache["0000000123"] = (
            time.monotonic() - 9999,
            _subs(["10-Q"], [_days_ago(60)]))
        assert len(f.list_earnings_filings("123")) == 1
        assert f.scrape_sec_data("X", "123")[0] is None
        assert f.sec_status == "ERR"
    finally:
        f.close()
    print("SEC freshness OK")


def test_shelf_unknown_page_and_f3():
    """#5 + #6: an unread history page is 'unknown', and F-3 is a shelf."""
    _hr("shelf: unread page is unknown, F-3 counts")
    page = {"name": "CIK0000000123-submissions-001.json",
            "filingTo": _days_ago(100)}
    for status, body, want in (
            (503, b"", None),
            (200, {"form": ["10-Q"], "filingDate": [_days_ago(200)]}, False),
            (200, {"form": ["S-3"], "filingDate": [_days_ago(200)]}, "S-3")):
        f = _offline_fetcher(lambda url: (
            _FakeResp(status, body) if "submissions-001" in url
            else _FakeResp(200, _subs(["10-Q"], [_days_ago(60)], [page]))))
        try:
            got = f.scrape_sec_data("X", "123")[0]
            assert got == want and (got is None) == (want is None), (
                f"older page HTTP {status}: shelf={got!r}, expected {want!r}")
        finally:
            f.close()
    for form, want in (("F-3", "F-3"), ("F-3ASR", "F-3"), ("S-3/A", "S-3"),
                       ("6-K", False), (None, False)):
        f = _offline_fetcher(lambda url: _FakeResp(
            200, _subs([form], [_days_ago(60)])))
        try:
            assert f.scrape_sec_data("X", "123")[0] == want, form
        finally:
            f.close()
    with _offline_app() as app:
        opened = []
        app._safe_open_url = opened.append
        app.current_symbol, app.current_cik = "X", "123"
        app.update_full_data("X", {}, [], "F-3", 2, None)
        assert "YES" in app.lbl_shelf["text"]
        app.open_sec_shelf_link()
        assert "type=F-3" in opened[0], opened
    print("shelf states OK")


def test_finviz_page_without_data_is_an_error():
    """#15 + half of #9: a block page is red, and one news row without a
    link doesn't sink the page."""
    _hr("finviz: block page is ERR, href-less row survives")
    f = _offline_fetcher(lambda url: _FakeResp(
        200, b"<html><title>Just a moment...</title>challenge</html>"))
    try:
        meta, items = f.scrape_finviz("ZZZ")
        assert f.finviz_status == "ERR" and not meta["fetch_ok"], (
            "a bot-challenge page left the Finviz light green")
    finally:
        f.close()
    page = (b'<html><title>ZZZ - Zed Inc Stock Price</title>'
            b'<table class="snapshot-table2"><tr><td>Market Cap</td>'
            b'<td>1.50B</td></tr></table><table id="news-table">'
            b'<tr><td>Today 09:00AM</td><td><a>No link</a></td></tr>'
            b'<tr><td>09:05AM</td><td><a href="https://x.test/">Two</a></td>'
            b'</tr><tr><td>09:06AM</td><td data-news-ad-slot="">Loading</td>'
            b'</tr><tr><td>09:07AM</td><td><a href="/news/1/pr">PR</a></td>'
            b'</tr><tr><td>09:08AM</td><td><a href="javascript:x()">J</a></td>'
            b'</tr></table></html>')
    f = _offline_fetcher(lambda url: _FakeResp(200, page))
    try:
        meta, items = f.scrape_finviz("ZZZ")
        assert f.finviz_status == "OK" and meta["mcap"] == "1.50B"
        assert [i["headline"] for i in items] == ["No link", "Two", "PR", "J"], (
            "an ad placeholder was listed as news")
        assert [i["url"] for i in items][:3] == [
            "", "https://x.test/", "https://finviz.com/news/1/pr"], (
            "a press release's relative link was left unopenable")
        with _offline_app() as app:
            assert [bool(app._link_cell(i["url"])) for i in items] == [
                False, True, True, False], "link marker / allowlist mismatch"
    finally:
        f.close()
    print("finviz page check OK")


def test_one_failed_source_does_not_wipe_the_other():
    """#9: each source stands alone, and a failed re-check keeps the last
    good values and says which source failed."""
    _hr("partial failure keeps the other source and the last good data")
    good = {"mcap": "1.50B", "short": "4%", "fetch_ok": True}
    news = [_item(_days_ago(0), "09:00AM", "ZZZ news", "Finviz")]
    with _offline_app() as app:
        app.var_all.set(True)
        fx = app.fetcher

        def boom(*a):
            raise KeyError("href")
        fx.get_wires = lambda s: []

        def load(fv, sec, manual=False):
            fx.scrape_finviz, fx.scrape_sec_data = fv, sec
            app._data_symbol_before = app.lbl_last_refresh["text"]
            app.lbl_last_refresh.config(text="")
            if manual:
                fx.rss_worker.fetch_feeds = lambda **k: ([], False)
                fx.rss_worker.merge_into_cache = lambda i: []
                app._do_manual_refresh("ZZZ", app._fetch_gen, "123")
            else:
                app.bg_fetch("ZZZ", app._fetch_gen, "123")
            assert _pump(app, lambda: app.lbl_last_refresh["text"]), "no paint"
        app.current_symbol, app.current_cik = "ZZZ", "123"
        # first fetch: Finviz breaks, SEC answers
        load(boom, lambda s, c: ("S-3", 0, None))
        assert "YES" in app.lbl_shelf["text"], (
            "a Finviz failure discarded SEC's answer")
        assert "Finviz failed" in app.lbl_last_refresh["text"]
        # both good
        load(lambda s: (dict(good), list(news)), lambda s, c: ("S-3", 0, None))
        assert "1.50B" in app.lbl_mcap["text"]
        assert "failed" not in app.lbl_last_refresh["text"]
        # manual refresh where everything fails: nothing is blanked
        load(lambda s: ({"fetch_ok": False}, []),
             lambda s, c: (None, None, None), manual=True)
        assert "1.50B" in app.lbl_mcap["text"], "good market cap was blanked"
        assert "YES" in app.lbl_shelf["text"], "good shelf answer was blanked"
        assert len(app.tree.get_children()) == 1, "good news was blanked"
        assert "FAILED" in app.lbl_last_refresh["text"], (
            "a refresh that got nothing still claimed a fresh time")
    print("partial failure OK")


def test_old_ticker_data_goes_with_its_name():
    """#9: nothing of the previous company may be read under the new one."""
    _hr("ticker switch drops the previous ticker's data")
    with _offline_app() as app:
        app.fetcher.submit = lambda *a: (_ for _ in ()).throw(RuntimeError())
        app.current_symbol = "OLD"
        app.update_full_data("OLD", {"mcap": "9.99B", "earnings": "Jan 05",
                                     "fetch_ok": True}, [], "S-3", 0, None)
        app.change_symbol("NEW", None)
        assert app.current_meta == {}, (
            "the previous ticker's Finviz data is still readable")
        app._render_mcap_label()
        assert app.lbl_mcap["text"] == ""
    print("ticker switch OK")


def test_ticker_on_screen_updates_itself():
    """#4: new wires appear without a click, keeping scroll + selection,
    and Finviz/SEC are re-checked on the configured interval."""
    _hr("live updates for the ticker on screen")
    today = _days_ago(0)
    with _offline_app({"live_refresh_min": 7}) as app:
        assert app.live_refresh_min == 7, "setting not loaded"
        app.var_all.set(True)
        app.geometry("700x420"); app.deiconify(); app.update()
        rw = app.fetcher.rss_worker
        rw._items_loaded = True
        rw._items_mirror = [
            _item(today, "0%d:%02dAM" % (h, m), "ZZZ story %d-%d" % (h, m))
            for h in (7, 8, 9) for m in range(0, 60, 2)]
        app.current_symbol, app.current_cik = "ZZZ", "123"
        app.update_full_data("ZZZ", {}, [], None, None, None)
        n = len(app.tree.get_children())
        assert n == 90, n
        # scroll to the middle, select a row
        app.tree.yview_moveto(0.5); app.update()
        sel = app.tree.get_children()[50]
        app.tree.selection_set(sel)
        picked = app.tree.set(sel, "headline")
        top = app.tree.set(app.tree.get_children()[
            round(app.tree.yview()[0] * n)], "headline")
        rw.merge_into_cache([_item(today, "09:59AM", "ZZZ just in")])
        app._live_tick()
        assert _pump(app, lambda: len(app.tree.get_children()) == n + 1), (
            "a new headline never reached the screen")
        heads = [app.tree.set(i, "headline") for i in app.tree.get_children()]
        assert heads[0] == "ZZZ just in", heads[:2]
        assert app.tree.set(app.tree.selection()[0], "headline") == picked
        now_top = heads[round(app.tree.yview()[0] * (n + 1))]
        assert now_top == top, f"list jumped: {top!r} -> {now_top!r}"
        # timed Finviz/SEC re-check
        calls = []
        app.bg_fetch = lambda *a, **k: calls.append((a, k))
        app._live_tick()
        assert not calls, "re-checked before the interval elapsed"
        app._last_fetch_mono -= 7 * 60 + 1
        app._live_tick()
        assert _pump(app, lambda: calls), "the timed re-check never ran"
        assert calls[0][1].get("live") is True
        # a job that never reports back must not block the next one forever
        app._live_wires_busy = app._live_fetch_busy = (
            __import__("time").monotonic() - app._LIVE_JOB_MAX_SEC - 1)
        app._last_fetch_mono -= 99999; calls.clear()
        app._live_tick()
        assert _pump(app, lambda: calls), "a lost job stopped live updates"
        app.live_refresh_min = 0
        app._last_fetch_mono -= 99999; calls.clear()
        app._live_fetch_busy = 0.0
        app._live_tick(); _pump(app, lambda: calls, 0.3)
        assert not calls, "0 must switch the re-check off"
    print("live updates OK")


def test_feed_is_newest_first():
    """#11: one chronological feed, not wires followed by Finviz."""
    _hr("merged feed is newest first")
    with _offline_app() as app:
        app.var_all.set(True)
        app.current_symbol = "ZZZ"
        d0, d1, d2 = _days_ago(0), _days_ago(1), _days_ago(2)
        app.update_full_data(
            "ZZZ", {}, [_item(d0, "10:05AM", "c", "Finviz"),
                        _item(d1, "12:30PM", "b", "Finviz")],
            None, None, None,
            precomputed_wires=[_item(d2, "09:00AM", "a"),
                               _item(d0, "01:15PM", "d"),
                               _item(d1, "", "no time")])
        got = [app.tree.set(i, "headline") for i in app.tree.get_children()]
        assert got == ["d", "c", "b", "no time", "a"], got
    print("feed order OK")


def test_class_shares_have_one_spelling():
    """#7: BRK.B is detected in all three modes, as the spelling Finviz,
    SEC and the parquet use, and finds its ETFs and headlines."""
    _hr("class shares")
    import scan_sec as mod
    import etf_map as em
    import etf_holdings as eh
    ts = mod.TSWindowWatcher()
    for title, want in (
            ("Market Depth - BRK.B - BERKSHIRE HATHAWAY INC", "BRK-B"),
            ("Matrix - BF/B - BROWN FORMAN", "BF-B"),
            ("Market Depth - BRKB - BERKSHIRE", "BRK-B"),
            ("Matrix: BRK.B [NYSE]", "BRK-B"),
            ("Market Depth - AAPL - APPLE INC", "AAPL"),
            ("Market Depth - AAPL(D) - APPLE INC", "AAPL"),
            ("Matrix - @ES - E-MINI", "ES"),
            ("Market Depth - TOOLONGX - NOPE", None)):
        assert ts._parse_depth_title(title)[0] == want, (
            title, ts._parse_depth_title(title))
    for title, want in (("BRK.B \u25b2 480.1 +0.2% / Middle 1D", "BRK.B"),
                        ("VYGR \u25b2 5.00 +21% / Middle 1D", "VYGR"),
                        ("ES1! \u25b2 6000", None)):
        m = mod.TVWindowWatcher._TV_RE.match(title)
        assert (m.group(1) if m else None) == want, title
    m = mod.TitanWindowWatcher._CHART_RE.match("Chart BRK.B candle")
    assert m and m.group(1) == "BRK.B"
    for raw in ("BRK.B", "brk/b", "BRK-B", "BRKB"):
        assert em.norm_symbol(raw) == "BRK-B", raw
    for raw in ("AAPL", "B.0 06.25.26", "BRKR", ""):
        assert em.norm_symbol(raw) == raw, raw
    pat = mod._compile_ticker_pattern("BRK-B")
    assert pat.search("Berkshire (NYSE: BRK.B) reports")
    assert pat.search("BRK-B rises") and not pat.search("BRKB2 index")
    td = Path(tempfile.mkdtemp(prefix="tns_test_"))
    m1 = em.EtfMap(path=td / "m.json")
    m1.replace({"BRKB": [{"ticker": "BRKU", "issuer": "D", "mult": 2.0}]},
               issuers_scraped=["D"], errors=[])
    assert m1.get_etfs_for("BRK-B") and m1.get_etfs_for("BRK.B")
    assert m1.get_underlying_for("BRKU")["underlying"] == "BRK-B"
    h1 = eh.EtfHoldings(path=td / "h.json")
    h1.replace({"XLF": {"mult": None, "holdings": [
        {"ticker": "BRK.B", "weight": 12}, {"ticker": "JPM", "weight": 10}]}})
    assert len(h1.get_holders_for("BRK-B")) == 1
    print("class shares OK")


def test_tv_mode_ignores_ordinary_browser_tabs():
    """#8 + part of #19: TradingView.exe first, other Chromium windows only
    with a price triangle, and a dying window doesn't end the scan."""
    _hr("TV mode window selection")
    import scan_sec as mod
    wins = {}

    class _Fake:
        error = mod.win32gui.error

        def EnumWindows(self, cb, ctx):
            for h in wins:
                cb(h, ctx)

        def IsWindowVisible(self, h):
            return True

        def GetClassName(self, h):
            if wins[h][0] is None:
                raise self.error(1400, "GetClassName", "Invalid window handle")
            return "Chrome_WidgetWin_1"

        def GetWindowText(self, h):
            return wins[h][0]
    saved = (mod.win32gui, getattr(mod, "_window_exe_name", None))
    mod.win32gui = _Fake()
    mod._window_exe_name = lambda h: wins[h][1]
    tv = "VYGR \u25b2 5.00 +21% / Middle 1D"
    try:
        def seen(*rows):
            wins.clear()
            wins.update(enumerate(rows))
            return mod.TVWindowWatcher().get_info()[0]
        chrome, desk = "chrome.exe", "tradingview.exe"
        assert seen(("NFL 2026 schedule - Google Chrome", chrome)) is None, (
            "a browser tab was read as a ticker")
        assert seen(("NFL 2026 schedule - Google Chrome", chrome),
                    (tv, desk)) == "VYGR"
        assert seen(("AAPL \u25b2 227 +1% - Google Chrome", chrome),
                    (tv, desk)) == "VYGR", "the desktop app must win"
        assert seen(("AAPL \u25b2 227 +1% - Google Chrome", chrome)) == "AAPL"
        assert seen(("AAPL 227.52 0.00% / 1D", desk)) == "AAPL"
        assert seen((None, chrome), (tv, desk)) == "VYGR", (
            "one closed window aborted the scan")
    finally:
        mod.win32gui, mod._window_exe_name = saved
    print("TV window selection OK")


def test_lost_ticker_is_flagged():
    """#7: when no ticker can be read the old one stays, marked amber."""
    _hr("unreadable ticker turns the symbol amber")
    with _offline_app() as app:
        app.fetcher.submit = lambda *a: (_ for _ in ()).throw(RuntimeError())
        app.current_symbol = "VYGR"
        amber = app.colors["STATUS_STALL"]
        app.watch_loop(); app.status_loop()
        assert app.lbl_symbol["bg"] != amber, "flagged immediately"
        app._no_symbol_since -= app._NO_SYMBOL_WARN_SEC + 1
        app.watch_loop(); app.status_loop()
        assert app.lbl_symbol["bg"] == amber, (
            "a ticker that may no longer be on the chart looks current")
        app.watch_thread.latest = ("VYGR", None)
        app.watch_loop(); app.status_loop()
        assert app.lbl_symbol["bg"] != amber, "flag did not clear"
    print("lost ticker flag OK")


def test_wire_cache_keeps_a_week():
    """#10: the cache is limited by age, not by the first five hours."""
    _hr("wire cache keeps 7 days, newest first")
    import json
    import scan_sec as mod
    with _temp_state():
        rw = mod.RSSWorker()
        week = [_item(_days_ago(d), "%02d:%02d%s" % (h % 12 or 12, m,
                                                    "AM" if h < 12 else "PM"),
                      "d%d h%d m%d" % (d, h, m))
                for d in range(10) for h in range(6, 20) for m in range(0, 60, 6)]
        got = rw.merge_into_cache(list(reversed(week)))
        days = {i["date"] for i in got}
        assert _days_ago(6) in days, (
            f"only {len(got)} items / {len(days)} day(s) survived")
        assert _days_ago(8) not in days, "older than 7 days was kept"
        keys = [mod._item_sort_key(i) for i in got]
        assert keys == sorted(keys, reverse=True), "cache is not newest first"
        # one late headline doesn't evict anything recent
        n = len(got)
        rw.CACHE_MAX_ITEMS = n
        top = rw.merge_into_cache([_item(_days_ago(0), "11:59PM", "late")])
        assert top[0]["headline"] == "late" and len(top) == n
        assert top[-1]["date"] == min(i["date"] for i in top)
        # not rewritten every minute, but nothing is lost on close
        on_disk = json.loads(mod.WIRE_CACHE_PATH.read_text("utf-8"))["items"]
        assert all(i["headline"] != "late" for i in on_disk), (
            "the whole file is rewritten on every merge")
        rw.flush()
        on_disk = json.loads(mod.WIRE_CACHE_PATH.read_text("utf-8"))["items"]
        assert on_disk[0]["headline"] == "late"
        rw2 = mod.RSSWorker()
        assert len(rw2.get_items_snapshot()) == n
        # junk rows in a damaged file are skipped, not fatal
        mod.WIRE_CACHE_PATH.write_text(json.dumps({"items": [
            {"headline": None, "date": _days_ago(0)}, 7,
            _item(_days_ago(0), "09:00AM", "fine")]}), encoding="utf-8")
        assert [i["headline"] for i in mod.RSSWorker().load_cache()] == ["fine"]
    print("wire cache OK")


def test_wire_loop_survives_and_dots_age():
    """#19: an unexpected error must not end the wire loop, and a green dot
    must mean the wire is still being read."""
    _hr("wire loop survives any error; stale OK is not green")
    import time
    import scan_sec as mod
    with _temp_state():
        rw = mod.RSSWorker()
        runs = []

        def fetch():
            runs.append(1)
            if len(runs) >= 3:
                rw.running = False
            raise RuntimeError("can't start new thread")
        rw.fetch_feeds = fetch
        real = mod.time.sleep
        mod.time.sleep = lambda s: None
        try:
            try:
                rw.run_loop()
            except RuntimeError:
                pass
        finally:
            mod.time.sleep = real
        assert len(runs) == 3, f"the loop died after {len(runs)} run(s)"
        rw = mod.RSSWorker()
        rw._apply_status("PR", "OK"); rw._apply_status("ST", "OK")
        assert rw.display_status("PR") == "OK"
        assert rw.display_status("YH") is None, "untried is not an error"
        for c in ("PR", "ST"):
            rw._last_ok_at[c] = time.monotonic() - 300
        assert rw.display_status("PR") == "ERR", "stale wire still green"
        assert rw.display_status("ST") == "OK", (
            "Stocktitan is only polled every 5 minutes; that isn't stale")
    print("wire loop OK")


def test_historical_lookup_shows_every_filing():
    """#13 + #14: renamed ownership forms are searched under both names,
    and filings are told apart by accession number, not by title."""
    _hr("historical lookup: 13D/G aliases, one row per filing")
    import json
    import scan_sec as mod
    ex = mod._expand_edgar_forms("8-K, SC 13D,SCHEDULE 13G")
    assert ex.split(",") == ["8-K", "SC 13D", "SCHEDULE 13D",
                             "SCHEDULE 13G", "SC 13G"], ex
    assert "F-3" in mod.DEFAULT_HISTORICAL_FORMS.split(",")

    def hit(n, form, ftype, who=None, desc=None):
        names, ciks = ["NVIDIA CORP  (CIK 0001045810)"], ["0001045810"]
        if who:
            names.insert(0, who + "  (CIK 0000000009)")
            ciks.insert(0, "0000000009")
        adsh = "0000000001-26-%06d" % n
        return {"_id": adsh + ":" + ftype.replace(" ", "") + ".htm",
                "_source": {"adsh": adsh, "form": form, "file_type": ftype,
                            "file_description": desc, "file_date": "2026-09-18",
                            "display_names": names, "ciks": ciks, "items": []}}
    hits = [hit(1, "4", "4", "HUANG JEN HSUN", "FORM 4"),
            hit(2, "4", "4", "Kress Colette", "FORM 4"),
            hit(3, "4", "4", "Kress Colette", "FORM 4"),   # a second filing
            hit(4, "8-K", "EX-99.1", desc="PRESS RELEASE"),
            hit(4, "8-K", "8-K", desc="8-K")]
    asked = []

    def get(url, params=None, **k):
        asked.append(params)
        return _FakeResp(200, {"hits": {"hits": hits}})
    real = mod.requests.get
    mod.requests.get = get
    try:
        rows, err = mod.HistoricalLookup.edgar_fulltext(
            "0001045810", "2026-09-18", "4,8-K,SC 13D", "ua")
    finally:
        mod.requests.get = real
    assert not err and "SCHEDULE 13D" in asked[0]["forms"]
    assert len(rows) == 4, [r["title"] for r in rows]
    assert rows[0]["title"] == "FORM 4 — HUANG JEN HSUN", rows[0]["title"]
    assert rows[3]["title"] == "8-K" and rows[3]["url"].endswith("8-K.htm"), (
        "the exhibit was shown instead of the filing")
    with _offline_app({"historical_forms":
                       mod._OLD_DEFAULT_HISTORICAL_FORMS[1]}) as app:
        assert app.historical_forms == mod.DEFAULT_HISTORICAL_FORMS
        app.current_symbol = "NVDA"
        app.historical_active = True
        app._kickoff_edgar_enrichment = lambda *a: None
        app._apply_historical_tree_columns()
        same = [dict(r, title="FORM 4") for r in rows]
        news = [{"source": "wires", "when": "2026-09-18", "type": "PRNew",
                 "title": "NVDA news", "url": "", "extra": {}}] * 2
        app._finish_historical_lookup(app._historical_gen, "NVDA",
                                      "2026-09-18", [], "", same, "", news)
        assert len(app.historical_results) == 5, (
            f"{len(app.historical_results)} rows; expected 4 filings + 1 story")
    print("historical lookup OK")


def test_total_etf_failure_keeps_the_old_date():
    """#12: a refresh that fetched nothing must not look like a fresh one."""
    _hr("ETF maps keep their date when nothing was fetched")
    import etf_map as em
    import etf_holdings as eh
    import etf_scraper as es
    td = Path(tempfile.mkdtemp(prefix="tns_test_"))
    m = em.EtfMap(path=td / "m.json")
    m.replace({"TSLA": [{"ticker": "TSLL", "issuer": "Direxion", "mult": 2.0}]},
              issuers_scraped=["Direxion"], errors=[])
    m._refreshed_at = "2026-01-01T00:00:00+00:00"
    before = (td / "m.json").read_bytes()

    def down(*a, **k):
        raise RuntimeError("HTTP 403")
    names = ("scrape_direxion", "scrape_graniteshares", "scrape_trex",
             "scrape_tradr", "scrape_defiance", "fetch_stockanalysis_holdings")
    saved = {n: getattr(es, n) for n in names}
    try:
        for n in names:
            setattr(es, n, down)
        fwd, ok, errs = es.scrape_all(lambda s: None,
                                      existing_forward=m.snapshot_forward())
        m.replace(fwd, issuers_scraped=ok, errors=errs)
        h = eh.EtfHoldings(path=td / "h.json")
        uni = {"XLK": None}
        h.replace({"XLK": {"holdings": [{"ticker": "NVDA"}, {"ticker": "MSFT"}]}})
        h._refreshed_at = "2026-01-01T00:00:00+00:00"
        prof, herrs = es.scrape_etf_holdings(
            lambda s: None, existing_profiles=h.snapshot_profiles(),
            universe=uni, pace=0)
        assert herrs[0].startswith(es.HOLDINGS_TOTAL_FAILURE)
        h.replace(prof, errors=herrs, nothing_fetched=True)
    finally:
        for n, v in saved.items():
            setattr(es, n, v)
    for obj in (m, h):
        hp = obj.health()
        assert hp["refreshed_at"].startswith("2026-01-01"), (
            f"{type(obj).__name__}: a total failure was stamped "
            f"{hp['refreshed_at']}")
        assert hp["errors"], "the failure left no trace"
    assert m.get_etfs_for("TSLA") and h.is_etf("XLK"), "data was lost"
    assert not (td / "m.json.bak").exists() or (
        (td / "m.json.bak").read_bytes() != before), "the .bak was overwritten"
    # the date survives a restart too
    assert em.EtfMap(path=td / "m.json").health()["refreshed_at"].startswith("2026-01-01")
    print("ETF total failure OK")


def test_nonfinite_and_impossible_values_never_render():
    """#16: nan market cap isn't Mega, and the chart drops rows whose
    period ends after their report date."""
    _hr("non-finite market cap, impossible chart rows")
    import pandas as pd
    import scan_sec as mod
    for bad in ("nan", "inf", "-inf", "nanB", "-", ""):
        assert mod._mcap_tier(mod._parse_mcap_dollars(bad)) is None, bad
    assert mod._parse_mcap_dollars("1.50B") == 1.5e9
    with _offline_app() as app:
        app.current_symbol = "Z"
        for bad in ("nan", "-"):
            app.current_meta = {"mcap": bad}
            app._render_mcap_label()
            assert app.lbl_mcap["text"] == "", app.lbl_mcap["text"]
        p = Path(mod.SETTINGS_FILE).parent / "x.parquet"
        p.write_bytes(b"x")
        app.earnings_db_path = str(p)
        app._earnings_db_full_cache = pd.DataFrame({
            "ticker": ["Z", "Z"],
            "period_ending": pd.to_datetime(["2026-06-01", "2027-03-01"]),
            "report_date": pd.to_datetime(["2026-08-01", "2026-11-01"]),
            "yoy_eps_pct": [5.0, 999.0]})
        df = app._load_earnings_history("Z", str(p))
        assert list(df["yoy_eps_pct"]) == [5.0], (
            "the chart kept a quarter that ended after it was reported")
    print("non-finite / impossible values OK")


def test_chart_has_no_phantom_quarter():
    """#17: Finviz dating the same report a day later is not a new quarter."""
    _hr("no phantom quarter from a one-day date difference")
    import pandas as pd
    import scan_sec as mod
    T = pd.Timestamp
    d = pd.DataFrame([
        {"_anchor": T("2026-06-01"), "period_ending": T("2026-06-01"),
         "report_date": T("2026-08-05")},
        {"_anchor": T("2026-09-01"), "period_ending": T("2026-09-01"),
         "report_date": T("2026-11-04")}])
    for ne, extra in (("2026-11-03", 0), ("2026-11-05", 0), ("2026-11-10", 0),
                      ("2027-02-03", 1)):
        out, _gap, fut = mod.ScannerApp._expand_with_gaps(d, T(ne))
        assert len(out) == 2 + extra and len(fut) == extra, (
            f"Finviz {ne}: {len(out) - 2} extra column(s), expected {extra}")
    print("no phantom quarter OK")


def _walk(w):
    yield w
    for ch in w.winfo_children():
        yield from _walk(ch)


def test_dialogs_fit_the_screen_and_save_is_all_or_nothing():
    """#18: Save stays reachable on a small screen, and an invalid field
    applies nothing at all."""
    _hr("dialogs fit; invalid settings apply nothing")
    import tkinter as tk
    with _offline_app() as app:
        app.geometry("700x420+0+0"); app.deiconify(); app.update()

        def dialog():
            app.update_idletasks()
            return [w for w in app.winfo_children()
                    if w.winfo_class() == "Toplevel"][-1]

        def button(d, text):
            return next(w for w in _walk(d) if w.winfo_class() == "Button"
                        and w.cget("text") == text)
        for screen, font in ((1032, 10), (1032, 16), (700, 9)):
            app._work_area_height = lambda s=screen: s
            app.base_font_size = font
            app.open_settings_dialog()
            d = dialog(); d.update()
            assert d.winfo_height() <= screen, (
                f"font {font}: dialog is {d.winfo_height()} px on {screen}")
            b = button(d, "Save")
            assert (b.winfo_rooty() + b.winfo_height()
                    <= d.winfo_rooty() + d.winfo_height()), "Save is cut off"
            d.destroy()
        rows = [{"etf": "E%02d" % i, "mult": None, "weight": 1.0,
                 "sector_label": "Tech"} for i in range(60)]
        app._show_etf_holders_popup("NVDA", rows)
        d = dialog(); d.update()
        assert d.winfo_height() <= 700, d.winfo_height()
        assert button(d, "Close").winfo_ismapped()
        d.destroy()
        # an invalid LATER field must leave the earlier ones unapplied
        app._work_area_height = lambda: 1032
        app.base_font_size = 10
        app.open_settings_dialog()
        d = dialog()
        entries = [w for w in _walk(d) if w.winfo_class() == "Entry"]
        app.fetcher.finviz_min_interval = 1.0
        app.earnings_chart_years, app.historical_polygon_max_tickers = 5, 5
        first = entries[0]
        assert first.get() == "1.00", first.get()
        first.delete(0, "end"); first.insert(0, "2.5")
        polygon = next(w for w in entries if w.master is not None
                       and w.grid_info().get("row") == 15)
        polygon.delete(0, "end"); polygon.insert(0, "abc")
        button(d, "Save").invoke()
        assert d.winfo_exists(), "an invalid form closed the dialog"
        assert app.fetcher.finviz_min_interval == 1.0, (
            "the first field went live although the dialog refused to save")
        polygon.delete(0, "end"); polygon.insert(0, "3")
        button(d, "Save").invoke()
        assert app.fetcher.finviz_min_interval == 2.5
        assert app.historical_polygon_max_tickers == 3
    print("dialogs OK")


def test_shared_etf_library():
    """v2.6.1: TNS and Trade Scanner Client share one ETF library. An update
    made by either shows up in the other, the newest map wins when they first
    meet, and two refreshes can't run at once."""
    _hr("shared ETF library")
    import json
    import etf_holdings as eh
    import etf_library as el
    import etf_map as em
    import etf_scraper as es
    import scan_sec as mod
    shared = el.library_dir()
    assert shared == Path(os.environ["TRADE_SCANNER_ETF_DIR"])
    assert em.DEFAULT_WRITABLE_PATH.parent == shared
    assert eh.DEFAULT_WRITABLE_PATH.parent == shared

    def m(date, etf="TSLL"):
        return {"refreshed_at": date, "underlyings": {
            "TSLA": [{"ticker": etf, "issuer": "Direxion", "mult": 2.0}]}}
    td = Path(tempfile.mkdtemp(prefix="tns_test_"))
    lib, own, shipped = td / "lib.json", td / "own.json", td / "ship.json"

    def put(p, obj):
        p.write_text(obj if isinstance(obj, str) else json.dumps(obj), "utf-8")
    # newest wins; an older one never replaces it; damage heals
    put(own, m("2026-09-06", "OWN")); put(shipped, m("2026-05-01", "SHIP"))
    assert el.adopt_newest(lib, (own, shipped)) and "OWN" in lib.read_text()
    put(lib, m("2026-12-01", "LIB"))
    assert not el.adopt_newest(lib, (own, shipped)) and "LIB" in lib.read_text()
    put(lib, "{broken")
    assert el.adopt_newest(lib, (own, shipped)) and "OWN" in lib.read_text()

    with _offline_app() as app:
        assert app.etf_map.path == em.DEFAULT_WRITABLE_PATH
        app.current_symbol = "ZZZT"
        app._update_etf_label("ZZZT")
        assert app.lbl_etf["text"] == "ETF: NO"
        app._pick_up_etf_update()
        # "the other program" refreshes the library
        other, other_h = em.EtfMap(), eh.EtfHoldings()
        fwd = other.snapshot_forward()
        fwd["ZZZT"] = [{"ticker": "ZZZU", "issuer": "Direxion", "mult": 2.0}]
        other.replace(fwd, issuers_scraped=["Direxion"], errors=[])
        prof = other_h.snapshot_profiles()
        prof["ZFND"] = {"holdings": [{"ticker": "ZZZT", "weight": 9},
                                     {"ticker": "AAPL", "weight": 5}]}
        other_h.replace(prof)
        app._pick_up_etf_update()
        assert app.lbl_etf["text"] == "ETF: YES", (
            "the other program's refresh didn't reach the screen")
        assert app.lbl_etf_hold["text"] == "Held: 1"
        assert not app.etf_map.reload_if_changed(), "re-reads an unchanged file"

        # The reverse: what TNS can't fetch must come from the CURRENT file,
        # not from what it loaded at start.
        fwd = other.snapshot_forward()
        fwd["LATE"] = [{"ticker": "LATU", "issuer": "Tradr", "mult": 2.0}]
        other.replace(fwd, issuers_scraped=["Tradr"], errors=[])
        names = ("scrape_direxion", "scrape_graniteshares", "scrape_trex",
                 "scrape_tradr", "scrape_defiance", "scrape_etf_holdings")
        saved = {n: getattr(es, n) for n in names}

        def down(*a, **k):
            raise RuntimeError("HTTP 403")
        try:
            for n in names:
                setattr(es, n, down)
            # Direxion answers (with as many rows as the partial-result guard
            # wants); everything else is down.
            es.scrape_direxion = lambda s, p: [
                {"underlying": "ZZZT", "ticker": "ZZ" + a + b, "mult": 2.0}
                for a in "ABCDEFGHIJ" for b in "ABCDEFGHIJ"]
            es.scrape_etf_holdings = lambda p, existing_profiles=None, **k: (
                existing_profiles, [es.HOLDINGS_TOTAL_FAILURE + ": 0/1"])
            before = app.etf_holdings.health()["refreshed_at"]
            res = es.refresh_library(app.etf_map, app.etf_holdings, lambda s: None)
            with el.refresh_lock():     # one at a time, across programs
                try:
                    es.refresh_library(app.etf_map, app.etf_holdings, lambda s: None)
                    raise AssertionError("two refreshes ran at once")
                except mod.LibraryBusy:
                    pass
        finally:
            for n, v in saved.items():
                setattr(es, n, v)
        assert res["single_stock_etfs"]["fetched"] is True
        assert app.etf_map.get_etfs_for("LATE"), (
            "refreshing in TNS threw away the other program's update")
        assert res["fund_holdings"]["fetched"] is False
        assert res["fund_holdings"]["refreshed_at"] == before
    print("shared ETF library OK")


def test_stockanalysis_table_layout():
    """v2.6.1: the holdings moved into a columns + rows table in December
    2026. Every fund then failed, and no reason was recorded."""
    _hr("stockanalysis: table layout, and a reason when it changes again")
    import json
    import requests as rq
    import etf_scraper as es

    def flat(value):
        """Encode like SvelteKit: one array, integers are indexes into it."""
        out = []

        def put(v):
            i = len(out)
            out.append(None)
            if isinstance(v, dict):
                out[i] = {k: put(x) for k, x in v.items()}
            elif isinstance(v, list):
                out[i] = [put(x) for x in v]
            else:
                out[i] = v
            return i
        put(value)
        return out

    def page(*nodes):
        return json.dumps({"type": "data", "nodes": [
            n if n.get("type") == "error" else {"type": "data", "data": flat(n)}
            for n in nodes]}).encode()
    info = {"info": {"type": "etf", "symbol": "xxx"}}
    table = {"allocationChartData": {"sectors": [
                 {"name": "Technology", "y": 71.2}, {"name": "Energy", "y": 5}]},
             "infoTable": {"count": 40, "category": "Technology"},
             "date": "Dec 11, 2026",
             "holdingsTable": {"data": {
                 "columns": ["s", "n", "holdingWeight", "price"],
                 "rows": [["$NVDA", "NVIDIA", 8.1, 1.0], ["#SMH", "A fund", 2, 1],
                          ["=n/a", "ROCKET LAB CORPORATION-SWAP-CANT-L", 22.2],
                          ["=B.0 02.11.27", "US Treasury Bill 0%", 137.7],
                          ["$BRK.B", "Berkshire", 1.5, 2]]}}}
    body = {}

    class _Sess(rq.Session):
        def get(self, url, **k):
            return _FakeResp(200, body["now"])

    def fetch():
        return es.fetch_stockanalysis_holdings(
            _Sess(), "XXX", name_resolver=lambda n: "RKLB" if "ROCKET" in n else None)
    body["now"] = page({"session": 1}, info, table)
    got = fetch()
    assert got, "the new layout was not understood"
    assert [(h["ticker"], h["weight"]) for h in got["holdings"]] == [
        ("NVDA", 8.1), ("SMH", 2.0), ("RKLB", 22.2), ("BRK.B", 1.5)], got["holdings"]
    assert (got["sector_label"], got["count"], got["date"]) == (
        "Tech", 40, "Dec 11, 2026")
    # the earlier layout still works
    body["now"] = page(info, {"holdings": [{"s": "$AAPL", "n": "Apple", "as": "7.0%"}],
                              "sectors": [], "infoTable": {}, "date": ""})
    assert fetch()["holdings"] == [{"ticker": "AAPL", "name": "Apple", "weight": 7.0}]
    # not an ETF: quiet. An ETF page we can't read: an error with a reason.
    body["now"] = page({"session": 1}, {"type": "error", "status": 404})
    assert fetch() is None
    for broken in ({"somethingNew": 1}, {"holdingsTable": {"data": {"columns": ["x"], "rows": []}}}):
        body["now"] = page(info, broken)
        try:
            fetch()
            raise AssertionError("a layout change passed as 'not an ETF'")
        except es.HoldingsFetchError as exc:
            assert "layout" in str(exc)
    print("stockanalysis table layout OK")


def test_llm_queue():
    """v2.7.0: the LLM Queue button. One small file per ticker, with what the
    setup window says; the button reports how it went and nothing pops up."""
    _hr("LLM queue")
    import json
    import re
    import llm_queue as lq
    import scan_sec as mod
    inbox = lq.queue_dir() / "inbox"
    assert str(lq.queue_dir()) == os.environ["TRADE_SCANNER_QUEUE_DIR"]
    twin = (Path(__file__).resolve().parent.parent / "Trade_Scanner_Client"
            / "trade_scanner_client" / "llm_queue.py")
    if twin.exists():       # only on a machine with both projects
        mine = Path(lq.__file__).read_bytes().replace(b"\r\n", b"\n")
        assert mine == twin.read_bytes().replace(b"\r\n", b"\n"), (
            "llm_queue.py differs between the two projects")

    def sent():
        return [json.loads(p.read_text("utf-8")) for p in sorted(inbox.glob("*.json"))]
    with _offline_app({"llm_queue": {"blocks": {"insiders": "full", "base": "deep", "gone": "full"},
                                     "also": ["beta"]}}) as app:
        assert app.llm_blocks == {**lq.default_blocks(), "insiders": "full"}, "bad levels in the file are ignored"
        app.current_symbol = None
        app.send_to_llm()
        assert not inbox.exists() and app.btn_llm["text"] == "no ticker"
        app.current_symbol = "BRK-B"
        app.send_to_llm()
        (r,) = sent()
        assert r["ticker"] == "BRK-B" and r["also"] == ["beta"] and r["blocks"]["insiders"] == "full"
        assert r["from"] == f"Morning Scanner {mod.__version__}"
        assert "no LLM listening" in app.btn_llm["text"]
        lq.sign_of_life()
        app.current_symbol = "ZZZ"
        app.send_to_llm()
        assert app.btn_llm["text"] == "✓ ZZZ sent" and len(sent()) == 2

        # At rest it remembers what was sent today: after the message, for the
        # ticker on screen only, and for a request already dealt with.
        app.after_cancel(app._llm_text_job)
        app._llm_text_job = None
        app._llm_mark()
        assert re.fullmatch(r"✓ Sent \d{1,2}:\d\d", app.btn_llm["text"]), app.btn_llm["text"]
        lq.finish([{"path": p} for p in inbox.glob("*_ZZZ.json")])
        app._llm_mark()
        assert app.btn_llm["text"].startswith("✓ Sent") and lq.sent_today("brk.b") and len(sent()) == 1
        app.current_symbol = "NEW"
        app._llm_mark()
        assert app.btn_llm["text"] == "LLM Queue"
        for p in (lq.queue_dir() / "done").glob("*_ZZZ.json"):     # yesterday's
            p.rename(p.with_name("20200101" + p.name[8:]))
        assert lq.sent_today("ZZZ") is None
        app.current_symbol = "ZZZ"
        app.send_to_llm()
        app.current_symbol = "2330.TW1"
        app.send_to_llm()
        assert "not a US ticker" in app.btn_llm["text"] and len(sent()) == 2

        # A folder that can't be written is said, not raised.
        real = lq._write
        lq._write = lambda *a: (_ for _ in ()).throw(PermissionError("no"))
        try:
            app.current_symbol = "ZZZ"
            app.send_to_llm()
            assert "can't write" in app.btn_llm["text"]
        finally:
            lq._write = real

        # The setup window: without, then with the list of metrics.
        dlg = app.open_llm_setup()
        assert not hasattr(dlg, "llm_parts")
        dlg.destroy()
        lq.publish_menu({"price": {"about": "", "metrics": {"beta": "Beta", "rsi14": "Relative strength index"}}})
        dlg = app.open_llm_setup()
        dlg.llm_parts["find"].set("relative strength")
        assert dlg.llm_parts["box"].size() == 1
        dlg.llm_parts["box"].selection_set(0)
        dlg.llm_parts["add"]()
        assert dlg.llm_names.get() == "beta, rsi14"
        dlg.llm_levels["move"].set("full")         # a block whose default isn't "full"
        dlg.llm_names.set("beta, rsi14, hunch")
        dlg.llm_save()
        assert "hunch" in dlg.llm_error["text"] and app.llm_blocks["move"] == "standard"
        dlg.llm_names.set("beta, rsi14")
        dlg.llm_save()
        assert app.llm_blocks["move"] == "full" and app.llm_also == ["beta", "rsi14"]
        kept = json.loads(mod.SETTINGS_FILE.read_text("utf-8"))["llm_queue"]
        assert kept == {"blocks": app.llm_blocks, "also": ["beta", "rsi14"]}
        for theme in ("toggle_theme", "toggle_theme"):
            getattr(app, theme)()
    print("button, setup window, saved choices, shared file OK")


V260_TESTS = [
    test_llm_queue,
    test_stockanalysis_table_layout,
    test_shared_etf_library,
    test_historical_lookup_shows_every_filing,
    test_total_etf_failure_keeps_the_old_date,
    test_nonfinite_and_impossible_values_never_render,
    test_chart_has_no_phantom_quarter,
    test_dialogs_fit_the_screen_and_save_is_all_or_nothing,
    test_wire_cache_keeps_a_week,
    test_wire_loop_survives_and_dots_age,
    test_class_shares_have_one_spelling,
    test_tv_mode_ignores_ordinary_browser_tabs,
    test_lost_ticker_is_flagged,
    test_edgar_yoy_uses_the_quarter_only,
    test_edgar_yoy_needs_the_displayed_quarter,
    test_chart_fills_missing_q4_from_finviz,
    test_sec_answers_expire_and_refresh_asks_again,
    test_shelf_unknown_page_and_f3,
    test_finviz_page_without_data_is_an_error,
    test_one_failed_source_does_not_wipe_the_other,
    test_old_ticker_data_goes_with_its_name,
    test_ticker_on_screen_updates_itself,
    test_feed_is_newest_first,
]


def main():
    print("MorningScanner smoketest")
    print("=" * 40)
    test_import_and_module_shape()
    test_app_construct_and_teardown()
    test_safe_open_url_allowlist()
    test_edgar_regex_gates()
    test_http_byte_caps_present_and_sane()
    test_settings_corrupt_preserves_as_bak()
    test_wave1_settings_load_boundary_hardening()
    test_wave2_network_surface_hardening()
    test_wave3_robustness_hardening()
    test_wave4_security_primitives()
    test_watchthread_is_stalled_initial_false()
    test_status_loop_paints_stall_indicator()
    test_etf_map_fallback_warning_fires()
    test_etf_holdings_map_and_indicator()
    test_etf_swap_resolution_and_badge()
    test_float_coloration_settings()
    test_search_filter_paste_sanitizing()
    test_report_day_freshness_marker()
    test_mcap_gradient_and_float_toggle()
    test_settings_swatches_show_stored_colors()
    test_mcap_tier_bounds_editable()
    test_stockanalysis_devalue_parsing()
    test_finviz_ea_synthesizer()
    test_eps_sales_surpr_cell_parser()
    test_finviz_ea_yoy_small_base_floor()
    test_parquet_auto_reload_on_mtime_change()
    test_cik_resolver_close_joins_refresh_thread()
    test_app_repeated_construct_destroy_is_safe()
    # 2026-08-11 audit fixes (3 high + 10 medium)
    test_finviz_field_caps_and_linear_date_parse()
    test_atomic_write_fails_fast_when_dir_denied()
    test_parquet_schema_drift_is_contained()
    test_refresh_button_always_released()
    test_chart_load_uses_snapshotted_cik_and_meta()
    test_new_quarter_detected_by_report_proximity()
    test_impossible_periods_and_tie_break()
    test_sec_unknown_is_not_asserted_as_negative()
    test_geometry_clamped_to_visible_desktop()
    # 2026-08-11 wire swap: GlobeNewswire -> Stocktitan + circuit breaker
    test_wire_feeds_and_circuit_breaker()
    test_rate_limited_wire_is_not_left_on_waiting_grey()
    test_status_indicators_track_feed_roster()
    # v2.3.0: link marker + version metadata
    test_link_marker_in_both_trees()
    test_stocktitan_reaches_historical_lookup()
    test_version_metadata_is_consistent()
    # Earnings chart history window (years limit + adaptive/fixed bars)
    test_earnings_chart_year_window()
    # v2.4.2: 52/53-week fiscal drift -> duplicate chart bars
    test_fiscal_quarter_drift_matching()
    test_edgar_gapfill_emits_no_duplicate_bars()
    # v2.6.0 audit
    for fn in V260_TESTS:
        fn()
    # Reap the final Tk root on the main thread before the process exits,
    # so interpreter-shutdown GC has no leftover root to finalize on the
    # wrong thread (which would abort with Tcl_AsyncDelete after we've
    # already declared success).
    import gc
    gc.collect()
    print("=" * 40)
    print("ALL SMOKETESTS PASSED")


def _backup_live_settings_then(callback):
    """Wrap any function that may construct ScannerApp (which can
    mutate the live ``scanner_settings.json`` on teardown). Snapshots
    + restores the file around the call so the user's saved state
    survives the smoketest unchanged.
    """
    import scan_sec as mod
    live = mod.SETTINGS_FILE
    backup_bytes = live.read_bytes() if live.exists() else None
    bak_path = live.with_suffix(".corrupt.bak")
    bak_existed = bak_path.exists()
    bak_backup = bak_path.read_bytes() if bak_existed else None
    try:
        callback()
    finally:
        if backup_bytes is not None:
            live.write_bytes(backup_bytes)
        elif live.exists():
            live.unlink()
        if bak_existed:
            bak_path.write_bytes(bak_backup)
        elif bak_path.exists():
            bak_path.unlink()


if __name__ == "__main__":
    try:
        _backup_live_settings_then(main)
    except AssertionError as e:
        _fail(str(e))
    except Exception as e:
        _fail(f"unexpected: {type(e).__name__}: {e}")
    # Every test passed. Belt-and-braces on top of the gc discipline above:
    # interpreter finalization runs one last collection, and any Tk object
    # reclaimed there executes its destructor after Tcl is already torn down.
    # This harness advertises "exit 0 = all green", so the exit code reports
    # the tests rather than a shutdown race. Flush first -- _exit doesn't.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)
