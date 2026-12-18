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
4. Each window asks the member's own route (MarketStack, or Yahoo for the names routed there), then Yahoo under the symbol the pipeline's own mapper gives the name. Yahoo is fetched once per member per run and keyed by the exchange's own date.
5. The fetched bars are put on the stored basis by the median ratio of stored to fetched close on the days both hold; the ratios must agree within 0.5% on at least two days, or the window is skipped and recorded. Only missing sessions are added; no stored bar is replaced. Each added bar carries `_source` (`refill:MarketStack` or `refill:Yahoo`) and its native close.
6. A window whose stored bars fall on two or more days the exchange was closed is a date-keying fault and is not refilled (see below).
7. Budgets per run: 600 MarketStack calls and 1,500 Yahoo calls. Holes left over wait for the next run.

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

MarketStack lacks most of its Tokyo listings on 19 sessions from May to October 2025 (in the 22 August 2026 store, up to 44 of the 50 stored Tokyo histories on one day, each of them taken from MarketStack in that period). The holes are the vendor's: the stored Tokyo bars are dated by their sessions (none on a closed day; their daily moves line up with the Yahoo-sourced Tokyo names on the same date in every month), the Yahoo symbols are right (`.T`), and Yahoo holds those sessions. The preview's manual refill of 18 December 2026 left most of them because its check found the stored and fetched US dollar closes more than 0.5% apart around the hole (255 windows, Tokyo and Taiwan among them). The refill now compares native closes wherever both sides carry them on every common day, so a stored bar converted at another day's rate can't block it, and its message says which closes disagreed and by how much. The preview re-derives its stored bars at the reference rates each run, as the public pipeline does.
