# Changelog

## 1.8.3 — 2026-12-14

- *Battery* submenu: while discharging, it lists the time to the low-battery level (`thresholds.lowBatteryPercent`, 20% by default) and to shutdown (`batteryReservePercent`), for example *Down to 25% in ~10h 52m* and *Shutdown 10% in ~15h 31m*. Only levels below the current charge are listed. The main menu keeps *Full in …* when charging and shows *Battery shutdown: 10% (~13h 11m)* when discharging (one line instead of two).

## 1.8.2 — 2026-12-13

- Excel export: new column **PV2 vs PV1 (%)** (*PV2 față de PV1*) in the *Days*, *Months* and *Years* sheets (with a formula, and a total row) and a line in *Summary*: how much the second string produced as a percentage of the first. Empty for days without the per-string detail; shown only when at least two strings produced.

## 1.8.1 — 2026-12-13

- *Export to Excel…* is now a submenu with one entry per language (English, Română): the workbook headers, months and notes follow the chosen language instead of the menu language. CLI: `--export-excel [en|ro]`; the file name ends with the language code (`deye-production-<date>-ro.xlsx`).

## 1.8.0 — 2026-12-13

- New **Export to Excel…** at the bottom of *Production by day* (CLI `--export-excel`): writes `deye-production-<date>.xlsx` to `~/Downloads` (`exportDir`) and shows it in Finder (`exportReveal`). Sheets: *Summary* (first and last day, total, average per day, best day, share per PV string), *Years*, *Months* and *Days* (one row per day: total, PV1, PV2, filterable, frozen header). Years and months have day counts, totals, per-string sums, average and best day, with a total row using formulas. Days without the per-string detail (older than about 90 days) are marked *total only*. Built from the stored daily history plus today, so it makes no API call; the .xlsx is written with the standard library only.
## 1.7.1 — 2026-12-11

- Battery section: the voltage / current / temperature line is gone (it is in the *Battery* submenu).

## 1.7.0 — 2026-12-10

- Refresh schedule: new *Fast interval* choice **While the panels produce** (`schedule.mode: "production"`, CLI `--set-schedule mode production`). The *inside* interval (1 min) applies while the last reading shows PV power, the *outside* one (5 min) when the panels produce nothing, so it follows sunrise and sunset instead of fixed hours. No extra calls: at night the plugin keeps fetching at the slow interval and the first reading with sun switches to the fast one. **During set hours** (the default) keeps the previous behavior.
- Battery section: a new line under the stored energy shows today's charged and discharged energy (`Charged today: 7.6kWh`, `Discharged today: 1.2kWh`, two lines), from the inverter's daily counters already fetched, so no extra call.

## 1.6.1 — 2026-12-10

