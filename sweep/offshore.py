#!/usr/bin/env python3
"""
Orion sokkellag: installasjoner, felt og rørledninger på norsk sokkel fra Sokkeldirektoratet → offshore.json.

Kilde: Sokkeldirektoratet (Sodir) FactMaps, ArcGIS FeatureServer
  https://factmaps.sodir.no/api/rest/services/DataService/Data/FeatureServer
  6000 = innretninger, 6100 = rørledninger, 7100 = felt. Lisens: NLOD 2.0.

Dataene endrer seg sjelden, så de hentes bare på nytt når forrige fil er eldre enn --max-age-h
(standard 24 t). Feiler kilden, gjenbrukes forrige fil.

Format:
  {"generated", "source", "counts": {...},
   "facilities": FeatureCollection (Point),  props: id, n, kind, cat, ph, op, dep, yr, bel, url, act
   "fields":     FeatureCollection (Polygon), props: id, n, st, hc, op, area, url
   "pipelines":  FeatureCollection (Line),   props: id, n, med, ph, fr, to, dim, op, url}

Bare standardbiblioteket. Bruk:
  python3 offshore.py --out offshore.json [--previous forrige.json] [--max-age-h 24]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
import urllib.parse
import urllib.request

USER_AGENT = "Orion/1.0 (+https://github.com/e-tech75/orion)"
FS = "https://factmaps.sodir.no/api/rest/services/DataService/Data/FeatureServer"
PAGE = 1000
NOW = dt.datetime.now(dt.timezone.utc)


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def get_json(url: str, params: dict) -> dict:
    full = url + "?" + urllib.parse.urlencode(params)
    last = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(full, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=90) as r:
                d = json.loads(r.read().decode("utf-8"))
            if isinstance(d, dict) and "error" in d:
                raise RuntimeError(f"ArcGIS-feil: {d['error']}")
            return d
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 ** attempt)
    raise RuntimeError(f"{url}: {last}")


def esri_to_geojson(geom: dict | None):
    """Reserve når tjenesten ikke svarer med f=geojson."""
    if not geom:
        return None
    if "x" in geom:
        return {"type": "Point", "coordinates": [geom["x"], geom["y"]]}
    if "paths" in geom:
        return {"type": "MultiLineString", "coordinates": geom["paths"]}
    if "rings" in geom:
        return {"type": "Polygon", "coordinates": geom["rings"]}
    return None


def query(layer: int, fields: str, where: str = "1=1", offset: float | None = None) -> list[dict]:
    """Alle objekter i et lag som [{geometry, properties}], med paging."""
    url = f"{FS}/{layer}/query"
    out: list[dict] = []
    start = 0
    use_geojson = True
    while True:
        p = {
            "where": where, "outFields": fields, "returnGeometry": "true", "outSR": 4326,
            "geometryPrecision": 4, "resultOffset": start, "resultRecordCount": PAGE,
            "orderByFields": "OBJECTID", "f": "geojson" if use_geojson else "json",
        }
        if offset:
            p["maxAllowableOffset"] = offset
        try:
            d = get_json(url, p)
        except RuntimeError:
            if not use_geojson:
                raise
            log(f"lag {layer}: f=geojson feilet, prøver f=json")
            use_geojson = False
            continue
        if use_geojson:
            batch = [{"geometry": f.get("geometry"), "properties": f.get("properties") or {}}
                     for f in d.get("features", [])]
            more = d.get("exceededTransferLimit") or (d.get("properties") or {}).get("exceededTransferLimit")
        else:
            batch = [{"geometry": esri_to_geojson(f.get("geometry")), "properties": f.get("attributes") or {}}
                     for f in d.get("features", [])]
            more = d.get("exceededTransferLimit")
        out += batch
        if not batch or (not more and len(batch) < PAGE):
            break
        start += len(batch)
    log(f"lag {layer}: {len(out)} objekter")
    return out


def s(v) -> str:
    return "" if v is None else str(v).strip()


def title(v) -> str:
    """«TROLL A» → «Troll A», men behold korte forkortelser (FPSO, GJØA)."""
    words = s(v).split()
    return " ".join(w if (len(w) <= 2 or any(c.isdigit() for c in w)) else w.capitalize() for w in words)


def year(v):
    if v in (None, ""):
        return None
    try:
        if isinstance(v, (int, float)):  # millisekunder siden epoch
            return dt.datetime.fromtimestamp(v / 1000, dt.timezone.utc).year
        return int(str(v)[:4])
    except (ValueError, OSError, OverflowError):
        return None


def num(v):
    try:
        f = float(v)
        return round(f) if f == f else None
    except (TypeError, ValueError):
        return None


def fac_category(kind: str) -> str:
    k = kind.upper()
    if any(x in k for x in ("FPSO", "FSU", "VESSEL", "MOPUSTOR")):
        return "skip"
    if any(x in k for x in ("SPAR", "SEMISUB", "TLP")):
        return "flyter"
    if any(x in k for x in ("JACKET", "CONDEEP", "CONCRETE", "MONOTOWER", "JACK-UP", "DORIS", "GRAVITY")):
        return "fast"
    if any(x in k for x in ("TEMPLATE", "SUBSEA", "MANIFOLD", "SINGLE WELL")):
        return "havbunn"
    if "ONSHORE" in k:
        return "land"
    if "LANDFALL" in k:
        return "ilandforing"
    if "LOADING" in k:
        return "lasting"
    if "WIND" in k:
        return "vind"
    return "annet"


ACTIVE_PHASES = ("IN SERVICE", "INSTALLATION", "FABRICATION", "FUTURE", "PARTLY REMOVED")


def fc(features: list[dict]) -> dict:
    return {"type": "FeatureCollection", "features": features}


def feat(geom, props: dict) -> dict:
    return {"type": "Feature", "geometry": geom, "properties": {k: v for k, v in props.items() if v not in (None, "")}}


def build() -> dict:
    errors: list[str] = []

    facilities = []
    try:
        for f in query(6000, "*"):
            p, g = f["properties"], f["geometry"]
            if not g or g.get("type") != "Point":
                continue
            xy = g.get("coordinates") or []
            if len(xy) < 2 or not all(isinstance(v, (int, float)) and v == v for v in xy[:2]):
                continue
            g = {"type": "Point", "coordinates": [round(xy[0], 5), round(xy[1], 5)]}
            if s(p.get("fclFixedOrMoveable")).upper() == "MOVEABLE":
                continue  # flyttbare rigger har ingen fast posisjon – de dekkes av AIS
            phase = s(p.get("fclPhase")).upper()
            if phase in ("DISPOSAL COMPLETED", "REMOVED", "ABANDONED IN PLACE", "DECOMMISSIONED"):
                continue
            kind = s(p.get("fclKind"))
            facilities.append(feat(g, {
                "id": p.get("fclNpdidFacility"),
                "n": title(p.get("fclName")),
                "kind": kind.lower(),
                "cat": fac_category(kind),
                "ph": phase.lower(),
                "act": 1 if any(x in phase for x in ACTIVE_PHASES) else 0,
                "op": s(p.get("fclCurrentOperatorName")),
                "dep": num(p.get("fclWaterDepth")),
                "yr": year(p.get("fclStartupDate")),
                "bel": title(p.get("fclBelongsToName")),
                "url": s(p.get("fclFactPageUrl")),
            }))
    except Exception as e:  # noqa: BLE001
        errors.append(f"installasjoner: {e}")

    fields = []
    try:
        for f in query(7100, "*", offset=0.002):
            p, g = f["properties"], f["geometry"]
            if not g:
                continue
            fields.append(feat(g, {
                "id": p.get("fldNpdidField"),
                "n": title(p.get("fldName")),
                "st": s(p.get("fldCurrentActivitySatus") or p.get("fldCurrentActivityStatus")).lower(),
                "hc": s(p.get("fldHcType")).lower(),
                "op": s(p.get("cmpLongName")),
                "area": s(p.get("fldMainArea")).lower(),
                "url": s(p.get("fldFactPageUrl")),
            }))
    except Exception as e:  # noqa: BLE001
        errors.append(f"felt: {e}")

    pipelines = []
    try:
        for f in query(6100, "*", offset=0.001):
            p, g = f["properties"], f["geometry"]
            if not g:
                continue
            phase = s(p.get("pplCurrentPhase")).upper()
            if phase and "SERVICE" not in phase and "INSTALLATION" not in phase:
                continue  # bare rør i drift / under installasjon
            pipelines.append(feat(g, {
                "id": p.get("pplNpdidPipeline"),
                "n": s(p.get("pplName")),
                "med": s(p.get("pplMedium")).lower(),
                "ph": phase.lower(),
                "fr": title(p.get("fclNameFrom")),
                "to": title(p.get("fclNameTo")),
                "dim": p.get("pplDimension"),
                "op": s(p.get("cmpLongName")),
                "url": s(p.get("pplFactPageUrl")),
            }))
    except Exception as e:  # noqa: BLE001
        errors.append(f"rørledninger: {e}")

    by_cat: dict[str, int] = {}
    for f in facilities:
        c = f["properties"]["cat"]
        by_cat[c] = by_cat.get(c, 0) + 1
    return {
        "generated": NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": "Sokkeldirektoratet (NLOD)",
        "counts": {
            "facilities": len(facilities), "fields": len(fields), "pipelines": len(pipelines),
            "producing": sum(1 for f in fields if "produc" in f["properties"].get("st", "")),
            "byCat": by_cat,
        },
        "facilities": fc(facilities),
        "fields": fc(fields),
        "pipelines": fc(pipelines),
        "errors": errors,
    }


def load(path: str | None) -> dict | None:
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if d.get("facilities", {}).get("features") else None
    except (OSError, ValueError, AttributeError):
        return None


def age_h(d: dict) -> float:
    try:
        g = dt.datetime.strptime(d["generated"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        return (NOW - g).total_seconds() / 3600
    except (KeyError, ValueError):
        return 1e9


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--previous")
    ap.add_argument("--max-age-h", type=float, default=24.0)
    a = ap.parse_args()

    prev = load(a.previous)
    if prev and age_h(prev) < a.max_age_h:
        log(f"Sokkeldata er {age_h(prev):.1f} t gamle – gjenbrukes")
        result = prev
    else:
        result = build()
        ok = result["facilities"]["features"] and result["fields"]["features"]
        if not ok and prev:
            log("Henting feilet – beholder forrige fil:", result["errors"])
            prev["errors"] = result["errors"]
            result = prev
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, separators=(",", ":"))
    log("Sokkel:", json.dumps(result.get("counts"), ensure_ascii=False), "feil:", result.get("errors"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
