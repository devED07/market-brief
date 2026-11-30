"""Market Brief: gold, US30 and US100 bias dashboard.

Start it with "Start Market Brief.bat" (Windows) or start_mac.command (Mac).
Leave the window open while you trade. Close it or press Ctrl+C to stop.

Options:
  --once         run one update and stop
  --demo         build the dashboard from made-up data (for a quick look)
  --no-browser   don't open the dashboard in your browser
  --hosted       GitHub mode: publish to GitHub Pages instead of a local file
                 (the workflow in .github/workflows uses this)
"""

import argparse
import json
import os
import sys
import time
import traceback
import webbrowser
from datetime import datetime, timedelta, timezone

from brief import bias as B
from brief import calendar_feed as C
from brief import dashboard as D
from brief import fred as F
from brief import geo as G
from brief import history_page as H
from brief import leadup as L
from brief import levels_page as LVL
from brief import news as N
from brief import prices as P
from brief import telegram as T
from brief.config import DASHBOARD_FILE, DATA_DIR, HISTORY_PAGE_FILE, LEVELS_PAGE_FILE, load_settings
from brief.util import atomic_write_json, atomic_write_text, fmt_time

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

SCORE_HISTORY_FILE = DATA_DIR / "score_history.json"
_hm = fmt_time


def next_run_time(now: datetime, settings, releases: list[dict]) -> datetime:
    """Regular slots on the clock (xx:02 and xx:32 for a 30-min refresh), plus
    extra runs before big releases and right after their reaction is readable."""
    step = settings.refresh_minutes
    minutes_today = now.hour * 60 + now.minute
    slot = (minutes_today // step + 1) * step + 2
    base = now.replace(hour=0, minute=0, second=0, microsecond=0)
    candidates = [base + timedelta(minutes=slot)]
    if candidates[0] <= now:
        candidates[0] += timedelta(minutes=step)

    for r in releases:
        if r["impact"] != "High" or r.get("all_day") or r.get("lead_only"):
            continue
        for t in (r["time"] - timedelta(minutes=61),
                  r["time"] - timedelta(minutes=16),
                  r["time"] + timedelta(minutes=r["window_min"] + B.YAHOO_DELAY_MIN + 1)):
            if t > now + timedelta(seconds=30):
                candidates.append(t)
    return min(candidates)


# Hosted mode: stay on around big releases so the 15-minute heads-up and the
# reaction score don't depend on GitHub's schedule, which can run late.
STAY_BEFORE_MIN = 45
MAX_JOB_MIN = 115


def update_score_history(bias: dict, now: datetime, persist: bool = True) -> list[dict]:
    """Maintain a rolling 48-hour log of instrument bias scores for sparklines."""
    now_ms = int(now.timestamp() * 1000)
    cutoff_ms = now_ms - 48 * 3600 * 1000
    rows: list[dict] = []
    if persist:
        try:
            loaded = json.loads(SCORE_HISTORY_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                rows = [r for r in loaded if isinstance(r, dict) and r.get("t", 0) >= cutoff_ms]
        except Exception:
            rows = []
    rows.sort(key=lambda r: r["t"])
    if not rows or (now_ms - rows[-1]["t"]) >= 5 * 60 * 1000:
        rows.append({
            "t": now_ms,
            "gold": round(bias["gold"]["score"], 2),
            "us30": round(bias["us30"]["score"], 2),
            "us100": round(bias["us100"]["score"], 2),
        })
    if persist:
        atomic_write_json(SCORE_HISTORY_FILE, rows)
    return rows


def _cadence_minutes(settings) -> int:
    raw = os.environ.get("UPDATE_CADENCE_MIN", "").strip()
    if raw.isdigit() and int(raw) >= 5:
        return int(raw)
    return settings.refresh_minutes


def run_cycle(settings, demo: bool, memory: dict, hosted: bool = False) -> tuple[dict, str]:
    tz = settings.tz
    symbols = {"gold": settings.gold, "us30": settings.us30, "us100": settings.us100, "dollar": settings.dollar,
               "treasury_10y": settings.treasury_10y, "vix": settings.vix}
    problems: list[str] = []
    clock_offset_ms = 0

    if demo:
        from brief import demo as DM
        now, rows, series, headlines = DM.build()
        for h in headlines:
            h["tags"] = N._tag(h["title"])
        snaps = {k: P.snapshot(s, now) for k, s in series.items()}
        clock_offset_ms = int((now - datetime.now(timezone.utc)).total_seconds() * 1000)
        geo_summary = {"ratio": 1.3, "level": "elevated", "time": now.isoformat()}
        market = {"open": True, "reason": "", "holiday_name": "", "reopen": None}
    else:
        now = datetime.now(timezone.utc)
        market = B.market_status(now, tz)
        rows, _fresh, note = C.load_raw()
        if note:
            problems.append(note)

        oanda_symbols = {"gold": settings.oanda_gold, "us30": settings.oanda_us30, "us100": settings.oanda_us100}
        td_symbols = {"gold": settings.twelvedata_gold, "us30": settings.twelvedata_us30, "us100": settings.twelvedata_us100}
        series, snaps, price_problems = P.fetch_all(
            symbols, now,
            oanda_key=settings.oanda_api_key,
            oanda_env=settings.oanda_env,
            oanda_symbols=oanda_symbols,
            twelvedata_key=settings.twelvedata_api_key,
            twelvedata_symbols=td_symbols,
        )
        cached_snaps = P.load_snaps_cache(now, weekend=market.get("reason") in ("weekend", "holiday"))
        for key in symbols:
            if key not in snaps:
                if key in memory.get("snaps", {}):
                    if key in memory.get("series", {}):
                        series[key] = memory["series"][key]
                    snaps[key] = memory["snaps"][key]
                elif key in cached_snaps:
                    snaps[key] = cached_snaps[key]
        for key in ("gold", "us30", "us100"):
            src = snaps.get(key, {}).get("source")
            if src == "oanda" and oanda_symbols.get(key):
                symbols[key] = oanda_symbols[key]
            elif src == "twelvedata" and td_symbols.get(key):
                symbols[key] = td_symbols[key]
        problems.extend(price_problems)
        memory.setdefault("series", {}).update(series)
        memory.setdefault("snaps", {}).update(snaps)
        P.save_snaps_cache(snaps, now)

        headlines, news_problems = N.recent_cache(now), []
        if not headlines:
            headlines, news_problems = N.fetch_headlines(now)
            if headlines:
                N.save_cache(headlines, now)
            else:
                headlines = N.load_cache(now)
        geo_summary, geo_problem = G.fetch(now)
        if geo_problem:
            problems.append(geo_problem)
        if news_problems and len(news_problems) == len(N.QUERIES):
            problems.append("Google News didn't respond")
            if hosted:
                for p in news_problems:
                    print(f"  ! {p}")

    releases = [B.score_release(r, series, now) for r in C.group_releases(C.usd_events(rows))]
    # Real numbers from FRED, where it has them (needs the free key).
    fred_key = "" if demo else F.api_key(settings)
    extras = []
    if demo:
        F.attach(releases, now, "", persist=False, fixed=DM.ACTUALS)
        extras.append(dict(DM.GASOLINE, time=now - timedelta(days=2)))
    else:
        fred_client = F._Fred(fred_key) if fred_key else None
        fred_problem = F.attach(releases, now, fred_key, fred=fred_client)
        if fred_problem:
            problems.append(fred_problem)
        gas = F.gasoline_lead(now, fred_key, fred=fred_client)
        if gas:
            extras.append(gas)
    B.apply_fred_fallback(releases)
    log = L.update_log(releases, now, persist=not demo, series=None if demo else series)
    leadups = L.build(releases, log, now, extras)
    upcoming_high = [r for r in releases if r["status"] == "upcoming" and r["impact"] == "High"]

    bias = B.build(
        releases, snaps, N.tone(headlines, now=now), now,
        geo=G.score(geo_summary), log=log, market_open=market["open"],
    )
    history = DM.demo_history(now, bias) if demo else update_score_history(bias, now, persist=True)

    brief = {
        "now": now,
        "tz": tz,
        "symbols": symbols,
        "releases": releases,
        "release_log": log,
        "next_release": upcoming_high[0] if upcoming_high else None,
        "snaps": snaps,
        "headlines": headlines,
        "bias": bias,
        "history": history,
        "geo": geo_summary,
        "market": market,
        "night": B.sessions_for_night(now, tz, market),
        "leadups": leadups,
        "problems": problems,
        "next_update": next_run_time(now, settings, releases),
        "cadence_min": _cadence_minutes(settings),
        "demo": demo,
        "hosted": hosted,
        "clock_offset_ms": clock_offset_ms,
    }
    html = D.render(brief)
    history_html = H.render(brief)
    levels_html = LVL.render(brief)
    brief["history_html"] = history_html
    brief["levels_html"] = levels_html
    if not hosted:
        atomic_write_text(DASHBOARD_FILE, html)
        atomic_write_text(HISTORY_PAGE_FILE, history_html)
        atomic_write_text(LEVELS_PAGE_FILE, levels_html)

    if not demo:
        err = T.process(settings, brief, now)
        if err:
            print(f"  ! {err}")
    return brief, html


def print_summary(brief: dict, tz) -> None:
    g, u, n = brief["bias"]["gold"], brief["bias"]["us30"], brief["bias"]["us100"]
    print(f"[{_hm(brief['now'], tz)}] Gold: {g['label']} ({g['score']:+.1f})   "
          f"US30: {u['label']} ({u['score']:+.1f})   US100: {n['label']} ({n['score']:+.1f})")
    nxt = brief["next_release"]
    if nxt:
        print(f"           Next big release: {nxt['headline']} at "
              f"{nxt['time'].astimezone(tz).strftime('%a')} {_hm(nxt['time'], tz)}")
    geo = brief.get("geo")
    if geo:
        print(f"           Geopolitical tension: {geo['level']} ({geo['ratio']:.2f}x normal)")
    for p in brief["problems"]:
        print(f"  ! {p}")


def _stay_until(releases: list[dict], now: datetime) -> datetime | None:
    """If a high-impact release is close or still being read, returns the
    time its reaction will have been scored."""
    ends = []
    for r in releases:
        if r["impact"] != "High" or r["status"] not in ("upcoming", "waiting"):
            continue
        if r["time"] - now <= timedelta(minutes=STAY_BEFORE_MIN):
            ends.append(r["time"] + timedelta(minutes=r["window_min"] + B.YAHOO_DELAY_MIN + 2))
    return max(ends) if ends else None


def run_hosted(settings) -> None:
    from brief import publish as PUB

    tz = settings.tz
    print("Market Brief, GitHub mode")
    print(PUB.restore_state())

    # Weekends: markets are shut, so a fresh update every 3 hours is plenty.
    now = datetime.now(timezone.utc)
    if B.market_status(now, tz)["reason"] == "weekend":
        try:
            last = json.loads((DATA_DIR / "last_meta.json").read_text(encoding="utf-8"))["generated"] / 1000
            age_min = (now.timestamp() - last) / 60
            if age_min < 170:
                print(f"Markets are closed and the last update is {age_min:.0f} min old. Skipping this one.")
                return
        except Exception:
            pass
    if settings.telegram_enabled:
        print("Telegram alerts are on.")
    memory: dict = {}
    started = datetime.now(timezone.utc)
    cycle_idx = 0
    last_until: datetime | None = None
    while True:
        try:
            brief, html = run_cycle(settings, False, memory, hosted=True)
            print_summary(brief, tz)
            PUB.publish(html, int(brief["now"].timestamp() * 1000),
                        f"Update {brief['now']:%Y-%m-%d %H:%M} UTC",
                        history_html=brief.get("history_html"),
                        levels_html=brief.get("levels_html"))
            print("           Published to GitHub Pages.")
            now = datetime.now(timezone.utc)
            last_until = _stay_until(brief["releases"], now)
            nxt = next_run_time(now, settings, brief["releases"])
        except Exception as exc:
            if cycle_idx == 0:
                raise
            print(f"  ! Stay-on update failed: {exc}. Retrying in 2 minutes.")
            with open(DATA_DIR / "error.log", "a", encoding="utf-8") as f:
                f.write(f"\n--- {datetime.now()} ---\n{traceback.format_exc()}")
            now = datetime.now(timezone.utc)
            nxt = now + timedelta(minutes=2)

        cycle_idx += 1
        if last_until is None or nxt > last_until or nxt > started + timedelta(minutes=MAX_JOB_MIN):
            break
        print(f"           Big release nearby, staying on. Next update at {_hm(nxt, tz)}\n")
        while datetime.now(timezone.utc) < nxt:
            time.sleep(min(30, max(1, (nxt - datetime.now(timezone.utc)).total_seconds())))


def main() -> None:
    ap = argparse.ArgumentParser(description="Gold, US30 and US100 market brief")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--hosted", action="store_true")
    args = ap.parse_args()

    settings = load_settings()
    tz = settings.tz
    if args.hosted:
        run_hosted(settings)
        return
    print("Market Brief is running.")
    print(f"Dashboard: {DASHBOARD_FILE}")
    print("Leave this window open while you trade. Close it or press Ctrl+C to stop.\n")

    memory: dict = {}
    first = True
    while True:
        try:
            brief, _html = run_cycle(settings, args.demo, memory)
            print_summary(brief, tz)
            nxt = brief["next_update"]
        except Exception as exc:
            print(f"  ! Update failed: {exc}. Trying again in 5 minutes. Details in data/error.log")
            with open(DATA_DIR / "error.log", "a", encoding="utf-8") as f:
                f.write(f"\n--- {datetime.now()} ---\n{traceback.format_exc()}")
            nxt = datetime.now(timezone.utc) + timedelta(minutes=5)

        if first and settings.open_browser and not args.no_browser and DASHBOARD_FILE.exists():
            webbrowser.open(DASHBOARD_FILE.as_uri())
        first = False

        if args.once or args.demo:
            break

        print(f"           Next update at {_hm(nxt, tz)}\n")
        try:
            while datetime.now(timezone.utc) < nxt:
                time.sleep(min(30, max(1, (nxt - datetime.now(timezone.utc)).total_seconds())))
        except KeyboardInterrupt:
            print("\nStopped. See you next session.")
            return


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
