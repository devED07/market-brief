"""The bias engine. Plain rules, so you can always see why it says what it says.

Six drivers feed each instrument, each turned into signed points:

1. US data this week: for every big USD release, how did 10Y T-note futures
   and the dollar move in the 15 min after it (30-45 min for the Fed)?
   T-notes down + dollar up = the market read it as hawkish. Older releases
   count less (half weight after 3 days).
2. Dollar and yields over the last 24h.
3. Risk mood from the VIX (level and change).
4. Headline tone from keyword tags.
5. Geopolitical tension: conflict news vs its 30-day normal (GDELT, see geo.py).
6. The instrument's own price trend (24h, 4h, and against its 5-day average).

Hawkish / USD-up pressure is bearish for gold, US30 and US100.
Risk-off is bullish for gold (safe haven) and bearish for the indices, except when
gold is falling along with stocks: then it's selling everything, and fear
isn't counted for gold.
Score runs from -10 (strongly bearish) to +10 (strongly bullish).
"""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .prices import pct, price_at
from .util import NEW_YORK, short_title

ZN_BIG = 0.25        # % move in 10Y T-note futures that counts as a big reaction
DXY_BIG = 0.35       # % move in the dollar index that counts as big
HALF_LIFE_H = 72     # a release's influence halves every 3 days
YAHOO_DELAY_MIN = 12 # futures on Yahoo lag ~10 min, so wait before scoring

_TOP_TIER_KEYS = (
    "non-farm", "cpi", "federal funds", "fomc", "pce", "average hourly earnings",
    "unemployment rate", "advance gdp", "retail sales", "ppi", "ism manufacturing",
    "ism services", "powell", "jolts",
)


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def _fmt_pct(x: float | None, digits: int = 2) -> str:
    return "n/a" if x is None else f"{x:+.{digits}f}%"


def _infer_weight(headline: str) -> float:
    low = (headline or "").lower()
    if "adp" not in low and any(k in low for k in _TOP_TIER_KEYS):
        return 1.5
    return 1.0


# ---------------------------------------------------------------- releases

def score_release(rel: dict, series: dict, now: datetime) -> dict:
    t = rel["time"]
    end = t + timedelta(minutes=rel["window_min"])
    out = dict(rel)
    out.update({"status": "upcoming", "hawk": None, "verdict": "", "zn_pct": None,
                "dxy_pct": None, "gold_pct": None, "us30_pct": None, "us100_pct": None,
                "gold_1h_pct": None, "us30_1h_pct": None, "us100_1h_pct": None,
                "gold_pre24h_pct": None})

    if rel.get("all_day"):
        out["status"] = "all_day"
        return out
    if t > now:
        return out
    if now < end + timedelta(minutes=YAHOO_DELAY_MIN):
        out["status"] = "waiting"
        out["verdict"] = "Reading the reaction"
        return out

    out["status"] = "done"
    moves = {}
    for key in ("treasury_10y", "dollar", "gold", "us30", "us100"):
        s = series.get(key)
        moves[key] = pct(price_at(s, t), price_at(s, end)) if s is not None else None
    out["zn_pct"], out["dxy_pct"] = moves["treasury_10y"], moves["dollar"]
    out["gold_pct"], out["us30_pct"], out["us100_pct"] = moves["gold"], moves["us30"], moves["us100"]
    gs = series.get("gold")
    if gs is not None:
        out["gold_pre24h_pct"] = pct(price_at(gs, t - timedelta(hours=24), max_gap_min=72 * 60), price_at(gs, t))
    if now >= t + timedelta(minutes=60 + YAHOO_DELAY_MIN):
        t_1h = t + timedelta(minutes=60)
        for key in ("gold", "us30", "us100"):
            s = series.get(key)
            out[f"{key}_1h_pct"] = pct(price_at(s, t), price_at(s, t_1h)) if s is not None else None

    parts = []
    if out["zn_pct"] is not None:
        parts.append(-out["zn_pct"] / ZN_BIG)
    if out["dxy_pct"] is not None:
        parts.append(out["dxy_pct"] / DXY_BIG)
    if not parts:
        out["verdict"] = "No price data for that window"
        return out

    hawk = clamp(sum(parts) / len(parts), -2.0, 2.0)
    out["hawk"] = hawk
    if hawk >= 1.0:
        out["verdict"] = "Hawkish surprise"
    elif hawk >= 0.3:
        out["verdict"] = "Leaned hawkish"
    elif hawk <= -1.0:
        out["verdict"] = "Dovish surprise"
    elif hawk <= -0.3:
        out["verdict"] = "Leaned dovish"
    else:
        out["verdict"] = "In line, little reaction"
    return out


