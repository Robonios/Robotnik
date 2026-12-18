# Robotnik

Robotnik is a frontier-technology intelligence platform covering robotics, semiconductors, space and critical materials across public markets, private funding, supply chains and index construction. Static multi-page site, no build tooling, hosted on GitHub Pages. Pre-launch.

## Architecture

- Multi-page static site: separate HTML pages, shared CSS and JS. No framework, no bundler, no package.json.
- Data pipeline: Python scripts in `scripts/` fetch and compute, writing JSON into `data/`; the frontend reads it via `fetch()`.
- Config: `.env` loaded by `scripts/config.py` (stdlib only). Vendor keys: EODHD, MarketStack, CoinGecko, OpenAlex.
- Dev server: `python3 -m http.server 8000` (launch config `robotniks-site`).
- Deploy: `.github/workflows/pages.yml` publishes `_site/`, which `scripts/build_site.py` assembles from an allowlist (the pages, their assets, and the data files the pages read) and `scripts/check_site.py` checks: every reference resolves, nothing withheld is published, no raw vendor field. It deploys once Settings > Pages > Source is GitHub Actions; until then the branch build serves the whole tracked tree. A page that reads a new data file adds it to `DATA` in `build_site.py`.

## HARD CONSTRAINT — vendor data (ToS)

ToS: no raw vendor price, % change, market cap, P/E or sparkline from MarketStack/Yahoo may be displayed on any public surface. Price may appear only in derived, relative or categorical form, pending licence verification.

Served-data rule: while the repository is public, every tracked file is public on GitHub, and until the Pages source is GitHub Actions the site serves the entire tracked tree too. So the constraint extends to every tracked file, not only rendered pages. The published tree carries no raw vendor field (price, % change, market cap, P/E, sparkline, native spot price) in any JSON. Raw pipeline inputs (the `data/prices/` substrate, `market_caps.json`, `robotnik_public_markets.json`, `enriched_equities.json`) live gitignored in the working tree only; published index files carry derived levels, series, returns and weights, never raw market cap or native spot prices.

## Directory map (verified 2026-07-03)

Root `*.html` — one page each: `index` (the public front door, light theme, task 2b; simplified on 6 December 2026 to a short overview: what Robotnik does, who it is for, the coverage map, the methods and a request-access close, with no index levels or returns), `assets` (placeholder), `funding`, `research`, `intelligence`, `thesis`, `about`, `news`, `report-1Q26`, `recreation`/`tetris`, plus `portfolio`, `signals`, `commodities`, which are noindex redirect stubs since task 2a.

- `assets/robot/` — the front door's robot: three WebP layers and `robot.json`, which positions them.

- `js/` — frontend modules:
  - `nav.js` — sidebar nav, footer and global search, injected on every page with `#nav-container`, which is every page but the front door (nav-item table at top); the request-access form (`openEarlyAccess`) is built on every page
  - `front-door.js` — front-door controller: the stack map from the `stack` section of `data/index/index_summary.json` (member counts only), the tier marquee, the robot and the request-access buttons
  - `index-chart.js` — reusable index-series chart (source `data/index/index_summary.json`)
  - `funding.js` — Funding Ops page (reads `data/funding/` + `private_capital_index.json`)
  - `research.js`, `frontier-conditions.js` — research index and frontier-conditions widget
