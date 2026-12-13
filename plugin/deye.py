#!/usr/bin/env python3
# <xbar.title>Deye Menubar</xbar.title>
# <xbar.version>v1.4.3</xbar.version>
# <xbar.desc>Deye inverter PV production, battery and consumption in the macOS menu bar.</xbar.desc>
# <xbar.dependencies>python3</xbar.dependencies>
# <swiftbar.hideRunInTerminal>true</swiftbar.hideRunInTerminal>
# <swiftbar.hideAbout>true</swiftbar.hideAbout>
#
# Developed by Bogdan Stoica (bogdan at 898 dot ro), November 2026.
# Co-developed by Claude.
# Released under the MIT License, see LICENSE.
"""
Deye Menubar - SwiftBar plugin for Deye Cloud OpenAPI.

Usage:
  deye.<interval>.py                    normal SwiftBar output
  deye.<interval>.py --check            test login, print stations as JSON (used by installer)
  deye.<interval>.py --set-language XX  set UI language (code of a file in locales/, or "auto")
  deye.<interval>.py --dump-device      print all inverter data points (key, value, unit)
  deye.<interval>.py --set-interval 2m  change the refresh interval (renames this plugin file)
  deye.<interval>.py --set-icons bar|menu mono|color|none   icon style (bar also: symbols; none: menu only)

Only the Python standard library is used.
"""
import base64
import calendar
import datetime
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from xml.sax.saxutils import escape

VERSION = "1.8.3"
CFG_DIR = os.path.expanduser("~/.config/deye")
CFG_FILE = os.path.join(CFG_DIR, "config.json")
TOKEN_FILE = os.path.join(CFG_DIR, "token.json")
LAST_FILE = os.path.join(CFG_DIR, "last.json")
DEVICE_FILE = os.path.join(CFG_DIR, "device.json")
USAGE_FILE = os.path.join(CFG_DIR, "usage.json")
STATE_FILE = os.path.join(CFG_DIR, "state.json")
PVSPLIT_FILE = os.path.join(CFG_DIR, "pvsplit.json")
DAILY_FILE = os.path.join(CFG_DIR, "daily.json")
INTERVALS = ["30s", "1m", "2m", "5m", "10m", "15m"]
# Optional time-of-day schedule: a fast interval inside a daily window, a slow one outside.
SCHEDULE_DEFAULTS = {"enabled": False, "from": 8, "to": 17, "inside": "1m", "outside": "5m",
                     "mode": "hours"}
MODE_LABELS = {"production": "sched_mode_production", "hours": "sched_mode_hours"}
SCHEDULE_MODES = ("hours", "production")   # production: "inside" while the panels produce
SCHEDULE_INSIDE_OPTIONS = ["30s", "1m", "2m", "5m"]
SCHEDULE_OUTSIDE_OPTIONS = ["1m", "2m", "5m", "10m", "15m"]
DEFAULT_QUOTA = 100000
HISTORY_MONTHS = 12          # config "historyMonths": how far back the daily history goes
HISTORY_DETAIL_DAYS = 95     # the cloud keeps per-string detail (1 to 5 min points) for about 90 days
HISTORY_CALLS_PER_RUN = 8    # config "historyCallsPerRun": backfill is spread over several runs
HISTORY_SECONDS_PER_RUN = 10
PV_ZERO_WATTS = 5            # below this the strings count as not producing (night): no history calls
PV_SPLIT_MINUTES = 5         # config "pvHistoryMinutes": how often the per-string history is fetched
MIN_FETCH_SECONDS = 60       # config "minFetchSeconds": reuse cached data younger than this
LOCALE_DIR = os.path.join(CFG_DIR, "locales")
KC_SERVICE = "deye-menubar"
DEFAULT_LANG = "en"
DEFAULT_BASE = "https://eu1-developer.deyecloud.com/v1.0"
DEYE_CLOUD_URL = "https://www.deyecloud.com"
SELF = os.path.abspath(__file__)


class ConfigError(Exception):
    pass


class ApiError(Exception):
    """transient=True: rate limit, server or network problem. Retrying right away would
    only burn quota, so callers wait for the next scheduled refresh instead."""

    def __init__(self, msg, transient=False):
        super().__init__(msg)
        self.transient = transient


# ---------------------------------------------------------------- files

def write_private(path, data):
    """Atomically write JSON readable only by the current user."""
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"      # unique: runs can overlap
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    try:
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_config():
    try:
        return read_json(CFG_FILE)
    except FileNotFoundError:
        raise ConfigError("config.json not found")
    except ValueError as e:
        raise ConfigError(f"config.json is invalid: {e}")


# ---------------------------------------------------------------- secrets

def keychain(account):
    try:
        r = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", KC_SERVICE, "-a", account, "-w"],
            capture_output=True, text=True, timeout=10,
        )
        return r.stdout.strip() if r.returncode == 0 else None
    except Exception:
        return None


def credentials(cfg):
    """Secrets live in the macOS Keychain; plaintext config values are a legacy fallback."""
    secret = keychain("appSecret") or cfg.get("appSecret")
    pw_hash = keychain("passwordHash")
    if not pw_hash and cfg.get("password"):
        pw_hash = hashlib.sha256(cfg["password"].encode()).hexdigest()
    if not (cfg.get("appId") and cfg.get("email") and secret and pw_hash):
        raise ConfigError("missing credentials")
    return secret, pw_hash


# ---------------------------------------------------------------- i18n

class I18n:
    """English is always loaded first, so any key missing from a translation falls back to English."""

    def __init__(self, lang):
        self.strings = self._load(DEFAULT_LANG)
        if lang != DEFAULT_LANG:
            self.strings.update(self._load(lang))

    @staticmethod
    def _load(code):
        try:
            return read_json(os.path.join(LOCALE_DIR, f"{code}.json"))
        except Exception:
            return {}

    def __call__(self, key, **kwargs):
        text = self.strings.get(key, key)
        try:
            return text.format(**kwargs)
        except (KeyError, IndexError, ValueError):
            return text


def available_languages():
    langs = []
    for path in sorted(glob.glob(os.path.join(LOCALE_DIR, "*.json"))):
        code = os.path.splitext(os.path.basename(path))[0]
        try:
            name = read_json(path).get("_language_name", code)
        except Exception:
            continue
        langs.append((code, name))
    return langs


def system_language():
    try:
        out = subprocess.run(
            ["/usr/bin/defaults", "read", "-g", "AppleLanguages"],
            capture_output=True, text=True, timeout=5,
        ).stdout
        for line in out.splitlines():
            token = line.strip().strip('(),"')
            if token:
                return token.split("-")[0].split("_")[0].lower()
    except Exception:
        pass
    return DEFAULT_LANG


def resolve_language(cfg):
    lang = str(cfg.get("language") or "auto").lower()
    if lang == "auto":
        lang = system_language()
    if os.path.exists(os.path.join(LOCALE_DIR, f"{lang}.json")):
        return lang
    return DEFAULT_LANG


def set_language(code):
    code = code.lower()
    valid = {"auto"} | {c for c, _ in available_languages()}
    if code not in valid:
        print(f"Unknown language '{code}'. Available: {', '.join(sorted(valid))}", file=sys.stderr)
        return 1
    cfg = load_config()
    cfg["language"] = code
    write_private(CFG_FILE, cfg)
    return 0


# ---------------------------------------------------------------- API

def count_api_call():
    """Local counter of Deye API calls per calendar month (this Mac only)."""
    month = time.strftime("%Y-%m")
    try:
        usage = read_json(USAGE_FILE)
    except Exception:
        usage = {}
    if usage.get("month") != month:
        usage = {"month": month, "count": 0, "since": time.time()}
    usage["count"] = usage.get("count", 0) + 1
    try:
        write_private(USAGE_FILE, usage)
    except Exception:
        pass


def api_post(cfg, path, body, token=None, query=""):
    base = str(cfg.get("base") or DEFAULT_BASE).rstrip("/")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"bearer {token}"
    req = urllib.request.Request(base + path + query, data=json.dumps(body).encode(),
                                 headers=headers, method="POST")
    try:
        count_api_call()
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            payload = json.load(e)
        except Exception:
            payload = {}
        payload.setdefault("success", False)
        payload.setdefault("code", str(e.code))
        payload.setdefault("msg", e.reason)
        payload["_http"] = e.code
        return payload
    except urllib.error.URLError as e:
        raise ApiError(f"network: {e.reason}", transient=True)


def get_token(cfg, force=False):
    if not force:
        try:
            t = read_json(TOKEN_FILE)
            same_account = t.get("appId") == cfg.get("appId") and t.get("email") == cfg.get("email")
            if same_account and t.get("exp", 0) > time.time() + 3600:
                return t["token"]
        except Exception:
            pass
    secret, pw_hash = credentials(cfg)
    r = api_post(cfg, "/account/token",
                 {"appSecret": secret, "email": cfg["email"], "password": pw_hash},
                 query="?appId=" + urllib.parse.quote(str(cfg["appId"])))
    token = r.get("accessToken")
    if not token:
        raise ApiError(f"login failed: {r.get('code')} {r.get('msg')}")
    exp = time.time() + int(float(r.get("expiresIn") or 86400))
    write_private(TOKEN_FILE, {"token": token, "exp": exp,
                               "appId": cfg["appId"], "email": cfg["email"]})
    return token


def api_call(cfg, path, body):
    """One request; logs in again only if the cached token was rejected."""
    d = {}
    for attempt in range(2):
        token = get_token(cfg, force=attempt == 1)
        d = api_post(cfg, path, body, token)
        if d.get("success"):
            return d
        auth_problem = d.get("_http") == 401 or "token" in str(d.get("msg", "")).lower()
        if not auth_problem:
            break
    http = d.get("_http") or 0
    transient = http == 429 or http >= 500 or str(d.get("code")) == "429"
    raise ApiError(f"{d.get('code')}: {d.get('msg')}", transient=transient)