def apply_fred_fallback(releases: list[dict]) -> None:
    """Use FRED's official surprise when market reaction bars are missing, and
    flag releases where the initial reaction ran opposite the official print."""
    for rel in releases:
        if rel.get("status") != "done":
            continue
        data = rel.get("data") or {}
        if not data:
            continue
        fred_z = clamp(sum(d["z"] for d in data.values()) / len(data), -2.0, 2.0)
        if rel.get("hawk") is None:
            rel["hawk"] = fred_z
            if fred_z >= 1.0:
                rel["verdict"] = "Hawkish surprise (FRED)"
            elif fred_z >= 0.3:
                rel["verdict"] = "Leaned hawkish (FRED)"
            elif fred_z <= -1.0:
                rel["verdict"] = "Dovish surprise (FRED)"
            elif fred_z <= -0.3:
                rel["verdict"] = "Leaned dovish (FRED)"
            else:
                rel["verdict"] = "In line (FRED)"
        elif rel["hawk"] * fred_z < -0.5 and abs(rel["hawk"]) >= 0.5 and abs(fred_z) >= 0.5:
            rel["discrepancy"] = "Market went opposite the print"


def data_score(releases: list[dict], now: datetime, log: list[dict] | None = None) -> tuple[float | None, str]:
    merged: dict[str, dict] = {}
    for entry in log or ():
        if entry.get("hawk") is None or entry.get("lead_only"):
            continue
        age_h = (now - entry["time"]).total_seconds() / 3600
        if 0 <= age_h <= 7 * 24:
            merged[entry["time"].isoformat()] = {
                "time": entry["time"],
                "headline": entry.get("headline", ""),
                "hawk": entry["hawk"],
                "verdict": entry.get("verdict", ""),
                "weight": entry.get("weight") if entry.get("weight") is not None else _infer_weight(entry.get("headline", "")),
            }
    for r in releases:
        if r.get("status") != "done" or r.get("hawk") is None or r.get("lead_only"):
            continue
        age_h = (now - r["time"]).total_seconds() / 3600
        if 0 <= age_h <= 7 * 24:
            merged[r["time"].isoformat()] = r

    total, used, notes = 0.0, 0, []
    for r in merged.values():
        age_h = (now - r["time"]).total_seconds() / 3600
        contrib = r["hawk"] * r["weight"] * 0.5 ** (age_h / HALF_LIFE_H)
        total += contrib
        used += 1
        notes.append((abs(contrib), r))
    if not used:
        return None, "No big US releases scored yet this week"
    notes.sort(key=lambda n: -n[0])
    lead = notes[0][1]
    scored = f"{used} release{'s' if used != 1 else ''} scored"
    detail = f"{scored}. Biggest: {short_title(lead['headline'])}, {lead['verdict'].lower()}"
    return clamp(total, -2.0, 2.0), detail


_short = short_title


# ---------------------------------------------------------------- market context

def _stale_tag(snap: dict, market_open: bool, threshold_min: int) -> str:
    if not market_open:
        return ""
    stale = snap.get("stale_min", 0)
    if stale >= threshold_min:
        return f" (stale {stale // 60}h)"
    return ""