- *Production by day*: the current day is now listed first in its month, marked *Today* (*Azi*), for example `10.12: 4.9kWh (Today)`. It comes from the live data already fetched (the inverter's daily total and the cached PV1 / PV2 shares), so it costs no API call, and it is included in the month's total. It is not stored: the next morning the finished day comes from the cloud as before.

## 1.6.0 — 2026-12-10

- New submenu **Production by day** (*Producție pe zile*): one entry per month (*December 2026: 107.9kWh*), each starting with a *Total* header and, when known, the PV1 / PV2 line, then one short row per day (`09.12: 18.7kWh`) that opens *Total*, *PV1* and *PV2* when you hover it. It goes back to the first day the cloud has data for (up to `historyMonths`, 12 by default).
- The totals come from `/device/history` (granularity 2, one call per month). The split per PV string is computed for each day from the per-minute (later: 5-minute) power points, scaled to that day's total. The Deye Cloud keeps that detail for about 90 days, so older days show only the total (with a short note).
- Past days never change, so each is fetched once and stored in `~/.config/deye/daily.json`. The first backfill is spread over several runs (`historyCallsPerRun`, default 8, and a 10 s limit per run), about 100 calls in total once; afterwards one totals call per day plus one split call per new day. `dailyHistory: false` turns it off.
- Unused PV inputs (strings that never produced) are not listed.

## 1.5.4 — 2026-12-10

- The per-string rows always add up to *Today*: the shares come from the cached split, which can be up to 5 minutes old, but the values are scaled to the live daily total at every refresh. Before, the rows could trail *Today* by a few hundred Wh while the sun was strong.
- After midnight, with nothing produced yet today, the per-string energy rows now show `PV1: 0.0kWh` / `PV2: 0.0kWh` instead of disappearing until the first history call of the day. The small gray note under them is always shown with the rows and now reads *(PV1/PV2 - every 5 min while producing)*, so it stays true at night, and the menu keeps the same number of rows all day.

## 1.5.3 — 2026-12-09

- No more history calls at night: when the PV strings together produce less than 5 W, the per-string energy is recomputed one last time (so the cache holds the full day) and then not again until production starts. The menu keeps showing the cached values. In the morning, as soon as the strings produce, the normal `pvHistoryMinutes` refresh resumes. After midnight, with nothing produced yet, no call is made either (and no per-string rows are shown until production starts). **Refresh now** still forces a recompute.

## 1.5.2 — 2026-12-09

- The per-string energy is now one row per string (`PV1: 14.5kWh`, `PV2: 0.7kWh`) with a small gray note below it saying how often it is refreshed, so the menu no longer gets wide.
- Fixed: overlapping plugin runs (a scheduled refresh together with opening the menu or *Refresh now*) wrote their cache files through the same temporary file, so one run could read an empty or half-written file. The per-string energy line then disappeared for one render, and SwiftBar, which updates an open menu in place, showed leftover rows such as a duplicated *Data from Deye* line. Each run now writes through its own temporary file.

## 1.5.1 — 2026-12-09

- The per-string energy is now recomputed every 5 minutes by default (was 30), and the line says so: `PV1: 14.1kWh · PV2: 0.7kWh (refreshed every 5 min)`. **Refresh now** also recomputes it right away. Change the interval with `pvHistoryMinutes` in `~/.config/deye/config.json` (`0` turns it off). At 5 minutes that is at most about 8,600 extra API calls per month.

## 1.5.0 — 2026-12-09

- New: today's energy per PV string (for example `PV1: 14.1kWh · PV2: 0.7kWh`), shown under the *Today* line of the solar section. The inverter has no per-string daily counter, so it is computed from `/device/history` (`DCPowerPV*`, about one point per minute) and scaled so the strings add up to the inverter's own daily total.
- This is one extra API call at most every 30 minutes (config `pvHistoryMinutes`, `0` turns it off), not one per refresh; at most about 1,500 calls per month (see 1.5.1 for the new default). A failing history endpoint is not retried on every refresh and never breaks the menu. Shown only when the inverter reports two or more strings.
- New runtime file `~/.config/deye/pvsplit.json` (cached result for the current day).

## 1.4.3 — 2026-11-24

- Fixed: a PV string was hidden at night when it reported 0 W and less than 20 V. A string is now listed unless its power, voltage and current are all zero, so unused strings (0 V) stay hidden while a connected one still shows (for example `PV1: 0W · 14.0V · 0.00A`).

## 1.4.2 — 2026-11-17

- Fixed: after changing the schedule hours, the *From* / *Until* submenus (and sometimes the refresh item itself) could turn gray and could no longer be opened. Submenu parents now carry a no-op action so SwiftBar keeps them enabled.
- The default schedule window is now 08:00–17:00 (was 07:00–21:00). The schedule is still off by default and existing configs keep their hours.

## 1.4.1 — 2026-11-17

- Dropdown text is easier to read: rows without an action are disabled menu items, which macOS draws in faded gray, so they now get an explicit high-contrast color (`menuTextColor`: `auto`, `default` for the old look, or a fixed color). With colored dropdown icons, section titles take their icon's color.
- The *Updated* line is now *Data from Deye* (*Date de la Deye*), so it is not confused with SwiftBar's own *Updated … ago* line at the bottom of the menu.

## 1.4.0 — 2026-11-17

- Optional refresh schedule by time of day (menu: **Refresh interval ▸ Schedule by time of day**, config key `schedule`, CLI `--set-schedule`): for example 1 min from 07:00 to 21:00 and 5 min otherwise. Hours and both intervals are configurable; off by default. Outside the window the plugin skips the API call until the slower interval has passed.
- **Refresh now** always fetches, also when a schedule is active. Picking an interval from the plain list turns the schedule off.
- New runtime file `~/.config/deye/state.json` (time and result of the last fetch attempt).

## 1.3.1 — 2026-11-16

- Documentation only: Romanian README (`README.ro.md`) with a language switch at the top of both READMEs.
- README: the low battery color is `lowBatteryColor` (yellow by default), not red.

## 1.3.0 — 2026-11-16

- Fewer API calls: a manual refresh or a menu setting change less than `minFetchSeconds` (default 60) after the last fetch now shows the cached data instead of calling the API. Scheduled runs are never skipped.
- On HTTP 429, 5xx or network errors the plugin no longer retries with the station endpoint; it shows the last data marked as stale and waits for the next scheduled refresh.

## 1.2.1 — 2026-11-16

- CI (Linux with Python 3.9 and 3.13, macOS) and an automated release workflow: pushing a `v*` tag runs the checks, builds `deye-menubar-<version>.zip` and publishes a GitHub release with the changelog section as notes.
- The release zip leaves out tests, docs, scripts and CI files (`.gitattributes`).

## 1.2.0 — 2026-11-16

- Menu bar: grid power next to PV, battery and home (positive = import, minus = export). During a grid outage the bolt-slash icon replaces the value.
- New menu bar icon style **Color (symbols)**: SF Symbols with an individual color each, picked to stay readable on tinted menu bars (`barIcons: "symbols"`).

## 1.1.1 — 2026-11-16

- Grid power is now shown exactly (e.g. "importing 17W") instead of "~0" below 20 W. New setting `thresholds.gridIdleWatts` (default 0); `idleWatts` now only applies to the battery.
- "Self-sufficiency" renamed to "Grid independence" (Romanian: "Independență față de rețea"): it is the share of today's consumption not bought from the grid, not a battery value.

## 1.1.0 — 2026-11-16

- Default refresh interval is now 5 minutes (the update interval of the Deye inverter itself), down from 1 minute: fewer API calls (~8,640 per month) with no loss of fresh data. Existing installs keep their current interval; change it any time from the **Refresh interval** menu.

## 1.0.1 — 2026-11-16

- Fixed: dropdown section icons stayed monochrome when set to **Color**. SwiftBar only tints
  `sfimage` icons through an `sfconfig` palette, which the plugin now sends.
- Tests: the palette configuration is decoded and checked in the smoke test.

## 1.0.0 — 2026-11-16

First public release.

- Menu bar: PV production, battery SoC with charge/discharge arrow, home consumption (SF Symbols or emoji).
- Grid outage indicator based on the inverter's grid relay status.
- Details per PV string and per phase (voltage, current, power) for load and grid.
- Battery submenu: voltage, current, temperature, BMS values, capacity, stored energy, today/lifetime charge and discharge, estimated cycles, time to full / to reserve.
- Energy today and lifetime totals submenus, with daily self-sufficiency.
- Inverter submenu: output per phase, temperature, grid relay, rated power, firmware.
- Icon style selectable from the menu (monochrome or color for the menu bar; monochrome, color or none for the dropdown).
- Refresh interval and language selectable from the menu; API quota projection and local call counter.
- One API call per refresh via `/device/latest`, with fallback to `/station/latest` and to cached data.
- Installer (SwiftBar setup, Keychain credentials, station selection, login item) and uninstaller.
- English and Romanian translations.