def list_stations(cfg):
    d = api_call(cfg, "/station/list", {"page": 1, "size": 50})
    stations = [{"id": s.get("id"), "name": s.get("name", "")} for s in d.get("stationList") or []]
    if not stations:
        raise ApiError("no stations found on this account")
    return stations


# ---------------------------------------------------------------- helpers

def num(x):
    try:
        return float(x) if x is not None else None
    except (TypeError, ValueError):
        return None


def fmt_power(w):
    if w is None:
        return "–"
    return f"{w / 1000:.1f}kW" if abs(w) >= 1000 else f"{w:.0f}W"


def fmt_energy(kwh):
    if kwh is None:
        return "–"
    return f"{kwh:.1f}kWh" if kwh < 1000 else f"{kwh / 1000:.2f}MWh"


def fmt_duration(hours):
    if hours > 24:
        return "24h+"
    minutes = int(round(hours * 60))
    h, m = divmod(minutes, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


def clean(text):
    """SwiftBar uses '|' as a separator and one item per line."""
    return str(text).replace("|", "/").replace("\n", " ")


def pretty_key(key):
    key = key.replace("- ", " ").replace("-", " ")
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", key).strip()


def join(*parts):
    return " · ".join(p for p in parts if p)


# Menu rows without an action are disabled items, which macOS draws in faded gray. An explicit
# color is not faded. "light,dark" pairs follow the menu bar appearance.
TEXT_COLORS = {"header": "#000000,#FFFFFF", "detail": "#3C3C43,#EBEBF0"}
_text_colors = {"header": "", "detail": ""}
_header_follows_icon = False      # "auto" + colored icons: header text gets the icon's color


def use_text_colors(cfg):
    """menuTextColor: "auto" (default, high contrast; section headers take the color of their
    icon when the dropdown icons are colored), "default" (SwiftBar/macOS gray) or a fixed
    color such as #FFFFFF or "#000000,#FFFFFF" (light,dark)."""
    global _header_follows_icon
    mode = str(cfg.get("menuTextColor") or "auto").strip()
    _header_follows_icon = mode.lower() == "auto" and menu_icons(cfg) == "color"
    for role in _text_colors:
        _text_colors[role] = ("" if mode.lower() == "default" else
                              TEXT_COLORS[role] if mode.lower() == "auto" else mode)


def text_param(role, separator=" | "):
    color = _text_colors[role]
    return f"{separator}color={color}" if color else ""


def row(text, prefix="--"):
    """A non-clickable row inside a submenu."""
    return f"{prefix}{clean(text)}{text_param('detail')}"


def detail(text):
    print(f"    {clean(text)} | trim=false size=12" + text_param("detail", " "))


# ---------------------------------------------------------------- data sources

def find_inverters(cfg):
    d = api_call(cfg, "/station/listWithDevice", {"page": 1, "size": 20})
    serials = []
    for station in d.get("stationList") or []:
        if cfg.get("stationId") and str(station.get("id")) != str(cfg["stationId"]):
            continue
        for dev in station.get("deviceListItems") or []:
            if str(dev.get("deviceType", "")).upper() == "INVERTER" and dev.get("deviceSn"):
                serials.append(dev["deviceSn"])
    return serials, d


def inverter_serial(cfg):
    serial = cfg.get("deviceSn")
    if not serial:
        serials, _ = find_inverters(cfg)
        if not serials:
            raise ApiError("no inverter found on this station")
        serial = serials[0]
        cfg["deviceSn"] = serial
        write_private(CFG_FILE, cfg)
    return serial


def fetch_device(cfg):
    serial = inverter_serial(cfg)
    r = api_call(cfg, "/device/latest", {"deviceList": [serial]})
    devices = r.get("deviceDataList") or []
    if not devices:
        raise ApiError("no device data returned")
    dev = devices[0]
    points = {}
    for item in dev.get("dataList") or []:
        if item.get("key"):
            points[item["key"]] = {"v": item.get("value"), "u": item.get("unit") or ""}
    data = {"_fetched": time.time(), "sn": dev.get("deviceSn", serial),
            "collectionTime": dev.get("collectionTime"), "points": points}
    write_private(DEVICE_FILE, data)
    return data


def cached_device():
    try:
        return read_json(DEVICE_FILE)
    except Exception:
        return None


def fetch_station(cfg):
    station_id = cfg.get("stationId")
    if not station_id:
        station_id = list_stations(cfg)[0]["id"]
        cfg["stationId"] = station_id
        write_private(CFG_FILE, cfg)
    return api_call(cfg, "/station/latest", {"stationId": station_id})


class Points:
    def __init__(self, dev):
        self.p = (dev or {}).get("points") or {}

    def get(self, *keys):
        """First existing numeric key -> (value, unit)."""
        for k in keys:
            if k in self.p:
                v = num(self.p[k]["v"])
                if v is not None:
                    return v, self.p[k]["u"]
        return None

    def val(self, *keys):
        pair = self.get(*keys)
        return pair[0] if pair else None

    def text(self, key):
        item = self.p.get(key)
        return str(item["v"]) if item and item.get("v") not in (None, "") else None

    def matching(self, pattern):
        rx = re.compile(pattern, re.I)
        return [k for k in sorted(self.p) if rx.search(k)]


# Normalized summary: grid > 0 = import, battery < 0 = charging.

def summary_from_device(dev):
    pt = Points(dev)
    pv = pt.val("TotalSolarPower")
    if pv is None:
        strings = [pt.val(f"DCPowerPV{i}") for i in range(1, 9)]
        pv = sum(s for s in strings if s) if any(s is not None for s in strings) else None
    soc = pt.val("SOC", "BMSSOC")
    if pv is None or soc is None:
        raise ApiError("device data lacks PV power or SOC")
    return {
        "pv": pv,
        "load": pt.val("TotalConsumptionPower", "UPSLoadPower"),
        "soc": soc,
        "battery": pt.val("BatteryPower"),
        "grid": pt.val("TotalGridPower"),
        "gridRelay": pt.text("GridRelayStatus"),
        "updated": num(dev.get("collectionTime")) or dev.get("_fetched"),
        "source": "device",
    }


def summary_from_station(d):
    return {
        "pv": num(d.get("generationPower")),
        "load": num(d.get("consumptionPower")),
        "soc": num(d.get("batterySOC")),
        "battery": num(d.get("batteryPower")),
        "grid": num(d.get("wirePower")),
        "gridRelay": None,
        "updated": num(d.get("lastUpdateTime")),
        "source": "station",
    }


def grid_is_down(relay):
    """GridRelayStatus 'Pull-in' = relay closed = connected to the grid."""
    if not relay:
        return False
    return relay.strip().lower().replace(" ", "").replace("-", "") not in ("pullin", "closed", "on")


# ---------------------------------------------------------------- title

def battery_symbol(soc):
    if soc is None:
        return "battery.0percent"
    for limit, name in ((88, "100"), (63, "75"), (38, "50"), (13, "25")):
        if soc >= limit:
            return f"battery.{name}percent"
    return "battery.0percent"


ICON_SCOPES = {"bar": ("mono", "color", "symbols"), "menu": ("mono", "color", "none")}
# Per-symbol colors for barIcons "symbols": "light menu bar,dark menu bar", picked to stay
# readable on tinted menu bars (including red) without using red or orange.
BAR_SYMBOL_COLORS = {"pv": "#D99A00,#FFD60A", "battery": "#1E9E52,#5EF2A0",
                     "home": "#0A84FF,#64D2FF", "grid": "#A04BD6,#D6A2FF"}
SECTION_COLORS = {"pv": "#FF9F0A", "home": "#0A84FF", "battery": "#30D158", "grid": "#BF5AF2"}


def bar_icons(cfg):
    """'mono' (SF Symbols that follow the menu bar text color), 'symbols' (SF Symbols with
    individual colors) or 'color' (emoji)."""
    value = str(cfg.get("barIcons") or "").lower()
    if value not in ICON_SCOPES["bar"]:
        value = "color" if str(cfg.get("titleStyle") or "").lower() == "emoji" else "mono"
    return value


def menu_icons(cfg):
    """'mono', 'color' or 'none' for the section icons in the dropdown."""
    value = str(cfg.get("menuIcons") or "mono").lower()
    return value if value in ICON_SCOPES["menu"] else "mono"


def set_icons(scope, value):
    value = value.lower()
    if scope not in ICON_SCOPES or value not in ICON_SCOPES[scope]:
        print("Usage: --set-icons bar mono|symbols|color  or  --set-icons menu mono|color|none",
              file=sys.stderr)
        return 1
    cfg = load_config()
    cfg["barIcons" if scope == "bar" else "menuIcons"] = value
    write_private(CFG_FILE, cfg)
    return 0


def section(text, cfg, symbol, color_key, color=None, text_color=True):
    """Print a dropdown section header with an SF Symbol, if menu icons are enabled."""
    mode = menu_icons(cfg)
    params = ""
    if mode != "none":
        params = f" | sfimage={symbol}"
        if mode == "color":
            # sfcolor alone does not tint the item image in dropdown menus; SwiftBar needs a
            # Palette rendering configuration (base64 JSON) for that.
            c = color or SECTION_COLORS[color_key]
            cfg_json = json.dumps({"renderingMode": "Palette", "colors": [c, c]},
                                  separators=(",", ":"))
            params += f" sfcolor={c} sfconfig={base64.b64encode(cfg_json.encode()).decode()}"
    header = (color or SECTION_COLORS[color_key]) if _header_follows_icon else _text_colors["header"]
    if text_color and header:
        params += (" " if params else " | ") + f"color={header}"
    return clean(text) + params


def build_title(cfg, s, soc_txt, arrow, is_low, stale, grid_down):
    """
    barIcons "mono" (default): monochrome SF Symbols that follow the menu bar text
    color, so they stay readable on tinted / inactive-display menu bars.
    barIcons "symbols": the same SF Symbols, each with its own color (sfcolor, sfcolor2, ...).
    barIcons "color": colored emoji. (The legacy titleStyle "emoji" still works.)
    """
    icons = bar_icons(cfg)
    style = "emoji" if icons == "color" else "sf"
    grid = s.get("grid")
    # Grid power: positive = import, negative (shown with a minus) = export.
    grid_txt = "–" if grid is None else ("-" if grid < 0 else "") + fmt_power(abs(grid))
    if style == "emoji":
        title = (f"☀️{fmt_power(s['pv'])} 🔋{soc_txt}{arrow} 🏠{fmt_power(s['load'])} "
                 + ("🔌✖" if grid_down else f"⚡{grid_txt}"))
        if stale:
            title += " ⏸"
    else:
        title = (f":sun.max.fill: {fmt_power(s['pv'])}  :{battery_symbol(s['soc'])}: {soc_txt}{arrow}"
                 f"  :house.fill: {fmt_power(s['load'])}  "
                 + (":bolt.slash.fill:" if grid_down else f":bolt.fill: {grid_txt}"))
        if stale:
            title += "  :pause.circle:"

    params = []
    alert = (is_low or grid_down) and not stale
    color = cfg.get("lowBatteryColor", "#FFD60A") if alert else cfg.get("titleColor")
    if color:
        params.append(f"color={color}")
        if style != "emoji":
            params.append(f"sfcolor={color}")
    if cfg.get("titleFont"):
        params.append(f"font={cfg['titleFont']}")
    if cfg.get("titleSize"):
        params.append(f"size={cfg['titleSize']}")
    if icons == "symbols" and not params:
        colors = [BAR_SYMBOL_COLORS[k] for k in ("pv", "battery", "home", "grid")]
        if stale:
            colors.append("gray")
        params += [f"sfcolor={colors[0]}"] + [f"sfcolor{i}={c}" for i, c in enumerate(colors[1:], 2)]
    params.append("symbolize=" + ("false" if style == "emoji" else "true"))
    return title + " | " + " ".join(params)


# ---------------------------------------------------------------- details

def pv_split_cached():
    """Today's energy per PV string (kWh, scaled to the inverter's daily total), or {}."""
    try:
        c = read_json(PVSPLIT_FILE)
        if c.get("day") == time.strftime("%Y-%m-%d"):
            return {int(k): float(v) for k, v in (c.get("kwh") or {}).items()}
    except Exception:
        pass
    return {}


def integrate_strings(history, strings):
    """kWh per string from a /device/history response: trapezoid rule over the DCPowerPVn points."""
    rows = []
    for e in history.get("dataList") or []:
        vals = {i.get("key"): num(i.get("value")) or 0.0 for i in e.get("itemList") or []}
        rows.append((int(e["time"]), vals))
    rows.sort(key=lambda x: x[0])
    wh = {i: 0.0 for i in strings}
    for (t0, a), (t1, b) in zip(rows, rows[1:]):
        gap = t1 - t0
        if 0 < gap <= 1800:                      # skip holes (logger offline), do not interpolate over them
            for i in strings:
                k = f"DCPowerPV{i}"
                wh[i] += (a.get(k, 0.0) + b.get(k, 0.0)) / 2 * gap / 3600
    return {i: v / 1000 for i, v in wh.items()}


def update_pv_split(cfg, dev):
    """Energy per PV string today = integral of DCPowerPVn from /device/history (about one
    point per minute). One extra call every pvHistoryMinutes (0 turns it off), never per
    refresh. Scaled so the strings add up to the inverter's own daily total."""
    minutes = float(cfg.get("pvHistoryMinutes", PV_SPLIT_MINUTES))
    if minutes <= 0:
        return
    pt = Points(dev)
    strings = [i for i in range(1, 9) if f"DCPowerPV{i}" in pt.p]
    if len(strings) < 2:
        return                                   # a single string needs no split
    day = time.strftime("%Y-%m-%d")
    try:
        c = read_json(PVSPLIT_FILE)
    except Exception:
        c = {}
    same_day = c.get("day") == day
    producing = sum(pt.val(f"DCPowerPV{i}") or 0 for i in strings) >= PV_ZERO_WATTS
    wait = minutes * 60
    if not producing:
        if not same_day or c.get("final"):
            return          # night (or nothing produced yet today): the cache is already the final value
        wait = min(wait, 60)    # production just stopped: one last recompute, then no more calls
    if same_day and 0 <= time.time() - c.get("fetched", 0) < wait:
        return
    # Record the attempt first, so a failing endpoint is not retried on every refresh.
    write_private(PVSPLIT_FILE, {"day": day, "fetched": time.time(), "kwh": c.get("kwh") if same_day else {},
                                 "final": False})
    r = api_call(cfg, "/device/history", {"deviceSn": inverter_serial(cfg), "startAt": day, "endAt": day,
                                          "granularity": 1,
                                          "measurePoints": [f"DCPowerPV{i}" for i in strings]})
    kwh = integrate_strings(r, strings)
    total, daily = sum(kwh.values()), pt.val("DailyActiveProduction", "PVDailyPowerGenerationActive")
    if total > 0 and daily:
        kwh = {i: v * daily / total for i, v in kwh.items()}
    write_private(PVSPLIT_FILE, {"day": day, "fetched": time.time(), "kwh": {str(i): v for i, v in kwh.items()},
                                 "final": not producing})



def daily_totals(cfg, sn, year, month):
    """Production per day of one month from /device/history (granularity 2): {YYYY-MM-DD: kWh}.
    Only days the cloud has data for are returned."""
    last = calendar.monthrange(year, month)[1]
    r = api_call(cfg, "/device/history", {"deviceSn": sn, "startAt": f"{year}-{month:02d}-01",
                                          "endAt": f"{year}-{month:02d}-{last:02d}", "granularity": 2})
    out = {}
    for e in r.get("dataList") or []:
        v = {i.get("key"): i.get("value") for i in e.get("itemList") or []}
        total, day = num(v.get("Production")), str(e.get("time") or "")[:10]
        if total is not None and re.match(r"^\d{4}-\d{2}-\d{2}$", day):
            out[day] = total
    return out


def day_split(cfg, sn, day, strings, total):
    """kWh per string for one past day, scaled to that day's total; None when the cloud no
    longer has the per-string detail for it."""
    r = api_call(cfg, "/device/history", {"deviceSn": sn, "startAt": day, "endAt": day, "granularity": 1,
                                          "measurePoints": [f"DCPowerPV{i}" for i in strings]})
    if len(r.get("dataList") or []) < 2:
        return None
    kwh = integrate_strings(r, strings)
    s = sum(kwh.values())
    if s > 0:
        kwh = {i: v * total / s for i, v in kwh.items()}
    return {str(i): v for i, v in kwh.items()}


def update_daily(cfg, dev):
    """Production per day (and per PV string) kept in daily.json. Past days never change, so each
    is fetched once: month totals newest first, then the per-string split of each day while the
    cloud still has it (about 90 days). The backfill is spread over runs (historyCallsPerRun,
    a time limit per run); afterwards it is one totals call per day plus one split call per new day."""
    if not cfg.get("dailyHistory", True):
        return
    pt = Points(dev)
    strings = [i for i in range(1, 9) if f"DCPowerPV{i}" in pt.p]
    sn = inverter_serial(cfg)
    today = datetime.date.today()
    today_s = today.isoformat()
    try:
        store = read_json(DAILY_FILE)
    except Exception:
        store = {}
    days = store.setdefault("days", {})
    done = set(store.get("months_done") or [])
    budget = int(cfg.get("historyCallsPerRun", HISTORY_CALLS_PER_RUN))
    deadline = time.time() + HISTORY_SECONDS_PER_RUN

    def can_call():
        return budget > 0 and time.time() < deadline

    try:
        y, m = today.year, today.month
        for _ in range(int(cfg.get("historyMonths", HISTORY_MONTHS))):
            key = f"{y}-{m:02d}"
            if store.get("oldest") and key < store["oldest"]:
                break
            current = (y, m) == (today.year, today.month)
            if (store.get("current_checked") != today_s) if current else key not in done:
                if not can_call():
                    break
                budget -= 1
                got = daily_totals(cfg, sn, y, m)
                for day, total in got.items():
                    if day < today_s:                # today is still growing
                        days.setdefault(day, {})["total"] = total
                if current:
                    store["current_checked"] = today_s
                else:
                    done.add(key)
                    if not got:
                        store["oldest"] = key        # nothing before the installation
            y, m = (y, m - 1) if m > 1 else (y - 1, 12)
        todo = sorted((d for d, v in days.items() if "total" in v and "pv" not in v), reverse=True)
        for day in todo:
            v = days[day]
            age = (today - datetime.date.fromisoformat(day)).days
            if len(strings) < 2 or age > HISTORY_DETAIL_DAYS:
                v["pv"] = None                       # no split: single string, or detail already gone
            elif v["total"] <= 0:
                v["pv"] = {str(i): 0.0 for i in strings}
            else:
                if not can_call():
                    break
                budget -= 1
                v["pv"] = day_split(cfg, sn, day, strings, v["total"])
    finally:
        store["months_done"] = sorted(done)
        try:
            write_private(DAILY_FILE, store)
        except Exception:
            pass


def today_entry(pt):
    """Today as a day entry, from the live data already fetched: no API call, never stored (a stored
    day would freeze at its partial value). Split: the cached shares scaled to today's total."""
    total = pt.val("DailyActiveProduction", "PVDailyPowerGenerationActive")
    if total is None:
        return None
    strings = [i for i in range(1, 9) if f"DCPowerPV{i}" in pt.p]
    split = None
    if len(strings) >= 2:
        cached = {i: v for i, v in pv_split_cached().items() if v > 0}
        if total <= 0:
            split = {str(i): 0.0 for i in strings}
        elif cached:
            share = sum(cached.values())
            split = {str(i): v * total / share for i, v in cached.items()}
    return {"total": total, "pv": split}


def submenu_history(pt, cfg, t):
    if not cfg.get("dailyHistory", True):
        return
    try:
        days = {d: v for d, v in (read_json(DAILY_FILE).get("days") or {}).items()
                if isinstance(v, dict) and num(v.get("total")) is not None}
    except Exception:
        days = {}
    today_s = datetime.date.today().isoformat()
    live = today_entry(pt)
    if live:
        days[today_s] = live
    if not days:
        return
    months = {}
    for d in sorted(days, reverse=True):
        months.setdefault(d[:7], []).append(d)

    used = {k for v in days.values() if isinstance(v.get("pv"), dict) for k, x in v["pv"].items() if x > 0}

    def parts(split):                              # strings that never produced (unused inputs) stay hidden
        return [f"PV{k} {fmt_energy(v)}" for k, v in sorted(split.items()) if k in used]

    # Three levels at most (month > day > Total/PV1/PV2): deeper menus run out of screen width and
    # macOS then draws the child menus over their parents.
    print(clean(t("history_title")))
    some_split = any(isinstance(v.get("pv"), dict) for v in days.values())
    missing = False
    for month, dl in months.items():
        splits = [days[d].get("pv") for d in dl]
        print(f"--{clean(t('month_' + str(int(month[5:]))) + ' ' + month[:4] + ': ' + fmt_energy(sum(days[d]['total'] for d in dl)))}"
              f" | {NOOP}{text_param('detail', ' ')}")
        # header of the month: its total, then the split per string, then a separator
        print("----" + section(f"{t('history_total')}: {fmt_energy(sum(days[d]['total'] for d in dl))}",
                               cfg, "sun.max.fill", "pv"))
        if all(isinstance(s, dict) for s in splits):
            keys = sorted({k for s in splits for k in s})
            sums = {k: sum(s.get(k, 0.0) for s in splits) for k in keys}
            print(row(" · ".join(parts(sums)), "----"))
        print("-------")
        for d in dl:
            split = days[d].get("pv")
            if some_split and not isinstance(split, dict) and d != today_s:
                missing = True
            day = f"{d[8:]}.{d[5:7]}: {fmt_energy(days[d]['total'])}" + (f" ({t('history_today')})" if d == today_s else "")
            if not isinstance(split, dict):
                print(row(day, "----"))
                continue
            print(f"----{clean(day)} | {NOOP}{text_param('detail', ' ')}")      # opens Total / PV1 / PV2
            print(row(f"{t('history_total')}: {fmt_energy(days[d]['total'])}", "------"))
            for k, v in sorted(split.items()):
                if k in used:
                    print(row(f"PV{k}: {fmt_energy(v)}", "------"))
    if missing:
        print(f"--{clean(t('history_no_split'))} | size=10 color={NOTE_COLOR}")
    print("-----")
    print(f"--{clean(t('export_menu'))} | {NOOP}")
    for code, name in available_languages():
        print(f'----{clean(name)} | bash="{SELF}" param1=--export-excel param2={code} terminal=false refresh=false')


def details_pv(pt, t, cfg):
    shown = []
    for i in range(1, 9):
        pw, v, a = pt.get(f"DCPowerPV{i}"), pt.get(f"DCVoltagePV{i}"), pt.get(f"DCCurrentPV{i}")
        # Skip unused strings (everything zero or missing), but keep a connected string
        # at night, when it still reports a few volts and 0 W.
        if not any(x and x[0] > 0 for x in (pw, v, a)):
            continue
        shown.append(i)
        detail(f"PV{i}: " + join(fmt_power(pw[0]) if pw else None,
                                 f"{v[0]:.1f}V" if v else None,
                                 f"{a[0]:.2f}A" if a else None))
    today = pt.val("DailyActiveProduction", "PVDailyPowerGenerationActive")
    if today is not None:
        detail(t("today_energy", energy=fmt_energy(today)))
    split = pv_split_cached()
    positive = [(i, v) for i, v in sorted(split.items()) if v > 0]
    if len(shown) >= 2 and today is not None and today <= 0:
        # new day, nothing produced yet (the cache may hold a few Wh or zeros): show zeros, not nothing
        rows = [(i, 0.0) for i in shown]
    elif positive and today:
        # the cached split can be a few minutes old while "Today" is live: keep the shares from
        # the cache but scale them to the current total, so the rows always add up to it
        total = sum(v for _, v in positive)
        rows = [(i, v * today / total) for i, v in positive]
    else:
        rows = []
    if rows:
        for i, v in rows:
            detail(f"PV{i}: {fmt_energy(v)}")
        minutes = float(cfg.get("pvHistoryMinutes", PV_SPLIT_MINUTES))
        # small, and with no explicit color so macOS draws it in faded gray
        print(f"    {clean(t('pv_split_note', minutes=f'{minutes:g}'))} | trim=false size=10")


def phase_line(n, v, a, pw):
    return f"L{n}: " + join(f"{v:.1f}V" if v is not None else None,
                            f"{a:.2f}A" if a is not None else None,
                            fmt_power(pw) if pw is not None else None)


def details_load(pt, t):
    ups = pt.val("UPSLoadPower")
    if ups is not None:
        detail(t("ups_load", power=fmt_power(ups)))
    for n in (1, 2, 3):
        v, pw = pt.val(f"LoadVoltageL{n}"), pt.val(f"LoadPowerL{n}")
        if v is not None or pw is not None:
            detail(phase_line(n, v, None, pw))
    today = pt.val("DailyConsumption")
    if today is not None:
        detail(t("today_energy", energy=fmt_energy(today)))


def details_battery(pt, cfg, s, t):
    # Capacity: config override, else rated Ah × nominal voltage (51.2V for 16s LiFePO4)
    cap_kwh = battery_capacity_kwh(pt, cfg)
    soc, batt = s.get("soc"), s.get("battery")
    if cap_kwh and soc is not None:
        stored = cap_kwh * soc / 100
        detail(t("battery_energy", stored=fmt_energy(stored), capacity=fmt_energy(cap_kwh)))
    chg, dis = pt.val("DailyChargingEnergy"), pt.val("DailyDischargingEnergy")
    if chg is not None:
        detail(t("battery_charged_today", value=fmt_energy(chg)))
    if dis is not None:
        detail(t("battery_discharged_today", value=fmt_energy(dis)))
    if cap_kwh and soc is not None:
        idle = float((cfg.get("thresholds") or {}).get("idleWatts", 20))
        if batt is not None and batt < -idle and soc < 100:
            detail(t("battery_full_in", duration=fmt_duration(cap_kwh * (100 - soc) / 100 / (-batt / 1000))))
        levels = battery_levels(pt, cfg, s)
        if levels:                               # the shutdown level is the last one
            detail(t("battery_shutdown", percent=levels[-1][0], duration=levels[-1][1]))


def details_grid(pt, t):
    for n in (1, 2, 3):
        v, a, pw = pt.val(f"GridVoltageL{n}"), pt.val(f"GridCurrentL{n}"), pt.val(f"GridPowerL{n}")
        if v is not None or pw is not None:
            detail(phase_line(n, v, a, pw))
    bought, sold = pt.val("DailyEnergyPurchased", "DailyEnergyBuy"), pt.val("DailyGridFeedIn", "DailyEnergySell")
    if bought is not None or sold is not None:
        detail(t("grid_today", bought=fmt_energy(bought), sold=fmt_energy(sold)))


ENERGY_TODAY = [("DailyActiveProduction", "e_solar"), ("DailyConsumption", "e_consumption"),
                ("DailyEnergyPurchased", "e_bought"), ("DailyGridFeedIn", "e_sold"),
                ("DailyChargingEnergy", "e_charged"), ("DailyDischargingEnergy", "e_discharged")]
ENERGY_TOTAL = [("TotalActiveProduction", "e_solar"), ("TotalConsumption", "e_consumption"),
                ("TotalEnergyBuy", "e_bought"), ("TotalEnergySell", "e_sold"),
                ("TotalChargeEnergy", "e_charged"), ("TotalDischargeEnergy", "e_discharged")]


def submenu_energy(pt, t, header, keys, ratio=False):
    rows = [(t(label), pt.val(k)) for k, label in keys if pt.val(k) is not None]
    if not rows:
        return
    print(clean(header))
    for label, value in rows:
        print(row(f"{label}: {fmt_energy(value)}"))
    if ratio:
        cons, bought = pt.val("DailyConsumption"), pt.val("DailyEnergyPurchased")
        if cons and bought is not None:
            pct = max(0.0, min(100.0, (1 - bought / cons) * 100))
            print(row(t('self_sufficiency', percent=f'{pct:.0f}%')))


def submenu_inverter(pt, t):
    rows = []
    total = pt.val("TotalInverterOutputPower")
    if total is not None:
        rows.append(t("inverter_output", power=fmt_power(total)))
    for n in (1, 2, 3):
        pw = pt.val(f"InverterOutputPowerL{n}")
        if pw is not None:
            rows.append(f"L{n}: {fmt_power(pw)}")
    for k in pt.matching(r"temp"):
        if "battery" in k.lower() or "bms" in k.lower():
            continue
        v = pt.val(k)
        if v is not None:
            rows.append(f"{pretty_key(k)}: {v:.1f}°C")
    relay = pt.text("GridRelayStatus")
    if relay:
        rows.append(t("grid_relay", status=relay))
    rated = pt.val("RatedPower")
    if rated:
        rows.append(t("rated_power", power=fmt_power(rated)))
    fw = join(*(f"{k} {pt.text(k)}" for k in ("MAIN", "HMI") if pt.text(k)))
    if fw:
        rows.append(t("firmware", version=fw))
    if rows:
        print(clean(t("inverter")))
        for text in rows:
            print(row(text))


def battery_capacity_kwh(pt, cfg):
    cap = num(cfg.get("batteryCapacityKWh"))
    ah = pt.val("BatteryRatedCapacity")
    if cap is None and ah:
        cap = ah * float(cfg.get("batteryNominalVoltage", 51.2)) / 1000
    return cap


def battery_levels(pt, cfg, s):
    """While discharging: [(percent label, duration)] to the low-battery level and to shutdown."""
    cap, soc, batt = battery_capacity_kwh(pt, cfg), s.get("soc"), s.get("battery")
    idle = float((cfg.get("thresholds") or {}).get("idleWatts", 20))
    if not cap or soc is None or batt is None or batt <= idle:
        return []
    reserve = float(cfg.get("batteryReservePercent", 10))
    low = float((cfg.get("thresholds") or {}).get("lowBatteryPercent", 20))
    return [(f"{level:.0f}%", fmt_duration(cap * (soc - level) / 100 / (batt / 1000)))
            for level in ([low] if low > reserve else []) + [reserve] if soc > level]


def submenu_battery(pt, cfg, t, s):
    rows = []
    soc, bms_soc = pt.val("SOC"), pt.val("BMSSOC")
    if soc is not None:
        rows.append(t("b_soc", value=f"{soc:.0f}%"
                      + (f" (BMS {bms_soc:.0f}%)" if bms_soc is not None and bms_soc != soc else "")))
    v, a, pw = pt.val("BatteryVoltage"), pt.val("BatteryTotalCurrent", "BatteryCurrent1"), pt.val("BatteryPower")
    if v is not None:
        rows.append(t("b_voltage", value=f"{v:.2f}V"))
    if a is not None:
        rows.append(t("b_current", value=f"{a:.2f}A"))
    if pw is not None:
        rows.append(t("b_power", value=fmt_power(pw)))
    levels = battery_levels(pt, cfg, s)               # the last one is the shutdown level
    rows += [t("battery_reserve_in" if i < len(levels) - 1 else "battery_shutdown_in", percent=p, duration=d)
             for i, (p, d) in enumerate(levels)]
    temp = pt.val("Temperature- Battery", "BatteryTemperature", "BMSTemperature")
    if temp is not None:
        rows.append(t("b_temperature", value=f"{temp:.1f}°C"))
    bms_v, bms_a = pt.val("BMSVoltage"), pt.val("BMSCurrent")
    if bms_v is not None or bms_a is not None:
        rows.append("BMS: " + join(f"{bms_v:.2f}V" if bms_v is not None else None,
                                   f"{bms_a:.0f}A" if bms_a is not None else None))
    chg_v = pt.val("BMSChargeVoltage")
    if chg_v:
        rows.append(t("b_charge_voltage", value=f"{chg_v:.1f}V"))
    ah, cap = pt.val("BatteryRatedCapacity"), battery_capacity_kwh(pt, cfg)
    if cap:
        rows.append(t("b_capacity", value=join(f"{ah:.0f}Ah" if ah else None, fmt_energy(cap))))
        if soc is not None:
            rows.append(t("b_stored", value=fmt_energy(cap * soc / 100)))
    today_c, today_d = pt.val("DailyChargingEnergy"), pt.val("DailyDischargingEnergy")
    if today_c is not None or today_d is not None:
        rows.append(t("b_today", charged=fmt_energy(today_c), discharged=fmt_energy(today_d)))
    tot_c, tot_d = pt.val("TotalChargeEnergy"), pt.val("TotalDischargeEnergy")
    if tot_c is not None or tot_d is not None:
        rows.append(t("b_total", charged=fmt_energy(tot_c), discharged=fmt_energy(tot_d)))
    if cap and tot_d:
        rows.append(t("b_cycles", value=f"~{tot_d / cap:.0f}"))
    fw = pt.text("LithiumBatteryVersionNumber")
    if fw:
        rows.append(t("firmware", version=fw))
    if rows:
        print(clean(t("battery_menu")))
        for text in rows:
            print(row(text))


# ---------------------------------------------------------------- rendering

def render(s, cfg, t, dev=None, stale_error=None):
    use_text_colors(cfg)
    th = cfg.get("thresholds") or {}
    low_battery = float(th.get("lowBatteryPercent", 20))
    idle = float(th.get("idleWatts", 20))               # battery flows below this are "idle"
    grid_idle = float(th.get("gridIdleWatts", 0))       # grid: show the exact value by default

    batt, grid, soc = s.get("battery"), s.get("grid"), s.get("soc")
    if batt is not None and cfg.get("invertBatterySign"):
        batt = -batt
    if grid is not None and cfg.get("invertGridSign"):
        grid = -grid
    s = dict(s, battery=batt, grid=grid)
    grid_down = grid_is_down(s.get("gridRelay"))

    if batt is None or abs(batt) < idle:
        arrow, batt_state = "", t("battery_idle")
    elif batt < 0:
        arrow, batt_state = "↑", t("battery_charging", power=fmt_power(-batt))
    else:
        arrow, batt_state = "↓", t("battery_discharging", power=fmt_power(batt))

    if grid_down:
        grid_state = t("grid_down", status=s.get("gridRelay"))
    elif grid is None or abs(grid) <= grid_idle:
        grid_state = t("grid_idle")
    elif grid > 0:
        grid_state = t("grid_import", power=fmt_power(grid))
    else:
        grid_state = t("grid_export", power=fmt_power(-grid))

    soc_txt = f"{soc:.0f}%" if soc is not None else "–"
    is_low = soc is not None and soc < low_battery
    print(build_title(cfg, s, soc_txt, arrow, is_low, bool(stale_error), grid_down))

    print("---")
    if stale_error:
        print(clean(t("stale_data", error=stale_error)) + " | color=orange")
        print("---")
    pt = Points(dev)
    print(section(t("pv_production", power=fmt_power(s.get("pv"))), cfg, "sun.max.fill", "pv"))
    details_pv(pt, t, cfg)
    print(section(t("home_consumption", power=fmt_power(s.get("load"))), cfg, "house.fill", "home"))
    details_load(pt, t)
    print(section(t("battery", soc=soc_txt, state=batt_state), cfg, battery_symbol(soc), "battery",
                  "#FFD60A" if is_low else None))
    details_battery(pt, cfg, s, t)
    grid_line = section(t("grid", state=grid_state), cfg,
                        "bolt.slash.fill" if grid_down else "bolt.fill", "grid",
                        "#FF453A" if grid_down else None, text_color=not grid_down)
    if grid_down:
        grid_line += (" " if "|" in grid_line else " | ") + "color=red"
    print(grid_line)
    details_grid(pt, t)
    updated = s.get("updated")
    if updated:
        age = max(0, int(time.time() - updated) // 60)
        print(clean(t("last_update", time=time.strftime("%H:%M", time.localtime(updated)),
                      minutes=age)))     # left to the system: faded gray, secondary info
    if pt.p:
        print("---")
        submenu_energy(pt, t, t("energy_today"), ENERGY_TODAY, ratio=True)
        submenu_energy(pt, t, t("energy_total"), ENERGY_TOTAL)
        submenu_battery(pt, cfg, t, s)
        submenu_inverter(pt, t)
        submenu_history(pt, cfg, t)
    menu_footer(cfg, t)


def current_interval():
    m = re.match(r"^deye\.([0-9]+[smhd])\.py$", os.path.basename(SELF))
    return m.group(1) if m else None


def interval_seconds(iv):
    n, unit = int(iv[:-1]), iv[-1]
    return n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]


def calls_per_month(iv):
    return 30 * 86400 / interval_seconds(iv)


def fmt_count(n):
    return f"{n / 1000:.1f}k".replace(".0k", "k") if n >= 1000 else f"{n:.0f}"


def interval_label(iv):
    n, unit = iv[:-1], iv[-1]
    return f"{n} {'sec' if unit == 's' else 'min' if unit == 'm' else unit}"


def valid_interval(iv):
    return bool(re.match(r"^[0-9]+[smhd]$", str(iv))) and interval_seconds(iv) >= 10


def rename_interval(iv):
    """The interval is part of the plugin's file name; SwiftBar picks the rename up."""
    if current_interval() == iv:
        return
    os.rename(SELF, os.path.join(os.path.dirname(SELF), f"deye.{iv}.py"))
    try:
        subprocess.run(["/usr/bin/open", "-g", "swiftbar://refreshallplugins"],
                       capture_output=True, timeout=10)
    except Exception:
        pass


def set_interval(iv):
    """Same interval all day: also turns the time-of-day schedule off."""
    if not valid_interval(iv):
        print(f"Invalid interval '{iv}' (examples: 30s, 1m, 5m)", file=sys.stderr)
        return 1
    try:
        cfg = load_config()
        if schedule_cfg(cfg)["enabled"]:
            cfg["schedule"] = dict(schedule_cfg(cfg), enabled=False)
            write_private(CFG_FILE, cfg)
    except ConfigError:
        pass
    rename_interval(iv)
    return 0


# ---------------------------------------------------------------- schedule

def schedule_cfg(cfg):
    """The schedule settings with defaults filled in and invalid values replaced."""
    s = dict(SCHEDULE_DEFAULTS)
    raw = cfg.get("schedule")
    if isinstance(raw, dict):
        for key in ("from", "to"):
            if isinstance(raw.get(key), int) and not isinstance(raw.get(key), bool) \
                    and 0 <= raw[key] <= 23:
                s[key] = raw[key]
        for key in ("inside", "outside"):
            if valid_interval(raw.get(key)):
                s[key] = raw[key]
        if raw.get("mode") in SCHEDULE_MODES:
            s["mode"] = raw["mode"]
        s["enabled"] = raw.get("enabled") is True
    return s


def window_hours(s):
    return (s["to"] - s["from"]) % 24 or 24      # from == to: the whole day


def schedule_interval(s, now=None):
    """Interval that applies right now: 'inside' during the daily window (or, in production
    mode, while the last reading shows the panels producing), else 'outside'."""
    if s.get("mode") == "production":
        return s["inside"] if producing_now() else s["outside"]
    now = now or time.localtime()
    hour = now.tm_hour + now.tm_min / 60
    return s["inside"] if (hour - s["from"]) % 24 < window_hours(s) else s["outside"]


def producing_now():
    """True if the last fetched summary shows PV power. At night the plugin still fetches at the
    slow interval, so the first reading with sun switches to the fast interval."""
    try:
        return (read_json(LAST_FILE).get("pv") or 0) >= PV_ZERO_WATTS
    except Exception:
        return False


def schedule_calls_per_month(s):
    width = 12 if s.get("mode") == "production" else window_hours(s)   # production: ~12 h of sun
    per_day = (width * 3600 / interval_seconds(s["inside"])
               + (24 - width) * 3600 / interval_seconds(s["outside"]))
    return 30 * per_day


def schedule_file_interval(s):
    """SwiftBar runs the plugin at the faster of the two intervals; the slower one is
    enforced by skipping the API call (see fetch_due)."""
    return min((s["inside"], s["outside"]), key=interval_seconds)


def read_state():
    try:
        return read_json(STATE_FILE)
    except Exception:
        return {}


def write_state(error=""):
    try:
        write_private(STATE_FILE, {"attempt": time.time(), "error": error})
    except Exception:
        pass


def fetch_due(cfg):
    """Without a schedule every run fetches. With one, a run fetches only if the interval
    of the current period has passed since the last attempt (half a run of tolerance, so
    a 5 min period with a 1 min plugin interval fetches on the 5th run, not the 4th)."""
    s = schedule_cfg(cfg)
    if not s["enabled"]:
        return True
    iv = current_interval()
    run_every = interval_seconds(iv) if iv else 60
    age = time.time() - float(read_state().get("attempt", 0) or 0)
    return age < 0 or age >= interval_seconds(schedule_interval(s)) - run_every / 2


def refresh_now():
    """'Refresh now' from the menu: the next run fetches even outside the schedule, and the
    per-string energy is recomputed too."""
    try:
        write_private(STATE_FILE, dict(read_state(), attempt=0))
    except Exception:
        pass
    try:                                    # also recompute the per-string energy on the next fetch
        c = read_json(PVSPLIT_FILE)
        write_private(PVSPLIT_FILE, dict(c, fetched=0, final=False))
    except Exception:
        pass
    return 0


def set_schedule(key, value):
    usage = ("Usage: --set-schedule enabled on|off | mode hours|production | from|to 0-23 | "
             "inside|outside <interval, e.g. 1m>")
    try:
        cfg = load_config()
    except ConfigError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    s = schedule_cfg(cfg)
    if key == "enabled" and value in ("on", "off"):
        s["enabled"] = value == "on"
    elif key == "mode" and value in SCHEDULE_MODES:
        s["mode"] = value
    elif key in ("from", "to") and value.isdigit() and 0 <= int(value) <= 23:
        s[key] = int(value)
    elif key in ("inside", "outside") and valid_interval(value):
        s[key] = value
    else:
        print(usage, file=sys.stderr)
        return 1
    cfg["schedule"] = s
    write_private(CFG_FILE, cfg)
    if s["enabled"]:
        rename_interval(schedule_file_interval(s))
    return 0


def sched_title(s, t):
    """Short summary, e.g. 'Refresh: 08:00–17:00 (1m), else 5m'."""
    if s.get("mode") == "production":
        return t("sched_title_production", inside=s["inside"], outside=s["outside"])
    return t("sched_title", start=f"{s['from']:02d}:00", end=f"{s['to']:02d}:00",
             inside=s["inside"], outside=s["outside"])


# Parent items with a submenu get a no-op action: SwiftBar otherwise sometimes draws
# them disabled (gray) after a setting was changed, and the submenu can't be opened.
NOTE_COLOR = "#8E8E93"        # mid gray that reads on light and dark menus (faded system gray is too faint)
NOOP = "bash=/usr/bin/true terminal=false refresh=false"


def menu_schedule(cfg, t, quota):
    s = schedule_cfg(cfg)
    hours = lambda h: f"{h:02d}:00"
    on = s["enabled"]
    print(f"--{clean(t('sched_menu'))} | {NOOP}" + (" checked=true" if on else ""))
    print(f'----{clean(t("sched_enabled"))} | bash="{SELF}" param1=--set-schedule param2=enabled '
          f'param3={"off" if on else "on"} terminal=false refresh=true' + (" checked=true" if on else ""))
    calls = schedule_calls_per_month(s)
    print(f"----{clean(sched_title(s, t))} | size=12")
    print(f"----{clean(t('api_projection', calls=fmt_count(calls), quota=fmt_count(quota)))} | size=12"
          + (" color=red" if calls > quota else ""))
    print("-------")
    print(f"----{clean(t('sched_mode', mode=t(MODE_LABELS[s['mode']])))} | {NOOP}")
    for mode, label_key in (("production", "sched_mode_production"), ("hours", "sched_mode_hours")):
        mark = " checked=true" if mode == s["mode"] else ""
        print(f'------{clean(t(label_key)[:1].upper() + t(label_key)[1:])} | bash="{SELF}" param1=--set-schedule param2=mode '
              f'param3={mode} terminal=false refresh=true{mark}')
    prod = s["mode"] == "production"
    for key, label_key, options in (("inside", "sched_inside_prod" if prod else "sched_inside",
                                     SCHEDULE_INSIDE_OPTIONS),
                                    ("outside", "sched_outside_prod" if prod else "sched_outside",
                                     SCHEDULE_OUTSIDE_OPTIONS)):
        print(f"----{clean(t(label_key, label=interval_label(s[key])))} | {NOOP}")
        for iv in options:
            mark = " checked=true" if iv == s[key] else ""
            print(f'------{clean(interval_label(iv))} | bash="{SELF}" param1=--set-schedule '
                  f'param2={key} param3={iv} terminal=false refresh=true{mark}')
    for key, label_key in (("from", "sched_from"), ("to", "sched_to")):
        if s["mode"] == "production":
            break
        print(f"----{clean(t(label_key, hour=hours(s[key])))} | {NOOP}")
        for h in range(24):
            mark = " checked=true" if h == s[key] else ""
            print(f'------{hours(h)} | bash="{SELF}" param1=--set-schedule param2={key} '
                  f'param3={h} terminal=false refresh=true{mark}')


def menu_interval(cfg, t):
    quota = int(cfg.get("monthlyQuota", DEFAULT_QUOTA))
    current = current_interval()
    s = schedule_cfg(cfg)
    title = (sched_title(s, t) if s["enabled"] else
             t("refresh_interval") + (f": {interval_label(current)}" if current else ""))
    print(f"{clean(title)} | {NOOP}")
    options = INTERVALS if current in INTERVALS or not current else INTERVALS + [current]
    for iv in options:
        calls = calls_per_month(iv)
        params = ["terminal=false", "refresh=false"]
        if iv == current and not s["enabled"]:
            params.append("checked=true")
        if calls > quota:
            params.append("color=red")
        print(f'--{clean(t("interval_option", label=interval_label(iv), calls=fmt_count(calls)))} | '
              f'bash="{SELF}" param1=--set-interval param2={iv} ' + " ".join(params))
    print("-----")
    menu_schedule(cfg, t, quota)
    print("-----")
    try:
        usage = read_json(USAGE_FILE)
        if usage.get("month") == time.strftime("%Y-%m"):
            print(f'--{clean(t("api_usage", count=usage.get("count", 0)))} | size=12')
    except Exception:
        pass
    calls = schedule_calls_per_month(s) if s["enabled"] else (calls_per_month(current) if current else None)
    if calls is not None:
        print(f'--{clean(t("api_projection", calls=fmt_count(calls), quota=fmt_count(quota)))} | size=12')
    print(f'--{clean(t("api_note"))} | size=11 color=gray')


def menu_icons_options(cfg, t):
    print(clean(t("icons")))
    names = {"mono": t("icons_mono"), "color": t("icons_color"), "none": t("icons_none"),
             "symbols": t("icons_symbols")}
    for scope, label, current in (("bar", t("icons_bar"), bar_icons(cfg)),
                                  ("menu", t("icons_menu"), menu_icons(cfg))):
        print(f"--{clean(label)}")
        for value in ICON_SCOPES[scope]:
            checked = " checked=true" if value == current else ""
            print(f'----{clean(names[value])} | bash="{SELF}" param1=--set-icons '
                  f'param2={scope} param3={value} terminal=false refresh=true{checked}')


def menu_footer(cfg, t):
    print("---")
    print(f"{clean(t('open_deye_cloud'))} | href={DEYE_CLOUD_URL}")
    raw = DEVICE_FILE if os.path.exists(DEVICE_FILE) else LAST_FILE
    if os.path.exists(raw):
        print(f'{clean(t("show_raw_json"))} | bash=/usr/bin/open param1=-t '
              f'param2="{raw}" terminal=false')
    menu_interval(cfg, t)
    menu_icons_options(cfg, t)
    print(clean(t("language")))
    current = str(cfg.get("language") or "auto").lower()
    for code, name in [("auto", t("language_auto"))] + available_languages():
        checked = " checked=true" if code == current else ""
        print(f'--{clean(name)} | bash="{SELF}" param1=--set-language param2={code} '
              f'terminal=false refresh=true{checked}')
    print(f'{clean(t("refresh_now"))} | bash="{SELF}" param1=--refresh-now terminal=false refresh=true')
    print(f"Deye Menubar v{VERSION} | size=11 color=gray")


def render_error(cfg, t, message):
    if bar_icons(cfg) == "color":
        print("☀️⚠️ | symbolize=false")
    else:
        print(":sun.max.fill: :exclamationmark.triangle.fill: | symbolize=true")
    print("---")
    print(clean(t("error", error=message)))
    menu_footer(cfg, t)


def render_not_configured(t):
    print(":sun.max.fill: :gearshape: | symbolize=true")
    print("---")
    print(clean(t("not_configured")))


# ---------------------------------------------------------------- Excel export

# cellXfs indexes of the styles in XLSX_STYLES
S_HEAD, S_NUM, S_TITLE, S_DATE, S_TOTAL, S_TOTAL_TEXT, S_INT, S_NOTE, S_TOTAL_INT, S_PCT, S_TOTAL_PCT = (
    1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11)
XLSX_STYLES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<numFmts count="3"><numFmt numFmtId="164" formatCode="0.0"/><numFmt numFmtId="166" formatCode="0.0%"/>'
    '<numFmt numFmtId="165" formatCode="yyyy\\-mm\\-dd"/></numFmts>'
    '<fonts count="5">'
    '<font><sz val="11"/><name val="Calibri"/></font>'
    '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>'
    '<font><b/><sz val="16"/><color rgb="FFB26A00"/><name val="Calibri"/></font>'
    '<font><b/><sz val="11"/><name val="Calibri"/></font>'
    '<font><i/><sz val="10"/><color rgb="FF8E8E93"/><name val="Calibri"/></font></fonts>'
    '<fills count="4"><fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill>'
    '<fill><patternFill patternType="solid"><fgColor rgb="FFE08A00"/><bgColor indexed="64"/></patternFill></fill>'
    '<fill><patternFill patternType="solid"><fgColor rgb="FFFFF1D6"/><bgColor indexed="64"/></patternFill></fill></fills>'
    '<borders count="2"><border><left/><right/><top/><bottom/><diagonal/></border>'
    '<border><left/><right/><top style="thin"><color rgb="FFE08A00"/></top><bottom/><diagonal/></border></borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="12">'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
    '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1">'
    '<alignment horizontal="center" vertical="center" wrapText="1"/></xf>'
    '<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
    '<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
    '<xf numFmtId="165" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" applyAlignment="1">'
    '<alignment horizontal="left"/></xf>'
    '<xf numFmtId="164" fontId="3" fillId="3" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1"/>'
    '<xf numFmtId="0" fontId="3" fillId="3" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>'
    '<xf numFmtId="1" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
    '<xf numFmtId="0" fontId="4" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
    '<xf numFmtId="1" fontId="3" fillId="3" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1"/>'
    '<xf numFmtId="166" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
    '<xf numFmtId="166" fontId="3" fillId="3" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1"/>'
    '</cellXfs></styleSheet>')


