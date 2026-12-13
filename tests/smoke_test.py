#!/usr/bin/env python3
"""
End-to-end smoke test: runs the plugin against a local mock of the Deye Cloud API
(fixture = real /device/latest data point names) and checks the SwiftBar output.
Runs on Linux and macOS; no network and no Keychain needed.
"""
import base64
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = Path(__file__).parent / "fixtures" / "device_dump.tsv"
STATE = {"daily_calls": 0, "empty_months": set(), "no_detail_months": set(), "history_calls": 0, "fail_history": False, "fail_device": False, "down": False, "fail_code": "429", "station_calls": 0}


def load_points():
    rows = []
    for line in FIXTURE.read_text(encoding="utf-8").splitlines():
        if line.strip():
            parts = (line.split("\t") + ["", ""])[:3]
            rows.append({"key": parts[0], "value": parts[1], "unit": parts[2]})
    return rows


class MockDeye(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except ValueError:
            body = {}
        path = self.path.split("?")[0]
        if path == "/v1.0/account/token":
            r = {"success": True, "accessToken": "tok", "expiresIn": "5183999"}
        elif path == "/v1.0/station/list":
            r = {"success": True, "stationList": [{"id": 1, "name": "Home"}]}
        elif path == "/v1.0/station/listWithDevice":
            r = {"success": True, "stationList": [{"id": 1, "deviceListItems": [
                {"deviceSn": "SN0001", "deviceType": "INVERTER"}]}]}
        elif path == "/v1.0/device/latest":
            r = ({"success": False, "code": STATE["fail_code"], "msg": "Device request failed"} if STATE["fail_device"]
                 else {"success": True, "deviceDataList": [{"deviceSn": "SN0001",
                       "collectionTime": "1794830000", "dataList": load_points()}]})
        elif path == "/v1.0/device/history" and body.get("granularity") == 2:
            STATE["daily_calls"] += 1
            month = str(body.get("startAt"))[:7]
            r = ({"success": True, "dataList": []} if month in STATE["empty_months"] else
                 {"success": True, "dataList": [{"time": f"{month}-{d:02d}", "itemList": [
                     {"key": "Production", "value": str(v), "unit": "kWh"}]} for d, v in ((1, 3.0), (2, 6.0), (3, 0.0))]})
        elif path == "/v1.0/device/history" and str(body.get("startAt"))[:7] in STATE["no_detail_months"]:
            r = {"success": True, "dataList": []}
        elif path == "/v1.0/device/history":
            STATE["history_calls"] += 1
            # one hour, a point every 10 min: PV1 1000 W (1 kWh), PV2 500 W (0.5 kWh)
            r = ({"success": False, "code": "2101006", "msg": "history failed"} if STATE["fail_history"]
                 else {"success": True, "dataList": [{"time": str(1794830000 + 600 * i), "itemList": [
                       {"key": "DCPowerPV1", "value": "1000", "unit": "W"},
                       {"key": "DCPowerPV2", "value": "500", "unit": "W"}]} for i in range(7)]})
        elif path == "/v1.0/station/latest":
            STATE["station_calls"] += 1
            r = {"success": True, "generationPower": 600, "consumptionPower": 400,
                 "wirePower": 30, "batteryPower": -170, "batterySOC": 42,
                 "lastUpdateTime": 1794830000}
        else:
            r = {"success": False, "msg": "unknown endpoint"}
        body = json.dumps(r).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


FAILURES = []


def expect(name, cond):
    print(f"  {'ok  ' if cond else 'FAIL'} {name}")
    if not cond:
        FAILURES.append(name)


def main():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockDeye)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    home = Path(tempfile.mkdtemp())
    cfg_dir = home / ".config" / "deye"
    (cfg_dir / "locales").mkdir(parents=True)
    for f in (ROOT / "locales").glob("*.json"):
        shutil.copy(f, cfg_dir / "locales")
    plugin_dir = home / "SwiftBar"
    plugin_dir.mkdir()
    plugin = plugin_dir / "deye.1m.py"
    shutil.copy(ROOT / "plugin" / "deye.py", plugin)
    plugin.chmod(0o755)
    env = dict(os.environ, HOME=str(home))

    def run(*args):
        r = subprocess.run([sys.executable, str(plugin), *args], capture_output=True,
                           text=True, env=env, timeout=30)
        return r.returncode, r.stdout, r.stderr

    print("not configured")
    _, out, _ = run()
    expect("shows not-configured item", "install.sh" in out)

    # Legacy plaintext credentials avoid the Keychain, so this also runs on Linux CI.
    (cfg_dir / "config.json").write_text(json.dumps({
        "base": f"http://127.0.0.1:{port}/v1.0", "appId": "app", "email": "user@example.com",
        "appSecret": "secret", "password": "pw", "language": "en",
        "minFetchSeconds": 0, "dailyHistory": False}))

    print("--check")
    code, out, _ = run("--check")
    expect("check succeeds", code == 0 and json.loads(out)["ok"])

    print("device mode (default)")
    _, out, _ = run()
    title = out.splitlines()[0]
    expect("title has PV, SoC, load", "593W" in title and "42%↑" in title and "393W" in title)
    main_menu = out.split("\n---\n")[1]          # section between title and submenus
    expect("PV strings listed", "PV1: 255W" in main_menu and "PV2: 338W" in main_menu
           and "PV3" not in main_menu)
    expect("grid positive = import", "Grid: importing 32W" in out)
    expect("battery shows today charged and discharged", "Charged today: 1.2kWh" in main_menu and "Discharged today: 0.5kWh" in main_menu)
    expect("battery submenu", "\nBattery\n" in out and "Cycles (estimated)" in out)
    expect("energy submenus", "Energy today" in out and "Grid independence: 36%" in out)
    expect("no frequency in main menu", "Frequency" not in main_menu)
    expect("interval menu with quota", "Refresh interval: 1 min" in out and "43.2k" in out)
    expect("usage counter written", (cfg_dir / "usage.json").exists())
    expect("no raw data-point dump in the menu", "ACVoltageRUA" not in out)

    expect("grid power in title", ":bolt.fill: 32W" in title)

    print("icons")
    expect("default: mono bar", out.splitlines()[0].startswith(":sun.max.fill:"))
    expect("default: mono menu icons",
           "Solar production: 593W | sfimage=sun.max.fill color=#000000,#FFFFFF\n" in out
           and "sfcolor" not in main_menu)
    expect("non-clickable rows get a readable color",
           "PV1: 255W" in out and "    PV1: 255W" in main_menu
           and any(l.startswith("    PV1:") and l.endswith("color=#3C3C43,#EBEBF0")
                   for l in out.splitlines())
           and any(l.startswith("Data from Deye:") and "color=" not in l for l in out.splitlines()))
    cfg_text = json.loads((cfg_dir / "config.json").read_text())
    (cfg_dir / "config.json").write_text(json.dumps(dict(cfg_text, menuTextColor="default")))
    _, out_default, _ = run()
    expect("menuTextColor default keeps the system look",
           "Solar production: 593W | sfimage=sun.max.fill\n" in out_default
           and "color=#3C3C43" not in out_default)
    (cfg_dir / "config.json").write_text(json.dumps(dict(cfg_text, menuTextColor="#FFFFFF")))
    _, out_fixed, _ = run()
    expect("menuTextColor accepts a fixed color", "sfimage=sun.max.fill color=#FFFFFF\n" in out_fixed)
    (cfg_dir / "config.json").write_text(json.dumps(cfg_text))
    expect("icons menu present", "\nIcons\n--Menu bar\n----Monochrome" in out
           and "param1=--set-icons param2=menu param3=none" in out)
    code, _, _ = run("--set-icons", "menu", "color")
    _, out, _ = run()
    expect("color menu icons", "sfimage=house.fill sfcolor=#0A84FF sfconfig=" in out
           and "sfimage=sun.max.fill sfcolor=#FF9F0A sfconfig=" in out)
    cfg_b64 = out.split("sfimage=house.fill sfcolor=#0A84FF sfconfig=")[1].split()[0]
    palette = json.loads(base64.b64decode(cfg_b64))
    expect("palette config carries the color",
           palette["renderingMode"] == "Palette" and palette["colors"][0] == "#0A84FF")
    expect("section headers take the icon color",
           any(l.startswith("Home consumption:") and l.endswith(" color=#0A84FF") for l in out.splitlines())
           and any(l.startswith("Solar production:") and l.endswith(" color=#FF9F0A")
                   for l in out.splitlines())
           and any(l.startswith("    UPS load:") and l.endswith("color=#3C3C43,#EBEBF0")
                   for l in out.splitlines()))
    code, _, _ = run("--set-icons", "bar", "color")
    _, out, _ = run()
    expect("color bar uses emoji", out.splitlines()[0].startswith("☀️") and "symbolize=false" in out.splitlines()[0])
    run("--set-icons", "bar", "symbols")
    _, out, _ = run()
    title = out.splitlines()[0]
    expect("colored symbols in bar", title.startswith(":sun.max.fill:") and "sfcolor=#D99A00,#FFD60A" in title
           and "sfcolor2=" in title and "sfcolor3=#0A84FF,#64D2FF" in title and "symbolize=true" in title)
    expect("grid symbol colored", "sfcolor4=#A04BD6,#D6A2FF" in title and ":bolt.fill: 32W" in title)
    expect("symbols option in icons menu", "----Color (symbols)" in out)
    run("--set-icons", "bar", "color")
    _, out, _ = run()
    expect("grid power in emoji title", out.splitlines()[0].count("⚡32W") == 1)
    run("--set-icons", "bar", "symbols")
    run("--set-icons", "menu", "none")
    _, out, _ = run()
    expect("no menu icons", "sfimage" not in out)
    expect("invalid icon option rejected", run("--set-icons", "bar", "none")[0] == 1
           and run("--set-icons", "foo", "mono")[0] == 1)
    run("--set-icons", "bar", "mono")
    run("--set-icons", "menu", "mono")

    print("small grid power")
    original = FIXTURE.read_text(encoding="utf-8")
    try:
        FIXTURE.write_text(original.replace("TotalGridPower\t32\tW", "TotalGridPower\t17\tW"),
                           encoding="utf-8")
        _, out, _ = run()
        expect("17 W grid shown exactly", "Grid: importing 17W" in out)
        cfg = json.loads((cfg_dir / "config.json").read_text())
        (cfg_dir / "config.json").write_text(json.dumps(dict(cfg, thresholds={"gridIdleWatts": 20})))
        _, out, _ = run()
        expect("gridIdleWatts hides small flows", "Grid: ~0" in out)
        (cfg_dir / "config.json").write_text(json.dumps(cfg))
    finally:
        FIXTURE.write_text(original, encoding="utf-8")

    print("Romanian")
    run("--set-language", "ro")
    _, out, _ = run()
    expect("translated", "Producție PV: 593W" in out and "Rețea: import 32W" in out)
    code, _, _ = run("--set-language", "xx")
    expect("unknown language rejected", code == 1)
    run("--set-language", "en")

    print("grid outage")
    original = FIXTURE.read_text(encoding="utf-8")
    try:
        FIXTURE.write_text(original.replace("GridRelayStatus\tPull-in", "GridRelayStatus\tBreak"),
                           encoding="utf-8")
        _, out, _ = run()
        expect("bolt-slash in title", "bolt.slash.fill" in out.splitlines()[0]
               and ":bolt.fill:" not in out.splitlines()[0])
        expect("grid disconnected line", "DISCONNECTED" in out)
    finally:
        FIXTURE.write_text(original, encoding="utf-8")

    print("PV strings at night")
    original = FIXTURE.read_text(encoding="utf-8")
    try:
        night = (original.replace("DCPowerPV1\t255\tW", "DCPowerPV1\t0\tW")
                 .replace("DCVoltagePV1\t311.40\tV", "DCVoltagePV1\t14.00\tV"))
        FIXTURE.write_text(night, encoding="utf-8")
        _, out, _ = run()
        main_menu = out.split("\n---\n")[1]
        expect("string with 0 W and a few volts is listed", "PV1: 0W" in main_menu and "14.0V" in main_menu)
        expect("unused strings stay hidden", "PV3" not in main_menu and "PV4" not in main_menu)
    finally:
        FIXTURE.write_text(original, encoding="utf-8")

    print("energy per PV string")
    split_file = cfg_dir / "pvsplit.json"
    cfg = json.loads((cfg_dir / "config.json").read_text())

    def fresh_run():
        """Run with the cached summary too old to be reused, so the plugin really fetches."""
        os.utime(cfg_dir / "last.json", (0, 0))
        return run()

    split_file.unlink(missing_ok=True)
    STATE["history_calls"] = 0
    _, out, _ = fresh_run()
    expect("per-string energy is shown, scaled to the daily total (3.3 kWh)",
           "\n    PV1: 2.2kWh | trim=false size=12" in out
           and "\n    PV2: 1.1kWh | trim=false size=12" in out
           and "\n    (PV1/PV2 - every 5 min while producing) | trim=false size=10\n" in out)
    expect("one history call fetched", STATE["history_calls"] == 1)
    fresh_run()
    expect("history is cached between refreshes", STATE["history_calls"] == 1)
    split_file.unlink()
    STATE["fail_history"] = True
    _, out, _ = fresh_run()
    expect("failing history endpoint leaves the menu intact", "Today: 3.3kWh" in out and "PV1: 2.2kWh" not in out and "PV1/PV2 - every 5 min" not in out)
    expect("failed history is not retried on every refresh", STATE["history_calls"] == 2 and
           (fresh_run(), STATE["history_calls"] == 2)[1])
    STATE["fail_history"] = False
    split_file.unlink()
    (cfg_dir / "config.json").write_text(json.dumps(dict(cfg, pvHistoryMinutes=0)))
    STATE["history_calls"] = 0
    fresh_run()
    expect("pvHistoryMinutes 0 turns the history call off", STATE["history_calls"] == 0)
    (cfg_dir / "config.json").write_text(json.dumps(cfg))

    import time as _time
    print("no history calls at night")
    daytime = FIXTURE.read_text(encoding="utf-8")
    night = "\n".join("\t".join([ln.split("\t")[0], "0"] + ln.split("\t")[2:]) if ln.startswith("DCPowerPV") else ln
                      for ln in daytime.splitlines()) + "\n"

    def _today():
        return _time.strftime("%Y-%m-%d")

    def read_split():
        return json.loads(split_file.read_text())
    fresh_run()                                 # daytime: cache for today, not final
    expect("daytime cache is not final", read_split().get("final") is False)
    # the cache is older than the daily counter: shares are kept, values follow today's total
    split_file.write_text(json.dumps({"day": _today(), "fetched": _time.time(), "final": False,
                                      "kwh": {"1": 1.0, "2": 0.5}}))
    _, out, _ = run()
    expect("stale cache is scaled to the live daily total (3.3 kWh)",
           "\n    PV1: 2.2kWh | " in out and "\n    PV2: 1.1kWh | " in out)
    fresh_run()
    try:
        FIXTURE.write_text(night, encoding="utf-8")
        STATE["history_calls"] = 0
        data = read_split(); data["fetched"] = _time.time() - 120; split_file.write_text(json.dumps(data))
        fresh_run()
        expect("production stopped: one last recompute, marked final",
               STATE["history_calls"] == 1 and read_split().get("final") is True)
        fresh_run(); fresh_run()
        expect("night: no more history calls, cached values still shown",
               STATE["history_calls"] == 1 and "PV1: 2.2kWh" in run()[1])
        data = read_split(); data["day"] = "2000-01-01"; split_file.write_text(json.dumps(data))
        fresh_run()
        expect("new day without production: no history call", STATE["history_calls"] == 1)
        FIXTURE.write_text("\n".join("\t".join([ln.split("\t")[0], "0.00"] + ln.split("\t")[2:])
                                     if ln.startswith(("DailyActiveProduction", "PVDailyPowerGenerationActive")) else ln
                                     for ln in night.splitlines()) + "\n", encoding="utf-8")
        _, out, _ = run()
        # dawn: a few Wh integrated into the cache while the inverter still reports 0.0 kWh today
        split_file.write_text(json.dumps({"day": _today(), "fetched": _time.time(), "final": False,
                                          "kwh": {"1": 0.0, "2": 0.00033}}))
        _, out2, _ = run()
        expect("dawn (tiny cached value, 0.0 kWh today): rows still shown",
               "\n    PV1: 0.0kWh | " in out2 and "\n    PV2: 0.0kWh | " in out2)
        split_file.write_text(json.dumps(dict(read_split(), day="2000-01-01")))
        expect("new day without production: strings show 0.0kWh, not nothing",
               "\n    PV1: 0.0kWh | " in out and "\n    PV2: 0.0kWh | " in out
               and "(PV1/PV2 - every 5 min while producing) | trim=false size=10" in out
               and STATE["history_calls"] == 1)
    finally:
        FIXTURE.write_text(daytime, encoding="utf-8")
    data = {"day": _today(), "fetched": 0, "kwh": {"1": 2.2, "2": 1.1}, "final": True}
    split_file.write_text(json.dumps(data))
    fresh_run()
    expect("production back in the morning: history is fetched again",
           STATE["history_calls"] == 2 and read_split().get("final") is False)

    fresh_run()
    STATE["history_calls"] = 0
    fresh_run()
    expect("history cache still honored before Refresh now", STATE["history_calls"] == 0)
    run("--refresh-now")
    fresh_run()
    expect("Refresh now also recomputes the per-string energy", STATE["history_calls"] == 1)
    fresh_run()                                 # leaves a fresh history cache for the call counting below

    print("daily history")
    import datetime as _dt
    first = _dt.date.today().replace(day=1)
    prev = (first - _dt.timedelta(days=1))
    prev2 = (prev.replace(day=1) - _dt.timedelta(days=1))
    pm, pm2 = prev.strftime("%Y-%m"), prev2.strftime("%Y-%m")
    older = (prev2.replace(day=1) - _dt.timedelta(days=1)).strftime("%Y-%m")
    daily_file = cfg_dir / "daily.json"
    daily_file.unlink(missing_ok=True)
    STATE["empty_months"], STATE["no_detail_months"], STATE["daily_calls"] = {older}, {pm2}, 0
    (cfg_dir / "config.json").write_text(json.dumps(dict(cfg, dailyHistory=True, historyMonths=6,
                                                         historyCallsPerRun=50, pvHistoryMinutes=0)))
    _, out, _ = fresh_run()
    store = json.loads(daily_file.read_text())
    expect("past days stored with total and per-string split",
           store["days"][pm + "-01"]["total"] == 3.0 and store["days"][pm + "-01"]["pv"]["1"] == 2.0
           and store["days"][pm + "-01"]["pv"]["2"] == 1.0)
    expect("a day with no production is stored with zeros", store["days"][pm + "-03"]["total"] == 0.0
           and store["days"][pm + "-03"]["pv"]["1"] == 0.0)
    expect("month without per-string detail keeps only the total", store["days"][pm2 + "-01"]["pv"] is None)
    expect("going back stops at the first empty month", store.get("oldest") == older)
    names = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
             "October", "November", "December"]
    expect("months are listed with name, year and total",
           f"\n--{names[prev.month - 1]} {pm[:4]}: 9.0kWh | " in out)
    expect("the month starts with a Total header and its PV1 / PV2 line",
           "\n----Total: 9.0kWh | sfimage=" in out and "\n----PV1 6.0kWh · PV2 3.0kWh | " in out)
    expect("a day is one short row that opens Total / PV1 / PV2",
           f"\n----01.{pm[5:]}: 3.0kWh | bash=" in out and "\n------Total: 3.0kWh | " in out
           and "\n------PV1: 2.0kWh | " in out and "\n------PV2: 1.0kWh | " in out)
    expect("months without detail show only the total", f"\n--{names[prev2.month - 1]} {pm2[:4]}: 9.0kWh | " in out
           and "PV1/PV2 split: last 90 days only | size=10 color=#8E8E93" in out)
    today_s = _dt.date.today().isoformat()
    expect("today is listed from the live data, marked Today",
           f"\n----{today_s[8:]}.{today_s[5:7]}: 3.3kWh (Today) | " in out
           and f"\n--{names[_dt.date.today().month - 1]} {today_s[:4]}: " in out)
    expect("today is not stored (it would freeze at a partial value)", today_s not in store["days"])
    expect("export item in the submenu", "\n--Export to Excel… | " in out and "param1=--export-excel param2=ro " in out
           and "param1=--export-excel param2=en " in out)
    import zipfile as _zf
    export_dir = cfg_dir / "export"
    (cfg_dir / "config.json").write_text(json.dumps(dict(cfg, dailyHistory=True, exportDir=str(export_dir),
                                                         exportReveal=False)))
    code, out_path, _ = run("--export-excel", "ro")
    expect("export language picks the file and the headers", out_path.strip().endswith("-ro.xlsx")
           and "Sumar" in _zf.ZipFile(out_path.strip()).read("xl/workbook.xml").decode()
           and run("--export-excel", "xx")[0] == 1)
    code, out_path, _ = run("--export-excel", "en")
    xlsx = _zf.ZipFile(out_path.strip())
    sheets = {n: xlsx.read(n).decode() for n in xlsx.namelist() if n.startswith("xl/worksheets/")}
    wb = xlsx.read("xl/workbook.xml").decode()
    expect("Excel export writes a workbook with four sheets", code == 0 and len(sheets) == 4
           and all(f'name="{n}"' in wb for n in ("Summary", "Years", "Months", "Days")))
    days_xml = sheets["xl/worksheets/sheet4.xml"]
    expect("Excel export lists each day with total and per-string values",
           "PV1 (kWh)" in days_xml and "PV2 (kWh)" in days_xml and "<v>3.0</v>" in days_xml and "<v>6.0</v>" in days_xml
           and "total only" in days_xml and "autoFilter" in days_xml)
    expect("Excel export has year totals with a formula", "SUM(" in sheets["xl/worksheets/sheet2.xml"]
           and str(_dt.date.today().year) in sheets["xl/worksheets/sheet2.xml"])
    (cfg_dir / "config.json").write_text(json.dumps(dict(cfg, dailyHistory=True, historyMonths=6,
                                                         historyCallsPerRun=50, pvHistoryMinutes=0)))
    calls = STATE["daily_calls"]
    fresh_run()
    expect("nothing is fetched again once the history is complete", STATE["daily_calls"] == calls)
    daily_file.unlink()
    STATE["daily_calls"] = 0
    (cfg_dir / "config.json").write_text(json.dumps(dict(cfg, dailyHistory=True, historyMonths=6,
                                                         historyCallsPerRun=2, pvHistoryMinutes=0)))
    fresh_run()
    expect("the backfill is limited per run", STATE["daily_calls"] == 2)
    (cfg_dir / "config.json").write_text(json.dumps(cfg))
    daily_file.unlink(missing_ok=True)
    STATE["daily_calls"] = 0
    _, out, _ = fresh_run()
    expect("dailyHistory off: no calls and no submenu", STATE["daily_calls"] == 0 and "Production by day" not in out)
    (cfg_dir / "config.json").write_text(json.dumps(cfg))

    print("battery levels while discharging")
    (cfg_dir / "config.json").write_text(json.dumps(dict(cfg, invertBatterySign=True, batteryReservePercent=10,
                                                         thresholds={"lowBatteryPercent": 30})))
    _, out, _ = fresh_run()
    main_part = out.split("\nBattery\n")[0]
    expect("time to the low-battery level and to shutdown only in the Battery submenu",
           "Down to" not in main_part and "Battery shutdown: 10% (~" in main_part and "\n--Down to 30% in ~" in out and "\n--Shutdown 10% in ~" in out
           and out.index("Down to 30%") < out.index("Shutdown 10%"))
    (cfg_dir / "config.json").write_text(json.dumps(cfg))

    print("minimum fetch age")
    def api_count():
        return json.loads((cfg_dir / "usage.json").read_text())["count"]
    cfg = json.loads((cfg_dir / "config.json").read_text())
    (cfg_dir / "config.json").write_text(json.dumps(dict(cfg, minFetchSeconds=60)))
    run()                                       # last.json was just written: served from cache
    before = api_count()
    _, out, _ = run()
    expect("recent data served from cache, no API call", api_count() == before
           and "593W" in out.splitlines()[0])
    (cfg_dir / "config.json").write_text(json.dumps(cfg))
    run()
    expect("minFetchSeconds 0 fetches again", api_count() == before + 1)

    print("time-of-day schedule")
    import time as _time
    hour = _time.localtime().tm_hour
    inside_from, inside_to = hour, (hour + 12) % 24          # now is inside this window
    outside_from, outside_to = (hour + 6) % 24, (hour + 18) % 24   # now is outside
    state_file = cfg_dir / "state.json"

    def set_attempt_age(seconds):
        state_file.write_text(json.dumps({"attempt": _time.time() - seconds, "error": ""}))

    cfg = json.loads((cfg_dir / "config.json").read_text())
    _, out, _ = run()
    expect("schedule is off by default", "\n--Schedule by time of day | bash=/usr/bin/true terminal=false refresh=false\n----Use a schedule | " in out
           and "Refresh interval: 1 min | bash=/usr/bin/true" in out)
    expect("invalid schedule setting rejected", run("--set-schedule", "from", "24")[0] == 1
           and run("--set-schedule", "inside", "soon")[0] == 1 and run("--set-schedule", "x", "1")[0] == 1)
    for key, value in (("from", str(inside_from)), ("to", str(inside_to)),
                       ("inside", "1m"), ("outside", "5m"), ("enabled", "on")):
        run("--set-schedule", key, value)
    sch = json.loads((cfg_dir / "config.json").read_text())["schedule"]
    expect("schedule saved", sch == {"enabled": True, "from": inside_from, "to": inside_to,
                                     "inside": "1m", "outside": "5m", "mode": "hours"})
    set_attempt_age(40)
    before = api_count()
    run()
    expect("inside the window: fetches every run", api_count() == before + 1)
    run("--set-schedule", "from", str(outside_from))
    run("--set-schedule", "to", str(outside_to))
    set_attempt_age(100)
    before = api_count()
    _, out, _ = run()
    expect("outside the window: no call before the slow interval", api_count() == before
           and "593W" in out.splitlines()[0])
    set_attempt_age(290)
    run()
    expect("outside the window: fetches after the slow interval", api_count() == before + 1)
    set_attempt_age(100)
    run("--refresh-now")
    run()
    # one device call + one history call (Refresh now also recomputes the per-string energy)
    expect("Refresh now fetches outside the schedule", api_count() == before + 3)
    _, out, _ = run()
    expect("schedule shown in the menu", f"Refresh: {outside_from:02d}:00–{outside_to:02d}:00 (1m), else 5m" in out
           and "Inside the window: 1 min" in out and "param1=--refresh-now" in out
           and f"param1=--set-schedule param2=from param3={inside_from} " in out)
    run("--set-schedule", "mode", "production")
    expect("invalid schedule mode rejected", run("--set-schedule", "mode", "moon")[0] == 1)
    last_file = cfg_dir / "last.json"
    last = json.loads(last_file.read_text())
    last_file.write_text(json.dumps(dict(last, pv=0)))
    set_attempt_age(100)
    before = api_count()
    run()
    expect("production mode, no sun: slow interval", api_count() == before)
    last_file.write_text(json.dumps(dict(last, pv=800)))
    set_attempt_age(100)
    run()
    expect("production mode, sun: fast interval", api_count() == before + 1)
    _, out, _ = run()
    expect("production mode shown in the menu", "Refresh: 1m while producing, else 5m" in out
           and "param2=mode param3=hours " in out and "Until:" not in out)
    run("--set-interval", "2m")
    expect("--set-interval turns the schedule off", json.loads(
        (cfg_dir / "config.json").read_text())["schedule"]["enabled"] is False
        and (plugin_dir / "deye.2m.py").exists())
    (plugin_dir / "deye.2m.py").rename(plugin)
    (cfg_dir / "config.json").write_text(json.dumps(cfg))
    state_file.unlink()

    print("fallback to station when device data fails")
    STATE["fail_device"], STATE["fail_code"] = True, "2101999"
    _, out, _ = run()
    expect("station summary used", out.splitlines()[0].count("600W") == 1)
    print("rate limited (429): no fallback call")
    STATE["fail_code"], STATE["station_calls"] = "429", 0
    _, out, _ = run()
    expect("429 shows cached data as stale", "pause.circle" in out.splitlines()[0])
    expect("429 does not trigger the station fallback", STATE["station_calls"] == 0)
    STATE["fail_device"] = False

    print("API down -> cached data")
    server.shutdown()
    server.server_close()
    _, out, _ = run()
    expect("stale indicator", "pause.circle" in out.splitlines()[0])

    print("installer default")
    expect("installer default interval is 5m",
           'DEFAULT_INTERVAL="5m"' in (ROOT / "install.sh").read_text(encoding="utf-8"))

    print("--set-interval")
    code, _, _ = run("--set-interval", "5m")
    expect("plugin renamed", code == 0 and (plugin_dir / "deye.5m.py").exists() and not plugin.exists())

    shutil.rmtree(home, ignore_errors=True)
    print(f"\n{len(FAILURES)} failure(s)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
