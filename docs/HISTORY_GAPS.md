# Missing sessions in the price history

The stored price history (`data/prices/history/`, gitignored, kept in the Actions cache) can lack a member's bar on a day its exchange traded. The daily refresh re-pulls a rolling 45-day window from MarketStack, so a bar MarketStack lacked inside those 45 days was never asked for again, and Yahoo served only the names routed to it. Until December 2026 no check looked for such holes: the staleness monitor checks the latest day, the weekly integrity check (`check_history_integrity.py`) looks for seams and vendor disagreement, and the Sunday gap-fill surface (`gap_fill_from_yahoo.py --dry`) counts only holes longer than seven calendar days. The census below replaces that blind spot.

A snapshot of the store from 22 August 2026 held 3,182 missing company-days on 888 exchange-days, 1,895 of them at index members. The Public Equities index carries a member's last close across a day it has no bar, so on such a day that member's move waits for its next bar.

## The census

`scripts/history_gaps.py` lists, for every name the pipeline fetches, each session of its exchange from its first stored bar to the exchange's latest data date on which it has no bar with a positive close.

- **Sessions** come from each exchange's trading calendar in `exchange_calendars` (4.13.4, pinned in `requirements.txt`). Weekends and holidays are not sessions; half-days are. `CALENDAR_BY_SUFFIX` maps each exchange suffix to its calendar. A ticker without a suffix takes the exchange its history's symbol shows (`6594`, fetched as `6594.T`, is Tokyo), and otherwise counts as a US listing.
- **The latest data date** of an exchange is its latest session on which at least half of its members hold a bar, so a day the vendors haven't delivered yet is the refresh's business, not a hole.
- **No calendar:** a listing whose exchange has none falls back to the weekdays on which at least half of the other members of its exchange hold a bar.

The census prints counts by exchange and by year. It never prints a price.

## The register

`data/prices/history/_register/gaps.json` records each open hole: when the census first saw it, how often the refill has tried it, when last, and with what outcome. It also logs the census totals. The register lives in a subdirectory of the store, which every reader of the store skips (they list `*.json` in the store itself), so it travels with the cache and never enters git.

## The refill

`scripts/refill_history_gaps.py` runs in every data run, after the refresh and the seam repairs and before the conversion at reference rates.

1. It takes the census and brings the register up to date.
2. When `data/registries/history_refill.json` sets `public_refill` to true, it refills the holes that are due: never tried, or last tried seven or more days ago, so a hole no source has costs one try a week.
3. Index members come first, then the newest holes. A member's holes within 10 days of one another form one window of at most 31 days, fetched with 10 days either side.
4. Each window asks the member's own route (MarketStack, or Yahoo for the names routed there), then Yahoo under the symbol the pipeline's own mapper gives the name. Yahoo is fetched once per member per run and keyed by the exchange's own date, at five years when any of the member's windows starts more than 90 days back (before 18 December 2026 the size followed the member's first window, the newest, so a member with a recent hole got 100 days of Yahoo bars and its older holes found none). A failed Yahoo fetch is not retried in the same run.
5. The fetched bars are put on the stored basis by the median ratio of stored to fetched close on the days both hold; the ratios must agree within 0.5% on at least two days, or the window is skipped and recorded. The ratios are taken on native closes over the common days where both sides carry one, when those are at least half the common days; only otherwise in US dollars. A stored bar converted at another day's rate, or one refilled before the store carried native closes, then can't block a refill the prices agree on, and the tolerance is the same either way. Only missing sessions are added; no stored bar is replaced. Each added bar carries `_source` (`refill:MarketStack` or `refill:Yahoo`) and its native close.
6. A skipped window is diagnosed and counted by kind in the run's RESULT line, with examples on the lines after it: `dated a session off` (the fetched bars match the stored ones a session earlier or later: a dating fault in one of the two), `step inside the window` (the ratios hold two levels either side of one date: a corporate action, or a stored seam), `native closes disagree` or `US dollar closes disagree` (scattered disagreement, such as another venue's closes), and `stored bars on closed days`. The register keeps each window's full outcome.
7. A window whose stored bars fall on two or more days the exchange was closed is a date-keying fault and is not refilled (see below).
8. Budgets per run: 600 MarketStack calls and 1,500 Yahoo calls. Holes left over wait for the next run.