def xlsx_col(i):
    name = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        name = chr(65 + r) + name
    return name


def xlsx_text(value):
    return escape(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(value)))


def xlsx_cell(ref, cell):
    """cell: None, a str, a number, a datetime.date, or a tuple (value, style[, formula])."""
    style, formula = 0, None
    if isinstance(cell, tuple):
        cell, style, formula = (cell + (None,))[:3]
    if cell is None and formula is None:
        return ""
    if isinstance(cell, datetime.date):
        cell = (cell - datetime.date(1899, 12, 30)).days
        style = style or S_DATE
    s = f' s="{style}"' if style else ""
    if isinstance(cell, str):
        return f'<c r="{ref}"{s} t="inlineStr"><is><t xml:space="preserve">{xlsx_text(cell)}</t></is></c>'
    f = f"<f>{xlsx_text(formula)}</f>" if formula else ""
    if not style and not isinstance(cell, bool):
        s = f' s="{S_NUM}"'
    return f'<c r="{ref}"{s}>{f}<v>{cell}</v></c>'


def xlsx_sheet(rows, widths, freeze=None, autofilter=None):
    out = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
           '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">']
    if freeze:
        out.append(f'<sheetViews><sheetView workbookViewId="0"><pane ySplit="{freeze}" '
                   f'topLeftCell="A{freeze + 1}" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>')
    out.append("<cols>" + "".join(f'<col min="{i + 1}" max="{i + 1}" width="{w}" customWidth="1"/>'
                                  for i, w in enumerate(widths)) + "</cols><sheetData>")
    for r, row in enumerate(rows, 1):
        cells = "".join(xlsx_cell(f"{xlsx_col(c)}{r}", cell) for c, cell in enumerate(row))
        out.append(f'<row r="{r}"' + (' ht="30" customHeight="1"' if row and isinstance(row[0], tuple)
                                      and row[0][1:2] == (S_HEAD,) else "") + f">{cells}</row>")
    out.append("</sheetData>")
    if autofilter:
        out.append(f'<autoFilter ref="{autofilter}"/>')
    out.append("</worksheet>")
    return "".join(out)


