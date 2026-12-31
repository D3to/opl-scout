#!/usr/bin/env python3
"""
OPL Scout – Daten aktualisieren und statische Seite bauen.

Läuft stündlich als GitHub Action, geht aber auch lokal:

    python3 build.py                       # alle Ligen, Budget 30 min
    python3 build.py --league 8283         # nur eine Liga (Event-ID oder URL)
    python3 build.py --team 11688          # ein Team sofort komplett neu laden
    python3 build.py --export-only         # nur aus dem Cache exportieren, keine Requests
    python3 -m http.server -d _site 8765   # Ergebnis ansehen

Zustand (Cache + zusätzlich hinzugefügte Ligen) liegt in --state (Standard: .state/),
in der GitHub Action ist das der Branch `data`.
"""
import argparse
import calendar
import json
import os
import re
import shutil
import sys
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from html import unescape
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from pathlib import Path

import scout_core as core

HERE = Path(__file__).resolve().parent
NOT_FOUND_RETRY = 24 * 3600   # nicht gefundene Riot-IDs nur 1x täglich erneut probieren


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def league_id(url):
    m = re.search(r"/event/(\d+)", url)
    return m.group(1) if m else re.sub(r"\W+", "-", url)[-40:]


def load_leagues(state):
    base = json.loads((HERE / "config" / "leagues.json").read_text())
    extra_file = state / "leagues.json"
    extra = json.loads(extra_file.read_text()) if extra_file.exists() else []
    seen, out = set(), []
    for lg in base["leagues"] + extra:
        lid = league_id(lg["url"])
        if lid not in seen:
            seen.add(lid)
            out.append({**lg, "id": lid})
    return base, out


def add_league(state, url, name):
    st = core.opl_standings(url, refresh=True)  # prüft, ob die URL lesbar ist
    extra_file = state / "leagues.json"
    extra = json.loads(extra_file.read_text()) if extra_file.exists() else []
    if all(league_id(x["url"]) != league_id(url) for x in extra):
        extra.append({"name": name or st["title"].split(" - ")[-1], "url": url})
        extra_file.write_text(json.dumps(extra, indent=2, ensure_ascii=False))
    log(f"Liga hinzugefügt: {st['title']} ({len(st['teams'])} Teams)")


def stats_key(region, riot_id):
    return f"stats:{region}:{riot_id.lower()}"


def refresh_players(riot_ids, region, deadline, force=False, max_age=50 * 60):
    """Lädt Spieler-Stats, älteste zuerst, bis das Zeitbudget aufgebraucht ist."""
    todo = []
    for rid in dict.fromkeys(riot_ids):           # Reihenfolge behalten, Duplikate raus
        key = stats_key(region, rid)
        age = core.cache.age(key)
        val = core.cache.peek(key) or {}
        limit = NOT_FOUND_RETRY if "nicht gefunden" in (val.get("error") or "") else max_age
        if force or age is None or age > limit:
            todo.append((age if age is not None else float("inf"), rid))
    todo.sort(reverse=True)
    log(f"{len(todo)} von {len(set(riot_ids))} Spielern brauchen ein Update")
    done = errors = 0
    stop = threading.Event()
    with ThreadPoolExecutor(3) as ex:
        pending = set()
        it = iter(todo)
        while True:
            while len(pending) < 3 and time.time() < deadline and not stop.is_set():
                nxt = next(it, None)
                if nxt is None:
                    break
                pending.add(ex.submit(core.player_stats, nxt[1], region, True))
            if not pending:
                break
            fin, pending = wait(pending, return_when=FIRST_COMPLETED)
            for f in fin:
                done += 1
                try:
                    res = f.result()
                except Exception as e:
                    errors += 1
                    log("Fehler:", e)
                    continue
                if res.get("fatal"):
                    log("ABBRUCH:", res.get("error"))
                    stop.set()
                if res.get("error") or res.get("mmr_error") or res.get("matches_error"):
                    errors += 1
                if done % 40 == 0:
                    core.cache.save()
                    log(f"… {done}/{len(todo)} Spieler")
    left = len(todo) - done
    log(f"Spieler aktualisiert: {done} ({errors} ohne Daten), offen: {left}")
    return left


def league_number(lg):
    m = re.search(r"(\d)\.\s*Liga", lg.get("name", "")) or re.search(r"(\d)Liga", lg.get("url", ""))
    return m.group(1) if m else None


def find_brackets(lg):
    """K.-o.-Events (Wildcard, Playoffs, Relegation) dieser Liga im OPL-Menü finden.
    Das Menü der Gruppenphase zeigt nur je Turnier einen Eintrag, die Geschwister-Events
    (z. B. „Wildcardturnier 2. Liga“) stehen im Menü dieses Turniers → eine Ebene tiefer suchen."""
    n = league_number(lg)
    if not n:
        return []
    found, seen = {}, set()
    queue = [e for e in core.opl_season_events(lg["url"]) if "Gruppenphase" not in e["slug"]]
    while queue:
        e = queue.pop(0)
        if e["id"] in seen:
            continue
        seen.add(e["id"])
        tail = e["slug"].split("-", 1)[-1]
        digits = set("".join(re.findall(r"([\d\-]+)Liga", tail)).replace("-", ""))
        if not digits:   # ältere Seasons: „Playoffs“ = 1. Liga, „Relegation“ = zwischen den Ligen
            digits = {"1"} if re.search(r"Playoff", tail) else set("123") if re.search(r"Relegation", tail) else set()
        if n in digits:
            found[e["id"]] = e
        try:
            for sub in core.opl_season_events(e["url"].replace("/course", "/standing")):
                if "Gruppenphase" not in sub["slug"] and sub["id"] not in seen:
                    queue.append(sub)
        except Exception as ex:
            log(f"  Menü {e['label']}: {ex}")
        time.sleep(0.2)
    return list(found.values())


def crawl_brackets(lg):
    """Brackets der Liga laden und alle Matches darin (Veto, Maps, Stats) wie in der Gruppenphase crawlen."""
    out = []
    for e in find_brackets(lg):
        b = core.opl_bracket(e["url"])
        if not b.get("rounds"):
            # nicht ausgelost: trotzdem anzeigen (Hinweis „hat nicht stattgefunden“ bzw. „noch nicht ausgelost“)
            name = (b.get("title") or "").replace(" | OPL", "").split(" - ")[-1].strip() or e["label"]
            out.append({"event": e["id"], "label": name, "url": e["url"], "stage": e["slug"].split("-", 1)[-1], "empty": True})
            log(f"  {name}: nicht ausgelost")
            continue
        n = 0
        for r in b["rounds"]:
            for x in r["matches"]:
                if not x["id"].isdigit():
                    continue
                before = (core.cache.peek(f"match:{x['id']}") or {}).get("fetched")
                try:
                    core.opl_match(x["id"])
                except Exception as ex:
                    log(f"  Match {x['id']} fehlgeschlagen: {ex}")
                    continue
                if (core.cache.peek(f"match:{x['id']}") or {}).get("fetched") != before:
                    n += 1
                    time.sleep(0.3)
        name = b["title"].replace(" | OPL", "").split(" - ")[-1].strip()
        out.append({"event": e["id"], "label": name or e["label"], "url": e["url"], "stage": e["slug"].split("-", 1)[-1]})
        log(f"  Bracket {name}: {sum(len(r['matches']) for r in b['rounds'])} Matches, {n} neu geladen")
    core.cache.set(f"league_brackets:{lg['id']}", out)
    return out


def _all_menu_events(start_url):
    """Alle Events einer Saison über die OPL-Menüs (rekursiv, jedes Event nur einmal)."""
    found, queue = {}, list(core.opl_season_events(start_url))
    while queue:
        e = queue.pop(0)
        if e["id"] in found:
            continue
        found[e["id"]] = e
        try:
            queue += [x for x in core.opl_season_events(e["url"].replace("/course", "/standing")) if x["id"] not in found]
        except Exception as ex:
            log(f"  Menü {e['label']}: {ex}")
        time.sleep(0.2)
    return list(found.values())


def _liga_digits(slug):
    tail = slug.split("-", 1)[-1]
    return sorted(set("".join(re.findall(r"([\d\-]+)Liga", tail) + re.findall(r"Liga(\d)", tail)).replace("-", "")))


TPL_KEY = "bracket_templates:2"   # Zähler erhöhen, wenn sich der Aufbau der Vorlage ändert
FF_ROUNDS = 10   # so viele gewonnene Runden trägt OPL dem Sieger eines kampflosen Spiels ein (5:0 je Map)


def rule_ranks(teams, matches):
    """Platz je Team in den Gruppen der 1./2. Liga nach Regelwerk § 2.3.2 (9): bei Punktgleichheit gewonnene Maps im direkten
    Vergleich, gewonnene Runden im direkten Vergleich, Rundendifferenz gesamt. OPL sortiert Gleichstände ab drei Teams anders,
    gesetzt wird in den K.-o.-Runden aber nach Regelwerk (geprüft an 24/25 bis Sommer 2026). 3. Liga (Buchholz) und Seasons
    ohne Map-Daten: OPL-Platz."""
    out, ties = {t["id"]: _int(t["rank"]) for t in teams}, {}
    if not any(m.get("maps") for m in matches):
        return out
    for t in teams:
        if t.get("group") and "points" in (t.get("stats") or {}):
            ties.setdefault((t["group"], _int(t["stats"]["points"])), []).append(t)
    for tied in ties.values():
        if len(tied) < 2 or any(out[t["id"]] is None for t in tied):
            continue
        maps, rounds = {t["id"]: 0 for t in tied}, {t["id"]: 0 for t in tied}
        for m in matches:
            a, b = m["t1"]["id"], m["t2"]["id"]
            if a not in maps or b not in maps:
                continue
            if m.get("maps"):
                for x in m["maps"]:
                    if x["s1"] != x["s2"]:
                        maps[a if x["s1"] > x["s2"] else b] += 1
                    rounds[a] += x["s1"]
                    rounds[b] += x["s2"]
            else:
                w = next((i for i, r in enumerate(m.get("result") or []) if r.get("winner")), None)
                if w is not None:
                    maps[(a, b)[w]] += 2
                    rounds[(a, b)[w]] += FF_ROUNDS
        ranks = sorted(out[t["id"]] for t in tied)
        order = sorted(tied, key=lambda t: (-maps[t["id"]], -rounds[t["id"]], -(_int(t["stats"].get("round dif")) or 0), out[t["id"]]))
        for r, t in zip(ranks, order):
            out[t["id"]] = r
    return out


def standing(lg):
    """Tabelle einer Liga aus dem Cache, Gleichstände nach Regelwerk sortiert (`rule_ranks`). Die Zone hängt am Platz, nicht am Team."""
    st = core.cache.peek("standing:" + lg["url"])
    if not st:
        return None
    ms = [m for m in (core.cache.peek(f"match:{mid}") for mid in core.cache.peek(f"league_matches:{lg['id']}") or []) if m]
    ranks = rule_ranks(st["teams"], ms)
    if all(ranks[t["id"]] == _int(t["rank"]) for t in st["teams"]):
        return st
    zone = {(t.get("group"), _int(t["rank"])): t.get("zone") for t in st["teams"]}
    order = {g: i for i, g in enumerate(dict.fromkeys(t.get("group") for t in st["teams"]))}
    teams = [{**t, "rank": str(ranks[t["id"]]), "zone": zone[(t.get("group"), ranks[t["id"]])]} for t in st["teams"]]
    return {**st, "teams": sorted(teams, key=lambda t: (order[t.get("group")], int(t["rank"])))}


def template_rounds(rounds):
    """Aus dem gespielten Bracket der Vorsaison die Vorlage machen: nie gespielte Matches hinter der Qualifikation weg,
    Setzrunden (komplett kampflos) und Freilose auflösen – der Startplatz rückt dorthin, wo das Team wirklich beginnt."""
    ms = [x for r in rounds for x in r["matches"]]
    drop = {x["id"] for x in ms if all(v == "N" for v in x["sc"])}
    first = rounds[0]["matches"] if rounds else []
    seeding = {x["id"] for x in first} if first and all(set(x["sc"]) <= {"W", "L"} for x in first) else set()
    for x in ms:
        if x["id"] in drop:
            continue
        byes = [i for i, sl in enumerate(x["slots"]) if sl.get("bye")]
        if len(x["slots"]) != 2 or not (byes or x["id"] in seeding):
            continue
        w = 1 - byes[0] if byes else x["win"]
        for y in ms:
            y["slots"] = [x["slots"][w if sl["from"] == "Sieger" else 1 - w] if sl.get("src") == x["id"] else sl for sl in y["slots"]]
        drop.add(x["id"])
    out = []
    for r in rounds:
        keep = [{"id": x["id"], "pos": x["pos"], "title": x["title"], "fmt": x["fmt"],
                 "slots": [{k: v for k, v in sl.items() if k != "src"} for sl in x["slots"]],
                 "winner": [v for v in x["winner"] if v not in drop], "loser": [v for v in x["loser"] if v not in drop],
                 **({"q": 1} if all(v == "Q" for v in x["sc"]) else {})} for x in r["matches"] if x["id"] not in drop]
        if keep:
            out.append({"key": len(out), "titles": r["titles"], "matches": keep})
    return out


def build_templates(cfg):
    """Leere Playoff-/Relegations-Brackets als Vorschau: Struktur aus der Vorsaison (config `bracket_template`),
    Startplätze als Tabellenplätze der Vorsaison (z. B. „1. Liga A3“). Wird wöchentlich neu gebaut."""
    url = cfg.get("bracket_template")
    if not url:
        return
    if core.cache.get(TPL_KEY, 7 * 24) is not None:
        return
    events = _all_menu_events(url.replace("/course", "/standing"))
    # Tabellen der Vorsaison → Startplatz jedes Teams
    seeds, done = {}, set()
    for e in events:
        if "Gruppenphase" not in e["slug"]:
            continue
        n = (_liga_digits(e["slug"]) or ["?"])[0]
        page = core.fetch(e["url"].replace("/course", "/standing"))
        # Gruppen-Ligen: Gesamttabelle des Elternevents (jede Seite verlinkt die Tabellen aller Ligen → passende wählen)
        parents = re.findall(r'event\\?/(\d+-[A-Za-z0-9]+-Gruppenphase-[A-Za-z0-9]*?)\\?/standing\\?/overview', page)
        parent = next((x for x in parents if _liga_digits(x) == [n]), None)
        st_url = (f"https://www.opleague.pro/event/{parent}/standing/overview" if parent and "Gruppe" in e["slug"]
                  else e["url"].replace("/course", "/standing"))
        if st_url in done:
            continue
        done.add(st_url)
        try:   # bei Lesefehlern abbrechen: lieber nächstes Mal neu bauen als eine Woche lang falsche Plätze zeigen
            st = core.opl_standings(st_url)
        except Exception as ex:
            log(f"  Vorlage: Tabelle {e['label']} nicht lesbar: {ex}")
            return
        try:
            course = core.opl_course(st_url.replace("/standing/overview", "/standing"))
            ranks = rule_ranks(st["teams"], [core.opl_match(mid) for mid in course["matches"]] if n != "3" else [])
        except Exception as ex:
            log(f"  Vorlage: Matches {e['label']} nicht lesbar: {ex}")
            return
        for t in st["teams"]:
            seeds[t["id"]] = {"n": n, "group": t.get("group") or "", "rank": ranks[t["id"]]}
    out = []
    for e in events:
        if not re.search(r"Playoff|Relegation", e["slug"], re.I):
            continue
        b = core.opl_bracket(e["url"])
        if not b.get("rounds"):
            continue
        idx = {x["id"]: (r, x) for r in b["rounds"] for x in r["matches"]}
        rounds = []
        for r in b["rounds"]:
            ms = []
            for x in r["matches"]:
                slots = []
                for t in x["teams"]:
                    used = {sl.get("src") for sl in slots}
                    src = next((idx[v] for v in x["before"] if v in idx and v not in used
                                and any(tt["id"] == t["id"] for tt in idx[v][1]["teams"])), None)
                    if src:
                        pr, px = src
                        slots.append({"from": "Verlierer" if x["id"] in px["loser"] else "Sieger", "round": _bracket_title(pr, px), "src": px["id"]})
                    elif str(t["id"]).startswith("-"):
                        slots.append({"bye": True})          # Freilos / Default Win
                    elif t["id"] in seeds:
                        slots.append({"seed": seeds[t["id"]]})
                    else:
                        slots.append({})
                try:
                    fmt = re.search(r"BO\d", core.opl_match(x["id"]).get("format") or "")
                except Exception:   # nur die Anzeige BO3/BO5 fehlt dann
                    fmt = None
                ms.append({"id": x["id"], "pos": x["pos"], "slots": slots, "winner": x["winner"], "loser": x["loser"],
                           "title": _bracket_title(r, x), "fmt": fmt.group(0) if fmt else "",
                           "sc": [str(t.get("score")) for t in x["teams"]],
                           "win": next((i for i, t in enumerate(x["teams"]) if str(t.get("score")) == "W"), 0)})
            rounds.append({"key": r["key"], "titles": r["titles"], "matches": ms})
        label = b["title"].replace(" | OPL", "").split(" - ")[-1].strip().replace("\\/", "/")
        season = re.search(r"(Sommer|Winter)season \d{4}(?:/\d{2})?", b["title"])
        out.append({"label": label, "stage": e["slug"].split("-", 1)[-1], "digits": _liga_digits(e["slug"]),
                    "source": season.group(0) if season else "Vorsaison", "url": e["url"], "rounds": template_rounds(rounds)})
        log(f"  Vorlage {label}: {sum(len(r['matches']) for r in rounds)} Matches")
    core.cache.set(TPL_KEY, out)


def crawl_matches(lg, refresh_course=True):
    """Lädt alle Matches einer Liga. Gültig sind nur Matches, deren Event-ID zur Liga
    (bzw. ihren Gruppen) gehört – damit zählt nur die ausgewählte Saison."""
    course = core.opl_course(lg["url"], refresh=refresh_course)
    ok, fetched = [], 0
    for mid in course["matches"]:
        before = (core.cache.peek(f"match:{mid}") or {}).get("fetched")
        try:
            m = core.opl_match(mid)
        except Exception as e:
            log(f"  Match {mid} fehlgeschlagen: {e}")
            continue
        if (core.cache.peek(f"match:{mid}") or {}).get("fetched") != before:   # wirklich neu geladen
            fetched += 1
            time.sleep(0.3)   # OPL schonen
        if m.get("event") in course["events"]:
            ok.append(mid)
    core.cache.set(f"league_matches:{lg['id']}", ok)
    log(f"  Matches: {len(ok)} gültig, {fetched} neu geladen (Events {', '.join(course['events'])})")
    try:
        crawl_brackets(lg)
    except Exception as e:
        log(f"  Brackets fehlgeschlagen: {e}")
    return ok


def league_meta(matches):
    """Map → {Agent: Anteil der Team-Comps in der Liga, die ihn auf dieser Map spielen}."""
    cnt, tot = {}, {}
    for m in matches:
        for x in m["maps"]:
            for team in (1, 2):
                ags = {p["agent"] for p in x["players"] if p["team"] == team and p["agent"]}
                if not ags:
                    continue
                tot[x["map"]] = tot.get(x["map"], 0) + 1
                for a in ags:
                    cnt.setdefault(x["map"], {})[a] = cnt.setdefault(x["map"], {}).get(a, 0) + 1
    return {mp: {a: c / tot[mp] for a, c in ags.items()} for mp, ags in cnt.items()}


# Rollen der Agents (valorant-api.com, wöchentlich; Fallback falls die API nicht erreichbar ist)
AGENT_ROLES_FALLBACK = {
    "Gekko": "Initiator", "Fade": "Initiator", "Breach": "Initiator", "Tejo": "Initiator", "KAY/O": "Initiator",
    "Skye": "Initiator", "Sova": "Initiator", "Deadlock": "Sentinel", "Chamber": "Sentinel", "Cypher": "Sentinel",
    "Killjoy": "Sentinel", "Vyse": "Sentinel", "Veto": "Sentinel", "Sage": "Sentinel", "Miks": "Controller",
    "Harbor": "Controller", "Viper": "Controller", "Astra": "Controller", "Brimstone": "Controller", "Clove": "Controller",
    "Omen": "Controller", "Raze": "Duelist", "Hush": "Duelist", "Phoenix": "Duelist", "Iso": "Duelist", "Neon": "Duelist",
    "Yoru": "Duelist", "Waylay": "Duelist", "Reyna": "Duelist", "Jett": "Duelist"}
_ROLES = None


def agent_roles():
    global _ROLES
    if _ROLES is None:
        roles = core.cache.get("agent_roles", 7 * 24)
        if not roles:
            try:
                d = json.loads(_http("https://valorant-api.com/v1/agents?isPlayableCharacter=true"))["data"]
                roles = {a["displayName"]: a["role"]["displayName"] for a in d if a.get("role")}
                core.cache.set("agent_roles", roles)
            except Exception:
                roles = core.cache.peek("agent_roles") or {}
        _ROLES = {**AGENT_ROLES_FALLBACK, **roles}
    return _ROLES