**Why the switch.** The Public Equities index and its sub-indices are rebuilt from the stored history on every run, so a refilled bar moves their published series on the days filled. The switch stays off until that restatement is accepted; meanwhile the census and the register run, and no vendor call is spent on holes. To see what the restatement would touch first, run the History integrity workflow by hand with **index_impact** ticked: it lists, for each published index day, the index weight (by today's weights) of members without a bar. Nothing is recomputed.

The private preview (Robonios/Robotnik-preview) runs the same scripts on its own store with the refill always on, since it publishes no index.

## The weekly check

The History integrity workflow (Saturdays) runs `history_gaps.py --check` and fails, so the failure alert opens an issue, when:

- a hole at an index member, within its exchange's last 30 sessions, is still open after the refill has tried it twice, or after 14 days when the refill hasn't tried it; or
- the index members' missing company-days rose by more than 20 since the census of a week before.

A day on which no member of an exchange holds a bar, and the refill found no source with one, is a closure the calendar lacks (a typhoon day, an unscheduled holiday) and doesn't alert.

To acknowledge a hole no source will ever have, add it to `data/registries/history_integrity_acks.json` with a reason and a lapse date, keyed by the ticker or by `<suffix> <YYYY-MM-DD>` for an exchange closure.

## Exchange-local dates and bars on closed days

Every bar is keyed by its exchange's own trading date. Yahoo stamps a daily bar at the regular session's open and names the exchange's time zone, and `fetch_yahoo_daily` keys the bar by the date in that zone. Keyed by the UTC date, as equity fetches were until December 2026, a session that opens before midnight UTC landed on the previous day: the ASX in Australian daylight time (10:00 AEDT is 23:00 UTC, early October to early April) and the NZX all year. Every other exchange the registry uses opens on its own UTC date (`scripts/exchange_dates_test.py` checks each against its calendar).

MarketStack sends a bar's date as `YYYY-MM-DDT00:00:00+0000`, the vendor's own date with no time to recover the session from, and its ASX dates don't match the exchange's sessions in the Australian summer. `marketstack_client.PREVIOUS_UTC_DAY_SUFFIXES` (`.AX`, `.NZ`) routes such listings to their Yahoo overrides in `data_source_overrides.json` (LYC AU and ARU AU).

The census also lists bars dated on days the member's exchange was closed (`bars dated on closed days`): a bar keyed a day off its session, or a vendor's bar on a holiday. The weekly check fails on any at an index member. Each fetcher's merge drops such bars inside the span it has just fetched (`history_gaps.drop_closed_days`), so they can't enter or outlive a refresh. Older ones stay until the member is rebuilt from source: run `fetch-data.yml` by hand with `rebuild_histories` listing the members. The rebuild takes the member's own route (its Yahoo override where it has one), leaves out any bar the source dates on a closed day, and is written only if it agrees with the second vendor; that check compares month by month at the best of three alignments (the same date, or the second vendor's bar a day earlier or later) and names the months that needed one. A rebuild changes the stored history the Public Equities index is rebuilt from, so its published series moves on the days rebuilt.

In the 22 August 2026 snapshot, LYC AU and ARU AU held 109 bars each dated on closed days (Sundays, each Australian summer from October 2021 to March 2025) and from October 2025 lacked most Monday sessions; ILU AU, not an index member, held 122 Sunday-dated bars. Isolated vendor bars on holidays sat at GSAT, ASX and the bare US listings on Thanksgiving 2023 or Good Friday 2024, three Taiwanese listings on the typhoon closure of 3 August 2023, and single days in Malaysia and India.