def trend_score(snaps: dict, market_open: bool = True) -> tuple[float | None, str]:
    parts, bits = [], []
    dx_snap = snaps.get("dollar", {})
    zn_snap = snaps.get("treasury_10y", {})
    dx = dx_snap.get("chg_24h")
    zn = zn_snap.get("chg_24h")
    if dx is not None:
        parts.append(clamp(dx / 0.5, -1.5, 1.5))
        bits.append(f"dollar {_fmt_pct(dx)}{_stale_tag(dx_snap, market_open, 180)}")
    if zn is not None:
        parts.append(clamp(-zn / 0.3, -1.5, 1.5))
        if abs(zn) < 0.05:
            y_txt = "yields flat"
        else:
            y_txt = "yields rising" if zn < 0 else "yields falling"
        bits.append(y_txt + _stale_tag(zn_snap, market_open, 180))
    if not parts:
        return None, "No dollar or yield data"
    return sum(parts) / len(parts), ", ".join(bits) + " (24h)"


def risk_score(snaps: dict, market_open: bool = True) -> tuple[float | None, str]:
    v = snaps.get("vix")
    if not v:
        return None, "No VIX data"
    level, chg = v["last"], v.get("chg_24h")
    stale_min = v.get("stale_min", 0)
    chg_term = clamp((chg or 0) / 10, -1.0, 1.0)
    if market_open and stale_min >= 360:
        chg_term *= 0.5
    score = chg_term
    if level >= 25:
        score += 0.75
    elif level >= 20:
        score += 0.35
    elif level <= 14:
        score -= 0.3
    mood = "nervous" if score > 0.4 else "calm" if score < -0.2 else "steady"
    detail = f"VIX {level:.1f}"
    if chg is not None:
        detail += f", {chg:+.0f}% in 24h"
    if market_open and stale_min >= 360:
        detail += f" (stale {stale_min // 60}h)"
    return clamp(score, -1.5, 1.5), f"{detail}; mood {mood}"


# How big a move counts as one full point of trend (%), per instrument.
TREND_SCALE = {
    "gold": {"chg_24h": 1.5, "chg_4h": 0.6, "vs_5d": 2.0},
    "us30": {"chg_24h": 1.0, "chg_4h": 0.4, "vs_5d": 1.5},
    "us100": {"chg_24h": 1.3, "chg_4h": 0.5, "vs_5d": 2.0},
}


def price_trend(key: str, snaps: dict) -> tuple[float | None, str]:
    """The instrument's own direction: last 24h, last 4h, and where it sits
    against its 5-day average. Roughly -1.5 (falling hard) to +1.5."""
    s = snaps.get(key)
    if not s:
        return None, "No price data"
    parts = []
    for field, w in (("chg_24h", 0.4), ("chg_4h", 0.3), ("vs_5d", 0.3)):
        v = s.get(field)
        if v is not None:
            parts.append((w, clamp(v / TREND_SCALE[key][field], -1.5, 1.5)))
    if not parts:
        return None, "Not enough price history"
    score = sum(w * x for w, x in parts) / sum(w for w, _ in parts)
    bits = []
    for field, label in (("chg_24h", "24h"), ("chg_4h", "4h")):
        if s.get(field) is not None:
            bits.append(f"{s[field]:+.1f}% in {label}")
    v5 = s.get("vs_5d")
    if v5 is not None:
        bits.append("above its 5-day average" if v5 > 0.15 else
                    "below its 5-day average" if v5 < -0.15 else "near its 5-day average")
    return score, ", ".join(bits)


def gold_risk(r: float, detail: str, snaps: dict) -> tuple[float, str]:
    """Fear only counts as safe-haven buying if gold is actually holding up.
    When gold falls along with stocks, traders are selling everything."""
    if r < 0.2:  # calm or barely moving: nothing to second-guess
        return r * 1.5, detail
    g = snaps.get("gold", {}).get("chg_24h")
    u = snaps.get("us30", {}).get("chg_24h")
    n = snaps.get("us100", {}).get("chg_24h")
    stocks_down = (u is not None and u < 0) or (n is not None and n < 0)
    if g is None:
        return r * 1.5, detail
    if g <= -0.5 and stocks_down:
        return 0.0, detail + ". Gold fell with stocks, so it's selling everything, not safe-haven buying"
    if g < -0.2:
        return r * 0.75, detail + ". Gold is slipping, so only half counts"
    return r * 1.5, detail