def write_xlsx(path, sheets):
    """sheets: [(name, xml)]. A minimal .xlsx written with the standard library only."""
    n = len(sheets)
    content_types = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                     '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                     '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                     '<Default Extension="xml" ContentType="application/xml"/>'
                     '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                     '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                     + "".join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                               for i in range(1, n + 1)) + "</Types>")
    rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
    workbook = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
                + "".join(f'<sheet name="{xlsx_text(name)[:31]}" sheetId="{i}" r:id="rId{i}"/>'
                          for i, (name, _) in enumerate(sheets, 1)) + "</sheets></workbook>")
    wb_rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
               '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
               + "".join(f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>'
                         for i in range(1, n + 1))
               + f'<Relationship Id="rId{n + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>')
    tmp = f"{path}.{os.getpid()}.tmp"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", rels)
        z.writestr("xl/workbook.xml", workbook)
        z.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        z.writestr("xl/styles.xml", XLSX_STYLES)
        for i, (_, xml) in enumerate(sheets, 1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", xml)
    os.replace(tmp, path)


def export_days():
    """Every stored day plus today (from the cached device data, if it is from today)."""
    days = {d: v for d, v in (read_json(DAILY_FILE).get("days") or {}).items()
            if isinstance(v, dict) and num(v.get("total")) is not None}
    try:
        if datetime.date.fromtimestamp(os.path.getmtime(DEVICE_FILE)) == datetime.date.today():
            live = today_entry(Points(cached_device()))
            if live:
                days[datetime.date.today().isoformat()] = live
    except Exception:
        pass
    return days


def build_export(days, t):
    """The workbook sheets: Summary, Years, Months, Days. Returns [(name, xml)]."""
    dates = sorted(days)
    parse = datetime.date.fromisoformat
    strings = sorted({k for v in days.values() if isinstance(v.get("pv"), dict)
                      for k, x in v["pv"].items() if x > 0})
    pvh = [t("export_pv", n=k) for k in strings]

    ratio = len(strings) >= 2                       # PV2 against PV1 (the first two strings that produced)
    ratio_label = t("export_ratio", a=strings[0], b=strings[1]) if ratio else None

    def pct(a, b, style, formula=None):
        """b as a share of a, or an empty cell."""
        if not ratio or a is None or b is None or a <= 0:
            return None
        return (round(b / a, 4), style, formula)

    def pv_of(d):
        split = days[d].get("pv")
        return [round(split.get(k, 0.0), 2) if isinstance(split, dict) else None for k in strings]

    def head(labels):
        return [(x, S_HEAD) for x in labels]

    def agg(group):
        """Rows per group key (a function of the date string), plus the grand total row."""
        keys = sorted({group(d) for d in dates})
        out = []
        for key in keys:
            ds = [d for d in dates if group(d) == key]
            tot = sum(days[d]["total"] for d in ds)
            pvs = [sum(x for x in (pv_of(d)[i] for d in ds) if x is not None) if any(
                pv_of(d)[i] is not None for d in ds) else None for i in range(len(strings))]
            out.append((key, ds, tot, pvs))
        return out

    # Days sheet
    rows = [head([t("export_date"), t("export_year"), t("export_month"), t("export_total")] + pvh
                 + ([ratio_label] if ratio else []) + [t("export_note")])]
    for d in dates:
        dt = parse(d)
        split = pv_of(d)
        note = "" if all(x is not None for x in split) or not strings else t("export_no_split")
        r = len(rows) + 1
        rows.append([dt, (dt.year, S_INT), t(f"month_{dt.month}"), round(days[d]["total"], 2)] + split
                    + ([pct(split[0], split[1], S_PCT, f"{xlsx_col(5)}{r}/{xlsx_col(4)}{r}")] if ratio else [])
                    + [(note, S_NOTE) if note else None])
    last = len(rows)
    ncols = 4 + len(strings) + (1 if ratio else 0) + 1
    day_sheet = xlsx_sheet(rows, [12, 7, 12, 14] + [12] * len(strings) + ([14] if ratio else []) + [34], freeze=1,
                           autofilter=f"A1:{xlsx_col(ncols - 1)}{last}")

    def split_note(ds):
        """Why the PV columns of a period do not add up to its total."""
        have = sum(1 for d in ds if isinstance(days[d].get("pv"), dict))
        if have == len(ds):
            return None
        text = t("export_note_none") if not have else t("export_note_partial", have=have, all=len(ds))
        return (text, S_NOTE)

    def table(groups, first_labels, first_cells, widths):
        n = len(first_labels)
        rc = 1 if ratio else 0
        rows = [head(first_labels + [t("export_col_days"), t("export_total")] + pvh + ([ratio_label] if ratio else [])
                     + [t("export_avg"), t("export_best_kwh")] + ([t("export_note")] if strings else []))]
        for key, ds, tot, pvs in groups:
            rows.append(first_cells(key) + [(len(ds), S_INT), round(tot, 2)] + [None if p is None else round(p, 2) for p in pvs]
                        + ([pct(pvs[0], pvs[1], S_PCT, f"{xlsx_col(n + 3)}{len(rows) + 1}/{xlsx_col(n + 2)}{len(rows) + 1}")]
                           if ratio else [])
                        + [round(tot / len(ds), 2), round(max(days[d]["total"] for d in ds), 2)]
                        + ([split_note(ds)] if strings else []))
        r1, r2 = 2, len(rows)
        cols = range(n, n + 2 + len(strings))
        tot_row = [(t("export_total_row"), S_TOTAL_TEXT)] + [("", S_TOTAL_TEXT)] * (n - 1)
        for c in cols:
            letter = xlsx_col(c)
            value = sum(len(g[1]) for g in groups) if c == n else (
                sum(g[2] for g in groups) if c == n + 1 else sum(g[3][c - n - 2] or 0 for g in groups))
            tot_row.append((value if c == n else round(value, 2), S_TOTAL_INT if c == n else S_TOTAL,
                            f"SUM({letter}{r1}:{letter}{r2})"))
        if ratio:
            sums = [sum(g[3][i] or 0 for g in groups) for i in (0, 1)]
            tot_row.append(pct(sums[0], sums[1], S_TOTAL_PCT, f"{xlsx_col(n + 3)}{r2 + 1}/{xlsx_col(n + 2)}{r2 + 1}")
                           or ("", S_TOTAL_TEXT))
        every = sum(len(g[1]) for g in groups)
        tot_row += [(round(sum(g[2] for g in groups) / every, 2), S_TOTAL, f"{xlsx_col(n + 1)}{r2 + 1}/{xlsx_col(n)}{r2 + 1}"),
                    (round(max(days[d]["total"] for g in groups for d in g[1]), 2), S_TOTAL,
                     f"MAX({xlsx_col(n + 3 + len(strings) + rc)}{r1}:{xlsx_col(n + 3 + len(strings) + rc)}{r2})")]
        rows.append(tot_row)
        rows.append([])
        if strings:
            rows.append([(t("export_pv_note"), S_NOTE)])
        return xlsx_sheet(rows, widths, freeze=1)

    widths_tail = [9, 14] + [12] * len(strings) + ([14] if ratio else []) + [16, 14] + ([46] if strings else [])
    year_sheet = table(agg(lambda d: d[:4]), [t("export_year")], lambda k: [(int(k), S_INT)], [8] + widths_tail)
    month_sheet = table(agg(lambda d: d[:7]), [t("export_year"), t("export_month")],
                        lambda k: [(int(k[:4]), S_INT), t(f"month_{int(k[5:])}")], [8, 14] + widths_tail)

    # Summary sheet
    total = sum(v["total"] for v in days.values())
    best = max(dates, key=lambda d: days[d]["total"])
    with_split = [d for d in dates if isinstance(days[d].get("pv"), dict)]
    rows = [[(t("export_title"), S_TITLE)],
            [(f"{t('export_generated')}: {datetime.datetime.now():%Y-%m-%d %H:%M}", S_NOTE)], [],
            [(t("export_first_day"), S_TOTAL_TEXT), parse(dates[0])],
            [(t("export_last_day"), S_TOTAL_TEXT), parse(dates[-1])],
            [(t("export_col_days"), S_TOTAL_TEXT), (len(dates), S_INT)],
            [(t("export_total"), S_TOTAL_TEXT), (round(total, 2), S_TOTAL)],
            [(t("export_avg"), S_TOTAL_TEXT), (round(total / len(dates), 2), S_TOTAL)],
            [(t("export_best"), S_TOTAL_TEXT), (round(days[best]["total"], 2), S_TOTAL), parse(best)]]
    for i, k in enumerate(strings):
        part = sum(days[d]["pv"].get(k, 0.0) for d in with_split)
        base = sum(days[d]["total"] for d in with_split)
        rows.append([(pvh[i], S_TOTAL_TEXT), (round(part, 2), S_TOTAL),
                     (f"{part / base:.0%}" if base else "", S_NOTE)])
    if ratio:
        a = sum(days[d]["pv"].get(strings[0], 0.0) for d in with_split)
        b = sum(days[d]["pv"].get(strings[1], 0.0) for d in with_split)
        rows.append([(ratio_label, S_TOTAL_TEXT), pct(a, b, S_TOTAL_PCT)])
    if strings:
        rows += [[], [(t("export_pv_note"), S_NOTE)]]
    summary = xlsx_sheet(rows, [30, 14, 14])
    return [(t("export_sheet_summary"), summary), (t("export_sheet_years"), year_sheet),
            (t("export_sheet_months"), month_sheet), (t("export_sheet_days"), day_sheet)]


def export_excel(lang=None):
    """Menu: Production by day > Export to Excel. Writes an .xlsx to ~/Downloads (config
    "exportDir") and shows it in Finder."""
    try:
        cfg = load_config()
        codes = {c for c, _ in available_languages()}
        if lang is not None and lang not in codes:
            raise RuntimeError(f"unknown language '{lang}' (available: {', '.join(sorted(codes))})")
        t = I18n(lang or resolve_language(cfg))
        days = export_days()
        if not days:
            raise RuntimeError("no daily data yet")
        folder = os.path.expanduser(str(cfg.get("exportDir") or "~/Downloads"))
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"deye-production-{datetime.date.today().isoformat()}"
                            + (f"-{lang}" if lang else "") + ".xlsx")
        write_xlsx(path, build_export(days, t))
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    print(path)
    if cfg.get("exportReveal", True):
        try:
            subprocess.run(["/usr/bin/open", "-R", path], timeout=10)
        except Exception:
            pass
    return 0


