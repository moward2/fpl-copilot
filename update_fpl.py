#!/usr/bin/env python3
"""Read-only weekly FPL data updater for FPL Strategy Co-Pilot."""

import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

BASE_URL = "https://fantasy.premierleague.com/api"
HEADERS = {"User-Agent": "FPL-Personal-CoPilot/1.0 (+read-only)"}
POS_MAP = {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}
MAX_ML_SAMPLE = 20


def fetch_json(path: str, delay_sec: float = 0.8):
    url = f"{BASE_URL}/{path}"
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if delay_sec > 0:
        time.sleep(delay_sec)
    return data


def to_float(val, default=0.0):
    try:
        return float(val) if val not in (None, "") else default
    except (TypeError, ValueError):
        return default


def resolve_status_pct(el: dict) -> int:
    chance = el.get("chance_of_playing_next_round")
    raw_status = el.get("status", "a")
    if chance is not None:
        return max(0, min(100, int(chance)))
    if raw_status in ("i", "s", "u"):
        return 0
    if raw_status == "d":
        return 50
    return 100


def estimate_dc_pts_per_90(el: dict, pos: str):
    if pos == "GK":
        return 0.0
    raw_dc = el.get("defensive_contribution_per_90")
    if raw_dc in (None, ""):
        return ""
    threshold = 10.0 if pos == "DEF" else 12.0
    return round(min(2.0, (to_float(raw_dc) / threshold) * 2.0), 2)


def estimate_free_transfers(history_data: dict) -> int:
    chip_events = {c["event"]: c["name"] for c in history_data.get("chips", [])}
    rows = sorted(history_data.get("current", []), key=lambda r: r["event"])
    if not rows:
        return 1
    fts = 1
    for row in rows:
        gw = row["event"]
        if gw == 1:
            continue
        if chip_events.get(gw) in ("wildcard", "freehit"):
            fts = max(0, min(5, fts))
        else:
            used = int(row.get("event_transfers", 0))
            fts = min(5, max(0, fts - used) + 1)
    return fts


def build_six_gw_fixtures(fixtures: list, team_map: dict, start_gw: int) -> dict:
    by_team_gw = {}
    for fx in fixtures:
        gw = fx.get("event")
        if gw is None or gw < start_gw or gw >= start_gw + 6:
            continue
        th, ta = fx["team_h"], fx["team_a"]
        by_team_gw.setdefault((th, gw), []).append(
            (f"{team_map[ta]} (H)", int(fx.get("team_h_difficulty", 3)))
        )
        by_team_gw.setdefault((ta, gw), []).append(
            (f"{team_map[th]} (A)", int(fx.get("team_a_difficulty", 3)))
        )

    out = {}
    for tid, short_name in team_map.items():
        seq = []
        for offset in range(6):
            gw = start_gw + offset
            games = by_team_gw.get((tid, gw), [])
            if not games:
                seq.append({"opp": "BGW", "fdr": 3, "type": "BGW"})
            elif len(games) == 1:
                seq.append({"opp": games[0][0], "fdr": games[0][1], "type": "STD"})
            else:
                labels = " + ".join(g[0] for g in games)
                avg_fdr = round(sum(g[1] for g in games) / len(games))
                seq.append({"opp": labels, "fdr": avg_fdr, "type": "DGW"})
        out[short_name] = seq
    return out


def build_chips(history_data: dict) -> list:
    used_h1, used_h2 = {}, {}
    for c in history_data.get("chips", []):
        if c["event"] <= 19:
            used_h1[c["name"]] = c["event"]
        else:
            used_h2[c["name"]] = c["event"]

    defs = [
        ("bb1", 1, "Bench Boost 1", "bboost", 18, "Use before GW19 deadline"),
        ("wc1", 1, "Wildcard 1", "wildcard", 18, "Use before GW19 deadline"),
        ("tc1", 1, "Triple Captain 1", "3xc", 18, "Use before GW19 deadline"),
        ("fh1", 1, "Free Hit 1", "freehit", 19, "Expires at GW19 deadline"),
        ("wc2", 2, "Wildcard 2", "wildcard", 28, "Plan around DGW swing"),
        ("fh2", 2, "Free Hit 2", "freehit", 29, "Target major Blank GW"),
        ("bb2", 2, "Bench Boost 2", "bboost", 33, "Target biggest Double GW"),
        ("tc2", 2, "Triple Captain 2", "3xc", 36, "Late-season double"),
    ]
    result = []
    for cid, half, label, api_key, default_gw, default_note in defs:
        bucket = used_h1 if half == 1 else used_h2
        if api_key in bucket:
            gw_played = bucket[api_key]
            result.append({
                "id": cid, "half": half, "name": label,
                "status": "Used", "targetGw": gw_played,
                "note": f"Played GW{gw_played}",
            })
        else:
            result.append({
                "id": cid, "half": half, "name": label,
                "status": "Available", "targetGw": default_gw,
                "note": default_note,
            })
    return result


def compute_mini_league_eo(league_id: str, picks_gw: int) -> tuple[dict, str]:
    standings = fetch_json(f"leagues-classic/{league_id}/standings/")
    league_name = standings.get("league", {}).get("name", "Mini-League")
    entries = standings.get("standings", {}).get("results", [])[:MAX_ML_SAMPLE]
    if not entries:
        return {}, ""

    totals = {}
    sampled = 0
    for row in entries:
        entry_id = row.get("entry")
        if not entry_id:
            continue
        try:
            p_data = fetch_json(f"entry/{entry_id}/event/{picks_gw}/picks/", delay_sec=0.5)
        except (urllib.error.URLError, TimeoutError):
            continue
        sampled += 1
        for pk in p_data.get("picks", []):
            eid = pk["element"]
            totals[eid] = totals.get(eid, 0) + int(pk.get("multiplier", 0))

    if sampled == 0:
        return {}, ""
    eo_map = {eid: round((mult / sampled) * 100.0, 1) for eid, mult in totals.items()}
    return eo_map, f"{league_name} (top {sampled} teams, GW{picks_gw} picks)"


