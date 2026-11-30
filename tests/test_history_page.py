import subprocess
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd

import main as M
from brief import bias as B
from brief import history_page as H
from brief import leadup as L
from brief import prices as P
from brief import publish as PUB
from brief.config import load_settings


def test_daily_levels_returns_5_completed_days_with_sessions():
    # Build 6 weekday NY trading days (Mon-Fri Nov 16..20, then Mon Nov 23)
    bars = []
    vals = []
    for day_offset, day_num in enumerate((16, 17, 18, 19, 20, 23)):
        day_start = pd.Timestamp(f"2026-11-{day_num} 00:00", tz="America/New_York").tz_convert("UTC")
        day_idx = pd.date_range(day_start, periods=204, freq="5min")
        for idx_i, ts in enumerate(day_idx):
            bars.append(ts)
            vals.append(4000.0 + day_offset * 10.0 + (idx_i % 20))

    series = pd.Series(vals, index=pd.DatetimeIndex(bars))
    levels = P.daily_levels(series, days=5)
    assert len(levels) == 5
    # Newest completed day first (Nov 20, since Nov 21 is current incomplete day)
    assert levels[0]["date"] == "2026-11-20"
    assert levels[-1]["date"] == "2026-11-16"
    for row in levels:
        assert row["high"] >= row["low"]
        assert row["london_h"] is not None and row["london_l"] is not None
        assert row["ny_h"] is not None and row["ny_l"] is not None


def test_score_release_computes_1h_follow_through_and_log_persists(tmp_path, monkeypatch):
    monkeypatch.setattr(L, "LOG_FILE", tmp_path / "release_log.json")
    t0 = datetime(2026, 11, 20, 13, 30, tzinfo=timezone.utc)
    idx = pd.date_range(t0 - timedelta(minutes=15), t0 + timedelta(minutes=75), freq="5min", tz="UTC")
    # 15m after t0: gold +0.5%, 60m after t0: gold -0.3% (reversal)
    gold_vals = []
    zn_vals = []
    for ts in idx:
        if ts < t0:
            gold_vals.append(4000.0)
            zn_vals.append(110.0)
        elif ts < t0 + timedelta(minutes=30):
            gold_vals.append(4020.0)
            zn_vals.append(109.7)
        else:
            gold_vals.append(3988.0)
            zn_vals.append(110.2)
    series = {
        "gold": pd.Series(gold_vals, index=idx),
        "us30": pd.Series(gold_vals, index=idx),
        "us100": pd.Series(gold_vals, index=idx),
        "treasury_10y": pd.Series(zn_vals, index=idx),
    }
    rel = {
        "time": t0,
        "headline": "CPI m/m",
        "window_min": 15,
        "weight": 1.5,
        "impact": "High",
        "lead_only": False,
        "events": [{"title": "CPI m/m", "forecast": "0.3%", "previous": "0.2%", "actual": "0.4%"}],
    }
    scored = B.score_release(rel, series, t0 + timedelta(minutes=75))
    assert scored["gold_pct"] is not None and scored["gold_pct"] > 0.4
    assert scored["gold_1h_pct"] is not None and scored["gold_1h_pct"] < -0.2

    rows = L.update_log([scored], t0 + timedelta(minutes=80), persist=True)
    assert len(rows) == 1
    assert rows[0]["actual"] == "0.4%"
    assert rows[0]["forecast"] == "0.3%"
    assert rows[0]["previous"] == "0.2%"
    assert rows[0]["gold_1h_pct"] == scored["gold_1h_pct"]