## Tokyo, May to October 2025

MarketStack lacks most of its Tokyo listings on 19 sessions from May to October 2025 (in the 22 August 2026 store, up to 44 of the 50 stored Tokyo histories on one day, each of them taken from MarketStack in that period). The holes are the vendor's: the stored Tokyo bars are dated by their sessions (none on a closed day; their daily moves line up with the Yahoo-sourced Tokyo names on the same date in every month), the Yahoo symbols are right (`.T`), and Yahoo holds those sessions. The preview's manual refill of 18 December 2026 left most of them because its check found the stored and fetched US dollar closes more than 0.5% apart around the hole (255 windows, Tokyo and Taiwan among them). The refill compares native closes wherever both sides carry them on at least half the common days, so a stored bar converted at another day's rate can't block it, and its RESULT line counts the skipped windows by kind. The preview re-derives its stored bars at the reference rates each run, as the public pipeline does.

## Wrong closes from the vendor: May to August 2025

The Tokyo holes had company: in May to August 2025 MarketStack's feed for Tokyo, Taipei, Hong Kong, Shanghai and Shenzhen also delivered closes that differ from the exchange's own. A diagnosis of the preview store on 19 December 2026 found 441 stored closes in the span more than 0.5% from Yahoo's on days the two agree around (Tokyo 227, Shanghai 86, Taipei 67, Shenzhen 47, Hong Kong 14, across 58 histories), by 0.5% to 8%. Every sampled day checked against an independent source matched Yahoo and none the stored close: the Taiwan Stock Exchange's daily closes on 11 of 11 days, Tencent's Shanghai, Shenzhen and Hong Kong closes on 36 of 36, Yahoo Japan on 19 of 19. Outside the span the stored closes and Yahoo's agree on effectively every day. These wrong neighbours are why the refill skipped most of the span's windows: its basis check found the stored closes around each hole off the fetched ones, as it should.

Neither the refresh (45 days) nor the refill (missing sessions only) touches a wrong close that is stored, and the weekly check compared the stored history with the source that had delivered it. So:

- `data/registries/vendor_defects.json` lists each such episode with its evidence: the vendor, the exchanges, the span and the replacement source. The first entry, `marketstack-asia-2025-05`, covers Tokyo, Taipei, Hong Kong, Shanghai and Shenzhen from 1 May to 31 August 2025, replaced from Yahoo.
- `scripts/repair_vendor_defects.py`, run on every pipeline run after the bar removals, replaces every stored bar in the span of a history the listed vendor owns, on a listed exchange, with the replacement's bar on the stored native basis, and adds the sessions the store lacks. The basis is set on the 90 days either side of the span, and a history is refused unless each side holds at least 10 common days, 90% of them within 0.5% of the basis, with each side's median within 0.5% of it, so a split or a venue change across the span is never papered over. Each written bar carries `_source: "repair:<id>"` and its native close; the history records the repair, and is left alone on later runs while the written bars are in place.
- The weekly check's H3 fails when, in one month, the stored closes of at least 3 index members on one exchange sit more than 50 bp from the second vendor on 10 or more days in all, each on a day the two agree around. Days inside a listed episode are left out when the second vendor is the listed one. A scatter at one or two members (usually the second vendor's own error or an adjustment it applies) is counted, not failed. An episode is acknowledged under the key `H3 <suffix> <YYYY-MM>`.

On a copy of the preview store, the repair rewrote 61 histories (35 index members): 3,109 stored bars replaced, 441 of them changed by more than 0.5%, and 1,962 missing sessions added; none was refused. The store's missing company-days fell from 2,429 to 467 (Tokyo 1,143 to 33, Shanghai and Shenzhen 558 to 0, Hong Kong 44 to 0, Taipei 311 to 61), and no stored close in the span remained more than 0.5% from Yahoo's. A repaired bar restates the Public Equities index on its day, under the correction note of 18 December 2026.

