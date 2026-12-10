#!/usr/bin/env python3
"""Prüft Bahnverbindungen, bewertet sie und sendet die beste per Push (ntfy).
Nur Nahverkehr (Semesterticket): ICE/IC/EC werden ausgefiltert.
Nur Python-Standardbibliothek nötig."""
import json, os, sys, urllib.request, urllib.parse
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

API = "https://v6.db.transport.rest"
TZ = ZoneInfo("Europe/Berlin")
BASE = Path(__file__).parent
STATE_FILE = BASE / "state.json"
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def get(path, params):
    url = f"{API}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "bahn-push/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def station_id(name):
    res = get("/locations", {"query": name, "results": 1, "stops": "true",
                             "addresses": "false", "poi": "false"})
    if not res:
        raise SystemExit(f"Haltestelle nicht gefunden: {name}")
    return res[0]["id"]


def parse(ts):
    return datetime.fromisoformat(ts) if ts else None


def evaluate(journey, penalty):
    legs = [l for l in journey["legs"] if not l.get("walking")]
    if not legs or any(l.get("cancelled") for l in legs):
        return None
    dep = parse(legs[0].get("departure") or legs[0]["plannedDeparture"])
    arr = parse(legs[-1].get("arrival") or legs[-1]["plannedArrival"])
    minutes = int((arr - dep).total_seconds() / 60)
    transfers = len(legs) - 1
    delay = int((legs[-1].get("arrivalDelay") or 0) / 60)
    lines = " > ".join(l.get("line", {}).get("name", "?") for l in legs)
    return {"dep": dep, "arr": arr, "min": minutes, "transfers": transfers,
            "delay": delay, "lines": lines,
            "score": minutes + penalty * transfers,
            "platform": legs[0].get("platform") or legs[0].get("plannedPlatform")}


def in_window(s, now):
    if DAYS[now.weekday()] not in s["tage"]:
        return False
    return s["von_uhrzeit"] <= now.strftime("%H:%M") <= s["bis_uhrzeit"]


def push(topic, title, msg, prio="default"):
    req = urllib.request.Request(
        f"https://ntfy.sh/{topic}", data=msg.encode("utf-8"),
        headers={"Title": title, "Priority": prio, "Tags": "train"})
    urllib.request.urlopen(req, timeout=30).close()


def main():
    cfg = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    now = datetime.now(TZ)
    allowed = set(cfg["erlaubte_produkte"])
    products = {p: (p in allowed) for p in
                ["nationalExpress", "national", "regionalExpress", "regional",
                 "suburban", "subway", "tram", "bus", "ferry", "taxi"]}
    # API nutzt "regionalExpress"; Config-Kurzform "regionalExp" wird übersetzt
    products["regionalExpress"] = "regionalExp" in allowed or "regionalExpress" in allowed

    for s in cfg["strecken"]:
        if "--force" not in sys.argv and not in_window(s, now):
            continue
        params = {
            "from": station_id(s["von"]), "to": station_id(s["nach"]),
            "results": cfg["ergebnisse"], "transfers": -1,
            **{k: str(v).lower() for k, v in products.items()}}
        target = None
        if s.get("ankunft_um"):
            h, m = map(int, s["ankunft_um"].split(":"))
            target = now.replace(hour=h, minute=m, second=0, microsecond=0)
            params["arrival"] = target.isoformat()
        else:
            start = now
            if s.get("abfahrt_ab"):
                h, m = map(int, s["abfahrt_ab"].split(":"))
                start = max(now, now.replace(hour=h, minute=m, second=0, microsecond=0))
            params["departure"] = start.isoformat()
        data = get("/journeys", params)
        evals = filter(None, (evaluate(j, cfg["umstieg_strafe_min"])
                              for j in data.get("journeys", [])))
        if target:  # nur Verbindungen, die rechtzeitig ankommen
            evals = (e for e in evals if e["arr"] <= target)
        # bester Score zuerst; bei Gleichstand die spätere Abfahrt
        ranked = sorted(evals, key=lambda e: (e["score"], -e["dep"].timestamp()))
        if not ranked:
            continue
        best = ranked[0]
        fingerprint = f'{best["dep"].isoformat()}|{best["delay"]}|{best["lines"]}'
        if state.get(s["name"]) == fingerprint:
            continue  # nichts Neues
        late = f' (+{best["delay"]} min)' if best["delay"] > 0 else ""
        msg = (f'{best["dep"]:%H:%M} → {best["arr"]:%H:%M}{late}\n'
               f'{best["min"]} min, {best["transfers"]} Umstieg(e)'
               + (f', Gleis {best["platform"]}' if best["platform"] else "")
               + f'\n{best["lines"]}')
        if len(ranked) > 1:
            alt = ranked[1]
            msg += f'\nAlternative: {alt["dep"]:%H:%M}, {alt["min"]} min, {alt["transfers"]} Umst.'
        push(os.environ.get("NTFY_TOPIC") or cfg["ntfy_topic"], f'{s["von"]} - {s["nach"]}', msg,
             "high" if best["delay"] >= 10 else "default")
        state[s["name"]] = fingerprint
    STATE_FILE.write_text(json.dumps(state))


if __name__ == "__main__":
    main()
  
