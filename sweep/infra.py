#!/usr/bin/env python3
"""
Orion infrastruktur: sjøkabler (tele og strøm) og havvind → infra.json.

Kilder:
  - Telekabler og landingspunkter: TeleGeography Submarine Cable Map (CC BY-NC-SA 3.0)
      https://www.submarinecablemap.com/api/v3/cable/cable-geo.json (+ landing-point-geo.json, cable/<id>.json)
  - Strømkabler til sjøs: OpenStreetMap via Overpass (ODbL), power=cable med location=underwater/submarine
  - Havvindparker: Wikidata (CC0), instanser av «offshore wind farm» med koordinater

Dataene endres sjelden: hentes på nytt når forrige fil er eldre enn --max-age-h (standard 168 t).
Hver kilde faller tilbake til forrige fil hvis den feiler.

Format:
  {"generated", "counts", "sources",
   "cables":    FeatureCollection (Line),   props: id, n, c (farge), own, rfs, len, url, nord (bool)
   "landings":  FeatureCollection (Point),  props: id, n
   "power":     FeatureCollection (Line),   props: id, n, v (kV), op, cir
   "wind":      FeatureCollection (Point), props: id, n, st (production/construction/planned/dismantled), mw, cc, yr, dev
   "errors"}

Bare standardbiblioteket. Bruk:
  python3 infra.py --out infra.json [--previous forrige.json] [--max-age-h 168]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
import time
import urllib.parse
import urllib.request

USER_AGENT = "Orion/1.0 (+https://github.com/e-tech75/orion)"
TG = "https://www.submarinecablemap.com/api/v3"
OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter",
            "https://overpass.private.coffee/api/interpreter"]
# Nord-Europa: sør, vest, nord, øst
BOX = (48.0, -15.0, 74.0, 35.0)
NOW = dt.datetime.now(dt.timezone.utc)


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def get(url: str, data: bytes | None = None, timeout: int = 120, tries: int = 3) -> bytes:
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"{url[:90]}: {last}")


def get_json(url: str, **kw):
    return json.loads(get(url, **kw).decode("utf-8"))


# ------------------------------------------------------------------ geometri

def _perp(p, a, b):
    (x, y), (x1, y1), (x2, y2) = p, a, b
    dx, dy = x2 - x1, y2 - y1
    if dx == 0 and dy == 0:
        return ((x - x1) ** 2 + (y - y1) ** 2) ** 0.5
    return abs(dy * x - dx * y + x2 * y1 - y2 * x1) / (dx * dx + dy * dy) ** 0.5


def simplify(pts: list, tol: float) -> list:
    """Douglas–Peucker, iterativ."""
    if len(pts) < 3:
        return pts
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        s, e = stack.pop()
        best, idx = 0.0, -1
        for i in range(s + 1, e):
            d = _perp(pts[i], pts[s], pts[e])
            if d > best:
                best, idx = d, i
        if best > tol and idx > 0:
            keep[idx] = True
            stack += [(s, idx), (idx, e)]
    return [p for p, k in zip(pts, keep) if k]


def clean_line(coords, tol: float, nd: int = 3) -> list | None:
    out = []
    for c in coords or []:
        try:
            x, y = float(c[0]), float(c[1])
        except (TypeError, ValueError, IndexError):
            continue
        if -180 <= x <= 180 and -90 <= y <= 90:
            out.append([x, y])
    out = simplify(out, tol)
    out = [[round(x, nd), round(y, nd)] for x, y in out]
    return out if len(out) >= 2 else None


def lines_of(geom: dict) -> list[list]:
    t = (geom or {}).get("type")
    if t == "LineString":
        return [geom["coordinates"]]
    if t == "MultiLineString":
        return list(geom["coordinates"])
    return []


def in_box(lon: float, lat: float, box=BOX) -> bool:
    s, w, n, e = box
    return s <= lat <= n and w <= lon <= e


def touches_box(parts: list[list], box=BOX) -> bool:
    return any(in_box(p[0], p[1], box) for part in parts for p in part)


# ------------------------------------------------------------------ kilder

def telecom() -> tuple[dict, dict]:
    geo = get_json(f"{TG}/cable/cable-geo.json")
    feats = []
    nordic = []
    for f in geo.get("features", []):
        p = f.get("properties") or {}
        parts = lines_of(f.get("geometry"))
        if not parts:
            continue
        north = touches_box(parts)
        # Nord-Europa i høy oppløsning, resten grovere
        tol = 0.01 if north else 0.08
        cl = [x for x in (clean_line(part, tol, 3 if north else 2) for part in parts) if x]
        if not cl:
            continue
        cid = p.get("id") or p.get("feature_id") or p.get("slug")
        props = {"id": cid, "n": p.get("name") or "", "c": p.get("color") or "#22D3EE", "nord": north}
        feats.append({"type": "Feature", "geometry": {"type": "MultiLineString", "coordinates": cl}, "properties": props})
        if north and cid:
            nordic.append(props)
    # Detaljer (eiere, idriftsettelse, lengde) bare for kabler i Nord-Europa
    done = 0
    for props in nordic:
        try:
            d = get_json(f"{TG}/cable/{urllib.parse.quote(str(props['id']))}.json", timeout=30, tries=2)
        except Exception:  # noqa: BLE001
            continue
        owners = d.get("owners")
        if isinstance(owners, list):
            owners = ", ".join(o.get("name", "") if isinstance(o, dict) else str(o) for o in owners)
        props["own"] = (owners or "")[:160]
        props["rfs"] = d.get("rfs") or d.get("rfs_year") or ""
        props["len"] = d.get("length") or ""
        props["url"] = d.get("url") or f"https://www.submarinecablemap.com/submarine-cable/{props['id']}"
        lps = d.get("landing_points") or []
        props["lp"] = ", ".join(x.get("name", "") for x in lps if isinstance(x, dict))[:240]
        done += 1
        time.sleep(0.15)
    log(f"Telekabler: {len(feats)} totalt, {len(nordic)} i Nord-Europa, detaljer for {done}")
    lp_geo = get_json(f"{TG}/landing-point/landing-point-geo.json")
    lps = []
    for f in lp_geo.get("features", []):
        g = f.get("geometry") or {}
        if g.get("type") != "Point":
            continue
        x, y = g["coordinates"][:2]
        if not in_box(x, y, (25.0, -80.0, 85.0, 50.0)):
            continue
        p = f.get("properties") or {}
        lps.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": [round(x, 4), round(y, 4)]},
                    "properties": {"id": p.get("id"), "n": p.get("name") or ""}})
    return {"type": "FeatureCollection", "features": feats}, {"type": "FeatureCollection", "features": lps}


def _overpass(q: str) -> dict:
    """Kjører én Overpass-spørring mot alle speil, to runder med pause (de svarer med HTML når de er overbelastet)."""
    last = None
    for attempt in range(2):
        for url in OVERPASS:
            raw = b""
            try:
                raw = get(url, data=urllib.parse.urlencode({"data": q}).encode(), timeout=150, tries=1)
                return json.loads(raw)
            except Exception as ex:  # noqa: BLE001
                last = ex
                snippet = re.sub(r"\s+", " ", raw.decode("utf-8", "replace") if isinstance(raw, bytes) else "")[:160]
                log(f"Overpass {url}: {str(ex)[:100]} {snippet}")
        time.sleep(20)
    raise RuntimeError(f"Overpass: {last}")


POWER_MISSING: list[str] = []


def power_cables() -> dict:
    s, w, n, e = BOX
    # Delt i fire ruter med enkle likhetsfiltre: én stor regex-spørring blir avvist som for tung
    ms, mw = (s + n) / 2, (w + e) / 2
    tiles = [(s, w, ms, mw), (s, mw, ms, e), (ms, w, n, mw), (ms, mw, n, e)]
    elements: dict = {}
    failed = 0
    for (a, b, c, d_) in tiles:
        bb = f"{a},{b},{c},{d_}"
        q = (f'[out:json][timeout:120];'
             f'(way["power"="cable"]["location"="underwater"]({bb});'
             f'way["power"="cable"]["location"="submarine"]({bb});'
             f'way["power"="cable"]["submarine"="yes"]({bb}););'
             f'out tags geom;')
        try:
            for el in _overpass(q).get("elements", []):
                elements[el.get("id")] = el
        except Exception as ex:  # noqa: BLE001
            failed += 1
            log(f"Strømkabler, rute {bb}: {ex}")
    if failed == len(tiles):
        raise RuntimeError("Overpass svarte ikke for noen ruter")
    d = {"elements": list(elements.values())}
    POWER_MISSING[:] = [f"{failed} av {len(tiles)} ruter"] if failed else []
    feats = []
    for el in d.get("elements", []):
        pts = [[g["lon"], g["lat"]] for g in el.get("geometry") or []]
        cl = clean_line(pts, 0.005, 3)
        if not cl:
            continue
        t = el.get("tags") or {}
        v = t.get("voltage", "")
        try:
            kv = max(int(x) for x in re.findall(r"\d+", v)) // 1000 if v else None
        except ValueError:
            kv = None
        name = t.get("name") or ""
        # Ta bort internkabler i vindparker o.l.: behold ≥ 100 kV, eller navngitte uten oppgitt spenning
        if not ((kv is not None and kv >= 100) or (kv is None and name)):
            continue
        feats.append({"type": "Feature", "geometry": {"type": "LineString", "coordinates": cl},
                      "properties": {"id": el.get("id"), "n": t.get("name") or t.get("description") or "",
                                     "v": kv, "op": t.get("operator", ""), "cir": t.get("circuits", ""),
                                     "fq": t.get("frequency", "")}})
    log(f"Strømkabler (OSM): {len(feats)} linjer")
    return {"type": "FeatureCollection", "features": feats}


WIKIDATA = "https://query.wikidata.org/sparql"
WIND_SPARQL = """
SELECT ?f ?fLabel ?coord ?amt ?unitLabel ?countryLabel ?inc ?statusLabel ?opLabel WHERE {
  ?class rdfs:label "offshore wind farm"@en .
  ?f wdt:P31 ?class ; wdt:P625 ?coord .
  OPTIONAL { ?f p:P2109/psv:P2109 [ wikibase:quantityAmount ?amt ; wikibase:quantityUnit ?unit ] }
  OPTIONAL { ?f wdt:P17 ?country }
  OPTIONAL { ?f wdt:P571 ?inc }
  OPTIONAL { ?f wdt:P5817 ?status }
  OPTIONAL { ?f wdt:P137 ?op }
  SERVICE wikibase:label { bd:serviceParam wikibase:language "nb,en". }
}
"""


def wind_status(status: str, year: int | None) -> str:
    s = (status or "").lower()
    if any(w in s for w in ("construction", "bygg")):
        return "construction"
    if any(w in s for w in ("planned", "proposed", "planlagt")):
        return "planned"
    if any(w in s for w in ("decommission", "demolish", "closed", "nedlagt")):
        return "dismantled"
    if "use" in s or "operat" in s or "drift" in s:
        return "production"
    if year:
        return "production" if year <= NOW.year else "construction"
    return ""


def wind_farms() -> dict:
    """Havvindparker fra Wikidata (CC0)."""
    url = WIKIDATA + "?" + urllib.parse.urlencode({"query": WIND_SPARQL, "format": "json"})
    d = get_json(url, timeout=90, tries=2)
    by_id: dict[str, dict] = {}
    for b in d.get("results", {}).get("bindings", []):
        def v(k):
            return (b.get(k) or {}).get("value")
        m = re.match(r"Point\(([-\d.]+) ([-\d.]+)\)", v("coord") or "")
        if not m:
            continue
        lon, lat = float(m.group(1)), float(m.group(2))
        if not in_box(lon, lat):
            continue
        fid = (v("f") or "").rsplit("/", 1)[-1]
        mw = None
        if v("amt"):
            try:
                amt = float(v("amt"))
                unit = (v("unitLabel") or "").lower()
                mw = amt * 1000 if "gigawatt" in unit else amt / 1000 if "kilowatt" in unit else \
                    amt / 1e6 if unit == "watt" else amt
                mw = round(mw, 1)
            except ValueError:
                mw = None
        year = int(v("inc")[:4]) if v("inc") and v("inc")[:4].isdigit() else None
        cur = by_id.get(fid)
        name = re.sub(r"\s+(offshore\s+)?wind\s*farm$|\s+havvindpark$|\s+vindpark$", "", v("fLabel") or "", flags=re.I)
        props = {"id": fid, "n": name, "st": wind_status(v("statusLabel") or "", year),
                 "mw": mw, "cc": v("countryLabel") or "", "yr": year, "dev": v("opLabel") or ""}
        if cur:
            # Flere rader per park (flere operatører/kapasiteter): behold største kapasitet, slå sammen operatører
            cp = cur["properties"]
            if mw and (cp["mw"] or 0) < mw:
                cp["mw"] = mw
            if props["dev"] and props["dev"] not in cp["dev"]:
                cp["dev"] = (cp["dev"] + ", " + props["dev"]).strip(", ")[:120]
            continue
        if props["n"].startswith("Q") and props["n"][1:].isdigit():
            continue
        by_id[fid] = {"type": "Feature", "geometry": {"type": "Point", "coordinates": [round(lon, 4), round(lat, 4)]},
                      "properties": props}
    feats = list(by_id.values())
    log(f"Havvind (Wikidata): {len(feats)} parker i Nord-Europa. Status: "
        f"{ {s: sum(1 for f in feats if f['properties']['st'] == s) for s in ('production', 'construction', 'planned', '')} }")
    return {"type": "FeatureCollection", "features": feats}


NUCLEAR_SPARQL = """
SELECT ?f ?fLabel ?coord ?amt ?unitLabel ?countryLabel ?inc ?end ?statusLabel ?opLabel WHERE {
  ?class rdfs:label "nuclear power plant"@en .
  ?f wdt:P31 ?class ; wdt:P625 ?coord .
  OPTIONAL { ?f p:P2109/psv:P2109 [ wikibase:quantityAmount ?amt ; wikibase:quantityUnit ?unit ] }
  OPTIONAL { ?f wdt:P17 ?country }
  OPTIONAL { ?f wdt:P571 ?inc }
  OPTIONAL { ?f wdt:P576 ?end }
  OPTIONAL { ?f wdt:P5817 ?status }
  OPTIONAL { ?f wdt:P137 ?op }
  SERVICE wikibase:label { bd:serviceParam wikibase:language "nb,en". }
}
"""


def nuclear_status(status: str, start: int | None, end: int | None) -> str:
    s = (status or "").lower()
    if end and end <= NOW.year:
        return "shutdown"
    if any(w in s for w in ("decommission", "shut", "closed", "nedlagt", "demolish", "abandon")):
        return "shutdown"
    if "construction" in s or "bygg" in s:
        return "construction"
    if any(w in s for w in ("planned", "proposed", "planlagt")):
        return "planned"
    if "use" in s or "operat" in s or "drift" in s:
        return "operating"
    if start:
        return "operating" if start <= NOW.year else "construction"
    return ""


def nuclear_plants() -> dict:
    """Kjernekraftverk globalt fra Wikidata (CC0)."""
    url = WIKIDATA + "?" + urllib.parse.urlencode({"query": NUCLEAR_SPARQL, "format": "json"})
    d = get_json(url, timeout=120, tries=2)
    by_id: dict[str, dict] = {}
    for b in d.get("results", {}).get("bindings", []):
        def v(k):
            return (b.get(k) or {}).get("value")
        m = re.match(r"Point\(([-\d.]+) ([-\d.]+)\)", v("coord") or "")
        if not m:
            continue
        lon, lat = float(m.group(1)), float(m.group(2))
        fid = (v("f") or "").rsplit("/", 1)[-1]
        mw = None
        if v("amt"):
            try:
                amt = float(v("amt"))
                unit = (v("unitLabel") or "").lower()
                mw = amt * 1000 if "gigawatt" in unit else amt / 1000 if "kilowatt" in unit else \
                    amt / 1e6 if unit == "watt" else amt
                mw = round(mw)
            except ValueError:
                mw = None
        start = int(v("inc")[:4]) if v("inc") and v("inc")[:4].isdigit() else None
        end = int(v("end")[:4]) if v("end") and v("end")[:4].isdigit() else None
        name = re.sub(r"\s+(nuclear\s+)?power\s+(plant|station)$|\s+kjernekraftverk$|\s+kärnkraftverk$", "",
                      v("fLabel") or "", flags=re.I)
        if name.startswith("Q") and name[1:].isdigit():
            continue
        cur = by_id.get(fid)
        if cur:
            cp = cur["properties"]
            if mw and (cp["mw"] or 0) < mw:
                cp["mw"] = mw
            op = v("opLabel") or ""
            if op and op not in cp["op"]:
                cp["op"] = (cp["op"] + ", " + op).strip(", ")[:120]
            continue
        by_id[fid] = {"type": "Feature", "geometry": {"type": "Point", "coordinates": [round(lon, 4), round(lat, 4)]},
                      "properties": {"id": fid, "n": name, "st": nuclear_status(v("statusLabel") or "", start, end),
                                     "mw": mw, "cc": v("countryLabel") or "", "yr": start, "end": end,
                                     "op": v("opLabel") or ""}}
    feats = list(by_id.values())
    log(f"Kjernekraft (Wikidata): {len(feats)} verk. Status: "
        f"{ {s: sum(1 for f in feats if f['properties']['st'] == s) for s in ('operating', 'construction', 'planned', 'shutdown', '')} }")
    return {"type": "FeatureCollection", "features": feats}


COAST_URL = "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/ne_10m_coastline.geojson"


def coastline() -> dict:
    """Kystlinje-punkter (Natural Earth 1:10M, fri bruk) i Nord-Europa, til kabelvaktens «åpent farvann»-test."""
    d = json.loads(get(COAST_URL, timeout=180).decode("utf-8"))
    pts: list[list] = []
    seen: set = set()
    for f in d.get("features", []):
        for part in lines_of(f.get("geometry")):
            if not touches_box([part]):
                continue
            line = clean_line(part, 0.004, 3) or []
            # Fyll inn punkter på lange strekk, så avstand til nærmeste punkt ≈ avstand til linjen
            for (x1, y1), (x2, y2) in zip(line, line[1:]):
                n = max(1, int(max(abs(x2 - x1) * 0.55, abs(y2 - y1)) / 0.02))
                for k in range(n):
                    x, y = round(x1 + (x2 - x1) * k / n, 3), round(y1 + (y2 - y1) * k / n, 3)
                    if in_box(x, y) and (x, y) not in seen:
                        seen.add((x, y))
                        pts.append([x, y])
    log(f"Kystlinje: {len(pts)} punkter")
    return {"generated": NOW.strftime("%Y-%m-%dT%H:%M:%SZ"), "source": "Natural Earth 1:10M", "pts": pts}


# ------------------------------------------------------------------ hovedløp

def load(path: str | None) -> dict | None:
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def age_h(d: dict) -> float:
    try:
        g = dt.datetime.strptime(d["generated"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        return (NOW - g).total_seconds() / 3600
    except (KeyError, ValueError, TypeError):
        return 1e9


def empty_fc():
    return {"type": "FeatureCollection", "features": []}


def build(prev: dict | None) -> dict:
    prev = prev or {}
    errors: list[str] = []
    out = {k: prev.get(k) or empty_fc() for k in ("cables", "landings", "power", "wind", "nuclear")}
    try:
        out["cables"], out["landings"] = telecom()
    except Exception as e:  # noqa: BLE001
        errors.append(f"TeleGeography: {e}"[:240])
    try:
        power = power_cables()
        if POWER_MISSING:
            # Delvis svar: ny runde om 6 t, og et mer komplett tidligere resultat beholdes
            errors.append(f"OSM strømkabler: mangler {POWER_MISSING[0]}")
            if len(power["features"]) >= len(out["power"]["features"]):
                out["power"] = power
        else:
            out["power"] = power
    except Exception as e:  # noqa: BLE001
        errors.append(f"OSM strømkabler: {e}"[:240])
    try:
        out["wind"] = wind_farms()
    except Exception as e:  # noqa: BLE001
        errors.append(f"Wikidata havvind: {e}"[:240])
    try:
        out["nuclear"] = nuclear_plants()
    except Exception as e:  # noqa: BLE001
        errors.append(f"Wikidata kjernekraft: {e}"[:240])
    return {
        "generated": NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sources": {"cables": "TeleGeography (CC BY-NC-SA 3.0)", "power": "OpenStreetMap (ODbL)",
                    "wind": "Wikidata (CC0)", "nuclear": "Wikidata (CC0)"},
        "counts": {k: len(out[k]["features"]) for k in out},
        "bytes": {k: len(json.dumps(out[k], separators=(",", ":"))) for k in out},
        **out,
        "errors": errors,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--previous")
    ap.add_argument("--max-age-h", type=float, default=168.0)
    ap.add_argument("--coast", help="skriv kystlinjepunkter hit (for watch.py)")
    ap.add_argument("--previous-coast")
    a = ap.parse_args()
    if a.coast:
        pc = load(a.previous_coast)
        if pc and pc.get("pts") and age_h(pc) < 30 * 24:
            coast = pc
        else:
            try:
                coast = coastline()
            except Exception as e:  # noqa: BLE001
                log("Kystlinje feilet:", e)
                coast = pc or {"pts": []}
        with open(a.coast, "w", encoding="utf-8") as f:
            json.dump(coast, f, separators=(",", ":"))
    prev = load(a.previous)
    # Ved feil i forrige runde prøves det igjen etter 6 t, ellers ukentlig
    limit = min(a.max_age_h, 6.0) if prev and prev.get("errors") else a.max_age_h
    # Nye datasett (f.eks. kjernekraft) i en eldre fil gir ny innhenting med en gang
    if prev and age_h(prev) < limit and "nuclear" in prev:
        log(f"Infrastrukturdata er {age_h(prev):.0f} t gamle – gjenbrukes")
        result = prev
    else:
        result = build(prev)
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, separators=(",", ":"))
    log("Infrastruktur:", result.get("counts"), "feil:", result.get("errors"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
