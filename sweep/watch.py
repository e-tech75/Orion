#!/usr/bin/env python3
"""
Orion kabelvakt: fartøy som ligger stille eller går sakte over sjøkabler og rørledninger
i åpent farvann → hendelser (kind "cable") i snapshot.json.

Kjøres etter sweep.py, ships.py, infra.py og offshore.py. Leser:
  snapshot.json (skrives tilbake), ships.json, infra.json, offshore.json, forrige snapshot (for varighet).

Regler (samme som kartets røde ring i appen):
  - fart < 3 kn, ikke fortøyd, AIS-posisjon < 60 min gammel
  - < 0,75 km fra en tele-/strømkabel (Nord-Europa) eller en rørledning på norsk sokkel
  - > 12 km fra kabel-/rørendepunkter og landingspunkter (havn, ilandføring)
  - > 5 km fra innretninger over havflaten (forsyning og beredskap er normalt)
  - fritidsbåter tas ikke med; fiske og undervannsarbeid bare når de ligger for anker

Hendelse (alvorlighet 2, «Betydelig») når fartøyet ligger for anker, eller har ligget der i minst 6 timer.
Kortere opphold vises bare som rød ring i kartet. Kandidater huskes i snapshot["cableWatch"].

Bare standardbiblioteket. Bruk:
  python3 watch.py --snapshot snapshot.json --ships ships.json --infra infra.json \
      --offshore offshore.json [--previous previous.json]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sweep as core  # noqa: E402  (region_of, score, iso)

NOW = dt.datetime.now(dt.timezone.utc)
RADIUS_KM = 0.75
SHORE_KM = 12.0
PLATFORM_KM = 5.0
COAST_KM = 4.0
MIN_LINGER_H = 6.0

# Vanlige flaggstater (MMSI-MID) i våre farvann
FLAGS = {
    "257": "Norge", "258": "Norge", "259": "Norge", "219": "Danmark", "220": "Danmark", "265": "Sverige",
    "266": "Sverige", "230": "Finland", "231": "Færøyene", "251": "Island", "211": "Tyskland", "218": "Tyskland",
    "244": "Nederland", "245": "Nederland", "246": "Nederland", "205": "Belgia", "226": "Frankrike",
    "227": "Frankrike", "228": "Frankrike", "232": "Storbritannia", "233": "Storbritannia",
    "234": "Storbritannia", "235": "Storbritannia", "261": "Polen", "273": "Russland", "275": "Latvia",
    "276": "Estland", "277": "Litauen", "209": "Kypros", "210": "Kypros", "212": "Kypros", "215": "Malta",
    "229": "Malta", "248": "Malta", "249": "Malta", "256": "Malta", "236": "Gibraltar", "237": "Hellas",
    "239": "Hellas", "240": "Hellas", "241": "Hellas", "255": "Madeira", "304": "Antigua og Barbuda",
    "305": "Antigua og Barbuda", "308": "Bahamas", "309": "Bahamas", "311": "Bahamas", "351": "Panama",
    "352": "Panama", "353": "Panama", "354": "Panama", "355": "Panama", "356": "Panama", "357": "Panama",
    "370": "Panama", "371": "Panama", "372": "Panama", "373": "Panama", "374": "Panama", "412": "Kina",
    "413": "Kina", "414": "Kina", "477": "Hongkong", "518": "Cookøyene", "538": "Marshalløyene",
    "563": "Singapore", "564": "Singapore", "565": "Singapore", "566": "Singapore", "572": "Tuvalu",
    "613": "Kamerun", "616": "Komorene", "620": "Komorene", "626": "Gabon", "636": "Liberia", "637": "Liberia",
    "667": "Sierra Leone", "671": "Togo",
}
KIND_TEXT = {"tele": "telekabel", "strøm": "strømkabel", "rør": "rørledning"}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def load(path: str | None):
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def parts_of(geom: dict) -> list[list]:
    t = (geom or {}).get("type")
    if t == "LineString":
        return [geom.get("coordinates") or []]
    if t == "MultiLineString":
        return list(geom.get("coordinates") or [])
    return []


def km(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371 * math.asin(min(1.0, math.sqrt(h)))


def seg_km(lat, lon, s) -> float:
    lon1, lat1, lon2, lat2 = s[0], s[1], s[2], s[3]
    kx, ky = 111.32 * math.cos(math.radians(lat)), 110.57
    ax, ay = (lon1 - lon) * kx, (lat1 - lat) * ky
    bx, by = (lon2 - lon) * kx, (lat2 - lat) * ky
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    t = 0.0 if l2 == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / l2))
    px, py = ax + t * dx, ay + t * dy
    return math.hypot(px, py)


class Index:
    """Rutenett på 0,25° over linjestykker (lon1, lat1, lon2, lat2, type, navn)."""

    def __init__(self):
        self.grid: dict[tuple, list] = {}

    def add(self, s):
        la0, la1 = math.floor((min(s[1], s[3]) - 0.02) * 4), math.floor((max(s[1], s[3]) + 0.02) * 4)
        lo0, lo1 = math.floor((min(s[0], s[2]) - 0.04) * 4), math.floor((max(s[0], s[2]) + 0.04) * 4)
        if (la1 - la0 + 1) * (lo1 - lo0 + 1) > 4000:
            return
        for a in range(la0, la1 + 1):
            for b in range(lo0, lo1 + 1):
                self.grid.setdefault((a, b), []).append(s)

    def near(self, lat, lon):
        return self.grid.get((math.floor(lat * 4), math.floor(lon * 4)), [])


class PointIndex:
    def __init__(self, pts):
        self.grid: dict[tuple, list] = {}
        for lon, lat in pts:
            self.grid.setdefault((math.floor(lat * 4), math.floor(lon * 4)), []).append((lat, lon))

    def within(self, lat, lon, dist_km) -> bool:
        a0, b0 = math.floor(lat * 4), math.floor(lon * 4)
        for a in range(a0 - 1, a0 + 2):
            for b in range(b0 - 1, b0 + 2):
                for la, lo in self.grid.get((a, b), []):
                    if km(lat, lon, la, lo) < dist_km:
                        return True
        return False


def build(infra: dict | None, offshore: dict | None):
    idx = Index()
    shore: list[tuple] = []
    plats: list[tuple] = []

    def add_lines(fc, kind, only_nord=False):
        for f in (fc or {}).get("features", []):
            p = f.get("properties") or {}
            if only_nord and not p.get("nord"):
                continue
            # Planlagte kabler (idriftsettelse senere enn i år) overvåkes ikke
            rfs = str(p.get("rfs") or "")[:4]
            if rfs.isdigit() and int(rfs) > NOW.year:
                continue
            name = p.get("n") or ""
            for part in parts_of(f.get("geometry")):
                pts = [(float(c[0]), float(c[1])) for c in part if isinstance(c, list) and len(c) >= 2]
                if len(pts) < 2:
                    continue
                shore.extend([pts[0], pts[-1]])
                for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
                    if y1 < 48 and y2 < 48:
                        continue
                    idx.add((x1, y1, x2, y2, kind, name))

    if infra:
        add_lines(infra.get("cables"), "tele", only_nord=True)
        add_lines(infra.get("power"), "strøm")
        for f in (infra.get("landings") or {}).get("features", []):
            c = (f.get("geometry") or {}).get("coordinates")
            if c:
                shore.append((c[0], c[1]))
    if offshore:
        add_lines(offshore.get("pipelines"), "rør")
        for f in (offshore.get("facilities") or {}).get("features", []):
            p = f.get("properties") or {}
            c = (f.get("geometry") or {}).get("coordinates")
            if c and p.get("cat") not in ("havbunn", None):
                plats.append((c[0], c[1]))
    return idx, PointIndex(shore), PointIndex(plats)


def candidates(ships_doc: dict, idx: Index, shore: PointIndex, plats: PointIndex,
               coast: PointIndex | None = None) -> list[dict]:
    fields = ships_doc.get("fields") or []
    pos = {k: i for i, k in enumerate(fields)}
    out = []
    for row in ships_doc.get("ships") or []:
        def g(k):
            i = pos.get(k)
            return row[i] if i is not None and i < len(row) else None
        try:
            lat, lon, sog = float(g("lat")), float(g("lon")), g("sog")
        except (TypeError, ValueError):
            continue
        if sog is None or float(sog) >= 3.0:
            continue
        nav, typ, age = g("navstat"), g("type"), g("age_min") or 0
        try:
            mmsi = int(g("mmsi"))
        except (TypeError, ValueError):
            continue
        # Bare ekte skip: MMSI 2xx–7xx (ikke bøyer, AtoN, fiskeredskap) med oppgitt skipstype
        if not (200_000_000 <= mmsi < 800_000_000) or not typ:
            continue
        nm = (g("name") or "").upper()
        if any(w in nm for w in ("BUOY", "BOUY", "BØYE", "BOYE", "NET ", "GARN")):
            continue
        if nav == 5 or (age or 0) > 60 or typ in (36, 37):
            continue
        anchored = nav == 1
        # Fiske, undervannsarbeid og fartøy med begrenset manøvreringsevne (anlegg/dykking): bare ved anker
        if (typ in (30, 33) or nav == 3) and not anchored:
            continue
        best, best_d = None, RADIUS_KM
        dlat = RADIUS_KM / 110.0
        for s in idx.near(lat, lon):
            if lat < min(s[1], s[3]) - dlat or lat > max(s[1], s[3]) + dlat:
                continue
            d = seg_km(lat, lon, s)
            if d < best_d:
                best, best_d = s, d
        if not best:
            continue
        if shore.within(lat, lon, SHORE_KM) or plats.within(lat, lon, PLATFORM_KM):
            continue
        if coast and coast.within(lat, lon, COAST_KM):
            continue
        out.append({"mmsi": int(g("mmsi")), "lat": lat, "lon": lon, "sog": float(sog), "nav": nav, "type": typ,
                    "name": (g("name") or "").strip(), "len": g("len"), "kind": best[4], "cable": best[5],
                    "dist": round(best_d, 2), "anchored": anchored})
    return out


def parse_t(s):
    try:
        return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        return None


def hours_text(h: float) -> str:
    if h < 1:
        return f"{max(1, round(h * 60))} min"
    return f"{h:.0f} t" if h >= 3 else f"{h:.1f} t".replace(".", ",")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", required=True)
    ap.add_argument("--ships", required=True)
    ap.add_argument("--infra")
    ap.add_argument("--offshore")
    ap.add_argument("--previous")
    ap.add_argument("--coast")
    a = ap.parse_args()

    snap = load(a.snapshot)
    ships = load(a.ships)
    if not snap or not ships or not ships.get("ships"):
        log("Kabelvakt: mangler snapshot eller skipsdata – hopper over")
        return 0
    idx, shore, plats = build(load(a.infra), load(a.offshore))
    if not idx.grid:
        log("Kabelvakt: ingen kabel-/rørdata – hopper over")
        return 0

    prev = load(a.previous) or {}
    prev_since = {w["mmsi"]: w["since"] for w in prev.get("cableWatch", []) if "mmsi" in w and "since" in w}
    prev_ids = {e["id"] for e in prev.get("events", [])}

    coast_doc = load(a.coast) or {}
    coast = PointIndex([tuple(p) for p in coast_doc.get("pts", [])]) if coast_doc.get("pts") else None
    if coast is None:
        log("Kabelvakt: mangler kystlinje – bruker bare endepunkt-regelen")
    cands = candidates(ships, idx, shore, plats, coast)
    watch, events = [], []
    for c in cands:
        since = prev_since.get(c["mmsi"]) or core.iso(NOW)
        watch.append({"mmsi": c["mmsi"], "since": since})
        hours = (NOW - (parse_t(since) or NOW)).total_seconds() / 3600
        # Bare betydelige tilfeller blir hendelser: for anker, eller over kabel/rør i minst 6 t.
        # Kortere opphold vises bare som rød ring i kartet.
        if not (c["anchored"] or hours >= MIN_LINGER_H):
            continue
        sev = 2
        name = c["name"] or f"MMSI {c['mmsi']}"
        flag = FLAGS.get(str(c["mmsi"])[:3])
        what = KIND_TEXT.get(c["kind"], "kabel")
        target = f"{what} {c['cable']}".strip() if c["cable"] else what
        if c["anchored"]:
            state = "for anker"
        elif c["sog"] < 0.5:
            state = "ligger stille"
        else:
            state = f"{c['sog']:.1f} kn".replace(".", ",")
        summary = " · ".join(x for x in [
            state.capitalize(),
            f"{int(c['dist'] * 1000)} m fra {target}",
            f"i {hours_text(hours)}",
            flag,
        ] if x)
        ev = core.event(
            id=f"kabel:{c['mmsi']}", kind="cable", source="AIS + kabelkart",
            title=f"{name} over {what}", summary=summary,
            detail=(f"Fartøyet har ligget {'for anker ' if c['anchored'] else ''}over eller tett ved {target} "
                    f"i åpent farvann siden {since[11:16]} UTC. Det kan ha naturlige årsaker (venter på los, "
                    f"vær, arbeid), men er verdt å følge med på."),
            lat=c["lat"], lon=c["lon"], time=since,
            url=f"https://www.marinetraffic.com/no/ais/details/ships/mmsi:{c['mmsi']}",
        )
        ev["severity"] = sev
        ev["score"] = round(core.score(ev), 2)
        ev["firstSeen"] = since
        events.append(ev)

    snap["events"] = [e for e in snap.get("events", []) if e.get("kind") != "cable"] + events
    snap["events"].sort(key=lambda e: e.get("score", 0), reverse=True)
    snap["cableWatch"] = watch
    delta = snap.get("delta") or {}
    if prev:
        delta.setdefault("new", [])
        delta["new"] += [e["id"] for e in events if e["id"] not in prev_ids]
    snap["delta"] = delta
    status = snap.setdefault("sources", {})
    status["kabelvakt"] = {"ok": True, "ms": 0, "count": len(events), "warnings": []}
    with open(a.snapshot, "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False, separators=(",", ":"))
    log(f"Kabelvakt: {len(cands)} fartøy over kabel/rør nå, {len(events)} hendelser")
    for e in events[:10]:
        log("  ", e["title"], "–", e["summary"])
    for c in cands[:10]:
        log("   kandidat:", c["name"], c["kind"], c["cable"], c["dist"], "km, nav", c["nav"], "type", c["type"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