- `scripts/` — Python, stdlib-first. Fetchers: `fetch_prices*.py`, `fetch_market_caps.py`, `fetch_fx.py`, `fetch_yahoo*.py`, `marketstack_client.py`, `fetch_news.py`, `fetch_research.py`, `fetch_filings.py`, `fetch_reports.py`. Index/calc: `calculate_index.py`, `calculate_composite_index.py`, `calculate_commodities_index.py`, `calculate_bottleneck_composite.py`, `calculate_private_index.py`, `build_index_summary.py`, `calculate_metrics.py`. Registry/enrichment: `match_entities.py`, `populate_value_chain.py`, `populate_subsectors.py`, `enrich_equities.py`, `build_material_nodes.py`, `build_dependency_edges.py`. Shared: `config.py`, `archive_utils.py`, `history_rebase.py`.
- `research/` — long-form methodology pages: `composite-index`, `public-equities-index`, `commodities-index`, `bottleneck-weighted-index`, `private-capital-index`, `frontier-conditions-index`, `control-points`, `value-chain-taxonomy`, `universe-membership`, `structured-context`, `sources-and-provenance`, `frontier-stack-thesis`.
- `data/registries/` — source-of-truth registries:
  - `entity_registry.json` — the universe (see below)
  - `taxonomy.json` — sector/subsector/value-chain taxonomy
  - `cik_map.json` — active-public ticker to SEC CIK map (generated from SEC `company_tickers.json`)
  - `search_index.json` — global-search index for `nav.js`, one row per active entity (id, name, ticker, sector, type, aliases); no vendor fields
  - `marketstack_symbols.json`, `data_source_overrides.json`, `corporate_action_route.json`, `index_membership_exceptions.json`
  - `history_seam_repairs.json` — splits checked against the exchange's notice whose seam the stored price history may carry; the pipeline's `repair_history_seams.py` removes each and leaves a repaired history alone. The refresh itself rebases stored bars when a split falls inside its window (`history_rebase.py`), and the lifecycle check's E12 flags any split-like step left in an index member's history within 200 days.
  - `history_refill.json` — whether the data run refills missing sessions in the stored history (`refill_history_gaps.py`; on since 18 December 2026, when Robert accepted the restatement of the Public Equities index on the days filled, dated on its methodology page). Every run takes the census against each exchange's trading calendar (`history_gaps.py`, `exchange_calendars`) and keeps a register of open holes in the cached store (`data/prices/history/_register/gaps.json`); the weekly history check fails on a recent hole left open or a week's growth. See `docs/HISTORY_GAPS.md`.
  - `history_integrity_acks.json` — members the weekly history check reports but does not fail, each with a reason and a lapse date. The check (`check_history_integrity.py`, workflow `history-integrity.yml`, Saturdays) compares every member's full stored history with its own source and the other vendor, and fails on a persistent seam or a stretch of disagreement both vendors confirm. The same script rebuilds a member's history from source (`fetch-data.yml` dispatch input `rebuild_histories`), after checking the rebuild against the second vendor. Found on 29 November 2026: KLA's June 2026 split seam (repaired through `history_seam_repairs.json`), and the histories of Air Liquide, Siemens, Jenoptik, Wacker Chemie and King Yuan, for rebuild from source. Keys are tickers, or `<suffix> <YYYY-MM-DD>` for an exchange closure the trading calendar lacks (history-gap check).
- `data/markets/` — public-market surface:
  - `robotnik_public_markets.json` — pipeline market data, one record per constituent (price, % change, mcap, sparkline, volume). Gitignored and unpublished (raw vendor fields); kept locally, regenerated by `calculate_metrics.py`, read by the pipeline only.
  - `enrichment_data.json` — bottleneck / control-point store, per entity (customers, suppliers, notes); 179 rated
  - `enriched_equities.json` — consolidated per-constituent record written by `enrich_equities.py`; gitignored and unpublished (raw vendor fields); not consumed by any page
  - `coverage_report.json`, `marketstack_coverage_report.json`, `ms_gap_*.json`, `known_lag_cohort.json`
- `data/index/` — index outputs:
  - `index_summary.json` — front-end index feed (composite, public, bottleneck, commodities, private, plus four sector sub-indices; each with series and returns; daily entries also carry `1D`). `stack` counts index members per sector and value-chain tier for the front door's map: counts and labels only. No per-constituent lists or weights.
  - `weights.json` — index membership authority, one row per constituent (ticker, sector, weight_pct; market cap omitted from published output)
  - `robotnik_index.json`, `composite_index.json`, `sub_indices.json`, `commodities_index.json`, `private_capital_index.json`, `bottleneck_weighted_composite.json` — per-index series and detail
  - `market_caps.json`, `base_date.json`, `quarantine.json`, `parity_guard_report.json`