def equity_dy_points(t: float, detail: str, r: float, snaps: dict, mult: float, key: str) -> tuple[float, str]:
    """When VIX is nervous and stocks are falling while yields drop, lower
    yields reflect flight-to-safety rather than a bullish tailwind for stocks."""
    drop_cut = -0.5 if key == "us30" else -0.7
    eq_chg = snaps.get(key, {}).get("chg_24h")
    if t < -0.2 and r >= 0.4 and eq_chg is not None and eq_chg <= drop_cut:
        return 0.0, detail + ". Yields falling on flight to safety, not counted as bullish for stocks"
    return -t * mult, detail


# ---------------------------------------------------------------- instruments

def _label(score: float) -> tuple[str, str]:
    a = abs(score)
    if a < 1.5:
        return "No clear lean", "flat"
    side = "bullish" if score > 0 else "bearish"
    tone = "bull" if score > 0 else "bear"
    if a < 4:
        return f"Leaning {side}", tone
    if a < 7:
        return side.capitalize(), tone
    return f"Strongly {side}", tone


def _instrument(name: str, drivers: list[dict], trend: dict) -> dict:
    drivers = drivers + [trend]
    raw = sum(d["points"] for d in drivers)
    score = clamp(raw, -10.0, 10.0)
    label, tone = _label(score)

    # Do the news and data point one way while price goes the other?
    fundamentals = sum(d["points"] for d in drivers if d is not trend)
    warning = ""
    if abs(fundamentals) >= 1.5 and abs(trend["points"]) >= 0.8 and fundamentals * trend["points"] < 0:
        side = "bullish" if fundamentals > 0 else "bearish"
        move = "falling" if trend["points"] < 0 else "rising"
        warning = (f"Price disagrees. The data and news lean {side}, but {name} has been {move} "
                   f"({trend['detail']}). Let price confirm before leaning on this.")
    strong = [d for d in drivers if abs(d["points"]) >= 0.5]
    signs = {1 if d["points"] > 0 else -1 for d in strong}
    if not signs:
        agreement = "Nothing is pushing hard either way"
    elif len(strong) == 1:
        agreement = f"Mostly one driver: {strong[0]['name'].lower()}"
    elif len(signs) == 1:
        agreement = "Drivers agree"
    else:
        agreement = "Drivers are mixed, lower conviction"
    return {"score": score, "raw_score": raw, "clamped": abs(raw) > 10.0,
            "label": label, "tone": tone, "drivers": drivers,
            "agreement": agreement, "warning": warning}


def build(releases: list[dict], snaps: dict, headline_tone: dict, now: datetime,
          geo: tuple[float | None, str] = (None, "No geopolitical data this time"),
          log: list[dict] | None = None, market_open: bool = True) -> dict:
    d_score, d_detail = data_score(releases, now, log=log)
    t_score, t_detail = trend_score(snaps, market_open=market_open)
    r_score, r_detail = risk_score(snaps, market_open=market_open)
    h = headline_tone
    c = h["count"]
    h_detail = (f"{c['hawkish']} hawkish, {c['dovish']} dovish, "
                f"{c['risk-off']} risk-off, {c['risk-on']} risk-on")

    d, t, r = d_score or 0.0, t_score or 0.0, r_score or 0.0
    g_trend, g_trend_detail = price_trend("gold", snaps)
    u_trend, u_trend_detail = price_trend("us30", snaps)
    n_trend, n_trend_detail = price_trend("us100", snaps)
    g_risk, g_risk_detail = gold_risk(r, r_detail, snaps)
    u_dy, u_dy_detail = equity_dy_points(t, t_detail, r, snaps, 1.5, "us30")
    n_dy, n_dy_detail = equity_dy_points(t, t_detail, r, snaps, 1.8, "us100")
    geo_s, geo_detail = geo
    gs = geo_s or 0.0

    gold = _instrument("gold", [
        {"name": "US data this week", "points": -d * 2.0, "detail": d_detail},
        {"name": "Dollar and yields", "points": -t * 2.0, "detail": t_detail},
        {"name": "Risk mood", "points": g_risk, "detail": g_risk_detail},
        {"name": "Headlines", "points": -h["rates"] * 1.0 + h["risk"] * 1.0, "detail": h_detail},
        {"name": "Geopolitics", "points": gs * 1.5, "detail": geo_detail},
    ], {"name": "Price trend", "points": (g_trend or 0.0) * 2.0, "detail": g_trend_detail})
    us30 = _instrument("US30", [
        {"name": "US data this week", "points": -d * 1.5, "detail": d_detail},
        {"name": "Dollar and yields", "points": u_dy, "detail": u_dy_detail},
        {"name": "Risk mood", "points": -r * 2.5, "detail": r_detail},
        {"name": "Headlines", "points": -h["rates"] * 0.8 - h["risk"] * 1.2, "detail": h_detail},
        {"name": "Geopolitics", "points": -gs * 1.0, "detail": geo_detail},
    ], {"name": "Price trend", "points": (u_trend or 0.0) * 2.0, "detail": u_trend_detail})
    # US100 is the most rate-sensitive of the three: growth stocks are worth
    # less when yields rise, so data and yields count a little more than for US30.
    us100 = _instrument("US100", [
        {"name": "US data this week", "points": -d * 1.8, "detail": d_detail},
        {"name": "Dollar and yields", "points": n_dy, "detail": n_dy_detail},
        {"name": "Risk mood", "points": -r * 2.5, "detail": r_detail},
        {"name": "Headlines", "points": -h["rates"] * 1.0 - h["risk"] * 1.2, "detail": h_detail},
        {"name": "Geopolitics", "points": -gs * 1.0, "detail": geo_detail},
    ], {"name": "Price trend", "points": (n_trend or 0.0) * 2.0, "detail": n_trend_detail})
    return {"gold": gold, "us30": us30, "us100": us100,
            "components": {"data": d_score, "trend": t_score, "risk": r_score,
                           "headline_rates": h["rates"], "headline_risk": h["risk"],
                           "geo": geo_s}}


