#!/usr/bin/env python3
"""Bahn-Push: prüft Nahverkehrs-Verbindungen (Semesterticket), bewertet sie
nach Fahrzeit + Umstiegen und sendet die beste per Push (ntfy).
Datenquelle: Transitous (api.transitous.org, MOTIS 2). Nur Standardbibliothek."""
import json, os, sys, urllib.request, urllib.parse
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

API = "https://api.transitous.org/api"
UA = "Bahn-Push/1.1 (+https://github.com/Zadeu/Bahn)"
TZ = ZoneInfo("Europe/Berlin")
BASE = Path(__file__).parent
STATE_FILE = BASE / "state.json"
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
MODE_MAP = {"regional": "REGIONAL_RAIL", "regionalExp": "REGIONAL_FAST_RAIL",
            "regionalExpress": "REGIONAL_FAST_RAIL", "suburban": "SUBURBAN",
            "subway": "SUBWAY", "tram": "TRAM", "bus": "BUS"}
STREET = ("WALK", "BIKE", "CAR", "RENTAL", "ODM", "FLEX", "SCOOTER")
FORBIDDEN = {"HIGHSPEED_RAIL", "LONG_DISTANCE", "NIGHT_RAIL", "AIRPLANE", "COACH"}


def get(path, params):
    url = f"{API}{path}?{urllib.parse.urlencode(params, doseq=True)}"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.load(r)


def station(name):
    res = get("/v1/geocode", {"text": name, "type": "STOP", "language": "de"})
    if not res:
        raise RuntimeError(f"Haltestelle nicht gefunden: {name}")
    print(f"  {name} -> {res[0].get('name')} ({res[0]['id']})")
    return res[0]["id"]