ROLE_LIMITS = {"Duelist": 2, "Initiator": 3, "Controller": 2, "Sentinel": 2}


def likely_comp(mp, map_comps, players, tagents, meta=None, mlist=None):
    """Wahrscheinlichste Comp einer Map.
    1. Aufstellung: Spieler der letzten 3 Matches (neuere zählen mehr).
    2. Pro Spieler Agent-Wahrscheinlichkeiten: auf dieser Map gespielt > eigener Pool > Liga-Meta der Map,
       neuere Maps zählen mehr.
    3. Beste Gesamtzuordnung (alle Kombinationen) mit Rollenregeln: mind. 1 Controller, Rollen-Obergrenzen,
       Nähe zur üblichen Rollenverteilung der Map in der Liga.
    Hat das Team die Map gespielt, wird die zuletzt gespielte Comp übernommen und nur die Slots von Spielern
    neu besetzt, die nicht mehr zur Aufstellung gehören."""
    import itertools, math
    roles = agent_roles()
    mm = (meta or {}).get(mp, {})
    played = [m for m in (mlist or []) if m.get("maps")]
    order = {m["id"]: i for i, m in enumerate(reversed(played))}          # 0 = neuestes Match
    decay = lambda mid: 0.75 ** order.get(mid, len(order))
    plist = list(players.values())

    # 1. Aufstellung
    recent = [m["id"] for m in reversed(played)][:3]
    def lineup_score(agg):
        hist = agg.get("history", [])
        seen = {h["m"] for h in hist}
        return sum((3 - i) * 10 for i, mid in enumerate(recent) if mid in seen) + agg["maps"]
    lineup = sorted(plist, key=lambda a: -lineup_score(a))[:5]

    # Übliche Rollenverteilung auf dieser Map (Ø Agents je Rolle pro Comp)
    template = {}
    for a, share in mm.items():
        r = roles.get(a)
        if r:
            template[r] = template.get(r, 0) + share

    # 2. Agent-Wahrscheinlichkeiten pro Spieler
    def probs(agg):
        w = {}
        for h in agg.get("history", []):
            if not h.get("agent"):
                continue
            k = decay(h["m"])
            w[h["agent"]] = w.get(h["agent"], 0) + k * (3.0 if h["map"] == mp else 1.0)
        tot = sum(w.values())
        p = {a: 0.85 * v / tot for a, v in w.items()} if tot else {}
        # Liga-Meta der Map als kleiner Grundwert (ganz ohne eigene Daten: nur Meta)
        meta_w = 0.15 if tot else 1.0
        msum = sum(mm.values()) or 1
        for a, share in sorted(mm.items(), key=lambda kv: -kv[1])[:8]:
            p[a] = p.get(a, 0) + meta_w * share / msum
        return dict(sorted(p.items(), key=lambda kv: -kv[1])[:6])

    def best(slots):
        """slots: Liste von (Name, {Agent: p}) bzw. (Name, fester Agent). Liefert beste Zuordnung."""
        cand = [[(a, p) for a, p in (opts.items() if isinstance(opts, dict) else [(opts, 1.0)])] or [(None, 1e-6)]
                for _, opts in slots]
        top, best_combo = -1e18, None
        for combo in itertools.product(*cand):
            ags = [a for a, _ in combo if a]
            if len(set(ags)) != len(ags):
                continue
            cnt = {}
            for a in ags:
                r = roles.get(a, "?")
                cnt[r] = cnt.get(r, 0) + 1
            if any(cnt.get(r, 0) > lim for r, lim in ROLE_LIMITS.items()):
                continue
            score = sum(math.log(max(p, 1e-6)) for _, p in combo)
            if len(ags) >= 4 and not cnt.get("Controller"):
                score -= 4.0                      # ohne Smokes praktisch nie
            if template and len(ags) == 5:
                score -= 0.6 * sum(abs(cnt.get(r, 0) - template.get(r, 0)) for r in ROLE_LIMITS)
            if score > top:
                top, best_combo = score, combo
        return best_combo

    # Gespielte Comp: zuletzt gespielte Besetzung dieser Map (Spieler → Agent)
    by_match = {}
    for agg in plist:
        for h in agg.get("history", []):
            if h["map"] == mp and h.get("agent"):
                by_match.setdefault(h["m"], {})[agg["name"]] = h["agent"]
    played_on_map = [mid for mid in by_match if len(by_match[mid]) == 5]
    # noch aktiv = in einem der letzten 3 Matches gespielt (Teams rotieren oft 6–7 Spieler)
    active = {a["name"] for a in plist if any(h["m"] in recent for h in a.get("history", []))}
    if played_on_map:
        last = min(played_on_map, key=lambda mid: order.get(mid, 99))
        assign = by_match[last]
        keep = {n: a for n, a in assign.items() if n in active}
        free = [a for a in lineup if a["name"] not in keep][:5 - len(keep)]
        slots = [(n, a) for n, a in keep.items()] + [(a["name"], probs(a)) for a in free]
        combo = best(slots)
        if combo:
            picks = [{"player": n, "agent": a, "p": None if n in keep else round(p, 2), "new": n not in keep}
                     for (n, _), (a, p) in zip(slots, combo) if a]
            n_same = sum(v[0] for k, v in map_comps.items() if list(k) == sorted(assign.values()))
            return {"agents": [x["agent"] for x in picks], "players": picks, "src": "played",
                    "n": n_same or 1, "of": sum(v[0] for v in map_comps.values()) or len(played_on_map),
                    "changed": [x["player"] for x in picks if x["new"]]}

    # Prognose
    slots = [(a["name"], probs(a)) for a in lineup]
    while len(slots) < 5:   # zu wenige Spieler mit Daten → mit Liga-Meta auffüllen
        slots.append((None, probs({"history": []}) or {a: 0.1 for a, _ in sorted(tagents.items(), key=lambda kv: -kv[1])[:6]}))
    combo = best(slots)
    if not combo:
        return None
    picks = [{"player": n, "agent": a, "p": round(p, 2)} for (n, _), (a, p) in zip(slots, combo) if a]
    return {"agents": [x["agent"] for x in picks], "players": picks, "src": "predicted"}


def season_bans():
    """Riot-IDs (klein) mit Saisonsperre aus web/bans.json – zählen nicht zum Ø-Rang."""
    try:
        bans = json.loads((HERE / "web" / "bans.json").read_text()).get("bans", [])
    except Exception:
        return set()
    return {b["riot_id"].strip().lower() for b in bans if b.get("type") == "season" and b.get("riot_id")}


def team_opl(tid, matches, meta=None):
    """Map-Pool, Match-Liste und Liga-Stats der Spieler für ein Team."""
    maps, players, mlist = {}, {}, []
    tagents = {}   # Agent → auf wie vielen Maps vom Team gespielt
    comps = {}     # Map → {(5 Agents): [Anzahl, zuletzt]}
    def mp(name):
        return maps.setdefault(name, {"pick": 0, "ban": 0, "opp_pick": 0, "opp_ban": 0, "decider": 0,
                                      "played": 0, "won": 0, "rw": 0, "rl": 0, "atk": 0, "def": 0})
    for m in sorted(matches, key=lambda x: x.get("start") or 0):
        if tid not in (m["t1"]["id"], m["t2"]["id"]):
            continue
        me = 1 if m["t1"]["id"] == tid else 2
        opp = m["t2"] if me == 1 else m["t1"]
        played = [x for x in m["maps"]]
        won = sum(1 for x in played if (x["s1"] > x["s2"]) == (me == 1) and x["s1"] != x["s2"])
        lost = len(played) - won
        # Ergebnis: offizieller OPL-Ergebnisblock (deckt auch kampflos/Freilos ab), sonst aus den Maps
        res = m.get("result") or []
        mine, theirs = (res[me - 1], res[2 - me]) if len(res) == 2 else ({}, {})
        if mine.get("val") == "Q":
            outcome = "Q"            # Wildcard: Match nicht nötig, beide Teams qualifiziert
        elif mine.get("winner"):
            outcome = "W"
        elif theirs.get("winner"):
            outcome = "L"
        elif played:
            outcome = "W" if won > lost else "L" if lost > won else "D"
        elif m.get("state") == "closed" and mine.get("val") and mine.get("val") == theirs.get("val"):
            outcome = "D"
        else:
            outcome = None
        ms = m.get("mscore")   # Toornament: nur Endstand (gewonnene Maps), keine Map-Details
        kind = "played" if played or ms else "qual" if outcome == "Q" else ("bye" if opp.get("id") in ("-1", "") or "default" in opp.get("name", "").lower()
                                         else "ff" if outcome else None)
        entry = {"id": m["id"], "start": m.get("start"), "state": m.get("state"), "format": m.get("format"),
                 "opp": opp, "home": me == 1,
                 "first": ("self" if m["first"] == me else "opp") if m.get("first") else None, "score": [won, lost] if played else ([ms[me - 1], ms[2 - me]] if ms else None), "outcome": outcome, "kind": kind,
                 "veto": [{"action": v["action"], "map": v["map"],
                           "by": "self" if v["by"] == me else "opp" if v["by"] else None,
                           "side": v["side"] if v["side_team"] == me else
                                   ({"atk": "def", "def": "atk"}.get(v["side"]) if v["side_team"] else None)}
                          for v in m["veto"]],
                 "maps": [{"map": x["map"], "us": x["s1"] if me == 1 else x["s2"],
                           "them": x["s2"] if me == 1 else x["s1"]} for x in played]}
        mlist.append(entry)
        if not played:
            continue
        # Veto zählen (nur gespielte Matches, damit offene Planungen nicht mitzählen)
        picks = [v for v in entry["veto"]]
        for i, v in enumerate(picks):
            s = mp(v["map"])
            if v["action"] == "ban":
                s["ban" if v["by"] == "self" else "opp_ban"] += 1
            elif v["action"] == "pick":
                if i == len(picks) - 1 and len(picks) >= 5:
                    s["decider"] += 1
                else:
                    s["pick" if v["by"] == "self" else "opp_pick"] += 1
            if v["side"] in ("atk", "def") and any(x["map"] == v["map"] for x in played):
                s[v["side"]] += 1   # Startseite nur für tatsächlich gespielte Maps
        for x in entry["maps"]:
            s = mp(x["map"])
            s["played"] += 1
            s["won"] += x["us"] > x["them"]
            s["rw"] += x["us"]
            s["rl"] += x["them"]
        for x in played:
            mine = [p["agent"] for p in x["players"] if p["team"] == me and p["agent"]]
            for ag in set(mine):
                tagents[ag] = tagents.get(ag, 0) + 1
            if len(mine) == 5:
                comp = tuple(sorted(mine))
                c = comps.setdefault(x["map"], {}).setdefault(comp, [0, 0])
                c[0] += 1
                c[1] = max(c[1], m.get("start") or 0)   # zuletzt gespielt
            for p in x["players"]:
                if p["team"] != me:
                    continue
                k = p["name"].lower()
                agg = players.setdefault(k, {"name": p["name"], "maps": 0, "acs": 0, "k": 0, "d": 0, "a": 0,
                                             "econ": 0, "fb": 0, "plants": 0, "defuses": 0, "won": 0, "agents": {}})
                agg["maps"] += 1
                agg["won"] += (x["s1"] > x["s2"]) == (me == 1)
                for f in ("acs", "k", "d", "a", "econ", "fb", "plants", "defuses"):
                    agg[f] += p[f] or 0
                us, them = (x["s1"], x["s2"]) if me == 1 else (x["s2"], x["s1"])
                agg.setdefault("history", []).append({
                    "m": m["id"], "start": m.get("start"), "opp": opp.get("name"), "opp_id": opp.get("id"),
                    "map": x["map"], "agent": p["agent"], "us": us, "them": them,
                    **{f: p[f] or 0 for f in ("acs", "k", "d", "a", "econ", "fb", "plants", "defuses")}})
                if p["agent"]:
                    agg["agents"][p["agent"]] = agg["agents"].get(p["agent"], 0) + 1
                    ma = agg.setdefault("map_agents", {}).setdefault(x["map"], {})
                    ma[p["agent"]] = ma.get(p["agent"], 0) + 1
    for agg in players.values():
        n = agg["maps"] or 1
        agg["acs"] = round(agg["acs"] / n)
        agg["econ"] = round(agg["econ"] / n)
        agg["kd"] = round(agg["k"] / agg["d"], 2) if agg["d"] else float(agg["k"])
        agg["winrate"] = round(100 * agg["won"] / n)
        # [Agent, Anzahl Maps, Anteil in %] – meistgespielte zuerst
        agg["agents"] = [[a, c, round(100 * c / n)] for a, c in sorted(agg["agents"].items(), key=lambda kv: -kv[1])]
    # Wahrscheinlichste Comp pro Map
    for mp, st in maps.items():
        st["comp"] = likely_comp(mp, comps.get(mp, {}), players, tagents, meta, mlist)
    for agg in players.values():
        agg.pop("map_agents", None)
    total = sum(1 for m in mlist for _ in m["maps"])
    team_agents = [[a, c, round(100 * c / total)] for a, c in sorted(tagents.items(), key=lambda kv: -kv[1])] if total else []
    record = {k: sum(1 for x in mlist if x["outcome"] == k) for k in ("W", "D", "L")}
    record["ff"] = sum(1 for x in mlist if x["kind"] in ("ff", "bye") and x["outcome"])
    return {"maps": maps, "players": players, "matches": mlist, "agents": team_agents, "maps_played": total,
            "record": record}


def _hd_player_fields(opl, name):
    """Rundendaten-Werte eines Spielers für die Bestenliste (hd_n = Maps mit Rundendaten)."""
    x = (((opl or {}).get("hd") or {}).get("players") or {}).get(name.lower())
    if not x:
        return {}
    duels = x["fk"] + x["fd"]
    return {"hd_n": x["n"], "adr": x["adr"], "kast": x["kast"], "hs": x["hs"], "fk": x["fk"], "fd": x["fd"],
            "esr": round(100 * x["fk"] / duels) if duels else None,   # Entry Success Rate: gewonnene Erst-Duelle
            "ags": x.get("ag") or {},   # je Agent: [Maps, ADR, KAST]
            "cl": sum(x["cl"]), "mk": x["mk"]}


def league_overview(matches, opl_by_team, teams):
    """Liga-weite Auswertung: Map-Raten, Startseite, Agents, Comps, Spieler-Bestenliste."""
    maps, agents, comps = {}, {}, {}
    nv = nmaps = 0
    bo = {}
    def mp(name):
        return maps.setdefault(name, {"played": 0, "pick": 0, "ban": 0, "decider": 0, "pick_won": 0, "pick_n": 0,
                                      "atk_won": 0, "atk_n": 0, "rounds": 0, "close": 0, "agents": {}, "agent_won": {}, "mirror": {}, "nm_n": {}, "nm_w": {}, "teams": 0})
    for m in matches:
        if not m["maps"]:
            continue
        b = re.search(r"BO(\d)", m.get("format") or "", re.I)
        if b:
            bo[b.group(1)] = bo.get(b.group(1), 0) + 1
        winner = {x["map"]: (1 if x["s1"] > x["s2"] else 2 if x["s2"] > x["s1"] else 0) for x in m["maps"]}
        if m["veto"]:
            nv += 1
        for i, v in enumerate(m["veto"]):
            s = mp(v["map"])
            if v["action"] == "ban":
                s["ban"] += 1
            elif v["by"] and not (i == len(m["veto"]) - 1 and len(m["veto"]) >= 5):   # letzter Pick = Decider
                s["pick"] += 1
                if winner.get(v["map"]):
                    s["pick_n"] += 1
                    s["pick_won"] += winner[v["map"]] == v["by"]
            else:
                s["decider"] += 1
            if v["side_team"] and v["side"] in ("atk", "def") and winner.get(v["map"]):
                atk_team = v["side_team"] if v["side"] == "atk" else 3 - v["side_team"]
                s["atk_n"] += 1
                s["atk_won"] += winner[v["map"]] == atk_team
        for x in m["maps"]:
            nmaps += 1
            s = mp(x["map"])
            s["played"] += 1
            s["rounds"] += x["s1"] + x["s2"]
            s["close"] += abs(x["s1"] - x["s2"]) <= 3
            side = {t: {p["agent"] for p in x["players"] if p["team"] == t and p["agent"]} for t in (1, 2)}
            for a in side[1] & side[2]:          # Mirror: beide Teams spielen den Agent
                s["mirror"][a] = s["mirror"].get(a, 0) + 1
            for team in (1, 2):
                ags = sorted(side[team])
                if not ags:
                    continue
                s["teams"] += 1
                won = x["s1" if team == 1 else "s2"] > x["s2" if team == 1 else "s1"]
                for a in ags:
                    s["agents"][a] = s["agents"].get(a, 0) + 1
                    s["agent_won"][a] = s["agent_won"].get(a, 0) + won
                    if a not in side[3 - team]:      # nur ein Team hatte ihn
                        s["nm_n"][a] = s["nm_n"].get(a, 0) + 1
                        s["nm_w"][a] = s["nm_w"].get(a, 0) + won
                    agents[a] = agents.get(a, 0) + 1
                if len(ags) == 5:
                    key = tuple(ags)
                    c = comps.setdefault(x["map"], {}).setdefault(key, [0, 0])
                    c[0] += 1
                    c[1] += x["s1" if team == 1 else "s2"] > x["s2" if team == 1 else "s1"]
    out_maps = {}
    for name, s in maps.items():
        t = s.pop("teams")
        aw, mir, nmn, nmw = s.pop("agent_won"), s.pop("mirror"), s.pop("nm_n"), s.pop("nm_w")
        # [Agent, Team-Maps, Anteil %, gewonnen, Mirror-Maps, Team-Maps ohne Mirror, davon gewonnen]
        s["agents"] = [[a, c, round(100 * c / t), aw.get(a, 0), mir.get(a, 0), nmn.get(a, 0), nmw.get(a, 0)]
                       for a, c in sorted(s["agents"].items(), key=lambda kv: -kv[1])] if t else []
        s["comps"] = [[list(k), n, w] for k, (n, w) in sorted(comps.get(name, {}).items(), key=lambda kv: (-kv[1][0], -kv[1][1]))[:6]]
        s["avg_rounds"] = round(s.pop("rounds") / s["played"], 1) if s["played"] else None
        out_maps[name] = s
    total_teams = 2 * nmaps
    players = []
    names = {t["id"]: t["name"] for t in teams}
    for tid in names:
        for agg in (opl_by_team.get(tid) or {}).get("players", {}).values():
            players.append({"name": agg["name"], "team": tid, "team_name": names[tid], "maps": agg["maps"],
                            "acs": agg["acs"], "kd": agg["kd"], "k": agg["k"], "d": agg["d"], "a": agg["a"],
                            "econ": agg["econ"], "fb": agg["fb"], "fbpm": round(agg["fb"] / agg["maps"], 2) if agg["maps"] else 0,
                            "winrate": agg["winrate"], "agents": agg["agents"][:3],
                            **_hd_player_fields(opl_by_team.get(tid), agg["name"])})
    # Pro Map: Bilanz jedes Teams und Stats jedes Spielers
    map_teams, map_players = {}, {}
    for tid in names:
        o = opl_by_team.get(tid) or {}
        for mpn, v in (o.get("maps") or {}).items():
            if v["played"] or v["pick"] or v["ban"]:
                map_teams.setdefault(mpn, []).append({"team": tid, "name": names[tid], **{k: v[k] for k in
                    ("played", "won", "rw", "rl", "pick", "ban", "opp_pick", "opp_ban", "decider", "atk", "def")}})
        for agg in (o.get("players") or {}).values():
            per = {}
            for h in agg.get("history", []):
                x = per.setdefault(h["map"], {"maps": 0, "won": 0, "acs": 0, "k": 0, "d": 0, "a": 0, "fb": 0, "agents": {}})
                x["maps"] += 1; x["won"] += h["us"] > h["them"]; x["acs"] += h["acs"]
                for f in ("k", "d", "a", "fb"):
                    x[f] += h[f]
                if h.get("agent"):
                    x["agents"][h["agent"]] = x["agents"].get(h["agent"], 0) + 1
            for mpn, x in per.items():
                map_players.setdefault(mpn, []).append({
                    "name": agg["name"], "team": tid, "team_name": names[tid], "maps": x["maps"], "won": x["won"],
                    "acs": round(x["acs"] / x["maps"]), "kd": round(x["k"] / x["d"], 2) if x["d"] else float(x["k"]),
                    "k": x["k"], "d": x["d"], "a": x["a"], "fbpm": round(x["fb"] / x["maps"], 2),
                    "agents": [a for a, _ in sorted(x["agents"].items(), key=lambda kv: -kv[1])]})
    for mpn, s in out_maps.items():
        s["teams_list"] = sorted(map_teams.get(mpn, []), key=lambda t: (-t["played"], -t["won"]))
        s["players"] = map_players.get(mpn, [])
    return {"matches": sum(1 for m in matches if m["maps"]), "veto_matches": nv, "maps_played": nmaps,
            "bo": int(max(bo.items(), key=lambda kv: kv[1])[0]) if bo else 3,
            "maps": out_maps,
            "agents": [[a, c, round(100 * c / total_teams)] for a, c in sorted(agents.items(), key=lambda kv: -kv[1])] if total_teams else [],
            "players": players}