# ---------------------------------------------------------------- timing

def _easter_date(year: int) -> date:
    """Gregorian Easter Sunday (Anonymous Gregorian algorithm)."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _observed_holiday(target: date) -> date:
    if target.weekday() == 5:
        return target - timedelta(days=1)
    if target.weekday() == 6:
        return target + timedelta(days=1)
    return target


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (n - 1) * 7)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    next_m = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    last = next_m - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _is_cme_holiday(d: date) -> str:
    if d == _observed_holiday(date(d.year, 1, 1)) or d == _observed_holiday(date(d.year + 1, 1, 1)):
        return "New Year's Day"
    if d == _easter_date(d.year) - timedelta(days=2):
        return "Good Friday"
    if d == _observed_holiday(date(d.year, 12, 25)):
        return "Christmas Day"
    return ""


def _is_cme_early_close(d: date) -> str:
    if d.weekday() >= 5:
        return ""
    if d == _nth_weekday(d.year, 1, 0, 3):
        return "Martin Luther King Jr. Day"
    if d == _nth_weekday(d.year, 2, 0, 3):
        return "Presidents' Day"
    if d == _last_weekday(d.year, 5, 0):
        return "Memorial Day"
    if d == _observed_holiday(date(d.year, 6, 19)):
        return "Juneteenth"
    if d == _observed_holiday(date(d.year, 7, 4)):
        return "Independence Day"
    if d == _nth_weekday(d.year, 9, 0, 1):
        return "Labor Day"
    thanksgiving = _nth_weekday(d.year, 11, 3, 4)
    if d == thanksgiving:
        return "Thanksgiving Day"
    if d == thanksgiving + timedelta(days=1):
        return "Day after Thanksgiving"
    if (d.month, d.day) == (12, 24) and not _is_cme_holiday(d):
        return "Christmas Eve"
    return ""


def market_status(now: datetime, local_tz) -> dict:
    """Gold, Dow and Nasdaq futures trade Sun 6pm to Fri 5pm New York time, with a
    one-hour break each day at 5pm New York and closures on CME holidays/early closes."""
    ny = now.astimezone(NEW_YORK)
    wd = ny.weekday()  # Monday = 0
    weekend = wd == 5 or (wd == 4 and ny.hour >= 17) or (wd == 6 and ny.hour < 18)
    if weekend:
        days_to_sunday = (6 - wd) % 7
        reopen = (ny + timedelta(days=days_to_sunday)).replace(hour=18, minute=0, second=0, microsecond=0)
        return {"open": False, "reason": "weekend", "holiday_name": "", "reopen": reopen.astimezone(local_tz)}
    holiday_name = _is_cme_holiday(ny.date())
    if holiday_name and (wd == 4 or ny.hour < 18):
        if wd == 4:
            reopen = (ny + timedelta(days=2)).replace(hour=18, minute=0, second=0, microsecond=0)
        else:
            reopen = ny.replace(hour=18, minute=0, second=0, microsecond=0)
        return {"open": False, "reason": "holiday", "holiday_name": holiday_name,
                "reopen": reopen.astimezone(local_tz)}
    early_name = _is_cme_early_close(ny.date())
    if early_name and ((ny.hour == 13 and ny.minute >= 15) or 14 <= ny.hour < 18):
        if wd == 4:
            reopen = (ny + timedelta(days=2)).replace(hour=18, minute=0, second=0, microsecond=0)
        else:
            reopen = ny.replace(hour=18, minute=0, second=0, microsecond=0)
        return {"open": False, "reason": "early close", "holiday_name": early_name,
                "reopen": reopen.astimezone(local_tz)}
    daily_break = ny.hour == 17
    if daily_break:
        reopen = ny.replace(hour=18, minute=0, second=0, microsecond=0)
        return {"open": False, "reason": "daily break", "holiday_name": "", "reopen": reopen.astimezone(local_tz)}
    return {"open": True, "reason": "", "holiday_name": "", "reopen": None}


def sessions_for_night(now: datetime, local_tz, market: dict | None = None) -> dict:
    """A 24h window in your time zone (6am to 6am) with the main sessions.
    Over the weekend it shows the first trading day after the reopen."""
    title = "Your trading day, 6am to 6am"
    if market and market.get("reason") in ("weekend", "holiday") and market.get("reopen"):
        now = market["reopen"] + timedelta(hours=1)
        title = f"{now.astimezone(local_tz):%A}'s trading day, 6am to 6am"
    local_now = now.astimezone(local_tz)
    start_day = local_now.date() if local_now.hour >= 6 else (local_now - timedelta(days=1)).date()
    win_start = datetime(start_day.year, start_day.month, start_day.day, 6, tzinfo=local_tz)
    win_end = win_start + timedelta(hours=24)

    lon_tz = ZoneInfo("Europe/London")
    asia_segs = []
    for offset in (-1, 0, 1, 2):
        day = (win_start.astimezone(NEW_YORK) + timedelta(days=offset)).date()
        if day.weekday() >= 5:
            continue
        prev_d = day - timedelta(days=1)
        o = datetime(prev_d.year, prev_d.month, prev_d.day, 18, 0, tzinfo=NEW_YORK).astimezone(local_tz)
        c = datetime(day.year, day.month, day.day, 8, 30, tzinfo=lon_tz).astimezone(local_tz)
        if c > win_start and o < win_end:
            asia_segs.append((max(o, win_start), min(c, win_end)))
    rows = []
    if asia_segs:
        rows.append({"name": "Asia", "open": asia_segs[0][0], "close": asia_segs[0][1], "segments": asia_segs})

    defs = [
        ("London", "Europe/London", (8, 30), (16, 30)),
        ("New York", "America/New_York", (9, 30), (16, 0)),
    ]
    for name, tzname, (oh, om), (ch, cm) in defs:
        tz = ZoneInfo(tzname)
        segs = []
        for offset in (-1, 0, 1):
            day = (win_start.astimezone(tz) + timedelta(days=offset)).date()
            if day.weekday() >= 5:
                continue
            o = datetime(day.year, day.month, day.day, oh, om, tzinfo=tz).astimezone(local_tz)
            c = datetime(day.year, day.month, day.day, ch, cm, tzinfo=tz).astimezone(local_tz)
            if c <= win_start or o >= win_end:
                continue
            segs.append((max(o, win_start), min(c, win_end)))
        if segs:
            rows.append({
                "name": name,
                "open": segs[0][0],
                "close": segs[0][1],
                "segments": segs,
            })
    return {"start": win_start, "end": win_end, "sessions": rows, "title": title}