def parse(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def evaluate(itin, penalty):
    legs = [l for l in itin.get("legs", []) if not l.get("mode", "").startswith(STREET)]
    if not legs or any(l.get("cancelled") for l in legs):
        return None
    if any(l.get("mode") in FORBIDDEN for l in legs):
        return None
    dep = parse(legs[0]["startTime"]).astimezone(TZ)
    arr = parse(legs[-1]["endTime"]).astimezone(TZ)
    last = legs[-1]
    delay = 0
    if last.get("scheduledEndTime"):
        delay = int((parse(last["endTime"]) - parse(last["scheduledEndTime"])).total_seconds() / 60)
    minutes = int((arr - dep).total_seconds() / 60)
    transfers = len(legs) - 1
    lines = " > ".join(l.get("displayName") or l.get("routeShortName") or l.get("mode", "?")
                       for l in legs)
    return {"dep": dep, "arr": arr, "min": minutes, "transfers": transfers,
            "delay": delay, "lines": lines, "score": minutes + penalty * transfers,
            "platform": (legs[0].get("from") or {}).get("track")}


def diagnose(params, raw):
    """Hilft bei 0 Treffern: zeigt, was der Dienst ohne Verkehrsmittel-Filter liefert."""
    for it in raw[:3]:
        print("  verworfen:", it.get("startTime"), "->", it.get("endTime"),
              [(l.get("mode"), l.get("displayName"), l.get("cancelled"))
               for l in it.get("legs", [])])
    if not raw:
        try:
            p = dict(params, transitModes="TRANSIT")
            alt = get("/v5/plan", p).get("itineraries", [])
            print(f"  Kontrolle ohne Filter: {len(alt)} Ergebnisse")
            for it in alt[:3]:
                print("   ", [(l.get("mode"), l.get("displayName"))
                              for l in it.get("legs", [])])
        except Exception as e:
            print("  Kontrolle fehlgeschlagen:", repr(e))


def in_window(s, now):
    if DAYS[now.weekday()] not in s["tage"]:
        return False
    return s["von_uhrzeit"] <= now.strftime("%H:%M") <= s["bis_uhrzeit"]


def push(topic, title, msg, prio="default", actions=None):
    headers = {"Title": title, "Priority": prio, "Tags": "train"}
    if actions:
        headers["Actions"] = actions
    req = urllib.request.Request(
        f"https://ntfy.sh/{topic}", data=msg.encode("utf-8"), headers=headers)
    urllib.request.urlopen(req, timeout=30).close()


def handle_question(s, state, topic, now, modes, force):
    """Fragt per Push mit Ja/Nein-Buttons; bei 'Nein' kommen spätere Verbindungen."""
    name, today = s["name"], now.date().isoformat()
    qk, ak, tk, fk = name + "_frage", name + "_antwort", name + "_ts", name + "_fp"
    reply = f"https://ntfy.sh/{topic}-antwort"
    if force or state.get(qk) != today:
        actions = (f"http, Ja, {reply}, method=POST, body=ja, clear=true; "
                   f"http, Nein, {reply}, method=POST, body=nein, clear=true")
        push(topic, "Rueckfrage Hinfahrt", s["frage"], "high", actions)
        state.update({qk: today, ak: "", tk: int(now.timestamp()), fk: ""})
        print("  Rückfrage gesendet")
        return
    if state.get(ak) not in ("ja", "nein"):  # Antwort abholen
        url = f"{reply}/json?poll=1&since={state.get(tk, int(now.timestamp()) - 3600)}"
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            lines = [json.loads(l) for l in r.read().decode().splitlines() if l.strip()]
        answers = [m.get("message", "").strip().lower() for m in lines
                   if m.get("event") == "message"]
        if answers:
            state[ak] = answers[-1]
        print(f"  Antwort: {state.get(ak) or 'noch keine'}")
    if state.get(ak) != "nein":
        return
    params = {"fromPlace": station(s["von"]), "toPlace": station(s["nach"]),
              "numItineraries": 16, "transitModes": ",".join(modes),
              "detailedTransfers": "false", "time": now.isoformat()}
    cands = [e for e in (evaluate(i, 0) for i in get("/v5/plan", params).get("itineraries", []))
             if e and e["dep"] >= now.replace(second=0)]
    if s.get("ankunft_nach"):  # nur Verbindungen, die nach dieser Zeit ankommen
        h, m = map(int, s["ankunft_nach"].split(":"))
        after = now.replace(hour=h, minute=m, second=0, microsecond=0)
        cands = [e for e in cands if e["arr"] > after]
    cands.sort(key=lambda e: e["dep"])
    nxt = cands[:s.get("anzahl", 4)]
    if not nxt:
        return
    fp = "|".join(f'{e["dep"]:%H:%M}{e["delay"]}{e["lines"]}' for e in nxt[:2])
    if state.get(fk) == fp:
        return
    rows = [f'{e["dep"]:%H:%M} → {e["arr"]:%H:%M}'
            + (f' +{e["delay"]}' if e["delay"] > 0 else "") + f' ({e["lines"]})' for e in nxt]
    push(topic, f'{s["von"]} - {s["nach"]}', "Spätere Verbindungen:\n" + "\n".join(rows),
         "high")
    state[fk] = fp


def main():
    force = "--force" in sys.argv
    cfg = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    topic = os.environ.get("NTFY_TOPIC") or cfg["ntfy_topic"]
    now = datetime.now(TZ).replace(microsecond=0)
    modes = [MODE_MAP[p] for p in cfg["erlaubte_produkte"] if p in MODE_MAP]
    errors = 0

    for s in cfg["strecken"]:
        if not force and not in_window(s, now):
            continue
        print(f'Strecke: {s["name"]}')
        try:
            if s.get("frage"):
                handle_question(s, state, topic, now, modes, force)
                continue
            params = {"fromPlace": station(s["von"]), "toPlace": station(s["nach"]),
                      "numItineraries": cfg["ergebnisse"], "transitModes": ",".join(modes),
                      "detailedTransfers": "false"}

            def today_at(hhmm):
                h, m = map(int, hhmm.split(":"))
                return now.replace(hour=h, minute=m, second=0, microsecond=0)

            # frühestmögliche Abfahrt: Config-Zeit, nie vor "jetzt"
            earliest = now
            for key in ("fruehestens_ab", "abfahrt_ab"):
                if s.get(key):
                    earliest = max(now, today_at(s[key]))
            target = limit = None
            if s.get("ankunft_um"):
                target = today_at(s["ankunft_um"])
                if force and target < now:  # Testlauf: nächste Gelegenheit
                    target += timedelta(days=1)
                    earliest = now
                limit = target + timedelta(minutes=s.get("toleranz_min", 0))
                params["time"] = limit.isoformat()
                params["arriveBy"] = "true"
            else:
                params["time"] = earliest.isoformat()
            data = get("/v5/plan", params)
            evals = list(filter(None, (evaluate(i, cfg["umstieg_strafe_min"])
                                       for i in data.get("itineraries", []))))
            n_all = len(evals)
            evals = [e for e in evals if e["dep"] >= earliest.replace(second=0)]
            print(f"  ab {earliest:%H:%M}: {len(evals)} von {n_all} auswertbaren Verbindungen")
            if limit:
                evals = [e for e in evals if e["arr"] <= limit]
            earliest_arrival = s.get("ziel") == "frueheste_ankunft"
            for e in evals:
                e["late"] = max(0, int((e["arr"] - target).total_seconds() / 60)) if target else 0
                base = int((e["arr"] - earliest).total_seconds() / 60) if earliest_arrival else e["min"]
                e["score"] = base + cfg["umstieg_strafe_min"] * e["transfers"]
            # pünktliche Verbindungen zuerst, dann bester Score, dann spätere Abfahrt
            ranked = sorted(evals, key=lambda e: (e["late"] > 0, e["score"], -e["dep"].timestamp()))
            raw = data.get("itineraries", [])
            print(f"  {len(raw)} Rohergebnisse, {len(ranked)} passende Verbindungen")
            if not ranked:
                diagnose(params, raw)
                continue
            if s.get("anzeige") == "abfahrten":
                # Abfahrtsliste: die nächsten Verbindungen nach Abfahrtszeit
                warn = today_at(s["warnen_nach"]) if s.get("warnen_nach") else None
                if s.get("ankunft_max"):  # nur Verbindungen, die bis dahin ankommen
                    lim = today_at(s["ankunft_max"])
                    dlim = today_at(s["abfahrt_bis"]) if s.get("abfahrt_bis") else None
                    # passt, wenn rechtzeitig angekommen ODER noch rechtzeitig abgefahren
                    ranked = [e for e in ranked
                              if e["arr"] <= lim or (dlim and e["dep"] <= dlim)]
                nxt = sorted(ranked, key=lambda e: e["dep"])[:s.get("anzahl", 4)]
                if not nxt:
                    continue
                rows = []
                for e in nxt:
                    d = f' +{e["delay"]}' if e["delay"] > 0 else ""
                    w = " ⚠" if warn and e["arr"] > warn else ""
                    rows.append(f'{e["dep"]:%H:%M} → {e["arr"]:%H:%M}{d}{w} ({e["lines"]})')
                fp = "|".join(f'{e["dep"]:%H:%M}{e["delay"]}{e["lines"]}' for e in nxt[:2])
                if state.get(s["name"]) == fp and not force:
                    continue
                note = f'\n⚠ = Ankunft nach {warn:%H:%M}' if warn and any("⚠" in r for r in rows) else ""
                push(topic, f'{s["von"]} - {s["nach"]}', "\n".join(rows) + note,
                     "high" if any(e["delay"] >= 10 for e in nxt[:2]) else "default")
                state[s["name"]] = fp
                continue
            best = ranked[0]
            extra = ""
            if s.get("zusatz_ziel"):  # z. B. nächste Abfahrten zum Hbf
                zp = dict(params, toPlace=station(s["zusatz_ziel"]),
                          numItineraries=8, time=earliest.isoformat())
                zp.pop("arriveBy", None)
                zr = [e for e in (evaluate(i, 0) for i in get("/v5/plan", zp).get("itineraries", []))
                      if e and e["dep"] >= earliest.replace(second=0)]
                zr.sort(key=lambda e: e["dep"])
                rows = []
                for e in zr[:3]:
                    d = f' +{e["delay"]}' if e["delay"] > 0 else ""
                    rows.append(f'{e["dep"]:%H:%M} → {e["arr"]:%H:%M}{d} ({e["lines"]})')
                if rows:
                    extra = f'\nNächste zum {s["zusatz_ziel"]}:\n' + "\n".join(rows)
            fp = f'{best["dep"].isoformat()}|{best["delay"]}|{best["lines"]}|{extra}'
            if state.get(s["name"]) == fp and not force:
                continue
            late = f' (+{best["delay"]} min)' if best["delay"] > 0 else ""
            if best["late"] > 0:
                late += f' ⚠ {best["late"]} min nach {target:%H:%M}'
            msg = (f'{best["dep"]:%H:%M} → {best["arr"]:%H:%M}{late}\n'
                   f'{best["min"]} min, {best["transfers"]} Umstieg(e)'
                   + (f', Gleis {best["platform"]}' if best["platform"] else "")
                   + f'\n{best["lines"]}')
            if len(ranked) > 1:
                a = ranked[1]
                msg += f'\nAlternative: {a["dep"]:%H:%M}, {a["min"]} min, {a["transfers"]} Umst.'
            msg += extra
            push(topic, f'{s["von"]} - {s["nach"]}', msg,
                 "high" if best["delay"] >= 10 else "default")
            state[s["name"]] = fp
        except Exception as e:  # Netzwerk/API-Fehler sollen den Zeitplan nicht stoppen
            errors += 1
            print(f"  FEHLER: {e!r}")
    STATE_FILE.write_text(json.dumps(state))
    if errors and force:
        sys.exit(1)


if __name__ == "__main__":
    main()
                