def test_history_page_renders_levels_releases_and_nav(tmp_path, monkeypatch):
    monkeypatch.setattr(M, "DASHBOARD_FILE", tmp_path / "dashboard.html")
    monkeypatch.setattr(M, "HISTORY_PAGE_FILE", tmp_path / "history.html")
    monkeypatch.setattr(M, "LEVELS_PAGE_FILE", tmp_path / "levels.html")
    settings = load_settings()
    brief, dash_html = M.run_cycle(settings, demo=True, memory={})
    hist_html = brief["history_html"]

    assert 'href="history.html"' in dash_html
    assert 'href="levels.html"' in dash_html
    assert 'href="dashboard.html"' in hist_html
    assert 'href="levels.html"' in hist_html
    assert "ISM Services PMI" in hist_html
    assert "Bullish" in hist_html or "Bearish" in hist_html
    assert "PDH / PDL" not in hist_html

    # Hosted mode links to index.html and shows Reversed badge when 1h flips
    brief["hosted"] = True
    brief["release_log"].append({
        "time": datetime(2026, 11, 20, 13, 30, tzinfo=timezone.utc),
        "headline": "Core CPI m/m",
        "impact": "High",
        "lead_only": False,
        "hawk": 1.2,
        "verdict": "Hawkish surprise",
        "actual": "0.4%",
        "forecast": "0.3%",
        "previous": "0.3%",
        "gold_pct": -0.55,
        "gold_1h_pct": 0.25,
        "us30_pct": -0.40,
        "us30_1h_pct": -0.60,
        "us100_pct": -0.70,
        "us100_1h_pct": -0.90,
        "discrepancy": "",
    })
    hosted_hist = H.render(brief)
    assert 'href="index.html"' in hosted_hist
    assert "Reversed" in hosted_hist


def test_publish_includes_history_html_without_state(tmp_path, monkeypatch):
    remote_dir = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote_dir)], check=True, capture_output=True)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setattr(PUB, "DATA_DIR", data_dir)
    monkeypatch.setenv("MB_PUBLISH_REMOTE", str(remote_dir))

    PUB.publish("<html>live</html>", 2000, "Test pub", history_html="<html>hist</html>")
    r = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", "gh-pages"],
        cwd=remote_dir, capture_output=True, text=True, check=True,
    )
    assert sorted(r.stdout.strip().splitlines()) == [".nojekyll", "history.html", "index.html", "meta.json"]


def test_history_dedupe_extract_cluster_pre24_and_sweep(tmp_path, monkeypatch):
    import json

    log_file = tmp_path / "release_log.json"
    monkeypatch.setattr(L, "LOG_FILE", log_file)

    # Seed legacy log containing duplicate 9:14/9:15 ADP rows + data dict with actual/forecast missing at top level
    t_lead = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)
    t_rel = datetime(2026, 11, 25, 13, 30, tzinfo=timezone.utc)
    log_file.write_text(json.dumps([
        {"time": "2026-11-10T13:14:00+00:00", "headline": "ADP Weekly Employment Change", "hawk": 0.1, "verdict": "In line"},
        {"time": "2026-11-10T13:15:00+00:00", "headline": "ADP Weekly Employment Change", "hawk": -0.05, "verdict": "In line"},
        {"time": "2026-11-23T13:30:00+00:00", "headline": "JOLTS Job Openings", "hawk": 0.7, "verdict": "Leaned hawkish"},
        {"time": t_lead.isoformat(), "headline": "ISM Services PMI", "hawk": 0.9, "verdict": "Hawkish surprise"},
        {
            "time": t_rel.isoformat(),
            "headline": "Core PCE Price Index m/m",
            "hawk": -0.08,
            "verdict": "In line, little reaction",
            "actual": "",
            "forecast": "",
            "previous": "0.3%",
            "gold_pct": -0.85,
            "gold_1h_pct": -1.15,
            "gold_pre24h_pct": -1.80,
            "data": {
                "Core PCE Price Index m/m": {"z": 0.0, "text": "0.3% vs 0.3% forecast"},
                "Prelim GDP q/q": {"z": 2.0, "text": "4.3% vs 3.5% forecast"},
            },
        },
    ]), encoding="utf-8")

    loaded = L.load_log()
    assert len(loaded) == 4  # 9:14 & 9:15 ADP merged into one
    pce = next(r for r in loaded if r["headline"] == "Core PCE Price Index m/m")
    assert pce["actual"] == "0.3%"
    assert pce["forecast"] == "0.3%"

    cl = L.cluster_score_72h(loaded, t_rel)
    assert cl["hawkish"] == 2 and cl["dovish"] == 0 and cl["label"] == "2H / 0D"

    brief = {
        "tz": ZoneInfo("Asia/Manila"),
        "now": datetime(2026, 11, 25, 16, 0, tzinfo=timezone.utc),
        "hosted": True,
        "problems": [],
        "release_log": loaded,
    }
    html = H.render(brief)
    assert "Pre-24h Gold" in html
    assert "72h Cluster" in html
    assert "-1.80%" in html
    assert "2H / 0D" in html
    assert "Sweep" in html
    assert "Co-release: Prelim GDP q/q 4.3% vs 3.5% forecast" in html