- `data/` other: `home.json` (the retired home page's contract; nothing reads it since the front door), `funding/` (`rounds.json`, `summary.json`), `news/` + `news.json`, `prices/` (price history and FX), `research.json`, `filings.json`, `reports.json`, `frontier_conditions.json`, `intel/` (interpretation layer, see below), `mappings/`.
- Exchange rates (from 29 November 2026): every bar in `data/prices/history/` carries its split-adjusted `native_close` beside the USD fields, and `convert_history_fx.py` re-derives the USD bars from it on every run at the reference rates of `fetch_fx.py`: the ECB's euro reference rates; for TWD, the Taipei interbank close published by Taiwan's central bank; the Federal Reserve's H.10 as a backup; Yahoo only as a last resort, keyed by exchange-local date. Bars stored before 29 November gain a native close through the one-off `backfill_native_closes` dispatch input of `fetch-data.yml`. `check_fx_sources.py`, in the Staleness Monitor, checks freshness, agreement with H.10, weekend dates, every member bar at the reference rate, and that every routed listing takes its currency from its exchange suffix.
- Intel feeds vs interpretation layer: the four raw feeds — `data/news.json`, `data/reports.json`, `data/filings.json`, `data/research.json` — are fetcher-owned (`fetch_news.py`, `fetch_reports.py`, `fetch_filings.py`, `fetch_research.py`) and overwritten in full on every run. `data/intel/*_catalogue.json` (research/reports/filings/news) is the separate Cowork-owned interpretation layer: append-only, taxonomy-tagged rows, NEVER regenerated or overwritten by any script. The two live in separate files by design so a feed refresh cannot destroy interpretation (a news refresh once wiped 150 entity-tagged items). Dedup keys: `doi` for research, `url` (or the accession embedded in the EDGAR url) for the others. `data/research.json` is live again as of 2026-08-15 (regenerated by `fetch_research.py`; the file had been archived at the v1.1.3 overhaul and dormant since 2026-04-09).
- `archive/` — retired code and historical data. Gitignored except `news/` and `research/`; `scripts/eodhd/` holds force-added tracked files. GitHub Pages serves anything tracked here, so retired pages and code leave the tracked tree instead (task 2a). They stay in git history, and the private preview repo keeps copies of the retired public pages, including the Frontier Assets screener, in `archive/public-site/`.

## Universe (`data/registries/entity_registry.json`)

- 649 entries, keyed by id. 481 active, 168 excluded (16 December 2026).
- Active rule: `status == null`. Excluded: `status == "excluded"` (carries `exclude_reason`, e.g. `non_frontier`).
  - `admission_pending`: ruled in, held out while the fetchers collect its price history. The registry change that admits it sets `index_entry_date` to a day after the latest published index day. Until the company's price history reaches that date it stays out of the index (`index_dates.pending_entries`), so the change can merge on any day before it without moving a published value. None open: the eleven held since 8 November 2026 (Lumentum, AXT, King Yuan Electronics, Red Cat, USA Rare Earth, Huayou Cobalt, Lygend, Chengxin Lithium, Yahua, Sinomine and Sumitomo Electric) were admitted on 10 November 2026 with `index_entry_date` 2026-11-12.
  - `contested`: an outside-core company whose peak position may or may not rate HIGH, held out until ruled. None open: on 8 November 2026 Sumitomo Electric was ruled in and IHI out, as a `supply_chain_node`.
  - Listings: Nscale is held as `pre_ipo_filed`: its S-1 for an NYSE listing as NSCL was filed on 18 September 2026 and amended on 12 November. The listing watch (E11) flags it once EDGAR shows a listing or withdrawal form, or 45 days after its last filing date. Agility Robotics, which has traded on Nasdaq (AGLT) since 5 November 2026 after its merger with Churchill Capital Corp XI, was found by the listing watch (E11) on 10 November and admitted on 11 November with `index_entry_date` on its listing day.
  - Listings in progress: Nth Cycle, active as private, has traded on the NYSE (NTH) since 4 December 2026 after its merger with Kensington Capital Acquisition Corp. VI; the listing watch (E11) found it on 15 December. Enflame, entered as private on 16 December 2026, has traded on the Shanghai STAR Market (688801) since 11 September 2026; its admission was decided on 22 October. The fetchers collect their price history first; the registry change that admits them, entering on their first trading days, follows.
- Active by type: 228 public, 43 token, 210 private. The latest private admission is Robotnik Automation (Paterna, Valencia; 25 November 2026), a mobile-robot maker majority-owned by United Robotics Group since January 2023. Humans&, an AI model lab, was ruled out on 25 November 2026 on the G42 precedent.
- Join keys: for public entities registry `id` == ticker (also `public_ticker`, `eodhd_ticker`); tokens join by `coingecko_id`; private entities have no market-side file.
- Index membership authority: `data/index/weights.json`: 216 constituents with Agility Robotics, 227 once the eleven admitted on 10 November 2026 enter on 12 November; the active public set less the names `index_membership_exceptions.json` documents (Stardust Power, below the $10M floor). A company enters on its `index_entry_date`: its listing day for a listing found late, or a day after the latest published index day for any other admission.
- Bottleneck / control-point store: `data/markets/enrichment_data.json` (213 of 228 active public companies rated, Agility Robotics not yet; also aggregated into `bottleneck_weighted_composite.json`).
- Value-chain tiers in use (8), the locked set in order: Upstream Materials, IP & Design, Capital Equipment, Fabrication & Manufacturing, Components & Subsystems, System Integration, Deployment & Operation, Software & Services. SpaceX, the only Launch Services entry, moved to Deployment & Operation on admission.

## Known placeholders

- `assets.html` — placeholder page (per-asset profiles in development); the retired screener is in git history and in the private preview repo (`archive/public-site/assets-screener/`).
- `portfolio.html`, `signals.html`, `commodities.html` — noindex redirect stubs since task 2a, out of the nav and the sitemap. `recreation.html` — retired.

## Conventions

- Prose: British English, no em-dashes, impersonal register, no bylines.
- Archive: `archive/*` is gitignored except `news/` and `research/`; new tracked files elsewhere under `archive/` need `git add -f`.
- Git (from 21 October 2026): Claude works on one short-lived branch per task, cut from the latest `main` and named `claude/<task>-<date>`, then opens a pull request. Robert reviews and merges on GitHub; nothing reaches `main` or the live site without his merge. Claude never pushes to `main`, never reuses a branch name, and rebases onto `main` immediately before a pull request is merged. Merged branches are deleted.
- Generated files are never edited in a pull request. The workflows alone write `data/index/*`, `data/prices/*`, `data/news.json`, `data/research.json`, `data/filings.json`, `data/reports.json`, `data/quarantine/weekly_report.md`, `data/registries/search_index.json`, and `sitemap.xml`. A change that needs new outputs changes the inputs or scripts and lets the next run regenerate them.
- Hand-maintained files inside paths the daily run also commits (`data/registries/`, `data/markets/`, `data/funding/`) can be edited in a pull request, but the pull request is rebased onto `main` and merged promptly so it never sits behind several daily runs.
- Before merging a pull request, Robert's local copy has no uncommitted changes; after merging, he pulls `main` in GitHub Desktop.
- Read-only audit before any consequential change. Each pull request is checked against its task's acceptance criteria before Robert reviews it.
- Failure alerts: a failed scheduled or `main` run of a data, monitoring or deploy workflow opens an issue titled "Failed: <workflow>" (`.github/workflows/failure-alert.yml`); further failures comment on it, and the next success closes it. Open "Failed:" issues are the first thing to check.