## Native closes the backfill leaves out

`convert_history_fx.py --backfill-native` records a native close only on a stored bar its own source explains at a candidate rate. Two kinds of bar fell through, and each forced the refill's comparison into US dollars wherever a window touched it: a session the own source never had (the bars the preview's manual refill of 18 December 2026 took from Yahoo, written before the store carried native closes), and a bar its source doesn't explain (one refilled at another day's rate). The same one-off now anchors them: a bar takes the source's close (the other vendor's, for a session the own source lacks; its own, when the two vendors agree on that day within 50 bp) times the median ratio of stored to source native closes over up to ten bars either side that carry one, provided at least three agree within 0.5%, on both sides where there are bars on both. Its US dollar bar is then re-derived at the reference rate. A history where more than a tenth of the bars match nothing is left for a rebuild. The bar records `native_from` (`anchored:own` or `anchored:second`).

## Histories with two owners

Each stored history has one owner (`scripts/history_owner.py`). Yahoo owns every active Yahoo override in `data_source_overrides.json` (provider `yahoo`, applying to MarketStack or EODHD, with a Yahoo symbol) and every corporate-action-route name with a Yahoo symbol; MarketStack owns the rest it can route. `fetch_yahoo_overrides.py --history-overrides` writes exactly Yahoo's set, and the MarketStack refresh and backfill (`fetch_price_history_marketstack.py`, rule `writes_history`) and the manual `rebackfill_history_v2.py` leave it alone whatever MarketStack's own coverage. The refill and the rebuild ask the owner first and the other vendor second, under their own checks.

Until 18 December 2026 a member with a fresh MarketStack symbol and an active override was written by both fetchers on every run (the MarketStack refresh, then the Yahoo pass, whose 100-day merge rewrites the tail), so its file mixed the two vendors' bars: 36 names, 22 of them index members carrying about 14% of the index weight, among them Samsung, SK hynix, MediaTek and Infineon. Robert decided on 18 December 2026 that the override owns. Their bars older than the Yahoo pass's window are still MarketStack's until they are rebuilt from Yahoo (`rebuild_histories`; the rebuild is written only if it agrees with MarketStack). The weekly integrity check fails on any index member both writers would write, which is empty unless a writer drifts from the owner rule.

The daily latest price is a separate path: `fetch_yahoo_overrides.py --overrides` writes an override name's latest price after MarketStack's, so Yahoo's stands whenever Yahoo answers, and MarketStack's serves only as that day's fallback in `all_prices.json`. That path writes no history file.

## Vendor bars on closed days older than the refresh

A vendor's bar on a day the exchange was closed, older than the refresh window, outlives the refresh's own `drop_closed_days`. `data/registries/history_bar_removals.json` lists each one reviewed with the closure's source (ticker, date, reason, source), and `scripts/remove_history_bars.py`, run on every pipeline run after the seam repairs, removes exactly those bars. It refuses an entry whose date the exchange's calendar counts as a session, or whose exchange has no calendar, so a mistyped date can't delete a real session, and it leaves a history already without the bar alone. Listed on 18 December 2026: Hiwin (2049) on the Taiwan Stock Exchange's typhoon closures of 3 August 2023 (Typhoon Khanun) and 25 July 2024 (Typhoon Gaemi), where a rebuild was refused because Yahoo's Taiwanese dates in 2021 and 2022 disagree with MarketStack's.

## Rebuilds and market moves

A rebuild is refused on a split-like one-day step (a move outside a factor of 0.55 to 1.8). A step the second vendor shows too, within 2%, is a market move, not an unadjusted split: it is reported (`market moves both vendors show`) and doesn't block the rebuild. Spire Global's fall of about half on 12 February 2025, after its going-concern warning, is one.