def _int(v):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def matchday(teams):
    """Aktueller Spieltag = häufigste Spielzahl (robust gegen Freilose und Nachholspiele)."""
    cnt = {}
    for t in teams:
        n = _int(t["stats"].get("played")) or 0
        cnt[n] = cnt.get(n, 0) + 1
    return max(cnt.items(), key=lambda kv: (kv[1], kv[0]))[0] if cnt else 0


def rebuild_previous(teams, opl_by_team, swiss):
    """Startwert ohne gespeicherte Historie: Tabelle vor dem letzten Spieltag aus den Ergebnissen
    zurückrechnen (letztes Ergebnis jedes Teams mit voller Spielzahl abziehen). Sortierung wie OPL:
    Punkte (Swiss: Siege, dann Buchholz), dann Rundendifferenz – Tiebreaker nur angenähert."""
    md = matchday(teams)
    rows = []
    for t in teams:
        st = t["stats"]
        wins, draws = _int(st.get("wins")) or 0, _int(st.get("draws")) or 0
        pts = _int(st.get("points")) if not swiss else wins
        rd = _int(st.get("round dif")) or 0
        if pts is None:
            pts = 2 * wins + draws
        res = [m for m in (opl_by_team.get(t["id"]) or {}).get("matches", []) if m["outcome"]]
        res.sort(key=lambda m: m.get("start") or 0)
        for last in res[max(0, md - 1):]:   # alles nach Spieltag md-1 abziehen
            if swiss:
                pts -= last["outcome"] == "W"
            else:
                pts -= {"W": 2, "D": 1}.get(last["outcome"], 0)
            rd -= sum(x["us"] - x["them"] for x in last["maps"])
        tb = _int(st.get("tiebreaker")) or 0   # Buchholz lässt sich nicht zurückrechnen → aktueller Wert als Näherung
        rows.append((t, pts, tb, rd))
    ranks = {}
    for g in {t.get("group", "") for t in teams}:
        grp = sorted([r for r in rows if r[0].get("group", "") == g], key=lambda r: (-r[1], -r[2], -r[3], _int(r[0]["rank"]) or 99))
        for i, (t, *_rest) in enumerate(grp):
            ranks[t["id"]] = i + 1
    return md - 1, ranks


def rank_history(lg, st, opl_by_team):
    """Speichert pro Spieltag den letzten Tabellenstand und liefert den Vergleichsstand
    (Ende des vorigen Spieltags). Spieltag = höchste Spielzahl eines Teams."""
    teams = st["teams"]
    md = matchday(teams)
    key = f"standing_hist:{lg['id']}"
    hist = core.cache.peek(key) or []
    if not hist and md > 0:
        pmd, pranks = rebuild_previous(teams, opl_by_team, "swiss" in (st.get("title", "") + json.dumps(st.get("columns", []))).lower()
                                       or "lives" in st.get("columns", []))
        hist = [{"md": pmd, "t": 0, "src": "rebuilt", "ranks": pranks}]
    cur = {"md": md, "t": time.time(), "src": "opl", "ranks": {t["id"]: _int(t["rank"]) for t in teams}}
    if hist and hist[-1]["md"] == md:
        hist[-1] = cur
    else:
        hist.append(cur)
    hist = hist[-12:]
    core.cache.set(key, hist)
    prev = next((h for h in reversed(hist) if h["md"] < md), None)
    return prev


# ------------------------------------------------------------------ YouTube-VODs (RSS, ohne API-Schlüssel)
def _http(url, cookie=None):
    h = {"User-Agent": "Mozilla/5.0 (OPL Scout)"}
    if cookie:
        h["Cookie"] = cookie
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8", "replace")