# ---------------------------------------------------------------- entry points

def check():
    """Used by the installer: force a fresh login and list stations."""
    try:
        cfg = load_config()
        if os.path.exists(TOKEN_FILE):
            os.remove(TOKEN_FILE)
        print(json.dumps({"ok": True, "stations": list_stations(cfg)}))
        return 0
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 1


def dump_device():
    """Print every data point the inverter reports."""
    cfg = load_config()
    serials, d = find_inverters(cfg)
    if not serials:
        print("No inverter found. Raw station/device response:")
        print(json.dumps(d, indent=2, ensure_ascii=False))
        return 1
    r = api_call(cfg, "/device/latest", {"deviceList": serials[:10]})
    devices = r.get("deviceDataList") or []
    if not devices:
        print(json.dumps(r, indent=2, ensure_ascii=False))
        return 1
    for dev in devices:
        print(f"# inverter {dev.get('deviceSn')}")
        for item in dev.get("dataList") or []:
            print(f"{item.get('key')}\t{item.get('value')}\t{item.get('unit') or ''}")
    return 0


def collect(cfg):
    """
    dataSource "device" (default): one /device/latest request gives the summary and
    all details. Falls back to /station/latest if device data is unusable.
    dataSource "station": station summary every run, device details at most every
    detailsRefreshSeconds.
    """
    source = str(cfg.get("dataSource") or "device").lower()
    if source == "device":
        try:
            dev = fetch_device(cfg)
            return summary_from_device(dev), dev
        except ConfigError:
            raise
        except ApiError as e:
            if e.transient:          # rate limited / server down: no second call, show cache
                raise
        except Exception:
            pass
    summary = summary_from_station(fetch_station(cfg))
    dev = cached_device()
    if cfg.get("showDetails", True):
        ttl = float(cfg.get("detailsRefreshSeconds", 120))
        if not dev or time.time() - dev.get("_fetched", 0) >= ttl:
            try:
                dev = fetch_device(cfg)
            except Exception:
                pass
    return summary, dev