def main():
    team_id = os.environ.get("FPL_TEAM_ID", "").strip()
    if not team_id.isdigit():
        raise SystemExit("ERROR: Set FPL_TEAM_ID to your numeric FPL entry ID.")
    mini_league_id = os.environ.get("FPL_MINI_LEAGUE_ID", "").strip()

    print("Fetching bootstrap-static and fixtures...")
    bootstrap = fetch_json("bootstrap-static/")
    all_fixtures = fetch_json("fixtures/")

    events = bootstrap["events"]
    curr_ev = next((e for e in events if e.get("is_current")), None)
    next_ev = next((e for e in events if e.get("is_next")), None)
    finished = [e for e in events if e.get("finished")]
    gw19_ev = next((e for e in events if e["id"] == 19), None)

    picks_gw = curr_ev["id"] if curr_ev else (finished[-1]["id"] if finished else 1)
    start_gw = next_ev["id"] if next_ev else min(38, picks_gw + 1)
    next_deadline_iso = next_ev["deadline_time"] if next_ev else None
    gw19_expiry_iso = gw19_ev["deadline_time"] if gw19_ev else "2027-01-02T13:30:00Z"

    team_map = {t["id"]: t["short_name"] for t in bootstrap["teams"]}
    el_map = {e["id"]: e for e in bootstrap["elements"]}

    print(f"Fetching entry {team_id} (GW{picks_gw} picks & history)...")
    entry = fetch_json(f"entry/{team_id}/")
    history = fetch_json(f"entry/{team_id}/history/")
    picks_data = fetch_json(f"entry/{team_id}/event/{picks_gw}/picks/")

    ml_eo_map, ml_eo_source = {}, ""
    if mini_league_id.isdigit():
        print(f"Fetching mini-league {mini_league_id} EO%...")
        ml_eo_map, ml_eo_source = compute_mini_league_eo(mini_league_id, picks_gw)

    players = []
    captain_id = None
    vice_captain_id = None
    for pk in picks_data["picks"]:
        eid = pk["element"]
        el = el_map[eid]
        pos = POS_MAP[el["element_type"]]
        position_slot = pk["position"]
        starter = position_slot <= 11
        bench_order = 0 if (starter or position_slot == 12) else (position_slot - 12)
        pid = f"p{eid}"

        if pk.get("is_captain"):
            captain_id = pid
        if pk.get("is_vice_captain"):
            vice_captain_id = pid

        mins = to_float(el.get("minutes"))
        xg = round(to_float(el.get("expected_goals_per_90")), 2) if mins > 0 else ""
        xa = round(to_float(el.get("expected_assists_per_90")), 2) if mins > 0 else ""

        players.append({
            "id": pid,
            "name": el["web_name"],
            "club": team_map[el["team"]],
            "pos": pos,
            "price": round(el["now_cost"] / 10.0, 1),
            "xg": xg,
            "xa": xa,
            "dc": estimate_dc_pts_per_90(el, pos) if mins > 0 else "",
            "nailed": 100 if mins >= 90 else 80,
            "status": resolve_status_pct(el),
            "globalEo": round(to_float(el.get("selected_by_percent")), 1),
            "mlEo": ml_eo_map.get(eid, ""),
            "starter": starter,
            "benchOrder": bench_order,
            "note": el.get("news") or f"Updated from GW{picks_gw} public feed",
        })

    eh = picks_data.get("entry_history", {})
    raw_leagues = entry.get("leagues", {}).get("classic", [])
    mini_leagues = [
        {
            "name": lg["name"],
            "rank": f"#{lg['entry_rank']:,}" if lg.get("entry_rank") else "—",
            "note": "Invitational" if lg.get("league_type") == "x" else "General",
        }
        for lg in raw_leagues[:10]
    ]

    payload = {
        "updatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "picksGw": picks_gw,
        "startGw": start_gw,
        "nextDeadlineIso": next_deadline_iso,
        "gw19ExpiryIso": gw19_expiry_iso,
        "teamName": entry.get("name", "My FPL Team"),
        "bank": round(entry.get("last_deadline_bank", eh.get("bank", 0)) / 10.0, 1),
        "squadValue": round(entry.get("last_deadline_value", eh.get("value", 1000)) / 10.0, 1),
        "freeTransfers": estimate_free_transfers(history),
        "captainId": captain_id,
        "viceCaptainId": vice_captain_id,
        "players": players,
        "fixtures": build_six_gw_fixtures(all_fixtures, team_map, start_gw),
        "chips": build_chips(history),
        "meta": {
            "overallPoints": entry.get("summary_overall_points"),
            "overallRank": entry.get("summary_overall_rank"),
            "gwPoints": entry.get("summary_event_points", eh.get("points")),
            "totalPlayers": bootstrap.get("total_players"),
            "miniLeagues": mini_leagues,
            "mlEoSource": ml_eo_source,
        },
    }

    with open("fpl_data.json", "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
    print(f"Wrote fpl_data.json (GW{picks_gw} picks -> planning GW{start_gw}–GW{start_gw + 5}).")


if __name__ == "__main__":
    main()