def test_history_page_renders_this_week_schedule_and_major_badges():
    ph = ZoneInfo("Asia/Manila")
    # Monday Nov 30, 2026 22:00 PHT
    now = datetime(2026, 11, 30, 22, 0, tzinfo=ph)
    t_old = datetime(2026, 11, 16, 13, 30, tzinfo=timezone.utc)
    t_ism = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)  # Tue Dec 1 11:00 PM PHT
    t_nfp = datetime(2026, 12, 4, 13, 30, tzinfo=timezone.utc)  # Fri Dec 4 9:30 PM PHT

    brief = {
        "tz": ph,
        "now": now,
        "hosted": True,
        "problems": [],
        "releases": [
            {
                "time": t_old, "headline": "Old Print", "others": [], "impact": "High",
                "lead_only": False, "top_tier": True, "status": "done", "verdict": "In line",
                "hawk": 0.0, "gold_pct": 0.1, "us30_pct": 0.1, "us100_pct": 0.1,
                "events": [{"title": "Old Print", "forecast": "1.0%", "previous": "0.9%", "actual": "1.0%"}],
            },
            {
                "time": t_ism, "headline": "ISM Manufacturing PMI", "others": ["ISM Manufacturing Prices"],
                "impact": "High", "lead_only": False, "top_tier": True, "status": "upcoming",
                "events": [{"title": "ISM Manufacturing PMI", "forecast": "49.5", "previous": "48.8"}],
            },
            {
                "time": t_nfp, "headline": "Non-Farm Employment Change",
                "others": ["Average Hourly Earnings m/m", "Unemployment Rate"],
                "impact": "High", "lead_only": False, "top_tier": True, "status": "upcoming",
                "events": [{"title": "Non-Farm Employment Change", "forecast": "185K", "previous": "170K"}],
            },
        ],
        "release_log": [
            {
                "time": t_old, "headline": "Old Print", "impact": "High", "lead_only": False,
                "hawk": 0.0, "verdict": "In line", "actual": "1.0%", "forecast": "1.0%", "previous": "0.9%",
                "gold_pct": 0.1, "gold_1h_pct": 0.1, "us30_pct": 0.1, "us30_1h_pct": 0.1,
                "us100_pct": 0.1, "us100_1h_pct": 0.1, "discrepancy": "",
            }
        ],
    }

    html = H.render(brief)
    wk_start = html.index('id="week-table"')
    wk_end = html.index('id="rel-table"')
    wk_chunk = html[wk_start:wk_end]

    assert "This week's US releases" in html
    assert "Non-Farm Employment Change" in wk_chunk
    assert "ISM Manufacturing PMI" in wk_chunk
    assert "Average Hourly Earnings m/m, Unemployment Rate" in wk_chunk
    assert "Major" in wk_chunk
    assert "Upcoming" in wk_chunk
    assert "185K" in wk_chunk
    assert "Old Print" not in wk_chunk
    assert "Old Print" in html[wk_end:]
    assert 'id="rel-week"' in html
    assert 'id="wk-high"' in html

    # Sunday Nov 29 PHT still previews the upcoming Nov 30 - Dec 6 week
    brief["now"] = datetime(2026, 11, 29, 20, 0, tzinfo=ph)
    sun_html = H.render(brief)
    assert "Nov 30" in sun_html
    assert "Non-Farm Employment Change" in sun_html