def fetch_youtube(cfg):
    """Neue Videos der konfigurierten Kanäle (RSS: jeweils die 15 neuesten) und einzeln
    eingetragener Videos (oEmbed) dauerhaft im Cache sammeln."""
    yt = cfg.get("youtube") or {}
    videos = core.cache.peek("yt:videos") or {}
    new = 0
    for ch in yt.get("channels", []):
        try:
            x = _http("https://www.youtube.com/feeds/videos.xml?channel_id=" + ch["id"])
        except Exception as e:
            log(f"  YouTube {ch.get('name')}: {e}")
            continue
        for e in re.findall(r"<entry>(.*?)</entry>", x, re.S):
            vid = re.search(r"<yt:videoId>(.*?)</yt:videoId>", e).group(1)
            pub = re.search(r"<published>(.*?)</published>", e).group(1)
            new += vid not in videos
            videos[vid] = {"id": vid, "title": unescape(re.search(r"<title>(.*?)</title>", e, re.S).group(1)),
                           "channel": ch.get("name"), "official": bool(ch.get("official")),
                           "published": time.mktime(time.strptime(pub[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone}
    for vid in yt.get("videos", []):
        vid = vid if isinstance(vid, str) else vid.get("id")
        if vid in videos:
            continue
        try:
            o = json.loads(_http("https://www.youtube.com/oembed?format=json&url=" +
                                 urllib.parse.quote("https://www.youtube.com/watch?v=" + vid)))
            # Upload-Datum steht nicht im oEmbed → von der Videoseite (Cookie überspringt die Zustimmungsseite)
            pub = None
            try:
                page = _http("https://www.youtube.com/watch?v=" + vid, cookie="SOCS=CAI")
                d = re.search(r'itemprop="(?:uploadDate|datePublished)" content="([^"]+)"', page)
                if d:
                    from datetime import datetime
                    pub = datetime.fromisoformat(d.group(1)).timestamp()
            except Exception:
                pass
            official = any(c.get("official") and c.get("name") == o.get("author_name") for c in yt.get("channels", []))
            videos[vid] = {"id": vid, "title": o.get("title", ""), "channel": o.get("author_name"),
                           "official": official, "published": pub}
            new += 1
        except Exception as e:
            log(f"  YouTube-Video {vid}: {e}")
    core.cache.set("yt:videos", videos)
    log(f"YouTube: {len(videos)} Videos bekannt, {new} neu")


def _norm(s):
    s = unicodedata.normalize("NFKC", s or "").lower()
    return re.sub(r"[^0-9a-zäöüß]+", "", s)


SEASON_RE = re.compile(r"(sommer|summer|winter)\s*(?:season)?\s*'?(\d{2,4})", re.I)


def _season_ok(title, league_title):
    """Titel mit fremder Saison (z. B. „Sommer 26“ in der Wintersaison) aussortieren."""
    m = SEASON_RE.search(title or "")
    if not m:
        return True
    cur = SEASON_RE.search(league_title or "")
    if not cur:
        return True
    same_kind = (m.group(1).lower() in ("sommer", "summer")) == (cur.group(1).lower() in ("sommer", "summer"))
    return same_kind and m.group(2)[-2:] == cur.group(2)[-2:]


def match_vods(matches, league_title):
    """Match-ID → [Videos]. Zuordnung: beide Teamnamen im Titel, passende Saison und
    Video nach Matchbeginn (bis 45 Tage) veröffentlicht."""
    videos = core.cache.peek("yt:videos") or {}
    out = {}
    for v in videos.values():
        if not _season_ok(v["title"], league_title):
            continue
        nt = _norm(v["title"])
        # Paarungen im Titel („A ⚔️ B | C ⚔️ D“ oder „A vs B“): beide Teams müssen in derselben stehen
        parts = [_norm(p) for p in re.split(r"\|", unicodedata.normalize("NFKC", v["title"])) if "⚔" in p or re.search(r"\bvs\.?\b", p, re.I)]
        # YouTube kürzt Titel auf 100 Zeichen → letzte Paarung evtl. abgeschnitten („KIT SC HN…“)
        cut = len(v["title"]) >= 95 and parts
        last_sides = [_norm(x) for x in re.split(r"⚔️?|\bvs\.?\b", unicodedata.normalize("NFKC", v["title"].split("|")[-1]), flags=re.I)] if cut else []
        for m in matches:
            a, b = _norm(m["t1"].get("name")), _norm(m["t2"].get("name"))
            if len(a) < 3 or len(b) < 3:
                continue
            start = m.get("start") or 0
            if v["published"] and start and not (start - 6 * 3600 <= v["published"] <= start + 45 * 86400):
                continue
            idx = next((i + 1 for i, p in enumerate(parts) if a in p and b in p), None)
            if idx is None and cut and len(last_sides) == 2 and v["published"] and start and 0 <= v["published"] - start <= 2 * 86400:
                l, r = last_sides
                if (l == a and b.startswith(r)) or (l == b and a.startswith(r)):
                    idx = len(parts)   # abgeschnittene letzte Paarung, nur bei Upload kurz nach dem Match
            if idx is None and (parts or a not in nt or b not in nt):
                continue
            # Position im Video (offizielle Streams zeigen 2 Matches hintereinander)
            out.setdefault(m["id"], []).append({"id": v["id"], "title": v["title"], "channel": v["channel"],
                                                 "official": v["official"], "part": idx if len(parts) > 1 else None})
    for lst in out.values():
        lst.sort(key=lambda x: (not x["official"], x["channel"] or ""))
    return out


def _bracket_title(r, x):
    t = r["titles"]
    return (t[x["pos"]] if x["pos"] < len(t) else "") or next((v for v in t if v), "")


def bracket_paths(tid, brackets):
    """Wo steht das Team in jedem Bracket? → nächstes Match mit Zielen bei Sieg/Niederlage,
    ausgeschieden, qualifiziert oder Turniersieg."""
    out = []
    for d, b in brackets:
        idx = {x["id"]: (r, x) for r in b["rounds"] for x in r["matches"]}
        mine = [(r, x) for r in b["rounds"] for x in r["matches"] if any(t["id"] == tid for t in x["teams"])]
        if not mine:
            continue
        r, x = mine[-1]   # letzte Runde, in der das Team steht = aktuelle Position
        me = next(t for t in x["teams"] if t["id"] == tid)
        opp = next((t for t in x["teams"] if t["id"] != tid), None)
        def target(ids, how=None):
            if not ids or ids[0] not in idx:
                return None
            tr, tx = idx[ids[0]]
            known = [t for t in tx["teams"] if t["id"] not in (tid, "", "0") and t["name"] not in ("TBD", "")]
            others = [idx[v][1] for v in tx["before"] if v in idx and v != x["id"]]
            if known:
                vs = known[0]["name"]
            elif others:
                o = others[0]
                who = "Verlierer" if tx["id"] in o["loser"] else "Sieger"   # wer aus dem anderen Match dorthin kommt
                vs = f"{who} aus " + " vs ".join(t["name"] for t in o["teams"] if t["name"]) if o["teams"] else "offen"
            else:
                vs = "offen"
            return {"round": _bracket_title(tr, tx), "match": tx["id"], "vs": vs}
        entry = {"label": d["label"], "event": d["event"], "url": d["url"], "round": _bracket_title(r, x), "match": x["id"],
                 "opp": opp["name"] if opp else None, "opp_id": opp["id"] if opp else None}
        sc = str(me.get("score") or "")
        if x["state"] != "closed":
            entry.update(state="next", win=target(x["winner"], "Sieger"), lose=target(x["loser"], "Verlierer"))
        elif sc == "Q":
            entry["state"] = "qualified"
        else:
            won = "--winner" in me["cls"] or sc == "W" or (opp and sc.isdigit() and str(opp.get("score") or "").isdigit() and int(sc) > int(opp["score"]))
            if won and not x["winner"]:
                entry["state"] = "champion"
            elif won:
                entry.update(state="waiting", win=target(x["winner"], "Sieger"))
            elif x["loser"]:
                entry.update(state="waiting", lose=target(x["loser"], "Verlierer"))
            else:
                entry["state"] = "out"
        out.append(entry)
    return out


# --------------------------------------------------------------------------- Bilder selbst hosten
# Teamlogos/Map-Bilder (opleague.pro) und Agent-/Waffen-/Rang-Bilder (valorant-api.com) werden beim Build
# heruntergeladen, verkleinert (mit Pillow, falls vorhanden) und unter _site/img/ ausgeliefert. Beim Aufruf
# der Seite gehen so keine Anfragen an Dritte. Cache: state/img/ (liegt mit im Branch `data`).
LOGO_RE = re.compile(r"https://www\.opleague\.pro/styles/media/team/(\d+)/Logo(?:_\d+)?\.webp(?:\?(\d+))?")
DEFAULT_LOGO_RE = re.compile(r"https://www\.opleague\.pro/styles/media/game/Val/icon_on_white(?:_\d+)?\.webp(?:\?\d+)?")
TM_LOGO_RE = re.compile(r"https://play\.toornament\.com/media/file/(\d+)/(?:logo|icon)_(?:small|medium|large)(?:\?v=\d+)?")
TIERS_UUID = "03621f52-342b-cf4e-4f86-9350a49c6d04"
GUN_ABILITIES = {"headhunter": "Headhunter", "tour de force": "Tour de Force", "overdrive": "Overdrive"}

try:
    from PIL import Image
    import io as _io
except Exception:
    Image = None


def _http_bytes(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (OPL Scout)"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read()


def mirror_images(state, out):
    img = state / "img"
    img.mkdir(parents=True, exist_ok=True)
    idx_file = img / "index.json"
    idx = json.loads(idx_file.read_text()) if idx_file.exists() else {}
    stats = {"neu": 0, "fehler": 0}

    def get(url, rel, box):
        """Bild nach img/<rel> holen (nur wenn neu oder Quelle geändert), auf box=(w,h) verkleinern."""
        f = img / rel
        if idx.get(rel) == url and f.exists():
            return True
        try:
            raw = _http_bytes(url)
        except Exception:
            stats["fehler"] += 1
            return f.exists()
        f.parent.mkdir(parents=True, exist_ok=True)
        if Image is not None:
            try:
                im = Image.open(_io.BytesIO(raw))
                im = im.convert("RGBA") if im.mode not in ("RGBA", "RGB") else im
                im.thumbnail(box, Image.LANCZOS)
                buf = _io.BytesIO()
                im.save(buf, "WEBP", quality=86, method=6)
                raw = buf.getvalue()
            except Exception:
                pass
        f.write_bytes(raw)
        idx[rel] = url
        stats["neu"] += 1
        return True

    # 1) Teamlogos: klein (Listen) und groß (Teamseite, Vorbereitung, Match); Links in den JSON-Dateien umschreiben
    files = sorted((out / "data").glob("*.json"))
    logos = {}
    for f in files:
        for m in LOGO_RE.finditer(f.read_text()):
            logos.setdefault(m.group(1), m.group(2) or "")
    ok = set()
    for f in files:   # schon umgeschriebene Links (erneuter Export derselben Dateien)
        ok.update(t for t in re.findall(r"img/t/(\d+)\.webp", f.read_text()) if (img / "t" / f"{t}.webp").exists())
    for tid, ver in logos.items():
        base = f"https://www.opleague.pro/styles/media/team/{tid}/"
        q = f"?{ver}" if ver else ""
        if get(base + "Logo_100.webp" + q, f"t/{tid}.webp", (64, 64)):
            get(base + "Logo.webp" + q, f"t/{tid}-l.webp", (256, 256))
            ok.add(tid)
    # Toornament-Logos (ältere Seasons) → img/t/tm<Datei-ID>.webp
    tm_ok = set()
    for f in files:
        for fid in set(TM_LOGO_RE.findall(f.read_text())):
            if fid in tm_ok:
                continue
            base = f"https://play.toornament.com/media/file/{fid}/"
            if get(base + "logo_medium", f"t/tm{fid}.webp", (64, 64)):
                get(base + "logo_large", f"t/tm{fid}-l.webp", (256, 256))
                tm_ok.add(fid)
    has_default = get("https://www.opleague.pro/styles/media/game/Val/icon_on_white_100.webp", "t/default.webp", (64, 64))
    if has_default:
        get("https://www.opleague.pro/styles/media/game/Val/icon_on_white.webp", "t/default-l.webp", (256, 256))
    # 2) Map-Bilder (Namen aus den Daten)
    maps = set()
    for f in files:
        maps.update(m.lower() for m in re.findall(r'"map":\s*"([A-Za-z ]{3,20})"', f.read_text()))
        try:
            maps.update(k.lower() for k in (json.loads(f.read_text()).get("overview") or {}).get("maps", {}) or {})
        except Exception:
            pass
    for mp in sorted(maps):
        get(f"https://www.opleague.pro/styles/media/game/Val/map/{urllib.parse.quote(mp)}_720.webp", f"map/{mp}.webp", (480, 270))
    # 2b) Flaggen (OPL, SVG unverändert) und ausgewählte Banner (valorant-api wideart) der Spieler
    ccs, cards = set(), set()
    for f in files:
        if f.name.startswith("team-"):
            t = f.read_text()
            ccs.update(re.findall(r'"cc":"([a-z0-9_-]{2,10})"', t))
            cards.update(re.findall(r'"card":"([0-9a-f-]{36})"', t))
    for cc in sorted(ccs):
        get(f"https://www.opleague.pro/styles/media/website/country_flags/{cc}.svg", f"flag/{cc}.svg", (40, 40))
    for cid in sorted(cards):
        get(f"https://media.valorant-api.com/playercards/{cid}/wideart.png", f"va/card/{cid}.webp", (452, 128))
    # 3) valorant-api: Agents, Rollen, Waffen, Ränge → data/va.json mit lokalen Pfaden (Liste wöchentlich neu)
    va_file = img / "va.json"
    va = json.loads(va_file.read_text()) if va_file.exists() else {}
    if time.time() - va.get("t", 0) > 7 * 24 * 3600 or not va.get("agents"):
        try:
            ag = json.loads(_http("https://valorant-api.com/v1/agents?isPlayableCharacter=true"))["data"]
            wp = json.loads(_http("https://valorant-api.com/v1/weapons"))["data"]
            va = {"t": time.time(), "agents": [], "weapons": [], "guns": []}
            for a in ag:
                va["agents"].append({"n": a["displayName"], "icon": a.get("displayIcon"), "art": a.get("fullPortraitV2") or a.get("fullPortrait") or a.get("bustPortrait"),
                                     "role": (a.get("role") or {}).get("displayName"), "roleIcon": (a.get("role") or {}).get("displayIcon")})
                for ab in a.get("abilities") or []:
                    g = GUN_ABILITIES.get((ab.get("displayName") or "").lower())
                    if g and ab.get("displayIcon"):
                        va["guns"].append({"n": g, "icon": ab["displayIcon"]})
            for w in wp:
                va["weapons"].append({"n": w["displayName"], "uuid": w["uuid"], "icon": w.get("killStreamIcon") or w.get("displayIcon")})
            va_file.write_text(json.dumps(va, ensure_ascii=False))
        except Exception as e:
            log(f"  valorant-api: {e}")
    slug = lambda n: re.sub(r"[^a-z0-9]+", "-", n.lower()).strip("-")
    pub = {"agents": [], "weapons": [], "guns": [], "roles": {}}
    for a in va.get("agents", []):
        s_ = slug(a["n"])
        x = {"n": a["n"], "role": a.get("role")}
        if a.get("icon") and get(a["icon"], f"va/a/{s_}.webp", (128, 128)):
            x["icon"] = f"img/va/a/{s_}.webp"
        if a.get("art") and get(a["art"], f"va/art/{s_}.webp", (512, 512)):
            x["art"] = f"img/va/art/{s_}.webp"
        if a.get("role") and a.get("roleIcon") and a["role"] not in pub["roles"] and get(a["roleIcon"], f"va/role/{slug(a['role'])}.webp", (64, 64)):
            pub["roles"][a["role"]] = f"img/va/role/{slug(a['role'])}.webp"
        pub["agents"].append(x)
    for w in va.get("weapons", []):
        x = {"n": w["n"], "uuid": w["uuid"]}
        if w.get("icon") and get(w["icon"], f"va/w/{slug(w['n'])}.webp", (240, 90)):
            x["icon"] = f"img/va/w/{slug(w['n'])}.webp"
        pub["weapons"].append(x)
    for g in va.get("guns", []):
        if get(g["icon"], f"va/w/{slug(g['n'])}.webp", (90, 90)):
            pub["guns"].append({"n": g["n"], "icon": f"img/va/w/{slug(g['n'])}.webp"})
    for t in range(0, 28):
        rel = f"va/r/{t}.webp"
        if idx.get(rel) == "-":   # Stufe gibt es nicht (z. B. 1, 2)
            continue
        if not get(f"https://media.valorant-api.com/competitivetiers/{TIERS_UUID}/{t}/smallicon.png", rel, (64, 64)) and not (img / rel).exists():
            idx[rel] = "-"
    (out / "data" / "va.json").write_text(json.dumps(pub, ensure_ascii=False, separators=(",", ":")))
    idx_file.write_text(json.dumps(idx, indent=0))
    # Logo-Links in den Daten auf die lokalen Dateien umschreiben (nur wenn das Bild da ist)
    for f in files:
        txt = f.read_text()
        new = LOGO_RE.sub(lambda m: f"img/t/{m.group(1)}.webp" if m.group(1) in ok else m.group(0), txt)
        new = TM_LOGO_RE.sub(lambda m: f"img/t/tm{m.group(1)}.webp" if m.group(1) in tm_ok else "", new)
        if has_default:
            new = DEFAULT_LOGO_RE.sub("img/t/default.webp", new)
        if new != txt:
            f.write_text(new)
    shutil.copytree(img, out / "img", dirs_exist_ok=True, ignore=shutil.ignore_patterns("*.json"))
    log(f"  Bilder: {len(ok) + len(tm_ok)} Logos, {len(maps)} Maps, {len(pub['agents'])} Agents · {stats['neu']} neu geladen, {stats['fehler']} Fehler"
        + ("" if Image else " (ohne Pillow: nicht verkleinert)"))


# --------------------------------------------------------------------------- Rundendaten (HenrikDev, Custom-Games)
# OPL-Matches werden als Custom-Games gespielt und stehen in der Riot-Historie der Spieler. Zuordnung über
# Map + Endstand + Spielernamen (nicht über die Uhrzeit: Matches werden oft verschoben, OPL-Zeit stimmt dann nicht).
HD_RESULT = {"Elimination": "E", "Detonate": "D", "Defuse": "F"}   # sonst: Zeit abgelaufen o. Ä. → "T"
HD_RETRY_H, HD_MAX_TRIES = 20, 7
HD_VERSION = 5   # 2 = Clutch-Fix + cs, 3 = Waffen, 4 = Clutches bei Wiederbelebung nicht werten, 5 = Riots Thrifty-Zeremonie
# 2: Clutches nur bis Rundenende, Spike-Clutches (cs) getrennt · 3: Waffen (Kills je Waffe, gekaufte Waffen, Kauf je Runde)


# Agenten-Waffen ohne Namen in den Riot-Daten (valorant-api führt sie nicht als Waffe)
AGENT_GUNS = {"856d9a7e": "Headhunter", "39099fb5": "Tour de Force", "95336ae4": "Overdrive"}


def _wname(w):
    """Waffe eines Kills: Name, sonst ID (Frontend löst sie über valorant-api auf); Fähigkeiten/Messer/Spike gruppiert."""
    w = w or {}
    t = w.get("type")
    if t == "Ability":
        return "Fähigkeit"
    if t == "Melee":
        return "Messer"
    if t == "Bomb":
        return "Spike"
    return w.get("name") or AGENT_GUNS.get((w.get("id") or "")[:8]) or w.get("id") or "?"


def _hd_names(players):
    return {(p.get("name") or "").strip().lower() for p in players if p.get("name")}


def _hd_side_map(g, names1, names2):
    """Welche Riot-Seite (Red/Blue) war OPL-Team 1? → (side1, side2) oder None."""
    sides = {}
    for p in g.get("players", []):
        sides.setdefault(p.get("team_id"), set()).add((p.get("name") or "").strip().lower())
    for s1, s2 in (("Red", "Blue"), ("Blue", "Red")):
        a, b = sides.get(s1, set()), sides.get(s2, set())
        if len(a & names1) >= 3 and (not names2 or len(b & names2) >= 3):
            return s1, s2
    return None


def _hd_fits(g, mp, names1, names2):
    """Passt das Riot-Spiel zur OPL-Map (Map-Name, Endstand, Spieler)? → (side1, side2) oder None."""
    md = g.get("metadata") or {}
    if (md.get("map", {}).get("name") or "").lower() != mp["map"]:
        return None
    sm = _hd_side_map(g, names1, names2)
    if not sm:
        return None
    won = {t["team_id"]: (t.get("rounds") or {}).get("won") for t in g.get("teams", [])}
    return sm if (won.get(sm[0]), won.get(sm[1])) == (mp["s1"], mp["s2"]) else None


def hd_condense(g, side1, side2):
    """Riot-Spiel → kompakte Rundendaten aus Sicht der OPL-Teams 1/2 (ohne Positionen)."""
    tnum = {side1: 1, side2: 2}
    players = {p["puuid"]: p for p in g.get("players", [])}
    team_of = {pu: tnum.get(p.get("team_id")) for pu, p in players.items()}
    rounds_raw = g.get("rounds", [])
    nr = len(rounds_raw) or 1
    kills = sorted(g.get("kills", []), key=lambda k: (k.get("round", 0), k.get("time_in_round_in_ms", 0)))
    by_round = {}
    for k in kills:
        by_round.setdefault(k.get("round", 0), []).append(k)
    ps = {pu: {"k": 0, "fk": 0, "fd": 0, "kast": 0, "mk": [0, 0, 0, 0], "cl": [0, 0, 0, 0, 0], "cs": [0, 0, 0, 0, 0], "pl": 0, "df": 0,
               "wk": {}, "wb": {}} for pu in players}
    for k in kills:   # Kills je Waffe (ohne Teamkills)
        ki, vi = (k.get("killer") or {}).get("puuid"), (k.get("victim") or {}).get("puuid")
        if ki in ps and team_of.get(ki) != team_of.get(vi):
            w = _wname(k.get("weapon")); ps[ki]["wk"][w] = ps[ki]["wk"].get(w, 0) + 1
    rounds = []
    for rd in rounds_raw:
        i = rd.get("id", len(rounds))
        ks = by_round.get(i, [])
        w = tnum.get(rd.get("winning_team"))
        role = rd.get("winning_team_role")
        atk1 = (w == 1) == (role == "Attacker") if w else None
        # Kills pro Spieler, First Kill/Death, KAST, Clutch
        rk, assisted, died, traded = {}, set(), {}, set()
        for k in ks:
            ki, vi = k.get("killer", {}).get("puuid"), k.get("victim", {}).get("puuid")
            if ki and team_of.get(ki) != team_of.get(vi):
                rk[ki] = rk.get(ki, 0) + 1
            for a in k.get("assistants") or []:
                assisted.add(a.get("assistant_puuid") or a.get("puuid"))
            if vi:
                died[vi] = (ki, k.get("time_in_round_in_ms", 0))
        for vi, (ki, t) in died.items():   # Trade: Killer des Opfers stirbt innerhalb von 5 s
            if ki in died and 0 <= died[ki][1] - t <= 5000:
                traded.add(vi)
        if ks:
            f = ks[0]
            fk, fd = f.get("killer", {}).get("puuid"), f.get("victim", {}).get("puuid")
            if fk in ps: ps[fk]["fk"] += 1
            if fd in ps: ps[fd]["fd"] += 1
        # Rundenende: Defuse-Zeitpunkt bzw. Plant + 45 s (Detonation); Kills danach (Post-Round) zählen nicht für Clutches
        end = None
        if rd.get("defuse") and rd["defuse"].get("round_time_in_ms"):
            end = rd["defuse"]["round_time_in_ms"]
        elif rd.get("result") == "Detonate" and rd.get("plant"):
            end = (rd["plant"].get("round_time_in_ms") or 0) + 45000
        ks_live = [k for k in ks if end is None or k.get("time_in_round_in_ms", 0) <= end]
        alive = {1: {pu for pu, t in team_of.items() if t == 1}, 2: {pu for pu, t in team_of.items() if t == 2}}
        clutch = {}
        for k in ks_live:
            vi = k.get("victim", {}).get("puuid")
            for t in (1, 2):
                alive[t].discard(vi)
            for t, o in ((1, 2), (2, 1)):
                if t not in clutch and len(alive[t]) == 1 and alive[o]:
                    clutch[t] = (next(iter(alive[t])), len(alive[o]))
        # Wiederbelebung (Sage, Clove …): Spieler stirbt ein zweites Mal oder holt > 10 s nach seinem Tod noch Kills
        # → Alive-Zählung stimmt nicht, Clutch für dieses Team nicht werten
        dead_t, revived = {}, set()
        for k in ks:
            ki, vi, tm = k.get("killer", {}).get("puuid"), k.get("victim", {}).get("puuid"), k.get("time_in_round_in_ms", 0)
            if ki in dead_t and tm - dead_t[ki] > 10000: revived.add(ki)
            if vi in dead_t: revived.add(vi)
            if vi: dead_t[vi] = tm
        if w in clutch and not any(team_of.get(pu) == w for pu in revived):
            pu, n = clutch[w]
            # überlebt → gewonnener 1vX; gestorben, Runde trotzdem gewonnen (Spike explodiert) → eigene Zählung „Spike-Clutch“
            if pu in ps and 1 <= n <= 5:
                ps[pu]["cl" if pu in alive[w] else "cs"][n - 1] += 1
        for pu in players:
            if rk.get(pu, 0) or pu in assisted or pu not in died or pu in traded:
                ps[pu]["kast"] += 1
            n = rk.get(pu, 0)
            if n >= 2: ps[pu]["mk"][min(n, 5) - 2] += 1
        eco, wp = {1: 0, 2: 0}, {1: [], 2: []}
        for st in rd.get("stats", []):
            pu = st.get("player", {}).get("puuid"); t = team_of.get(pu)
            if t:
                ec = st.get("economy") or {}
                eco[t] += ec.get("loadout_value") or 0
                wn = (ec.get("weapon") or {}).get("name") or (ec.get("weapon") or {}).get("id")
                if wn:
                    wp[t].append(wn)
                    if pu in ps: ps[pu]["wb"][wn] = ps[pu]["wb"].get(wn, 0) + 1
        r = {"w": w, "a1": atk1, "r": HD_RESULT.get(rd.get("result"), "T"), "eco": [eco[1], eco[2]], "wp": [sorted(wp[1]), sorted(wp[2])]}
        if rd.get("ceremony") == "CeremonyThrifty" and w:
            r["th"] = 1   # Riots eigene Thrifty-Zeremonie (nur eine Zeremonie pro Runde – Clutch/Ace verdrängen sie)
        if ks:
            r["fb"] = [players.get(ks[0].get("killer", {}).get("puuid"), {}).get("name"), players.get(ks[0].get("victim", {}).get("puuid"), {}).get("name"),
                       _wname(ks[0].get("weapon"))]
        if rd.get("plant"):
            pl = rd["plant"]; pu = (pl.get("player") or {}).get("puuid")
            r["pl"] = {"s": pl.get("site"), "by": players.get(pu, {}).get("name"), "t": round((pl.get("round_time_in_ms") or 0) / 1000)}
            if pu in ps: ps[pu]["pl"] += 1
        if rd.get("defuse"):
            dfu = rd["defuse"]; pu = (dfu.get("player") or {}).get("puuid")
            r["df"] = {"by": players.get(pu, {}).get("name")}
            if pu in ps: ps[pu]["df"] += 1
        rounds.append(r)
    out_players = []
    for pu, p in players.items():
        s, x = p.get("stats") or {}, ps[pu]
        shots = (s.get("headshots") or 0) + (s.get("bodyshots") or 0) + (s.get("legshots") or 0)
        out_players.append({
            "n": p.get("name"), "tag": p.get("tag"), "t": team_of.get(pu), "ag": (p.get("agent") or {}).get("name"),
            "acs": round((s.get("score") or 0) / nr), "k": s.get("kills", 0), "d": s.get("deaths", 0), "a": s.get("assists", 0),
            "adr": round(((s.get("damage") or {}).get("dealt") or 0) / nr), "hs": round(100 * (s.get("headshots") or 0) / shots) if shots else 0,
            "kast": round(100 * x["kast"] / nr), "fk": x["fk"], "fd": x["fd"], "mk": x["mk"], "cl": x["cl"], "cs": x["cs"], "pl": x["pl"], "df": x["df"],
            "wk": x["wk"], "wb": x["wb"],
        })
    md = g.get("metadata") or {}
    return {"rid": md.get("match_id"), "map": (md.get("map", {}).get("name") or "").lower(), "start": md.get("started_at"),
            "len": round((md.get("game_length_in_ms") or 0) / 1000), "rounds": rounds,
            "players": sorted(out_players, key=lambda p: (p["t"] or 9, -p["acs"]))}


def hd_match(m, region, budget):
    """Rundendaten zu einem fertigen OPL-Match suchen. budget = [verbleibende Anfragen]. Ergebnis im Cache `hdm:<id>`."""
    key = f"hdm:{m['id']}"
    old = core.cache.peek(key) or {}
    stale = old.get("done") and old.get("v", 1) < HD_VERSION   # gefunden, aber mit älterer Verdichtung
    # alle Maps durchsuchen – auch solche, zu denen OPL keine Spielerstatistik hat (Index passt so zur Match-Seite)
    maps = [mp for mp in m.get("maps", []) if mp.get("map") and mp.get("s1") is not None]
    # andere Map-Anzahl als beim letzten Versuch (neue Maps bei OPL oder geänderte Suche) → sofort neu suchen
    changed = not old.get("done") and old.get("games") is not None and len(old["games"]) != len(maps)
    if not changed:
        if (old.get("done") and not stale) or (not stale and old.get("tries", 0) >= HD_MAX_TRIES):
            return old
        # frisches Match (< 36 h): Riot-Daten kommen oft verzögert → schon nach 30 min erneut versuchen
        fresh = time.time() - (m.get("start") or 0) < 36 * 3600
        if not stale and old.get("last") and time.time() - old["last"] < (0.5 if fresh else HD_RETRY_H) * 3600:
            return old
    if not maps:
        return old
    with_pl = [mp for mp in maps if mp.get("players")]
    names1 = set().union(set(), *[_hd_names([p for p in mp["players"] if p["team"] == 1]) for mp in with_pl])
    names2 = set().union(set(), *[_hd_names([p for p in mp["players"] if p["team"] == 2]) for mp in with_pl])
    # Spieler mit Riot-ID (Kader aus dem Cache), abwechselnd aus beiden Teams; ohne OPL-Spielerliste → ganzer Kader
    ids = []
    for tk, names in (("t1", names1), ("t2", names2)):
        team = core.cache.peek(f"team:{m[tk]['id']}") or {}
        roster = [x["riot_id"] for x in team.get("members", []) if x.get("riot_id")]
        if not names:
            names.update(r.split("#")[0].strip().lower() for r in roster)
        ids.append([r for r in roster if r.split("#")[0].strip().lower() in names])
    order = [x for pair in zip(ids[0] + [None] * 3, ids[1] + [None] * 3) for x in pair if x][:4]
    found = (old.get("games") if not stale else None) or [None] * len(maps)
    if len(found) != len(maps):
        found = [None] * len(maps)
    used = {g["rid"] for g in found if g}
    start = m.get("start") or 0

    def consider(g):
        for i, mp in enumerate(maps):
            if found[i]:
                continue
            sm = _hd_fits(g, mp, names1, names2)
            rid = (g.get("metadata") or {}).get("match_id")
            if sm and rid not in used:
                found[i] = hd_condense(g, *sm); used.add(rid)
                return

    def ts(s):
        try:
            return calendar.timegm(time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S"))
        except Exception:
            return 0
    for rid in order:
        if all(found) or budget[0] <= 0:
            break
        name, tag = rid.split("#", 1)
        try:
            budget[0] -= 1
            d = core.henrik(f"/valorant/v4/matches/{region}/pc/{core.q(name)}/{core.q(tag)}?mode=custom&size=10")
            # bei mehreren Kandidaten gewinnt das Spiel, das zeitlich am nächsten am OPL-Termin liegt
            for g in sorted(d.get("data") or [], key=lambda g: abs(ts((g.get("metadata") or {}).get("started_at") or "") - start)):
                consider(g)
            if all(found) or budget[0] <= 0:
                break
            # ältere Spiele: gespeicherte Historie durchsuchen, passende per Match-ID nachladen
            budget[0] -= 1
            sm_list = core.henrik(f"/valorant/v1/stored-matches/{region}/{core.q(name)}/{core.q(tag)}?mode=custom&size=40").get("data") or []
            for x in sorted(sm_list, key=lambda x: abs(ts(x["meta"].get("started_at") or "") - start)):
                if all(found) or budget[0] <= 0:
                    break
                mid, mname = x["meta"].get("id"), (x["meta"].get("map", {}).get("name") or "").lower()
                sc = {x["teams"].get("red"), x["teams"].get("blue")}
                if mid in used or not any(not found[i] and mp["map"] == mname and {mp["s1"], mp["s2"]} == sc for i, mp in enumerate(maps)):
                    continue
                budget[0] -= 1
                g = core.henrik(f"/valorant/v4/match/{region}/{mid}").get("data") or {}
                consider(g)
        except core.HenrikError as e:
            log(f"  Rundendaten {m['id']}: {name}#{tag}: {e}")
    if stale and not all(found):
        # Neu-Verdichtung nicht komplett geklappt (z. B. Spiel nicht mehr in der Historie): alte Daten behalten, später erneut
        og = old.get("games") or []
        res = {**old, "games": [f or (og[i] if i < len(og) else None) for i, f in enumerate(found)], "last": time.time(),
               "tries_v": old.get("tries_v", 0) + 1}
        if res["tries_v"] >= HD_MAX_TRIES:
            res["v"] = HD_VERSION   # aufgeben: alte Verdichtung bleibt
        core.cache.set(key, res)
        return res
    fresh = time.time() - (m.get("start") or 0) < 36 * 3600
    # Versuche an frischen Matches zählen nicht gegen HD_MAX_TRIES
    res = {"games": found, "done": all(found), "tries": old.get("tries", 0) + (0 if fresh and not all(found) else 1), "last": time.time(), "v": HD_VERSION}
    core.cache.set(key, res)
    return res


def fetch_round_data(leagues, region, budget_n):
    """Für fertige OPL-Matches (Liga + K.-o.) ohne Rundendaten: suchen, höchstens budget_n Anfragen."""
    budget = [budget_n]
    mids = []
    for lg in leagues:
        mids += core.cache.peek(f"league_matches:{lg['id']}") or []
        for d in core.cache.peek(f"league_brackets:{lg['id']}") or []:
            b = core.cache.peek("bracket:" + d["url"]) or {}
            mids += [x["id"] for r in b.get("rounds", []) for x in r["matches"]]
    todo = []
    for mid in dict.fromkeys(mids):
        m = core.cache.peek(f"match:{mid}")
        h = core.cache.peek(f"hdm:{mid}") or {}
        if m and m.get("state") == "closed" and m.get("maps") and (not h.get("done") or h.get("v", 1) < HD_VERSION):
            todo.append(m)
    todo.sort(key=lambda m: -(m.get("start") or 0))   # neueste zuerst (ältere fallen aus der kurzen Historie)
    n0 = sum(1 for _ in todo)
    done = 0
    for m in todo:
        if budget[0] <= 0:
            break
        if hd_match(m, region, budget).get("done"):
            done += 1
    log(f"Rundendaten: {done} von {n0} offenen Matches gefunden ({budget_n - budget[0]} Anfragen)")


THRIFTY = 12500   # Thrifty = Runde gewonnen mit mind. 12.500 weniger Loadout als der Gegner – aus 188 Maps gegen Riots Zeremonie geprüft (trennt 107 Thrifties von 2405 normalen Runden fehlerfrei)


def _buy(v, pistol):
    return "Pistol" if pistol else "Eco" if v < 5000 else "Semi-Eco" if v < 10000 else "Semi-Buy" if v < 20000 else "Full Buy"


def hd_maps_agg(games):
    """Liga-weite Rundendaten je Map (unabhängig vom Team): Seitenbalance, Pistol-Folgerunde, Plants je Site
    mit Siegquote der Angreifer danach, Rundenausgänge, Thrifties."""
    out = {}
    for g in games:
        if not g:
            continue
        x = out.setdefault(g["map"], {"n": 0, "rounds": 0, "atk": 0, "pistol_conv": [0, 0], "plant": {}, "res": {}, "thrifty": 0, "wk": {}, "op": [0, 0], "op_ag": {}})
        x["n"] += 1
        for p in g.get("players", []):
            for w, c in (p.get("wk") or {}).items():
                x["wk"][w] = x["wk"].get(w, 0) + c
            opr = (p.get("wb") or {}).get("Operator", 0)   # Operator-Runden je Agent
            if opr and p.get("ag"):
                x["op_ag"][p["ag"]] = x["op_ag"].get(p["ag"], 0) + opr
        rs = g["rounds"]
        for i, r in enumerate(rs):
            if not r.get("w") or r.get("a1") is None:
                continue
            x["rounds"] += 1
            att = 1 if r["a1"] else 2
            x["atk"] += r["w"] == att
            x["res"][r.get("r", "T")] = x["res"].get(r.get("r", "T"), 0) + 1
            if r.get("pl"):
                p = x["plant"].setdefault(r["pl"]["s"], [0, 0]); p[1] += 1; p[0] += r["w"] == att
            if i in (0, 12) and i + 1 < len(rs) and rs[i + 1].get("w"):
                x["pistol_conv"][1] += 1; x["pistol_conv"][0] += rs[i + 1]["w"] == r["w"]
            if r.get("wp"):   # Team-Runden mit mind. einem Operator
                x["op"][1] += 2; x["op"][0] += sum("Operator" in side for side in r["wp"])
            lw, ll = r["eco"][r["w"] - 1], r["eco"][2 - r["w"]]
            if r.get("th") or ll - lw >= THRIFTY:
                x["thrifty"] += 1
    return out


def _eco_new():
    return {"after": {}, "vs": {}}


def _eco_add(e, rounds, side):
    """Economy-Verhalten eines Teams auf einer Map. after[Lage][Kaufart] = [gewonnen, Runden], Lage: Runde nach gewonnener (pw) bzw.
    verlorener Pistol (pl), nach 1 (l1) bzw. mind. 2 verlorenen Runden in Folge (l2). vs[eigene Kaufart][Kaufart Gegner] = [gewonnen, Runden].
    Pistol-Runden und Verlängerung (festes Startgeld) zählen nicht; nach dem Seitenwechsel beginnt die Serie neu."""
    streak = 0   # verlorene Runden in Folge in dieser Halbzeit
    for i, r in enumerate(rounds[:24]):
        if i == 12:
            streak = 0
        if not r.get("w"):
            streak = 0
            continue
        won = r["w"] == side
        if i not in (0, 12):
            own, opp = _buy(r["eco"][side - 1], False), _buy(r["eco"][2 - side], False)
            x = e["vs"].setdefault(own, {}).setdefault(opp, [0, 0]); x[1] += 1; x[0] += won
            prev = rounds[i - 1].get("w")
            key = None
            if i in (1, 13):
                key = ("pw" if prev == side else "pl") if prev else None
            elif streak:
                key = "l1" if streak == 1 else "l2"
            if key:
                x = e["after"].setdefault(key, {}).setdefault(own, [0, 0]); x[1] += 1; x[0] += won
        streak = 0 if won else streak + 1


def hd_team_agg(tid, match_ids):
    """Rundendaten aller Matches eines Teams zusammenfassen: je Map (Seiten, Pistol, Plants/Retakes je Site,
    Kaufarten, First Kills) und je Spieler (ADR, KAST, HS%, FK/FD, Multikills, Clutches, Werte je Map für das Form-Diagramm)."""
    maps, players, n_games, eco = {}, {}, 0, _eco_new()
    for mid in dict.fromkeys(match_ids):
        hd = core.cache.peek(f"hdm:{mid}") or {}
        m = core.cache.peek(f"match:{mid}") or {}
        if not any(hd.get("games") or []):
            continue
        side = 1 if str((m.get("t1") or {}).get("id")) == str(tid) else 2 if str((m.get("t2") or {}).get("id")) == str(tid) else None
        if not side:
            continue
        for g in hd["games"]:
            if not g:
                continue
            n_games += 1
            mp = maps.setdefault(g["map"], {"n": 0, "rounds": 0, "atk": [0, 0], "def": [0, 0], "pistol": [0, 0], "fk": [0, 0], "thrifty": [0, 0], "after_pl": {}, "op": [0, 0],
                                            "plant": {}, "retake": {}, "buy": {}})
            mp["n"] += 1
            _eco_add(eco, g["rounds"], side)
            first_team = {p["n"]: p["t"] for p in g["players"]}
            for i, r in enumerate(g["rounds"]):
                won = r["w"] == side
                mp["rounds"] += 1
                atk = None if r.get("a1") is None else ((side == 1) == r["a1"])
                if i in (0, 12):
                    mp["pistol"][1] += 1; mp["pistol"][0] += won
                if atk is True:
                    mp["atk"][1] += 1; mp["atk"][0] += won
                    if r.get("pl"):
                        x = mp["plant"].setdefault(r["pl"]["s"], [0, 0]); x[1] += 1; x[0] += won
                elif atk is False:
                    mp["def"][1] += 1; mp["def"][0] += won
                    if r.get("pl"):
                        x = mp["retake"].setdefault(r["pl"]["s"], [0, 0]); x[1] += 1; x[0] += won
                if r.get("fb"):
                    mp["fk"][1] += 1; mp["fk"][0] += first_team.get(r["fb"][0]) == side
                # Thrifty-Chance: eigenes Loadout mind. 12.500 unter dem gegnerischen (wie Riots „Thrifty“)
                own, opp = r["eco"][side - 1], r["eco"][2 - side]
                if (r.get("th") and won) or opp - own >= THRIFTY:
                    mp["thrifty"][1] += 1; mp["thrifty"][0] += won
                if r.get("wp"):
                    mp["op"][1] += 1; mp["op"][0] += "Operator" in r["wp"][side - 1]
                bt = _buy(r["eco"][side - 1], i in (0, 12))
                # Runde nach verlorener Pistol-Runde: Kaufart und Ergebnis (Force oder Eco?)
                if i in (1, 13) and i - 1 < len(g["rounds"]) and g["rounds"][i - 1]["w"] and g["rounds"][i - 1]["w"] != side:
                    x = mp["after_pl"].setdefault(bt, [0, 0]); x[1] += 1; x[0] += won
                x = mp["buy"].setdefault(bt, [0, 0]); x[1] += 1; x[0] += won
            nr = len(g["rounds"]) or 1
            for p in g["players"]:
                if p["t"] != side or not p.get("n"):
                    continue
                x = players.setdefault(p["n"].lower(), {"name": p["n"], "n": 0, "r": 0, "k": 0, "d": 0, "a": 0, "dmg": 0, "hs_w": 0, "kast_r": 0,
                                                        "fk": 0, "fd": 0, "mk": [0, 0, 0, 0], "cl": [0, 0, 0, 0, 0], "cs": [0, 0, 0, 0, 0], "pl": 0, "df": 0, "per": [], "ag": {}, "wk": {}, "wb": {}})
                x["n"] += 1; x["r"] += nr; x["k"] += p["k"]; x["d"] += p["d"]; x["a"] += p["a"]
                x["dmg"] += p["adr"] * nr; x["hs_w"] += p["hs"] * nr; x["kast_r"] += p["kast"] * nr / 100
                x["fk"] += p["fk"]; x["fd"] += p["fd"]
                x["mk"] = [a + b for a, b in zip(x["mk"], p["mk"])]; x["cl"] = [a + b for a, b in zip(x["cl"], p["cl"])]
                x["cs"] = [a + b for a, b in zip(x["cs"], p.get("cs") or [0] * 5)]; x["pl"] += p.get("pl", 0); x["df"] += p.get("df", 0)
                x["per"].append([str(mid), g["map"], p["adr"], p["kast"], p["hs"]])   # Form-Diagramm/Verlauf je Map
                for f in ("wk", "wb"):   # Kills je Waffe, gekaufte Waffen (Runden)
                    for w, c in (p.get(f) or {}).items():
                        x[f][w] = x[f].get(w, 0) + c
                if p.get("ag"):   # je Agent: Maps, Runden, Schaden, KAST-Runden
                    a = x["ag"].setdefault(p["ag"], [0, 0, 0, 0]); a[0] += 1; a[1] += nr; a[2] += p["adr"] * nr; a[3] += p["kast"] * nr / 100
    out_players = {}
    for k, x in players.items():
        r = x["r"] or 1
        out_players[k] = {"name": x["name"], "n": x["n"], "r": x["r"], "adr": round(x["dmg"] / r), "kast": round(100 * x["kast_r"] / r),
                          "hs": round(x["hs_w"] / r), "fk": x["fk"], "fd": x["fd"], "mk": x["mk"], "cl": x["cl"], "cs": x["cs"],
                          "pl": x["pl"], "df": x["df"], "per": x["per"],
                          "ag": {a: [v[0], round(v[2] / v[1]), round(100 * v[3] / v[1])] for a, v in x["ag"].items() if v[1]},
                          "wk": x["wk"], "wb": x["wb"]}
    return {"n": n_games, "maps": maps, "players": out_players, "eco": eco} if n_games else None


def league_history(matches, bmeta):
    """Verlauf: alle gespielten Matches einer Liga (Gruppenphase + K.-o.), neueste zuerst – für den Reiter „Verlauf“ mit Suche."""
    history = []
    for m in matches:
        if m.get("state") != "closed" or not (m.get("maps") or m.get("result")):
            continue
        mp = m.get("maps") or []
        w1, w2 = sum(x["s1"] > x["s2"] for x in mp), sum(x["s2"] > x["s1"] for x in mp)
        e = {"id": m["id"], "start": m.get("start"), "t1": m.get("t1"), "t2": m.get("t2"),
             "score": [w1, w2] if mp else [r.get("val") for r in (m.get("result") or [])][:2],
             "maps": [{"map": x["map"], "s1": x["s1"], "s2": x["s2"]} for x in mp],
             "players": sorted({p["name"] for x in mp for p in x.get("players", []) if p.get("name")})}
        if m["id"] in bmeta:
            e.update(stage=bmeta[m["id"]]["stage"], bracket=bmeta[m["id"]]["bracket"], wildcard=bmeta[m["id"]]["wildcard"])
        if any((core.cache.peek(f"hdm:{m['id']}") or {}).get("games") or []):
            e["hd"] = 1
        if m.get("mscore") and not mp:
            e["nomaps"] = 1   # Toornament: gespielt, aber ohne Map-Details
        history.append(e)
    history.sort(key=lambda e: -(e.get("start") or 0))
    return history


def brackets_export(lst, bmatch, vods):
    """Brackets einer Liga für die Playoff-Ansicht (mit Termin, Format, VODs aus den Match-Details)."""
    out = []
    for d, b in lst:
        rounds = []
        for r in b["rounds"]:
            ms = []
            for x in r["matches"]:
                m = bmatch.get(x["id"]) or {}
                ms.append({**x, "start": m.get("start"), "format": m.get("format"), "vods": vods.get(x["id"], []),
                           "maps": [{"map": mp["map"], "s1": mp["s1"], "s2": mp["s2"]} for mp in m.get("maps", [])],
                           "title": _bracket_title(r, x)})
            rounds.append({"key": r["key"], "titles": r["titles"], "matches": ms})
        entry = {"event": d["event"], "label": d["label"], "url": d["url"], "rounds": rounds}
        if not rounds:
            entry["empty"] = True
            # Gruppenphase läuft schon → ein nicht ausgelostes Turnier vor der Saison (Wildcard) fand nicht statt
            entry["note"] = ("Hat diese Saison nicht stattgefunden – auf OPL nie ausgelost."
                             if "Wildcard" in d.get("stage", "") else "Noch nicht ausgelost.")
        out.append(entry)
    return out


# --------------------------------------------------------------------------- Toornament (Uniliga bis Sommer 2023)
# Ältere Seasons liefen auf Toornament. Die öffentliche Seite lädt ihre Daten aus einer JSON-Schnittstelle:
# Stages, Matches (nur Ergebnis, keine Maps/Stats) und Teilnehmer (mit Riot-IDs). Einmal laden, nie wieder.
TM = "https://play.toornament.com"


def _tm_get(path):
    return json.loads(core.fetch(TM + "/api" + path, headers={"Accept": "application/json"}))


def _tm_all(path):
    out, off = [], 0
    while True:
        d = _tm_get(f"{path}&offset={off}&limit=50")
        out += d.get("items") or []
        total = (d.get("range") or {}).get("total") or 0
        off += 50
        if off >= total or not d.get("items"):
            return out
        time.sleep(0.3)


def _tm_logo(cf):
    lg = (cf or {}).get("logo") or {}
    return lg.get("logo_large") or lg.get("logo_medium") or ""


def tm_tournament(tid):
    """Toornament-Turnier in kompakter Form (Cache ohne Ablauf – vergangene Seasons ändern sich nicht)."""
    key = f"tm:{tid}"
    hit = core.cache.peek(key)
    if hit:
        return hit
    stages = [{"id": x["id"], "name": x["name"], "type": x["type"], "number": x["number"]}
              for x in _tm_get(f"/stages?tournament_ids={tid}").get("items") or []]
    matches = []
    for m in _tm_all(f"/matches?tournament_ids={tid}"):
        fmt = ((m.get("settings") or {}).get("format") or {})
        bo = 2 if fmt.get("type") == "home_and_away" else (fmt.get("options") or {}).get("nb_match_sets")
        matches.append({
            "id": m["id"], "stage": m["stage"]["id"], "group": m["group"]["number"], "gname": m["group"].get("name"),
            "round": m["round"]["number"], "number": m.get("number"), "status": m.get("status"), "bo": bo,
            "at": m.get("playedAt") or m.get("scheduledDatetime"),
            "opp": [{"pid": (o.get("participant") or {}).get("id"), "name": (o.get("participant") or {}).get("name"),
                     "logo": _tm_logo((o.get("participant") or {}).get("customFieldValues")),
                     "score": o.get("score"), "result": o.get("result"), "ff": bool(o.get("forfeit"))} for o in m.get("opponents") or []]})
    parts = [{"id": x["id"], "name": x["name"], "logo": _tm_logo(x.get("customFieldValues")),
              "lineup": [{"name": p.get("name"), "riot": (p.get("customFieldValues") or {}).get("riot_id")} for p in x.get("lineup") or []]}
             for x in _tm_all(f"/participants?tournament_ids={tid}")]
    res = {"id": tid, "stages": stages, "matches": matches, "participants": parts}
    core.cache.set(key, res)
    log(f"  Toornament {tid}: {len(stages)} Stages, {len(matches)} Matches, {len(parts)} Teams")
    return res


def _tm_norm(m):
    """Ergebnis vereinheitlichen: fehlendes Ergebnis einer Seite ergänzen; „maps“ = gewonnene Maps,
    „rounds“ = Rundensumme (BO2/Hin-Rückspiel: Toornament speichert dort die Runden statt der Maps)."""
    o = [dict(a) for a in m["opp"]]
    if len(o) == 2:
        r = [a.get("result") for a in o]
        inv = {"win": "loss", "loss": "win", "draw": "draw"}
        if r[0] and not r[1]:
            o[1]["result"] = inv.get(r[0])
        elif r[1] and not r[0]:
            o[0]["result"] = inv.get(r[1])
    m = {**m, "opp": o}
    sc = [a.get("score") for a in o]
    if len(o) != 2 or any(a.get("ff") for a in o) or not all(isinstance(v, int) for v in sc):
        return m
    if max(sc) > 3:
        m["rounds"] = sc
        mp = {"win": [2, 0], "loss": [0, 2], "draw": [1, 1]}.get(o[0].get("result")) if m.get("bo") == 2 or o[0].get("result") == "draw" else None
        if mp:
            m["maps"] = mp
    else:
        m["maps"] = sc
    return m


def _norm_team(n):
    return re.sub(r"[^a-z0-9]+", "", (n or "").lower())


def _ts(iso):
    if not iso:
        return None
    from datetime import datetime
    return datetime.fromisoformat(iso).timestamp()


ROUND_SE = ["Final", "Semifinal", "Quarterfinal", "Round of 16", "Round of 32"]


def tm_season(x, team_id):
    """Eine Toornament-Season in das OPL-Format umrechnen.
    team_id(name, pid) → kanonische Team-ID (OPL-ID bei gleichem Namen, sonst tm<Teilnehmer-ID>).
    → je Liga (Konfig-Eintrag): (Tabelle, Gruppenphasen-Matches, Brackets [(Eintrag, Bracket)], Match → Match, Match → Bracket-Infos, Kader)"""
    tms = [tm_tournament(t) for t in x["toornament"]]
    stages = {st["id"]: {**st, "tid": t["id"]} for t in tms for st in t["stages"]}
    raw = [_tm_norm(m) for t in tms for m in t["matches"]]
    parts = {p["id"]: p for t in tms for p in t["participants"]}

    def lineup(pid):
        return [v for p in (parts.get(pid) or {}).get("lineup") or [] for v in (p.get("name"), (p.get("riot") or "").split("#")[0]) if v]

    def team(o):
        if not o.get("pid"):
            return {"id": "-1", "name": "Freilos"}
        return {"id": team_id(o["name"], o["pid"], lineup(o["pid"])), "name": o["name"], "logo": o.get("logo") or ""}

    conv = {}
    for m in raw:
        st = stages.get(m["stage"]) or {}
        kind = {"pools": "round robin", "swiss": "swiss"}.get(st.get("type"), st.get("type", "").replace("_", " "))
        o = (m["opp"] + [{}, {}])[:2]
        sc = m.get("maps")
        conv[m["id"]] = {
            "id": "tm" + m["id"], "start": _ts(m["at"]), "state": "closed" if m["status"] == "completed" else "open",
            "format": f"{kind}, BO{m['bo']}" if m.get("bo") else kind, "t1": team(o[0]), "t2": team(o[1]),
            "maps": [], "veto": [], "first": None, "event": m["stage"],
            "result": [{"val": "FF" if a.get("ff") else (sc[i] if sc else None), "winner": a.get("result") == "win"} for i, a in enumerate(o)],
            **({"mscore": sc} if sc else {})}

    out = []
    for lg in x["leagues"]:
        gstage = next((st for st in stages.values() if st["name"] == lg["stage"]), None)
        if not gstage:
            continue
        n = league_number(lg) or "1"
        gm = [m for m in raw if m["stage"] == gstage["id"]]
        gms = [conv[m["id"]] for m in gm]
        # Tabelle aus den Ergebnissen (Toornament liefert keine Rangliste)
        swiss = gstage["type"] == "swiss"
        rows = {}
        for m in gm:
            if m["status"] != "completed" or len(m["opp"]) < 2 or not any(a.get("result") for a in m["opp"]):
                continue
            for i, a in enumerate(m["opp"]):
                if not a.get("pid"):
                    continue
                b = m["opp"][1 - i]
                r = rows.setdefault(a["pid"], {"pid": a["pid"], "name": a["name"], "logo": a.get("logo"), "group": m["group"],
                                                "p": 0, "w": 0, "d": 0, "l": 0, "mw": 0, "ml": 0, "opps": []})
                r["p"] += 1
                r["w"] += a.get("result") == "win"
                r["d"] += a.get("result") == "draw"
                r["l"] += a.get("result") == "loss"
                if m.get("maps"):
                    r["mw"] += m["maps"][i]; r["ml"] += m["maps"][1 - i]
                if m.get("rounds"):
                    r["rw"] = r.get("rw", 0) + m["rounds"][i]; r["rl"] = r.get("rl", 0) + m["rounds"][1 - i]
                if b.get("pid"):
                    r["opps"].append(b["pid"])
        for r in rows.values():
            r["pts"] = 2 * r["w"] + r["d"]
        for r in rows.values():
            r["bh"] = sum(rows[o]["w"] for o in r["opps"] if o in rows)   # Buchholz: Siege der Gegner
        groups = sorted({r["group"] for r in rows.values()})
        gname = {g: (chr(64 + g) if len(groups) > 1 else "") for g in groups}
        any_draw = any(r["d"] for r in rows.values())
        nr = sum(1 for m in gm if m.get("rounds"))
        has_rounds = nr > len(gm) / 2   # 1. Liga (BO2): Toornament speichert die Rundensumme statt der Maps
        diff = "round dif" if has_rounds else "map dif"
        cols = (["played", "wins"] + (["draws"] if any_draw else []) + ["losses", "tiebreaker", diff] if swiss
                else ["played", "wins", "draws", "losses", "points", diff])
        dkey = (lambda r: r.get("rw", 0) - r.get("rl", 0)) if has_rounds else (lambda r: r["mw"] - r["ml"])
        key = (lambda r: (-r["pts"], -r["bh"], -dkey(r), -r["mw"])) if swiss else (lambda r: (-r["pts"], -dkey(r), -r["mw"]))
        teams = []
        for g in groups:
            for i, r in enumerate(sorted([r for r in rows.values() if r["group"] == g], key=key)):
                stats = {"played": r["p"], "wins": r["w"], "draws": r["d"], "losses": r["l"], "points": r["pts"],
                         "tiebreaker": r["bh"], "map dif": r["mw"] - r["ml"], "round dif": r.get("rw", 0) - r.get("rl", 0)}
                teams.append({"group": gname[g], "id": team_id(r["name"], r["pid"], lineup(r["pid"])), "pid": r["pid"],
                              "url": f"{TM}/en_US/tournaments/{gstage['tid']}/participants/{r['pid']}/",
                              "name": r["name"], "rank": str(i + 1), "zone": "", "logo": r.get("logo") or "",
                              "stats": {c: str(stats[c]) for c in cols}})
        title = f"Uniliga VALORANT {x['label']} - {lg['name']} (Toornament)"
        st = {"title": title, "url": f"{TM}/en_US/tournaments/{gstage['tid']}/stages/{gstage['id']}/",
              "columns": cols, "groups": [gname[g] for g in groups if gname[g]], "teams": teams}
        # K.-o.-Stages dieser Liga (Ziffern im Namen; ohne Ziffern = Playoffs der 1. Liga)
        lst, bmatch, bmeta = [], {}, {}
        for bst in sorted(stages.values(), key=lambda s: (s["tid"], s["number"])):
            if bst["type"] in ("pools", "swiss"):
                continue
            digits = set(re.findall(r"\d", bst["name"])) or {"1"}
            if n not in digits:
                continue
            bm = sorted([m for m in raw if m["stage"] == bst["id"]], key=lambda m: (m["group"], m["round"], m.get("number") or 0))
            if not bm:
                continue
            de = bst["type"] == "double_elimination"
            ngr = max(m["group"] for m in bm)
            def rkey(m):
                if not de:
                    return m["round"]
                return {1: 2 * m["round"], 2: 2 * m["round"] + 1}.get(m["group"], 1000 + m["round"])
            def rtitle(m):
                if not de:
                    last = max(x_["round"] for x_ in bm)
                    k = last - m["round"]
                    return ROUND_SE[k] if k < len(ROUND_SE) else f"Round {m['round']}"
                if m["group"] == 1:
                    return f"UB Round {m['round']}"
                if m["group"] == 2:
                    return f"LB Round {m['round']}"
                return "Grand Final"
            # Ziele (Sieger/Verlierer) aus dem nächsten Auftritt der Teams im selben Bracket
            seq = sorted(bm, key=lambda m: (_ts(m["at"]) or 0, rkey(m)))
            nxt = {}
            for i, m in enumerate(seq):
                for a in m["opp"]:
                    if a.get("pid"):
                        later = next((y for y in seq[i + 1:] if any(b.get("pid") == a["pid"] for b in y["opp"])), None)
                        if later:
                            nxt[(m["id"], a["pid"])] = "tm" + later["id"]
            rounds = {}
            for m in bm:
                k = rkey(m)
                r = rounds.setdefault(k, {"key": k, "titles": ["", ""], "matches": []})
                pos = 1 if de and m["group"] == 2 else 0
                r["titles"][pos] = rtitle(m)
                w = [nxt[(m["id"], a["pid"])] for a in m["opp"] if a.get("pid") and a.get("result") == "win" and (m["id"], a["pid"]) in nxt]
                l = [nxt[(m["id"], a["pid"])] for a in m["opp"] if a.get("pid") and a.get("result") == "loss" and (m["id"], a["pid"]) in nxt]
                c = conv[m["id"]]
                r["matches"].append({
                    "id": c["id"], "pos": pos, "state": "closed" if m["status"] == "completed" else "open", "date": None,
                    "teams": [{**(c["t1"] if i == 0 else c["t2"]), "short": None, "score": ("FF" if a.get("ff") else (m.get("maps") or [None, None])[i]),
                               "cls": "--winner" if a.get("result") == "win" else "--loser" if a.get("result") == "loss" else ""}
                              for i, a in enumerate((m["opp"] + [{}, {}])[:2])],
                    "winner": w[:1], "loser": l[:1], "before": []})
            b = {"title": f"{bst['name']} | Toornament", "rounds": [rounds[k] for k in sorted(rounds)]}
            d = {"event": bst["id"], "label": bst["name"], "url": f"{TM}/en_US/tournaments/{bst['tid']}/stages/{bst['id']}/",
                 "stage": bst["name"], "final": [rounds[k]["matches"][0]["id"] for k in [max(rounds)] if len(rounds[k]["matches"]) == 1 and (not de or ngr >= 3)]}
            lst.append((d, b))
            for r in b["rounds"]:
                for xm in r["matches"]:
                    bmatch[xm["id"]] = conv[xm["id"][2:]]
                    bmeta[xm["id"]] = {"stage": _bracket_title(r, xm), "bracket": d["label"], "event": d["event"],
                                       "wildcard": "Wildcard" in bst["name"], "league": gstage["id"]}
        # Kader aus der Anmeldung (Riot-IDs), je kanonischer Team-ID
        rosters = {t["id"]: [{"opl_name": p["name"] or p["riot"], "riot_id": p["riot"] or "", "position": "Player"}
                             for p in (parts.get(t["pid"]) or {}).get("lineup") or [] if p.get("name") or p.get("riot")] for t in teams}
        out.append((lg, st, gms, lst, bmatch, bmeta, rosters))
    return out


def history_seasons(base):
    """Vergangene Seasons aus der Config (`history`). OPL-Ligen mit ID aus der URL; Toornament-Seasons
    (`toornament`: Turnier-IDs) nennen je Liga die Stage der Gruppenphase, die ID ist dann die Stage-ID."""
    return [{"key": x["key"], "label": x["label"], **({"toornament": x["toornament"]} if x.get("toornament") else {}),
             "leagues": [{**lg, "id": league_id(lg["url"]) if lg.get("url") else None, "season": x["key"]} for lg in x["leagues"]]}
            for x in base.get("history", [])]


HIST_VERSION = 3   # erhöhen, wenn sich das Crawlen ändert → vergangene Seasons einmal neu (Matches bleiben im Cache)


def crawl_history(base, deadline):
    """Vergangene Seasons einmalig crawlen: OPL (Tabelle, Matches, Brackets) bzw. Toornament (Turnier komplett).
    Eine Liga gilt als fertig, wenn alle Matches geladen und abgeschlossen sind – danach wird sie nie wieder abgefragt."""
    done = lambda k: isinstance(d := core.cache.peek(f"hist_done:{k}"), dict) and d.get("v", 0) >= HIST_VERSION
    todo = [(x, lg) for x in history_seasons(base) if not x.get("toornament") for lg in x["leagues"] if not done(lg["id"])]
    tm_todo = [x for x in history_seasons(base) if x.get("toornament") and not done("tm:" + x["key"])]
    if not todo and not tm_todo:
        return
    log(f"Historie: {len(todo)} OPL-Ligen, {len(tm_todo)} Toornament-Seasons offen")
    for x in tm_todo:
        if time.time() > deadline:
            log("Historie: Zeitbudget erreicht – Rest beim nächsten Lauf")
            return
        try:
            for t in x["toornament"]:
                tm_tournament(t)
            core.cache.set(f"hist_done:tm:{x['key']}", {"t": time.time(), "v": HIST_VERSION})
        except Exception as e:
            log(f"Historie {x['label']} (Toornament) fehlgeschlagen: {e}")
        core.cache.save()
    for x, lg in todo:
        if time.time() > deadline:
            log("Historie: Zeitbudget erreicht – Rest beim nächsten Lauf")
            return
        try:
            st = core.cache.peek("standing:" + lg["url"]) or core.opl_standings(lg["url"], refresh=True)
            log(f"Historie {st['title']}: {len(st['teams'])} Teams")
            crawl_matches(lg, refresh_course=not core.cache.peek("course:" + lg["url"]))
            course = core.cache.peek("course:" + lg["url"]) or {}
            ms = [core.cache.peek(f"match:{mid}") for mid in course.get("matches", [])]
            if ms and all(m and m.get("state") == "closed" for m in ms):
                core.cache.set(f"hist_done:{lg['id']}", {"t": time.time(), "v": HIST_VERSION})
            else:
                log(f"  noch nicht vollständig ({sum(1 for m in ms if m)}/{len(ms)} Matches)")
        except Exception as e:
            log(f"Historie {lg['name']} fehlgeschlagen: {e}")
        core.cache.save()


def _league_brackets(lg):
    """Brackets einer Liga aus dem Cache → (Liste (Eintrag, Bracket), Match-ID → Match, Match-ID → Bracket-Infos)."""
    lst, bmatch, bmeta = [], {}, {}
    for d in core.cache.peek(f"league_brackets:{lg['id']}") or []:
        b = core.cache.peek("bracket:" + d["url"])
        if not b:
            continue
        lst.append((d, b))
        for r in b["rounds"]:
            for x in r["matches"]:
                m = core.cache.peek(f"match:{x['id']}")
                if m:
                    bmatch[x["id"]] = m
                    bmeta[x["id"]] = {"stage": _bracket_title(r, x), "bracket": d["label"], "event": d["event"],
                                      "wildcard": "Wildcard" in d.get("stage", "") + d["label"], "league": lg["id"]}
    return lst, bmatch, bmeta


def _clean(m):
    """Ältere OPL-Matches enthalten teils Maps ohne Namen → weglassen."""
    if all(x.get("map") for x in m.get("maps") or []) and all(v.get("map") for v in m.get("veto") or []):
        return m
    return {**m, "maps": [x for x in m.get("maps") or [] if x.get("map")], "veto": [v for v in m.get("veto") or [] if v.get("map")]}


def export_history(data, base, current_leagues=()):
    """Vergangene Seasons exportieren: Liga-Dateien wie die aktuelle Season (ohne Ränge/Rundendaten),
    Teamdaten je Season unter data/s/<Season>/team-<ID>.json.
    → (Seasons für meta.json, Team-ID → [Teilnahmen], Match-Pool für „Alle Seasons“)"""
    seasons, team_seasons, pool = [], {}, {}
    H = history_seasons(base)
    # Toornament-Teams mit OPL-Teams (bzw. jüngeren Toornament-Seasons) verbinden: zuerst über den Namen,
    # sonst über gemeinsame Spieler (mind. 2 Namen aus Kader/Matches) – Teams haben sich beim Wechsel oft umbenannt
    names, players_of, resolved, used = {}, {}, {}, set()
    pname = lambda v: re.sub(r"\s+", " ", (v or "").strip().lower())
    for lg in list(current_leagues) + [lg for x in H if not x.get("toornament") for lg in x["leagues"]]:
        for t in (core.cache.peek("standing:" + lg["url"]) or {}).get("teams", []):
            names.setdefault(_norm_team(t["name"]), t["id"])
    for m in [core.cache.peek(k) for k in list(core.cache.data) if k.startswith("match:")]:
        for x_ in (m or {}).get("maps") or []:
            for p in x_.get("players") or []:
                tid = (m["t1"] if p.get("team") == 1 else m["t2"])["id"]
                players_of.setdefault(tid, set()).add(pname(p.get("name")))
    def team_id(name, pid, lineup=()):
        if pid in resolved:
            return resolved[pid]
        ln = {pname(v) for v in lineup if v}
        tid = names.get(_norm_team(name))
        if not tid and ln:
            best = max(((len(ln & ps), t) for t, ps in players_of.items() if t not in used), default=(0, None))
            tid = best[1] if best[0] >= 2 else None
        tid = tid or "tm" + str(pid)
        names.setdefault(_norm_team(name), tid)
        resolved[pid] = tid
        used.add(tid)
        players_of.setdefault(tid, set()).update(ln)
        return tid
    for x in H:
        sdir = data / "s" / x["key"]
        out_leagues = []
        items = []
        used.clear()   # eine Team-ID je Season nur einmal vergeben
        if x.get("toornament"):
            if not all(core.cache.peek(f"tm:{t}") for t in x["toornament"]):
                continue
            for lg, st, gms, lst, bmatch, bmeta, rosters in tm_season(x, team_id):
                items.append(({**lg, "id": st["url"].rstrip("/").split("/")[-1], "url": st["url"]}, st, gms, lst, bmatch, bmeta, rosters, True))
        else:
            for lg in x["leagues"]:
                st = standing(lg)
                if not st:
                    continue
                gms = [_clean(m) for m in (core.cache.peek(f"match:{mid}") for mid in core.cache.peek(f"league_matches:{lg['id']}") or []) if m]
                lst, bmatch, bmeta = _league_brackets(lg)
                items.append((lg, st, gms, lst, {k: _clean(m) for k, m in bmatch.items()}, bmeta, None, False))
        for lg, st, gms, lst, bmatch, bmeta, rosters, is_tm in items:
            ko = [m for mid, m in bmatch.items() if not bmeta[mid]["wildcard"]]
            meta = league_meta(gms)
            opl_by_team, paths = {}, {}
            finals = {fid for d, _ in lst for fid in d.get("final", [])}
            sdir.mkdir(parents=True, exist_ok=True)
            for t in st["teams"]:
                tid = t["id"]
                wc = [m for mid, m in bmatch.items() if bmeta[mid]["wildcard"] and tid in (m["t1"]["id"], m["t2"]["id"])]
                opl = opl_by_team[tid] = team_opl(tid, gms + ko, meta)
                if wc:
                    opl["matches"] = team_opl(tid, gms + ko + wc, meta)["matches"]   # Match-Liste komplett, Stats ohne Wildcard
                for e in opl["matches"]:
                    if e["id"] in bmeta:
                        e.update({k: v for k, v in bmeta[e["id"]].items() if k != "league"})
                ps = [{**p, "league": lg["id"]} for p in bracket_paths(tid, lst)]
                if is_tm:   # Toornament: Turniersieg nur im Finale, sonst (z. B. Relegation) „qualifiziert“
                    for p in ps:
                        if p.get("state") == "champion" and p["match"] not in finals:
                            p["state"] = "qualified"
                if ps:
                    paths[tid] = [{**p, "start": (bmatch.get(p["match"]) or {}).get("start"), "wildcard": bmeta.get(p["match"], {}).get("wildcard", False)} for p in ps]
                # Kader: Toornament-Anmeldung, sonst alle, die mind. eine Map gespielt haben (meistgespielte zuerst)
                members = rosters.get(tid) if rosters is not None else [
                    {"opl_name": p["name"], "riot_id": p["name"] + "#", "position": "Player"}
                    for p in sorted(opl["players"].values(), key=lambda p: -p["maps"])]
                (sdir / f"team-{tid}.json").write_text(json.dumps(
                    {"id": tid, "name": t["name"], "logo": t.get("logo"), "season": x["key"], "league": lg["id"],
                     **({"source": "toornament", "url": t.get("url")} if is_tm else {}),
                     "members": members or [], "stats": {}, "opl": opl, **({"brackets": paths[tid]} if ps else {})},
                    ensure_ascii=False, separators=(",", ":")))
                team_seasons.setdefault(tid, []).append({"s": x["key"], "l": lg["id"], "rank": t.get("rank"), "group": t.get("group") or "",
                                                         "name": t["name"]})
            for m in gms + ko:
                pool[m["id"]] = m
            overview = league_overview(gms + ko, opl_by_team, st["teams"])
            (data / f"league-{lg['id']}.json").write_text(json.dumps(
                {**st, "id": lg["id"], "name": lg["name"], "season": x["key"], "season_label": x["label"],
                 **({"source": "toornament"} if is_tm else {}),
                 "summaries": {}, "overview": overview, "movement": None,
                 "brackets": brackets_export(lst, bmatch, {}), "paths": paths, "gs_done": True,
                 "history": league_history(gms + list(bmatch.values()), bmeta), "updated": None},
                ensure_ascii=False, separators=(",", ":")))
            out_leagues.append({"id": lg["id"], "name": lg["name"], "url": lg["url"], "title": st["title"], "zones": [],
                                **({"source": "toornament"} if is_tm else {})})
        if out_leagues:
            seasons.append({"key": x["key"], "label": x["label"], "leagues": out_leagues,
                            **({"source": "toornament"} if x.get("toornament") else {})})
            log(f"Historie {x['label']}: {len(out_leagues)} Ligen exportiert")
    return seasons, team_seasons, pool


# Teamstärke (Elo). Werte an den Seasons ab Sommer 2024 geprüft: ~65 % der Maps richtig, Prozentwerte passen zur
# Wirklichkeit; die Tagesform (tau) sorgt dafür, dass BO2 nicht zu oft 1:1 prognostiziert werden.
ELO = {"k": 50, "margin": 1.5, "gap": 300, "carry": 0.6, "scale": 310, "tau": 150}


def export_strength(data, seasons):
    """Elo aus allen gespielten Maps seit Winter 23/24 → data/strength.json. Start je Liga (1./2./3. Liga im Abstand gap),
    zwischen zwei Seasons rückt jedes Team zum Startwert seiner Liga (Kader wechseln). Hohe Siege zählen mehr.
    Alle Maps eines Matches werden mit der Stärke vor dem Match bewertet."""
    R, teams, pre = {}, {}, {}
    for s in reversed(seasons):   # älteste zuerst
        lgs = [json.loads((data / f"league-{x['id']}.json").read_text(encoding="utf-8")) for x in s["leagues"]]
        level = {t["id"]: _int(re.sub(r"\D.*", "", L["name"]) or 3) or 3 for L in lgs for t in L["teams"]}
        base = lambda t: 1500 + ELO["gap"] * (2 - min(3, level.get(t, 3)))
        for t in level:
            R[t] = base(t) + ((R[t] - base(t)) * ELO["carry"] if t in R else 0)
        if s.get("current"):
            teams = {t: {"r0": round(R[t]), "h": []} for t in level}
        ms = {m["id"]: m for L in lgs for m in L["history"]}
        for m in sorted(ms.values(), key=lambda m: (m.get("start") or 0, m["id"])):
            mp = [(x["s1"], x["s2"]) for x in m["maps"] if x["s1"] != x["s2"]]
            a, b = str((m.get("t1") or {}).get("id")), str((m.get("t2") or {}).get("id"))
            if not mp:
                continue
            for t in (a, b):
                R.setdefault(t, base(t))
            diff = R[a] - R[b]
            p = 1 / (1 + 10 ** (-diff / 400))
            d = ELO["k"] * sum((1 + ELO["margin"] * (abs(x - y) - 6) / 12) * ((x > y) - p) for x, y in mp)
            R[a] += d
            R[b] -= d
            if s.get("current"):
                for t, sg in ((a, 1), (b, -1)):
                    if t in teams:
                        teams[t]["h"].append([m["id"], round(R[t]), round(sg * d), round(sg * diff), m.get("start")])
    for t, x in teams.items():
        x["r"] = round(R[t])
    (data / "strength.json").write_text(json.dumps({"scale": ELO["scale"], "tau": ELO["tau"], "teams": teams}, separators=(",", ":")))
    log(f"Teamstärke: {len(teams)} Teams")


# ------------------------------------------------------------------ News: Änderungen zwischen zwei Läufen
NEWS_DAYS = 120       # so lange bleibt eine Meldung gespeichert und sichtbar
RANK_GROUPS = ["Iron", "Bronze", "Silver", "Gold", "Platinum", "Diamond", "Ascendant", "Immortal", "Radiant"]


def _uid(url):
    m = re.search(r"/user/(\d+)", url or "")
    return m.group(1) if m else ""


def _rank_group(tier):
    return min(8, (tier - 3) // 3) if isinstance(tier, int) and tier >= 3 else -1


def news_snapshot(leagues, region, league_matches, bmatch):
    """Vergleichsstand für die News: Kader je Team, offene/geschlossene Matches. Nur was für den Vergleich nötig ist."""
    now, teams, matches, src = time.time(), {}, {}, {}
    for lg in leagues:
        st = core.cache.peek("standing:" + lg["url"])
        if not st:
            continue
        src[lg["id"]] = now - (core.cache.age("standing:" + lg["url"]) or 0)   # wann OPL zuletzt gelesen wurde
        for t in st["teams"]:
            team = core.cache.peek(f"team:{t['id']}")
            if not team:                    # steht in der Tabelle, Kader aber (noch) nicht geladen
                teams[t["id"]] = {"n": t["name"], "l": lg["id"], "t": 0, "m": None}
                continue
            mem = {}
            for m in team.get("members", []):
                u = _uid(m.get("opl_url"))
                if not u:
                    continue
                st = core.cache.peek(stats_key(region, m["riot_id"])) if m.get("riot_id") else None
                mem[u] = {"n": m["opl_name"], "p": m.get("position") or "", "r": m.get("riot_id") or "",
                          "k": ((st or {}).get("peak") or {}).get("tier")}
            teams[t["id"]] = {"n": t["name"], "l": lg["id"], "t": team.get("updated") or 0, "m": mem}
    for m in [m for ms in league_matches.values() for m in ms] + list(bmatch.values()):
        res = m.get("result") or []
        matches[m["id"]] = [m.get("start"), m.get("state") == "closed",
                            [str(x.get("val")) for x in res] if len(res) == 2 and all(x.get("val") not in (None, "") for x in res) else None,
                            [str((m.get(k) or {}).get("id") or "") for k in ("t1", "t2")], [(m.get(k) or {}).get("name") or "" for k in ("t1", "t2")], m.get("fetched")]
    return {"t": now, "src": src, "teams": teams, "matches": matches}


def _peaks(teams):
    """Person → [Riot-ID, Peak dieses Accounts, höchster Peak über alle Accounts]."""
    return {u: [m["r"], m["k"], m["k"]] for t in teams.values() for u, m in (t["m"] or {}).items() if m.get("r") and m.get("k") is not None}


def news_peaks(old, new):
    """Erstmals Immortal oder Radiant: je Person eine Meldung, auch bei mehreren Teams oder Teamwechsel.
    Die Rekorde stehen in snap["peaks"] und bleiben erhalten, wenn jemand gerade kein Team hat."""
    out, best = [], dict(old["peaks"] if "peaks" in old else _peaks(old["teams"]))
    for u, (r, k, _) in _peaks(new["teams"]).items():
        p = best.get(u)
        if not p:
            best[u] = [r, k, k]
            continue
        top = max(k, p[2])
        if p[0].lower() == r.lower() and _rank_group(k) > _rank_group(p[2]) and _rank_group(k) >= 7:   # anderer Account: nur merken
            tms = [t for t, x in new["teams"].items() if u in (x["m"] or {})]
            t = new["teams"][tms[0]]
            e = {"tm": tms[0], "l": t["l"], "u": u, "n": t["m"][u]["n"], "k": "peak", "b": RANK_GROUPS[_rank_group(k)], "tier": k,
                 "t": new["t"], "t0": old["t"]}
            if tms[1:]:
                e["tms"] = tms[1:]         # weitere Teams dieser Person
                l2 = next((new["teams"][x]["l"] for x in tms[1:] if new["teams"][x]["l"] != t["l"]), None)
                if l2:
                    e["l2"] = l2
            out.append(e)
        best[u] = [r, max(k, p[1]) if p[0].lower() == r.lower() else k, top]
    new["peaks"] = best
    return out


def news_diff(old, new):
    """Unterschiede zweier Stände als Meldungen. t = festgestellt, t0 = letzter Stand davor (dazwischen ist es passiert).
    Verändert `new`, wo ein alter Wert weiter gelten muss (leere Kaderseite, fehlende Riot-ID)."""
    out, ot, nt = [], old["teams"], new["teams"]
    leagues_old = {x["l"] for x in ot.values()}
    # Zeiten aus der Quelle, nicht vom Lauf: stündliche Läufe rechnen mit unveränderten OPL-Daten
    span = lambda l: {"t": new.get("src", {}).get(l) or new["t"], "t0": old.get("src", {}).get(l) or old["t"]}
    for tid, b in nt.items():
        a = ot.get(tid)
        base = {"tm": tid, "l": b["l"]}
        if not a:
            if b["l"] in leagues_old:      # neue Season = neue Ligen: kein Zugang
                out.append({**base, "k": "in", **span(b["l"])})
            continue
        if a.get("n") and a["n"] != b["n"]:   # Name kommt aus der Tabelle, nicht von der Kaderseite
            out.append({**base, "k": "name", "a": a["n"], "b": b["n"], **span(b["l"])})
        if a["m"] and not b["m"]:          # Kaderseite ohne Tabelle (Störung bei OPL): alten Kader behalten
            b["m"], b["t"] = a["m"], a["t"]
            continue
        if not a["m"]:                     # bisher kein Kader bekannt: nichts zu vergleichen
            continue
        base.update(t=b["t"] or new["t"], t0=a["t"] or old["t"])
        for u, y in b["m"].items():
            x = a["m"].get(u)
            who = {**base, "u": u, "n": y["n"]}
            if x is None:
                out.append({**who, "k": "join", "p": y["p"]})
                continue
            if x["p"] != y["p"]:
                out.append({**who, "k": "role", "a": x["p"], "b": y["p"]})
            if "r" not in x:               # Startbestand ohne Riot-ID und Rang
                continue
            if not y["r"]:
                y["r"], y["k"] = x["r"], x["k"]
        for u, x in a["m"].items():
            if u not in b["m"]:
                out.append({**base, "u": u, "n": x["n"], "k": "leave", "p": x["p"]})
    out += news_peaks(old, new)
    leagues_new = {x["l"] for x in nt.values()}
    for tid, a in ot.items():
        if tid not in nt and a["l"] in leagues_new:
            out.append({"tm": tid, "l": a["l"], "k": "out", **span(a["l"])})
    for mid, y in new.get("matches", {}).items():
        x = old.get("matches", {}).get(mid)
        if not x or x[3] != y[3] or not all(y[3]):   # Paarung stand noch nicht fest
            continue
        tid = next((t for t in y[3] if t in nt), None)
        if not tid:
            continue
        base = {"tm": tid, "op": y[3][1] if y[3][0] == tid else y[3][0], "on": y[4][1] if y[3][0] == tid else y[4][0],
                "l": nt[tid]["l"], "m": mid, "t": y[5] or new["t"], "t0": x[5] or old["t"]}
        l2 = nt.get(base["op"], {}).get("l")
        if l2 and l2 != base["l"]:         # ligaübergreifend (Relegation, Playoffs 2./3. Liga): in beiden Ligen zeigen
            base["l2"] = l2
        if not x[1] and not y[1] and x[0] and y[0] and abs(x[0] - y[0]) >= 1800:
            out.append({**base, "k": "moved", "a": x[0], "b": y[0]})
        if x[1] and y[1] and x[2] and y[2] and x[2] != y[2]:
            flip = y[3][0] != tid
            out.append({**base, "k": "score", "a": x[2][::-1] if flip else x[2], "b": y[2][::-1] if flip else y[2]})
    return out


def news_merge(news, add):
    """Neue Meldungen anfügen. Ab- und Zugang desselben Spielers binnen 30 Tagen = Wechsel (fr/to = Team-ID);
    kurz verschwunden und beim selben Team wieder da (3 Tage) = keine Meldung."""
    for e in sorted(add, key=lambda e: (e["t"], e["k"] == "join")):   # Abgänge vor Zugängen
        if e["k"] in ("join", "leave"):
            other = "leave" if e["k"] == "join" else "join"
            pair = [x for x in news if x["k"] == other and x["u"] == e["u"] and not x.get("to") and not x.get("fr")]
            same = next((x for x in pair if x["tm"] == e["tm"] and e["k"] == "join" and e["t"] - x["t"] < 3 * 86400), None)
            if same:
                news.remove(same)
                continue
            p = next((x for x in reversed(pair) if x["tm"] != e["tm"] and e["t"] - x["t"] < 30 * 86400), None)
            if p:
                j, l = (e, p) if e["k"] == "join" else (p, e)
                j["fr"], l["to"] = l["tm"], j["tm"]
        news.append(e)
    return news


def news_ranks(news, snap, region):
    """Hängt an Zu- und Abgänge den aktuellen Rang: rk = [Tier, Name, Stand]. Ohne Team wird niemand mehr aktualisiert,
    dann bleibt der letzte bekannte Rang stehen (auch wenn der Spieler später aus dem Cache fällt)."""
    rid = {}
    for k in list(core.cache.data):
        if k.startswith("riot:"):
            rid[_uid(k)] = core.cache.peek(k)
    for t in snap["teams"].values():
        rid.update({u: m["r"] for u, m in (t["m"] or {}).items() if m.get("r")})
    for e in news:
        if e["k"] not in ("join", "leave") or not rid.get(e["u"]):
            continue
        s = core.cache.peek(stats_key(region, rid[e["u"]])) or {}
        cur = s.get("current")
        if s.get("updated") and cur is not None:
            ranked = (cur.get("tier") or 0) >= 3
            e["rk"] = [cur["tier"] if ranked else 0, (cur.get("name") or "") if ranked else "", round(s["updated"])]


def news_seed(seed, now):
    """Rückblick vor dem ersten Lauf: config/news_seed.json enthält ältere Kaderstände nur als OPL-Nummern (keine Namen).
    Namen kommen aus dem Cache; wer dort nicht mehr vorkommt, wird übersprungen."""
    names = {}
    for k in list(core.cache.data):
        m = re.search(r"/user/(\d+)-(.+)$", k)
        if m:
            names.setdefault(m.group(1), urllib.parse.unquote(m.group(2)))
    for t in now["teams"].values():
        names.update({u: m["n"] for u, m in (t["m"] or {}).items()})
    news, snaps = [], []
    for s in seed["snaps"]:
        snaps.append({"t": s["t"], "teams": {tid: {"n": "", "l": lid, "t": s["t"], "m": {u: {"n": names.get(u, ""), "p": seed["pos"][p]} for u, p in mem.items()}}
                                             for lid, tms in s["leagues"].items() for tid, mem in tms.items()}})
    for a, b in zip(snaps, snaps[1:] + [now]):
        news_merge(news, [e for e in news_diff(a, b) if "u" not in e or e["n"]])
    return news


def save_season_ranks(season, leagues, region, league_matches, now=None):
    """Ø-Rang (Top 5) je Team und Season festhalten, Cache-Schlüssel `season_ranks`: {Season: {start, end, begun}}.
    `start` = letzter Stand vor dem ersten Match, danach eingefroren; `end` läuft bis zum Saisonwechsel in config/leagues.json mit
    und bleibt dann stehen. Je {t, teams: {ID: [Elo, Stufe, Spieler mit Rang]}}. Player + Captain nach OPL-Position, damit alle Stände vergleichbar sind."""
    if not season:
        return
    now = now or time.time()
    ranks, bans = {}, season_bans()
    for lg in leagues:
        for t in (core.cache.peek("standing:" + lg["url"]) or {}).get("teams", []):
            top = (core.team_summary(t["id"], region, None, bans) or {}).get("top5")
            if top:
                ranks[t["id"]] = [top["elo"], top["tier"], top["n"]]
    if not ranks:
        return
    old = core.cache.peek("season_ranks") or {}
    cur = dict(old.get(season) or {})
    if not cur.get("begun") and any(m.get("maps") or m.get("state") == "closed" or (m.get("start") or now + 1) <= now
                                    for ms in league_matches.values() for m in ms):
        cur["begun"] = 1
    for k in ("end",) if cur.get("begun") else ("start", "end"):
        cur[k] = {"t": round(now), "teams": {**(cur.get(k) or {}).get("teams", {}), **ranks}}   # fehlt ein Team kurz, bleibt sein letzter Wert
    core.cache.set("season_ranks", {**old, season: cur})


def export_news(data, leagues, region, league_matches, bmatch):
    """Vergleicht den Datenstand mit dem des letzten Laufs und schreibt data/news.json (alle Ligen, neueste zuerst)."""
    new = news_snapshot(leagues, region, league_matches, bmatch)
    if not new["teams"]:
        return
    old, news = core.cache.peek("news_snap"), list(core.cache.peek("news") or [])
    if old:
        # Liga ohne Tabelle in diesem Lauf: Teams nicht als ausgeschieden melden
        have = {t["l"] for t in new["teams"].values()}
        for tid, t in old["teams"].items():
            if t["l"] in {lg["id"] for lg in leagues} - have:
                new["teams"].setdefault(tid, t)
                new["src"].setdefault(t["l"], old["src"].get(t["l"]))
        # Match in diesem Lauf nicht lesbar: alten Stand behalten, sonst ginge eine Verlegung verloren
        for mid, m in old["matches"].items():
            if all(t in new["teams"] for t in m[3]) and (m[0] or new["t"]) > new["t"] - 60 * 86400:
                new["matches"].setdefault(mid, m)
        news_merge(news, news_diff(old, new))
    else:
        f = HERE / "config" / "news_seed.json"
        if f.exists():
            news = news_seed(json.loads(f.read_text(encoding="utf-8")), new)
        new["peaks"] = _peaks(new["teams"])
    news = [e for e in news if e["t"] > new["t"] - NEWS_DAYS * 86400][-1500:]
    news_ranks(news, new, region)
    core.cache.set("news_snap", new)
    core.cache.set("news", news)
    # Namen und Logos aller vorkommenden Teams (auch ausgeschiedener)
    st = {t["id"]: t for lg in leagues for t in (core.cache.peek("standing:" + lg["url"]) or {}).get("teams", [])}
    teams = {}
    for tid in {e[k] for e in news for k in ("tm", "op", "fr", "to") if e.get(k)}:
        t, l = st.get(tid), new["teams"].get(tid, {}).get("l", "")
        teams[tid] = [t["name"] if t else (core.cache.peek(f"team:{tid}") or {}).get("name") or next((e["on"] for e in news if e.get("op") == tid), "Team " + tid),
                      (t or {}).get("logo") or "", l]
    def item(e):
        m = (new["teams"].get(e["tm"], {}).get("m") or {}).get(e.get("u"))
        # noch im Kader → Profil verlinkbar (c), mit dem aktuellen Namen
        return {**{k: v for k, v in e.items() if k != "u"}, **({"c": 1, "n": m["n"]} if m else {})}
    (data / "news.json").write_text(json.dumps(
        {"days": NEWS_DAYS, "teams": teams, "items": [item(e) for e in sorted(news, key=lambda e: -e["t"])]},
        ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    log(f"News: {len(news)} Meldungen")


def update_former(season, news, snap, now=None):
    """Ehemalige je Season festhalten, Cache-Schlüssel `former`: {Season: {since, teams: {Team: {OPL-Nutzer: {n, p, r, t, t0, to}}}}}.
    Quelle sind nur die Abgänge aus dem Kadervergleich (News). Namen aus Spielberichten reichen nicht: dort stehen auch umbenannte
    Accounts und von OPL vertauschte Gegner. Eigener Speicher, weil News nach NEWS_DAYS verfallen. Wer zurückkommt, fällt wieder raus."""
    now = now or time.time()
    old = core.cache.peek("former") or {}
    cur = old.get(season) or {"since": now if old else 0, "teams": {}}   # neue Season: zählt nur, wer danach noch im Kader stand (t0)
    rid = {_uid(k): core.cache.peek(k) for k in list(core.cache.data) if k.startswith("riot:")}
    teams = {tid: dict(ps) for tid, ps in cur["teams"].items()}
    for e in news:
        if e["k"] == "leave" and e.get("u") and e["t0"] >= cur["since"]:
            x = teams.setdefault(e["tm"], {}).get(e["u"]) or {}
            if e["t"] > x.get("t", 0):     # Riot-ID vom Abgang behalten: darunter stehen die Spiele für dieses Team
                teams[e["tm"]][e["u"]] = {"n": e["n"], "p": e.get("p") or "", "r": rid.get(e["u"]) or "",
                                          "t": e["t"], "t0": e["t0"]}
            if e.get("to"):
                teams[e["tm"]][e["u"]]["to"] = e["to"]
    for tid, ps in teams.items():
        here = (snap["teams"].get(tid) or {}).get("m") or {}
        for u in [u for u in ps if u in here]:
            del ps[u]
    core.cache.set("former", {**old, season: {**cur, "teams": {tid: ps for tid, ps in teams.items() if ps}}})
    return teams


def export_former(data, season, region, names):
    """Hängt an die Teamdateien der laufenden Season `former`: wer im Kader stand und nicht mehr eingetragen ist (neueste zuerst).
    Manager, Coach und Analyst nur, wenn sie gespielt haben. Rang = letzter bekannter Stand, wird nicht mehr aktualisiert."""
    n, snap = 0, core.cache.peek("news_snap") or {"teams": {}}
    for tid, ps in update_former(season, core.cache.peek("news") or [], snap).items():
        f = data / f"team-{tid}.json"
        if not ps or not f.exists():
            continue
        team, out = json.loads(f.read_text(encoding="utf-8")), []
        played = {**((team.get("opl_wc") or {}).get("players") or {}), **((team.get("opl") or {}).get("players") or {})}
        for u, x in sorted(ps.items(), key=lambda kv: (-kv[1]["t"], kv[1]["n"].lower())):
            if x["p"] not in ("Player", "Captain", "Stand-In") and x["r"].split("#")[0].lower() not in played and x["n"].lower() not in played:
                continue
            st = core.cache.peek(stats_key(region, x["r"])) if x["r"] else None
            if st:
                team["stats"].setdefault(x["r"].lower(), st)
            out.append({"opl_name": x["n"], "position": x["p"], "riot_id": x["r"], "t": x["t"], "t0": x["t0"],
                        **({"to": [x["to"], names[x["to"]]]} if x.get("to") in names and u in ((snap["teams"].get(x["to"]) or {}).get("m") or {}) else {})})
        if out:
            n += len(out)
            f.write_text(json.dumps({**team, "former": out}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    log(f"Ehemalige Spieler: {n}")


def export_search(data, meta_leagues, opl_by_team):
    """Kleiner Index für die globale Suche (wird erst beim Öffnen der Suche geladen): Teams, Spieler, Matches der aktuellen Season."""
    teams, players, matches = [], [], {}
    for lg in meta_leagues:
        L = json.loads((data / f"league-{lg['id']}.json").read_text(encoding="utf-8"))
        for t in L["teams"]:
            teams.append([lg["id"], t["id"], t["name"], t.get("logo") or ""])
            P = (opl_by_team.get(t["id"]) or {}).get("players") or {}
            seen = set()
            for m in (core.cache.peek(f"team:{t['id']}") or {}).get("members", []):
                riot, nick = (m.get("riot_id") or "").split("#")[0], m.get("opl_name") or ""
                op = P.get(riot.lower()) or P.get(nick.lower())   # wie memberKey() auf der Seite
                key = op["name"].lower() if op else riot.lower() or nick.lower()
                if key and key not in seen:
                    seen.add(key)
                    players.append([lg["id"], t["id"], key, nick or riot, riot if riot.lower() != nick.lower() else ""])
        for m in L["history"]:
            if m["maps"]:
                ids = {t["id"] for t in L["teams"]}
                own = next((str(x["id"]) for x in (m["t1"], m["t2"]) if str(x["id"]) in ids), None)
                if own:
                    matches[m["id"]] = [lg["id"], own, m["id"], m["t1"]["name"], m["t2"]["name"], ":".join(map(str, m["score"])), m.get("start"), m.get("stage") or ""]
    (data / "search.json").write_text(json.dumps({"teams": teams, "players": players, "matches": sorted(matches.values(), key=lambda m: -(m[6] or 0))},
                                                 ensure_ascii=False, separators=(",", ":")))
    log(f"Suche: {len(teams)} Teams, {len(players)} Spieler, {len(matches)} Matches")


def export_demographics(data, leagues, opl_by_team):
    """Demografie der aktuellen Season (Seite nur per Link: #l=…&demo). Angaben aus den OPL-Profilen.
    Veröffentlicht wird je Spieler nur Alter, Geschlecht, Land, Team und Liga-Stats – keine Namen."""
    rows, teams = [], {}
    for lg in leagues:
        st = core.cache.peek("standing:" + lg["url"]) or {}
        for t in st.get("teams", []):
            teams[t["id"]] = {"n": t["name"], "logo": t.get("logo"), "l": lg["id"]}
            team = core.cache.peek(f"team:{t['id']}") or {}
            P = (opl_by_team.get(t["id"]) or {}).get("players") or {}
            for m in team.get("members", []):
                url = m.get("opl_url")
                pe = core.cache.peek("person:" + url) if url else None
                co = core.cache.peek("country:" + url) if url else None
                if not pe and not co:
                    continue
                op = P.get((m.get("riot_id") or "").split("#")[0].lower()) or P.get((m.get("opl_name") or "").lower()) or {}
                r = {"l": lg["id"], "t": t["id"]}
                if pe and pe.get("age"):
                    r["a"] = pe["age"]
                if pe and pe.get("gender"):
                    r["g"] = pe["gender"]
                if co and co.get("cc"):
                    r["c"], r["cn"] = co["cc"], co.get("name", "")
                if op.get("maps"):
                    r.update({"maps": op["maps"], "acs": op.get("acs"), "kd": op.get("kd")})
                rows.append(r)
    (data / "demographics.json").write_text(json.dumps({"updated": time.time(), "teams": teams, "players": rows},
                                                       ensure_ascii=False, separators=(",", ":")))
    log(f"Demografie: {len(rows)} Spieler, {sum(1 for r in rows if 'a' in r)} mit Alter")


def export(out, leagues, region, repo, ref, base_cfg, state=None):
    data = out / "data"
    data.mkdir(parents=True, exist_ok=True)
    meta_leagues = []
    team_ids = set()
    team_league = {}   # Team-ID → Liga-ID (Links in Brackets auf Teamseiten anderer Ligen)
    league_matches = {lg["id"]: [m for m in (core.cache.peek(f"match:{mid}") for mid in
                                  core.cache.peek(f"league_matches:{lg['id']}") or []) if m]
                      for lg in leagues}
    opl_by_team, opl_all_by_team, paths_by_team, gs_by_team = {}, {}, {}, {}
    metas = {lid: league_meta(ms) for lid, ms in league_matches.items()}
    # K.-o.-Brackets (Wildcard, Playoffs, Relegation) aller Ligen
    league_brackets, bmatch, bmeta = {}, {}, {}
    for lg in leagues:
        lst = []
        for d in core.cache.peek(f"league_brackets:{lg['id']}") or []:
            b = core.cache.peek("bracket:" + d["url"])
            if not b:
                continue
            lst.append((d, b))
            for r in b["rounds"]:
                for x in r["matches"]:
                    m = core.cache.peek(f"match:{x['id']}")
                    if m:
                        bmatch[x["id"]] = m
                        bmeta[x["id"]] = {"stage": _bracket_title(r, x), "bracket": d["label"], "event": d["event"],
                                          "wildcard": "Wildcard" in d.get("stage", "") + d["label"], "league": lg["id"]}
        league_brackets[lg["id"]] = lst
    all_brackets = [x for lst in league_brackets.values() for x in lst]
    # Vorschau-Brackets (Vorlage aus der Vorsaison), solange OPL das Event noch nicht angelegt hat
    templates = core.cache.peek(TPL_KEY) or []
    cur_seed = {}   # (Liga-Nr., Gruppe, Platz) → Team nach aktuellem Tabellenstand
    for lg in leagues:
        for t in (standing(lg) or {}).get("teams", []):
            cur_seed[(league_number(lg), t.get("group") or "", _int(t["rank"]))] = {"id": t["id"], "name": t["name"], "logo": t.get("logo")}
    def template_for(lg):
        n, real = league_number(lg), {d.get("stage") for d, _ in league_brackets.get(lg["id"], [])}
        out = []
        for tp in templates:
            if n not in tp["digits"] or tp["stage"] in real:
                continue
            rounds = [{"key": r["key"], "titles": r["titles"], "matches": [{**x, "slots": [
                {**sl, "team": cur_seed.get((sl["seed"]["n"], sl["seed"]["group"], sl["seed"]["rank"]))} if sl.get("seed") else sl
                for sl in x["slots"]]} for x in r["matches"]]} for r in tp["rounds"]]
            out.append({"event": "tpl-" + tp["stage"], "label": tp["label"], "template": True, "source": tp["source"],
                        "digits": tp["digits"], "url": tp["url"], "rounds": rounds})
        return out
    bracket_league = {d["event"]: lid for lid, lst in league_brackets.items() for d, _ in lst}
    hd_stats = []
    for lg in leagues:
        st = standing(lg)
        if not st:
            continue
        summaries = {}
        for t in st["teams"]:
            # Statistik = Gruppenphase + Playoffs/Relegation; Wildcardturnier nur optional (Umschalter, Standard aus)
            bm = [m for m in bmatch.values() if t["id"] in (m["t1"]["id"], m["t2"]["id"])]
            ko = [m for m in bm if not bmeta[m["id"]]["wildcard"]]
            wc = [m for m in bm if bmeta[m["id"]]["wildcard"]]
            opl = opl_by_team[t["id"]] = team_opl(t["id"], league_matches[lg["id"]] + ko, metas[lg["id"]])
            gs_by_team[t["id"]] = team_opl(t["id"], league_matches[lg["id"]], metas[lg["id"]]) if ko else opl
            hd = hd_team_agg(t["id"], [m["id"] for m in league_matches[lg["id"]] + ko])
            if hd:
                opl["hd"] = hd
            if wc:
                full = team_opl(t["id"], league_matches[lg["id"]] + ko + wc, metas[lg["id"]])
                opl["matches"] = full["matches"]          # Match-Liste immer komplett
                opl_all_by_team[t["id"]] = full
                hdw = hd_team_agg(t["id"], [m["id"] for m in league_matches[lg["id"]] + ko + wc])
                if hdw:
                    full["hd"] = hdw
            for e in opl["matches"]:
                if e["id"] in bmeta:
                    e.update({k: v for k, v in bmeta[e["id"]].items() if k != "league"})
                if any((core.cache.peek(f"hdm:{e['id']}") or {}).get("games") or []):
                    e["hd"] = 1   # Rundendaten vorhanden → Match-Seite lädt data/match-<id>.json
            paths_by_team[t["id"]] = [{**p, "league": bracket_league.get(p["event"])} for p in bracket_paths(t["id"], all_brackets)]
            # aktive Spieler = mind. ein Ligaspiel; ohne gespielte Matches → OPL-Position
            active = set(opl["players"]) if opl["maps_played"] else None
            summaries[t["id"]] = core.team_summary(t["id"], region, active, season_bans())
        ko_league = [m for mid, m in bmatch.items() if bmeta[mid]["league"] == lg["id"] and not bmeta[mid]["wildcard"]]
        overview = league_overview(league_matches[lg["id"]] + ko_league, opl_by_team, st["teams"])
        # Rundendaten je Map der Liga (Gruppenphase + K.-o. dieser Liga, ohne Wildcard)
        lg_games = [g for m in league_matches[lg["id"]] + ko_league for g in ((core.cache.peek(f"hdm:{m['id']}") or {}).get("games") or []) if g]
        for mpn, v in hd_maps_agg(lg_games).items():
            if mpn in overview["maps"]:
                overview["maps"][mpn]["hd"] = v
        # Economy: Liga-Ø zum Vergleich (alle Teams zusammen)
        if lg_games:
            overview["eco"] = _eco_new()
            for g in lg_games:
                for side in (1, 2):
                    _eco_add(overview["eco"], g["rounds"], side)
        vods = match_vods(league_matches[lg["id"]] + list(bmatch.values()), st.get("title", ""))
        for t in st["teams"]:
            for o in (opl_by_team.get(t["id"]), opl_all_by_team.get(t["id"])):
                for e in (o or {}).get("matches", []):
                    if e["id"] in vods:
                        e["vods"] = vods[e["id"]]
        # Brackets dieser Liga für die Playoff-Ansicht (mit Termin, Format, VODs aus den Match-Details)
        brackets_out = brackets_export(league_brackets.get(lg["id"], []), bmatch, vods)
        log(f"  {lg['name']}: {len(vods)} Matches mit VOD")
        prev = rank_history(lg, st, gs_by_team)   # Tabelle: nur Gruppenphase
        movement = {"md": prev["md"], "src": prev["src"], "ranks": prev["ranks"]} if prev else None
        # Seitenleiste nach der Gruppenphase: Stand jedes Teams in den K.-o.-Runden (Termin des nächsten Matches dazu)
        lpaths = {}
        for t in st["teams"]:
            ps = [{**p, "start": (bmatch.get(p["match"]) or {}).get("start"),
                   "wildcard": bmeta.get(p["match"], {}).get("wildcard", False)} for p in paths_by_team.get(t["id"], [])]
            if ps:
                lpaths[t["id"]] = ps
        gms = league_matches[lg["id"]]
        gs_done = bool(gms) and all(m.get("state") == "closed" for m in gms)
        # Verlauf: alle gespielten Matches der Liga (Gruppenphase + K.-o. dieser Liga), für den Reiter „Verlauf“ mit Suche
        ko_all = [m for mid, m in bmatch.items() if bmeta[mid]["league"] == lg["id"]]
        history = league_history(gms + ko_all, bmeta)
        # Übersicht für das Log/die Zusammenfassung des Laufs: erkannt, gespielt (ohne kampflose Siege/Freilose), mit Rundendaten
        played = [e for e in history if e["maps"]]
        n_hd = sum(1 for e in played if e.get("hd"))
        n_v = sum(1 for e in played if e.get("hd") and (core.cache.peek(f"hdm:{e['id']}") or {}).get("v", 1) >= HD_VERSION)
        hd_stats.append((lg["name"], len(history), len(played), n_hd, n_v))
        log(f"  {lg['name']}: {len(history)} Matches erkannt, {len(played)} gespielt (ohne kampflose/Freilose), "
            f"{n_hd} mit Rundendaten ({n_v} aktuell, Version {HD_VERSION})")
        (data / f"league-{lg['id']}.json").write_text(json.dumps(
            {**st, "id": lg["id"], "name": lg["name"], "summaries": summaries, "overview": overview, "movement": movement, "brackets": brackets_out + template_for(lg),
             "paths": lpaths, "gs_done": gs_done, "history": history,
             "updated": time.time() - (core.cache.age("standing:" + lg["url"]) or 0)},
            ensure_ascii=False, separators=(",", ":")))
        meta_leagues.append({"id": lg["id"], "name": lg["name"], "url": lg["url"], "title": st["title"],
                             "zones": lg.get("zones") or []})
        team_ids.update(t["id"] for t in st["teams"])
        team_league.update({t["id"]: lg["id"] for t in st["teams"]})


    # Rundendaten je Match (eigene Datei, wird erst auf der Match-Seite geladen)
    n_hd = 0
    for key in [k for k in list(core.cache.data) if k.startswith("hdm:")]:
        v = core.cache.peek(key) or {}
        if any(v.get("games") or []):
            mid = key[4:]
            m = core.cache.peek(f"match:{mid}") or {}
            (data / f"match-{mid}.json").write_text(json.dumps(
                {"id": mid, "t1": m.get("t1"), "t2": m.get("t2"), "maps": v["games"]}, ensure_ascii=False, separators=(",", ":")))
            n_hd += 1
    log(f"Rundendaten: {n_hd} Matches exportiert")

    # Zusammenfassung des GitHub-Laufs (Actions → Lauf öffnen): Matches und Rundendaten je Liga
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary and hd_stats:
        rows = "\n".join(f"| {n} | {a} | {b} | {c} ({round(100 * c / b) if b else 0} %) | {v} |" for n, a, b, c, v in hd_stats)
        tot = [sum(x[i] for x in hd_stats) for i in range(1, 5)]
        with open(summary, "a", encoding="utf-8") as f:
            f.write("### Matches und Rundendaten\n\n| Liga | erkannt | gespielt (ohne kampflose/Freilose) | mit Rundendaten | davon aktuelle Version |\n"
                    f"|---|---|---|---|---|\n{rows}\n| **Gesamt** | {tot[0]} | {tot[1]} | {tot[2]} ({round(100 * tot[2] / tot[1]) if tot[1] else 0} %) | {tot[3]} |\n\n")

    rank_times = []
    for tid in team_ids:
        team = core.cache.peek(f"team:{tid}")
        if not team:
            continue
        stats = {}
        for m in team["members"]:
            if m.get("riot_id"):
                s = core.cache.peek(stats_key(region, m["riot_id"]))
                if s:
                    stats[m["riot_id"].lower()] = s
                    if s.get("updated") and s.get("current"):
                        rank_times.append(s["updated"])
        gs = opl_by_team.get(tid) or {"maps": {}, "players": {}, "matches": [], "agents": [], "maps_played": 0}
        full = opl_all_by_team.get(tid)
        extra = {}
        if full:   # Teamseite: Umschalter „inkl. Wildcardturnier“ (Standard aus)
            extra["opl_wc"] = {k: full[k] for k in ("maps", "players", "agents", "maps_played", "record")}
            extra["opl_wc"]["hd"] = full.get("hd")
        if paths_by_team.get(tid):
            extra["brackets"] = paths_by_team[tid]
        # Land (Flagge) von der OPL-Spielerseite an die Mitglieder hängen
        members = []
        for m in team["members"]:
            c = core.cache.peek("country:" + m["opl_url"]) if m.get("opl_url") else None
            members.append({**m, "cc": c["cc"], "country": c.get("name", "")} if c and c.get("cc") else m)
        (data / f"team-{tid}.json").write_text(json.dumps(
            {**team, "members": members, "stats": stats, "opl": gs, **extra}, ensure_ascii=False, separators=(",", ":")))

    export_demographics(data, leagues, opl_by_team)

    # Vergangene Seasons + „Alle Seasons“ je Team (nur Teams mit mehr als einer Season)
    cur_season = base_cfg.get("season") or {"key": "cur", "label": "Aktuelle Season"}
    hist_seasons, team_seasons, pool = export_history(data, base_cfg, leagues)
    for lg in leagues:
        st = standing(lg) or {}
        for t in st.get("teams", []):
            team_seasons.setdefault(t["id"], []).insert(0, {"s": cur_season["key"], "l": lg["id"], "rank": t.get("rank"),
                                                            "group": t.get("group") or "", "name": t["name"]})
        for m in league_matches[lg["id"]]:
            pool[m["id"]] = m
    for mid, m in bmatch.items():
        if not bmeta[mid]["wildcard"]:
            pool[mid] = m
    pool_list = list(pool.values())
    n_all = 0
    for tid, ss in team_seasons.items():
        if len(ss) < 2:
            continue
        o = team_opl(tid, pool_list)
        (data / f"team-{tid}-all.json").write_text(json.dumps(
            {"opl": {k: o[k] for k in ("maps", "players", "matches", "agents", "maps_played", "record")}},
            ensure_ascii=False, separators=(",", ":")))
        n_all += 1
    log(f"Alle Seasons: {n_all} Teams mit mehreren Seasons")

    export_strength(data, [{"current": True, "leagues": meta_leagues}] + hist_seasons)
    try:
        save_season_ranks((base_cfg.get("season") or {}).get("key"), leagues, region, league_matches)
    except Exception as e:
        log(f"Saison-Ränge fehlgeschlagen: {e}")
    export_search(data, meta_leagues, opl_by_team)
    try:
        export_news(data, leagues, region, league_matches, bmatch)
    except Exception as e:   # News sind Beiwerk – der Export soll daran nicht scheitern
        log(f"News fehlgeschlagen: {e!r}")
    try:
        export_former(data, cur_season["key"], region, {t["id"]: t["name"] for lg in leagues for t in (standing(lg) or {}).get("teams", [])})
    except Exception as e:
        log(f"Ehemalige Spieler fehlgeschlagen: {e!r}")

    (data / "meta.json").write_text(json.dumps({
        "generated": time.time(),
        "repo": repo, "ref": ref, "region": region,
        "workflow": "update.yml",
        "schedule_minute": base_cfg.get("schedule_minute", 17),
        "opl_daily": base_cfg.get("opl_daily", "23:00"),
        # Rang-Updates: neuestes und ältestes Spieler-Update (stündlich werden die ältesten zuerst erneuert)
        "ranks_updated": max(rank_times) if rank_times else None,
        "ranks_oldest": min(rank_times) if rank_times else None,
        "opl_updated": max([core.cache.peek("standing:" + lg["url"]) and
                            time.time() - (core.cache.age("standing:" + lg["url"]) or 0) or 0 for lg in leagues] or [0]),
        "leagues": meta_leagues,
        "team_league": team_league,
        "seasons": [{**cur_season, "current": True, "leagues": meta_leagues}] + hist_seasons,
        "team_seasons": team_seasons,
    }, ensure_ascii=False, indent=1))

    if state is not None:
        try:
            mirror_images(Path(state), out)
        except Exception as e:   # Bilder sind Beiwerk – der Export soll daran nicht scheitern
            log(f"  Bilder: {e}")
    for f in (HERE / "web").iterdir():
        if f.is_file():
            shutil.copy(f, out / f.name)
    (out / ".nojekyll").write_text("")
    log(f"Export: {len(meta_leagues)} Ligen, {len(team_ids)} Teams → {out}")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--state", default=str(HERE / ".state"), help="Ordner für Cache + Liga-Liste")
    p.add_argument("--out", default=str(HERE / "_site"), help="Ausgabeordner der Webseite")
    p.add_argument("--league", default="all", help="'all', Event-ID oder Standing-URL")
    p.add_argument("--team", default="", help="Team-ID: nur dieses Team, komplett neu")
    p.add_argument("--add-league", default="", help="neue Standing-URL dauerhaft hinzufügen")
    p.add_argument("--add-league-name", default="", help="Anzeigename der neuen Liga")
    p.add_argument("--budget-minutes", type=float, default=30, help="max. Zeit für Spieler-Updates")
    p.add_argument("--stats-max-age", type=float, default=50, help="Stats älter als X min neu laden")
    p.add_argument("--export-only", action="store_true")
    p.add_argument("--history-minutes", type=float, default=0, help="max. Zeit für das einmalige Crawlen vergangener Seasons")
    p.add_argument("--round-requests", type=int, default=0, help="max. HenrikDev-Anfragen für Rundendaten (OPL-Matches als Custom-Games)")
    p.add_argument("--matches-only", action="store_true", help="nur OPL-Matches crawlen (keine API-Anfragen)")
    p.add_argument("--quick", action="store_true",
                   help="schnell: Tabelle + Matches + Rundendaten neu, Kader/Riot-IDs aus dem Cache, keine Rang-Updates")
    p.add_argument("--skip-opl", action="store_true",
                   help="OPL nicht abfragen (Standings/Kader/Matches aus dem Cache), nur Ranked-Stats aktualisieren")
    a = p.parse_args()

    state, out = Path(a.state), Path(a.out)
    state.mkdir(parents=True, exist_ok=True)
    cache_file = state / "cache.json"
    if not cache_file.exists() and (HERE / ".cache.json").exists() and not os.environ.get("GITHUB_ACTIONS"):
        shutil.copy(HERE / ".cache.json", cache_file)   # lokaler Start: vorhandenen Cache übernehmen
    core.use_cache(cache_file, autosave=False)
    deadline = time.time() + a.budget_minutes * 60

    if a.add_league:
        add_league(state, a.add_league.strip(), a.add_league_name.strip())
    base_cfg, leagues = load_leagues(state)
    region = base_cfg.get("region", "eu")
    has_key = bool(os.environ.get("HENRIKDEV_API_KEY"))
    if not has_key and not a.export_only:
        log("WARNUNG: kein HENRIKDEV_API_KEY – es werden nur OPL-Daten aktualisiert")

    if not a.export_only and not a.skip_opl:
        try:
            build_templates(base_cfg)
        except Exception as e:
            log(f"Bracket-Vorlagen fehlgeschlagen: {e}")
    if a.history_minutes > 0 and not a.export_only and not a.skip_opl:
        try:
            crawl_history(base_cfg, time.time() + a.history_minutes * 60)
        except Exception as e:
            log(f"Historie fehlgeschlagen: {e}")
    if not a.export_only:
        try:
            fetch_youtube(base_cfg)
        except Exception as e:
            log(f"YouTube fehlgeschlagen: {e}")
    try:
        if a.matches_only:
            for lg in leagues if a.league in ("", "all") else [x for x in leagues if x["id"] == league_id(a.league)]:
                log(lg["name"]); crawl_matches(lg)
        elif not a.export_only:
            sel = leagues
            if a.league not in ("", "all"):
                sel = [lg for lg in leagues if lg["id"] == league_id(a.league) or lg["url"] == a.league]
                if not sel:
                    sys.exit(f"Liga nicht gefunden: {a.league}")

            if a.team:
                # Manuelles Team-Update: Kader, Riot-IDs und alle Spieler sofort neu
                team = core.opl_team(a.team, refresh=True, refresh_ids=True)
                for lg in sel if a.league not in ("", "all") else []:
                    crawl_matches(lg)
                log(f"Team {team['name']}: {len(team['members'])} Mitglieder")
                if has_key:
                    refresh_players([m["riot_id"] for m in team["members"] if m.get("riot_id")],
                                    region, deadline, force=True)
            else:
                riot_ids = []
                for lg in sel:
                    # --skip-opl (stündlicher Lauf): OPL nur lesen, wenn noch gar nichts im Cache ist
                    st = (core.cache.peek("standing:" + lg["url"]) if a.skip_opl else None) \
                        or core.opl_standings(lg["url"], refresh=True)
                    log(f"{st['title']}: {len(st['teams'])} Teams" + (" (OPL aus Cache)" if a.skip_opl else " (Kader aus Cache)" if a.quick else ""))
                    for t in st["teams"]:
                        # --quick: Kader nur laden, wenn das Team neu ist
                        team = core.cache.peek(f"team:{t['id']}") if a.skip_opl or a.quick else None
                        if not team:
                            # täglicher OPL-Lauf: Kader + Riot-IDs komplett neu
                            try:
                                team = core.opl_team(t["id"], refresh=True, refresh_ids=not (a.skip_opl or a.quick))
                            except Exception as e:
                                log(f"  Kader {t['name']} fehlgeschlagen: {e}")
                                team = core.cache.peek(f"team:{t['id']}")
                                if not team:
                                    continue
                        riot_ids += [m["riot_id"] for m in team["members"] if m.get("riot_id")]
                    if not a.skip_opl:
                        crawl_matches(lg)
                    core.cache.save()
                if has_key and a.round_requests > 0:
                    try:   # vor den Rang-Updates: Custom-Games fallen schnell aus der kurzen Riot-Historie
                        fetch_round_data(sel, region, a.round_requests)
                    except Exception as e:
                        log(f"Rundendaten fehlgeschlagen: {e}")
                    core.cache.save()
                if has_key and not a.quick:
                    refresh_players(riot_ids, region, deadline, max_age=a.stats_max_age * 60)
    finally:
        core.cache.save()

    repo = os.environ.get("GITHUB_REPOSITORY", "")
    ref = os.environ.get("GITHUB_REF_NAME", "main")
    export(out, leagues, region, repo, ref, base_cfg, state)
    core.cache.save()   # Tabellen-Historie (für die Pfeile) sichern


if __name__ == "__main__":
    main()
