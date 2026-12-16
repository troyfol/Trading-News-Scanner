# Morning Scanner

![version](https://img.shields.io/badge/version-2.8.0-blue) ![platform](https://img.shields.io/badge/platform-Windows-lightgrey) ![license](https://img.shields.io/badge/license-MIT-green)

A real-time news, SEC filing, and earnings scanner for active traders on Windows. Morning Scanner floats above your charting platform, automatically detects which ticker you're viewing, and pulls up relevant news headlines, SEC filing activity, float and short data, earnings proximity, and more — switching automatically as you change symbols.

![Morning Scanner running alongside a chart, showing the news feed, SEC and ETF indicators, and the earnings row](qmco.png)

A **single unified script** — [`scan_sec.py`](scan_sec.py) — supports three trading platforms. Switch between them with the **TS / TITAN / TV** radio buttons; the active mode persists across sessions.

| Mode | Platform | Symbol Detection |
| --- | --- | --- |
| **TS** | TradeStation (classic desktop) | `win32gui` — parses Market Depth / Matrix child-window titles |
| **TITAN** | TradeStation TITAN X (Electron) | UI Automation (`comtypes`) — TreeWalker + FindAll fallback |
| **TV** | TradingView Desktop (Electron) | `win32gui` — `TradingView.exe`'s window title; TradingView in a browser works too, when its tab title carries the ▲/▼ price triangle |

The window watcher runs on a dedicated daemon thread with a stall watchdog, so a hung platform call can't freeze the UI. If the platform call hangs, or no ticker can be read for 5 seconds, the symbol turns **amber**: what you see is then the last ticker detected, not necessarily the one on your chart.

Class shares work in all three modes. `BRK.B`, `BRK/B` and `BRK-B` are treated as the same ticker and shown as `BRK-B`.

---

## Features

- **Automatic symbol detection** — reads the active ticker from your trading-platform window in real time; no manual input. Polls continuously with a short debounce.
- **News aggregation** — combines headlines from Finviz, PRNewswire, Stocktitan, and Yahoo Finance into a single feed, newest first. New wire headlines for the ticker on screen appear by themselves, within about a minute (Stocktitan: about five) (see [Staying current](#staying-current)). Each wire has its own status dot, and a feed whose origin goes dark is automatically taken out of rotation rather than being allowed to slow the healthy ones down (see [Wire resilience](#wire-resilience)).
- **SEC filing awareness** — uses the modern `data.sec.gov/submissions` JSON API for all SEC lookups:
  - **Recency indicator** — color-coded by the date of the company's newest filing: today (`<24h`, hot), yesterday (`<48h`, warm), or older (`>48h`, cold). SEC publishes filing *dates*, so this goes by calendar day rather than clock hours. Click to open EDGAR.
  - **Shelf registration** — flags a shelf filed in the last three years: form S-3, or form F-3 for foreign issuers. Click to view that form type on EDGAR.
  - **Unknown ≠ negative** — when SEC can't be reached, when part of a company's filing history can't be read, or when no CIK resolves for the symbol, the indicators show an em-dash (`Shelf: —`, `SEC: —`) rather than asserting `Shelf: NO`. A transient SEC error is retried rather than remembered.
- **CIK resolution** — maps tickers to SEC CIK numbers via the official `sec.gov/files/company_tickers.json` endpoint with fuzzy name-matching fallback; cached locally.
- **Market cap** — always shown in the header in a large font, optionally colored by a 6-tier stepped gradient (red at the bottom through to deep green at the top). The toggle, all six tier colors, **and the five cutoffs between them** are tunable in **Settings → Market Cap** (see [Market-cap tiers](#market-cap-tiers)).
- **Float & short data** — shares float (toggleable via the **Float** checkbox, optionally colored by a low-float cutoff) and short-float percentage from Finviz. The cutoff, the low/high colors, and the coloration on/off toggle are tunable in **Settings → Float**.
- **Earnings row** — earnings date, EPS surprise, sales surprise, and EPS / revenue YoY on a dedicated togglable row, color-coded by proximity, with a future-date suppression safeguard.
- **Earnings chart** — double-click any earnings label to open a per-quarter chart (YoY % and Surprise % bars on outlier-robust axes, click-to-highlight a quarter, live color editor). The chart shows a configurable history window — 5 years by default — and can draw that window at a **fixed** width so bars stay the same size on every ticker (see [Earnings chart history window](#earnings-chart-history-window)). Reads an optional earnings-history parquet you supply (see [Optional earnings data](#optional-earnings-data)).
- **Historical Lookup** — surfaces news and SEC EDGAR filings around any date for the active symbol, with async one-line summaries for filing rows. It draws on three sources: your cached wires (the last 7 days), SEC EDGAR full-text search (years), and optionally Polygon (see [API keys](#api-keys--privacy)). Every filing gets its own row, and insider (Form 4) and ownership (13D / 13G) rows name the person or holder. Note that RSS wires are *current-news* formats with no archive, so the wire cache holds what the scanner collected **while it was running**; for anything else, EDGAR and Polygon are what reach back.
- **ETF coverage** — two indicators driven by a local ETF library you can refresh from Settings (see [ETF library](#etf-library)):
  - **Single-stock ETF** — flags any active symbol covered by a leveraged / inverse single-stock ETF (and, when the symbol *is* one, what it tracks). The map covers five issuers: Direxion, GraniteShares, T-Rex, Tradr, and Defiance.
  - **Multi-holding ETFs** — a second **Held: N** indicator counts the sector / index / thematic / leveraged-index ETFs that hold the active stock as a top holding (click for the list). When the active symbol *is* one of those ETFs, the indicator turns blue with a high-confidence sector/strategy + leverage label (e.g. `ETF: Tech`, `ETF: 3X`), and hovering lists its current constituents. Holdings are sourced from [stockanalysis.com](https://stockanalysis.com); swap-based leveraged/inverse funds have their constituents recovered from the swap descriptions (via SEC name→ticker matching), falling back to a leverage-only badge when they can't be resolved.
- **Link indicator** — a small **↗** in a narrow gutter on the left marks every row that double-click will actually open, in both the news list and Historical Lookup. Rows without one (the historical banner, error notices, a scraped item whose link was missing) are text-only, so you never double-click into nothing. The marker mirrors the URL allowlist exactly, so it can't promise a click the app would then refuse.
- **Quality-of-life** — keyword highlighting, time filters (Today / 48 h / All), live per-source status dots, clickable headlines, dark / light theme, adjustable font size, always-on-top, and persistent settings. Window position is restored on launch and re-centred automatically if the monitor it was saved on is no longer attached. The running version is shown in the window title.

## Staying current

You can leave the scanner on one ticker and trust what it shows:

- **Wires** are downloaded continuously, and a new headline for the ticker on screen is added to the list without a click. Your scroll position and selected row stay where they are, and the Age column keeps counting.
- **Finviz and SEC** are re-checked for that ticker every 5 minutes. Change it in **Settings → Finviz → Re-check ticker every (min)**; `0` turns it off. It pauses while Historical Lookup is open.
- **↻** asks every source again right away, bypassing the app's own short-lived caches.
- **A failed re-check never blanks good data.** The last good values stay up and "Last Refreshed" names the source that didn't answer. If neither answered, it reads "Refresh FAILED" instead of showing a new time.

## Wire resilience

News origins fail in a way that's easy to miss: they accept the connection and then simply never answer. One such feed used to cost the app three retries × the request timeout on *every* cycle — and because a cycle waits for its slowest feed, that delayed the healthy wires and blocked every manual refresh by the same amount.

- **A dark origin is taken out of rotation.** After a few consecutive failures the feed is skipped entirely and re-probed once (single attempt) every ~10 minutes. A successful probe closes the circuit immediately, so recovery is automatic — no restart.
- **`429` is treated as an instruction, not a failure.** A rate-limited origin trips the breaker on the *first* response and is left alone for exactly the `Retry-After` it asked for. Retrying through a 429 only restarts the limiter's window.
- **Per-feed poll floors.** Origins rate-limit at very different rates, so each feed carries its own minimum interval. Stocktitan is polled every 5 minutes rather than every 60 seconds; its pulls are ~100 items deep, so nothing is missed.
- **Short timeouts.** Every healthy feed answers in well under a second, so the request timeout is 6 s — a longer one only buys latency when an origin goes dark.
- **A dot never overstates a wire.** Green means recent polls are succeeding; if a feed goes unread for several polls in a row, for any reason, its dot turns red until a read succeeds. A feed that is being skipped — because it rate-limited us, or because the breaker is open — also reads red, not green and not the grey "still starting up" shade. Those two states used to disagree: a `429` opened the breaker on the first refusal, but colouring the dot red needed two *consecutive* failures, and a skipped feed can never accumulate the second one. A rate-limiting wire could therefore sit on startup-grey for an entire session while delivering nothing.

Net effect: one dead source costs you one red dot, not slower news everywhere.

> **Note on GlobeNewswire:** it was replaced by Stocktitan on 2026-08-11. Its edge began completing the TLS handshake and then never responding — every path on the host, including the homepage, read-timed-out, and a VPN made no difference. Stocktitan also carries a ticker in ~94% of its headlines (vs ~37% for the other wires), which is what the per-symbol news filter matches on.

> **Note on Yahoo Finance:** in October 2026 Yahoo retired `finance.yahoo.com/news/rssindex` along with every other `finance.yahoo.com` RSS path. They all answer `404` with Yahoo's error page, whatever the client, which turned the YH dot red. The YH wire now reads Yahoo's surviving headline feed (`feeds.finance.yahoo.com/rss/2.0/headline`), keyed on the S&P 500 (`^GSPC`). That is the same broad market-news stream the old index carried, at about 20 headlines per pull.

## Earnings chart history window

A deep-history ticker charts 100+ quarters, which squeezes the bars you actually care about down to slivers. The pop-out therefore draws a bounded window, set in **Settings → Earnings chart**:

- **History window (years)** — how far back to draw, **5 years (20 quarters) by default**. The window is anchored on the newest column and counts backwards, and an upcoming earnings date counts as one of those quarters, so the chart stays pinned to the present rather than drifting with the parquet's age. `0` means **All** — no limit, the original behavior.
- **Bars: Adaptive / Fixed** — *adaptive* draws only the quarters that exist, so a thin-history ticker stretches its bars across the panel. *Fixed* always draws the full window, padding the missing older quarters as blank dated slots, so bar width and column count are identical on every ticker and two charts can be read side by side.

A padded slot is deliberately **not** the same thing as a missing quarter: quarters the app knows about but has no data for render `??`, while padding older than the ticker's history is simply blank. The window applies to Historical Lookup charts too — and if the date you looked up is older than the window, the window is extended back to reach it rather than trimming away the quarter you were looking for.

## ETF library

The ETF indicators read two JSON maps from a folder in your Windows user profile: `%LOCALAPPDATA%\TradeScannerShared\etf_library`. [Trade Scanner Client](https://github.com/troyfol/Trade_Scanner_Client), the command-line companion to this app, uses the same folder, so **a refresh in either program updates both**. A running scanner picks up the other program's refresh within about a minute.

- The first time a version with this feature starts, it moves in the newest map it can find: the one already there, an older one beside the app, or the one shipped with it. Files beside the app are left where they are.
- Only one refresh runs at a time, and whatever a refresh can't fetch is kept from the current library.
- A custom map path in Settings still works, but a map kept elsewhere isn't shared.
- Set the `TRADE_SCANNER_ETF_DIR` environment variable to keep the library in another folder. Both programs honor it.

## LLM queue

**LLM Queue** sends the ticker on screen to an LLM that works with [Trade Scanner Client](https://github.com/troyfol/Trade_Scanner_Client). The client fetches a one-screen sheet (size and dilution, the catalyst, past big moves and how they turned out, the base) and the LLM turns it into a report.

- **▾** opens the setup: how much detail of each part the LLM gets (off, brief, standard, full), and any further metrics by name. It applies to every ticker you send until you change it.
- The button says what happened: `✓ ABCD sent`, or `queued, no LLM listening` when nobody is waiting. A queued ticker is answered as soon as the LLM looks, within 12 hours.
- **It remembers the day.** When a ticker you already sent comes back on screen, the button reads `✓ Sent 9:47`, also after a restart. Pressing it again sends it again, for a fresh sheet. At midnight the marks are gone.
- Each request is a small file in `%LOCALAPPDATA%\TradeScannerShared\llm_queue\inbox`. Nothing is sent over the network.

## Market-cap tiers

The header's market-cap value is painted by which band it falls in. Six bands ship by default:

| Tier | Default range | Default color |
| --- | --- | --- |
| Micro | `< $190M` | `#FF2B2B` bright red |
| Semi-micro | `$190M – $250M` | `#f987c5` pink |
| Small | `$250M – $2B` | `#00FFFF` cyan |
| Mid | `$2B – $10B` | `#CFF5C8` pale green |
| Large | `$10B – $200B` | `#5FD35F` green |
| Mega | `$200B +` | `#0b6623` deep forest green |

Every one of those is editable in **Settings → Market Cap**. Each row carries the **top** of its band (exclusive) plus its color; Mega shows a dash because it is open-ended, and **Reset ranges** restores the defaults above.

Cutoffs accept the same suffixed form the data itself uses — `190M`, `2B`, `200B`, `1.5B`, or a plain `250000000`. A set that does not **strictly ascend** is refused with the offending pair named, rather than saved: an out-of-order cutoff would make a whole band unreachable and silently mis-color every ticker in it. Colors and cutoffs persist independently, so changing a range never disturbs a palette you have tuned.

## Data integrity

This is a trading tool, so the design bias throughout is **show nothing rather than show something wrong**:

- **Quarters are never mixed.** The earnings row decides which quarter it is showing by whether the local parquet row and the live Finviz date describe the *same reporting event*, not by assuming consecutive quarters are far apart. A quarter the parquet hasn't ingested yet shows its own date and surprises with YoY left blank (then backfilled asynchronously) — it never borrows the previous quarter's YoY, period, or surprise.
- **A quarter's growth is only ever that quarter's.** SEC filings tag three-month, year-to-date, and full-year figures with the same end date. When YoY is filled from SEC data, only a span of one fiscal quarter that belongs to the quarter on display is used. A 10-K usually has no quarterly figure, so those quarters are filled from Finviz, marked `(f)`, or left blank.
- **Rows that can't be true are discarded.** A parquet row whose fiscal period ends *after* the date it was reported is dropped rather than displayed, and genuine duplicates are resolved by report-lag plausibility and source preference rather than by file order.
- **The chart shows the ticker in its title.** The earnings pop-out snapshots its symbol, CIK, and metadata when you open it, so changing charts mid-load can never merge another company's figures into it; a load whose symbol went stale is discarded.
- **A bad data file degrades, it doesn't break.** The optional earnings parquet is validated and type-normalized once when loaded; a renamed column or a drifted dtype leaves the earnings row blank instead of silently stopping the news list from updating.
- **Non-finite values never render.** `nan` / `inf` reaching a percentage or market-cap cell is treated as no-data rather than formatted as a magnitude.
- **One source failing doesn't take the other down.** Finviz and SEC answers are handled separately, so a Finviz hiccup never hides a shelf registration.
- **A refresh that fetched nothing says so.** An ETF data refresh reports per-source failures rather than swallowing them, and one in which *every* item failed is called out explicitly and keeps the previous refresh date instead of stamping a fresh one on untouched data. A stale map that looks freshly updated is worse than one that admits it is stale.

## Requirements

- **Windows only** — all editions use Windows APIs for symbol detection.
- **Python 3.10+** — the released exe is built on **3.11.13**; `requirements.txt` pins the exact package versions it is built with.

```bash
pip install -r requirements.txt
```

The default **TS** and **TV** modes need only `pywin32`. The **TITAN** mode additionally requires `comtypes` (UI Automation). `rapidfuzz` is optional — the code falls back to the stdlib `difflib` for CIK name-matching when it's absent.

A headless smoketest covers construction/teardown, settings persistence, the URL allowlist, the EDGAR regex gates, and the data-integrity guarantees above:

```bash
venv\Scripts\python.exe _smoketest.py    # exit 0 = all green
```

## Usage

1. Open your trading platform. **TS** mode reads the ticker from a **Market Depth** or **Matrix** window, so one of those must be open (a chart on its own isn't enough). **TITAN** and **TV** read it from the chart itself.
2. Run the scanner:

   ```bash
   python scan_sec.py
   ```

3. Pick your platform with the **TS / TITAN / TV** radio buttons.
4. The scanner detects the active ticker and loads news, SEC data, earnings, and market metadata. Switch symbols in your platform and the scanner follows automatically.

### Controls

| Control | Action |
| --- | --- |
| **48h** / **All** checkboxes | Widen the news window from today to today + yesterday / show all headlines |
| **Float** checkbox | Show the shares-float value in the header (market cap is always shown) |
| **Rel Vol** checkbox | Show relative volume in the metadata bar |
| **Earnings** checkbox | Show the earnings row (date, EPS / sales surprise, YoY) |
| **New** / **Old** fields | Comma-separated keywords to highlight in the news table, in green / red |
| **↻** button | Ask every source again now |
| **⚙** button | Settings |
| **LLM Queue** button | Send the ticker on screen to an LLM (see [LLM queue](#llm-queue)) |
| **▾** beside it | Choose what the LLM gets |
| **+** / **−** buttons | Increase / decrease font size |
| Theme button | Toggle dark / light |
| Double-click headline | Open the article in your browser (rows marked **↗** are clickable) |
| Double-click an earnings label | Open the per-quarter earnings chart |
| Click company name | Open the Finviz quote page |
| Click **SEC:** / **Shelf:** labels | Open EDGAR recent filings / S-3 filings |
| Click **ETF:** label | Stock with tracking ETFs → list of them; single-stock ETF → Finviz for the underlying; multi-holding ETF → constituents popup |
| Hover **ETF:** label (when symbol is an ETF) | Tooltip of the ETF's current constituents |
| Click **Held: N** label | List of multi-holding ETFs that hold the active stock |

## API keys & privacy

- **Polygon (optional)** — Historical Lookup news enrichment can use the Polygon API. The key is stored in the **Windows Credential Manager** via `keyring` (never written to disk, never logged) and sent as an `Authorization: Bearer` header. Set / clear it from the Settings dialog. Without it, Historical Lookup still works from EDGAR.
- **SEC contact** — SEC fair-access guidance asks for a declared contact in the `User-Agent`. Set it in the **Settings dialog** (*SEC access → Contact email*) — it's saved with your other settings and applied live. The `MS_SEC_CONTACT` environment variable is still honored as a fallback when the Settings field is blank. If neither is set, a non-deliverable placeholder is used and SEC may throttle requests. No contact email is hardcoded in the source.

## Optional earnings data

The earnings YoY columns and the double-click earnings chart read an optional `earnings_history.parquet` produced by your own earnings-data pipeline (per-quarter EPS / revenue actuals, surprises, and YoY). Point the scanner at your file via **Settings**; by default it looks for `earnings_history.parquet` next to the app. Missing fields are gap-filled live from SEC EDGAR XBRL company-facts and from Finviz for the most-recent quarter. **The scanner runs fine without the parquet** — those fields simply stay empty.

## Building a standalone executable

A PyInstaller spec is included:

```bash
pip install pyinstaller
pyinstaller TNS.spec
```

This bundles Tcl/Tk, the `single_stock_etfs.json` + `etf_holdings.json` seeds, and the keyring/pyarrow/matplotlib backends. TITAN (UIA) mode additionally requires `comtypes` to be installed in the build environment, and the app to have been run once there in TITAN mode so the generated wrappers exist; the spec bundles them and warns if they are missing.

## Data sources

| Source | Provides |
| --- | --- |
| [Finviz](https://finviz.com) | Company name, float, short interest, market cap, relative volume, earnings date, EPS / sales surprise, catalyst text |
| [SEC EDGAR](https://data.sec.gov) | CIK mapping, filing recency, S-3 / F-3 shelf registration, XBRL company-facts (via the `submissions` / `companyfacts` JSON APIs) |
| [PRNewswire](https://www.prnewswire.com) · [Stocktitan](https://www.stocktitan.net) · [Yahoo Finance](https://feeds.finance.yahoo.com/rss/2.0/headline?s=%5EGSPC&region=US&lang=en-US) | Press-release and market-news headlines (RSS) |
| [Polygon](https://polygon.io) | Optional historical news for the Historical Lookup |
| [stockanalysis.com](https://stockanalysis.com) | Multi-holding ETF holdings, sector mix, and category for the ETF indicators (refreshed from Settings) |

> **Note on the ETF holdings source:** stockanalysis.com retired its `api.stockanalysis.com` JSON API in 2026 (every symbol began answering `404`), which silently froze the holdings map. The scanner now reads the site's own route-data endpoint instead, and a refresh in which *every* fund fails is called out explicitly in the refresh log and recorded in the map's error list rather than passing for a clean run.

## Limitations

- **Windows only** — requires `pywin32` (TS / TV) or `comtypes` + UI Automation (TITAN).
- **Web-scraping fragility** — Finviz data is extracted from HTML; site redesigns can break extraction. A source's status dot turns red when it fails, including when Finviz answers with a page that has no quote data on it.
- **Rate limiting** — outbound requests are throttled (Finviz and SEC have fair-access limits). Rapid symbol switching may briefly delay data.
- **Not a price feed** — this is a news / filing / earnings scanner, not a real-time quote source.

---

## Disclaimer

**This software is provided for educational and informational purposes only. It is not financial advice, and nothing in this application constitutes a recommendation to buy, sell, or hold any security.**

- All displayed data (news, SEC filings, float, short interest, earnings, surprise figures) is sourced from public providers and may be delayed, incomplete, or inaccurate.
- SEC filing detection uses the `data.sec.gov` API and **is not guaranteed to be accurate or complete**. Always verify filings directly on [EDGAR](https://www.sec.gov/edgar/searchedgar/companysearch).
- The authors and contributors accept **no liability** for any trading losses, errors, or damages arising from use of this tool. **Use at your own risk** — you are solely responsible for your own trading decisions.

## License

[MIT](LICENSE) © 2026 Troy Folmer