def fresh_cache(cfg):
    """Last summary if it is too recent to fetch again (manual refresh, menu setting
    changes), else None. Keeps the effective interval at or above minFetchSeconds."""
    try:
        min_age = float(cfg.get("minFetchSeconds", MIN_FETCH_SECONDS))
        iv = current_interval()
        if iv:                       # never skip a scheduled run of a short interval
            min_age = min(min_age, 0.8 * interval_seconds(iv))
        age = time.time() - os.path.getmtime(LAST_FILE)
        if min_age <= 0 or not 0 <= age < min_age:
            return None
        last = read_json(LAST_FILE)
        return last if "source" in last else None
    except Exception:
        return None


def run():
    try:
        cfg = load_config()
    except ConfigError:
        render_not_configured(I18n(resolve_language({})))
        return 0

    t = I18n(resolve_language(cfg))
    cached = fresh_cache(cfg)
    if cached:
        render(cached, cfg, t, dev=cached_device())
        return 0
    if not fetch_due(cfg):                    # time-of-day schedule: not due yet, show the cache
        try:
            last = read_json(LAST_FILE)
            if "source" in last:
                render(last, cfg, t, dev=cached_device(),
                       stale_error=read_state().get("error") or None)
                return 0
        except Exception:
            pass
    try:
        summary, dev = collect(cfg)
        write_private(LAST_FILE, summary)
        write_state()
        for extra in (update_pv_split, update_daily):
            try:
                extra(cfg, dev)
            except Exception:
                pass                              # optional extras: never break the menu
        render(summary, cfg, t, dev=dev)
    except ConfigError:
        render_not_configured(t)
    except Exception as e:
        write_state(str(e))
        try:
            last = read_json(LAST_FILE)
            if "source" not in last:              # v1.0-1.2 stored the raw station response
                last = summary_from_station(last)
            render(last, cfg, t, dev=cached_device(), stale_error=str(e))
        except Exception:
            render_error(cfg, t, str(e))
    return 0


def main():
    args = sys.argv[1:]
    if args[:1] == ["--check"]:
        return check()
    if args[:1] == ["--set-language"] and len(args) > 1:
        return set_language(args[1])
    if args[:1] == ["--set-icons"] and len(args) > 2:
        return set_icons(args[1], args[2])
    if args[:1] == ["--set-interval"] and len(args) > 1:
        return set_interval(args[1])
    if args[:1] == ["--set-schedule"] and len(args) > 2:
        return set_schedule(args[1], args[2].lower())
    if args[:1] == ["--export-excel"]:
        return export_excel(args[1].lower() if len(args) > 1 else None)
    if args[:1] == ["--refresh-now"]:
        return refresh_now()
    if args[:1] == ["--dump-device"]:
        try:
            return dump_device()
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
    if args[:1] in (["--version"], ["-v"]):
        print(VERSION)
        return 0
    return run()


if __name__ == "__main__":
    sys.exit(main())
