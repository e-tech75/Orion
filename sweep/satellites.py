#!/usr/bin/env python3
"""
Orion satellitter: baneelementer (GP/OMM) fra CelesTrak → satellites.json.

Kilde: https://celestrak.org/NORAD/elements/gp.php?GROUP=<gruppe>&FORMAT=json (fritt tilgjengelig).
CelesTrak oppdaterer dataene omtrent hver 2. time og ber om at samme gruppe ikke lastes oftere,
så vi henter høyst hver --max-age-min (standard 180) minutt og gjenbruker forrige fil ellers.

Appen regner posisjonene selv (Kepler med J2-drift) ut fra elementene, så punktene beveger seg live.

Format:
  {"generated", "source", "count", "groups": {kode: antall},
   "fields": ["id","name","grp","epoch","n","e","i","raan","argp","m"],
   "sats": [[norad, navn, gruppe, epoch_unix_s, omløp/døgn, eksentrisitet, inkl°, RAAN°, perigeumarg°, middelanomali°], ...]}

Bare standardbiblioteket. Bruk:
  python3 satellites.py --out satellites.json [--previous forrige.json] [--max-age-min 180]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
import urllib.request

USER_AGENT = "Orion/1.0 (+https://github.com/e-tech75/orion)"
URL = "https://celestrak.org/NORAD/elements/gp.php?GROUP={g}&FORMAT=json"
FIELDS = ["id", "name", "grp", "epoch", "n", "e", "i", "raan", "argp", "m"]

# (CelesTrak-gruppe, vår kode). Rekkefølgen avgjør hvilken gruppe en satellitt havner i.
GROUPS = [
    ("stations", "stasjon"),
    ("visual", "synlig"),
    ("weather", "vaer"),
    ("resource", "jordobs"),
    ("sarsat", "redning"),
    ("gnss", "navigasjon"),
    ("military", "militaer"),
    ("science", "forskning"),
    ("geo", "geo"),
    ("oneweb", "oneweb"),
    ("starlink", "starlink"),
]

NOW = dt.datetime.now(dt.timezone.utc)


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def fetch(group: str) -> list[dict]:
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(URL.format(g=group), headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=90) as r:
                text = r.read().decode("utf-8", "replace").strip()
            if not text.startswith("["):
                raise RuntimeError(text[:160] or "tomt svar")
            return json.loads(text)
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"{group}: {last}")


def epoch_unix(s: str) -> float | None:
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "")).replace(tzinfo=dt.timezone.utc)
        return round(t.timestamp(), 1)
    except (ValueError, AttributeError):
        return None


def build() -> dict:
    sats: list[list] = []
    seen: set[int] = set()
    counts: dict[str, int] = {}
    errors: list[str] = []
    for group, code in GROUPS:
        try:
            rows = fetch(group)
        except Exception as e:  # noqa: BLE001
            errors.append(str(e)[:200])
            continue
        n = 0
        for o in rows:
            try:
                sid = int(o["NORAD_CAT_ID"])
                ep = epoch_unix(o["EPOCH"])
                vals = [float(o[k]) for k in ("MEAN_MOTION", "ECCENTRICITY", "INCLINATION",
                                              "RA_OF_ASC_NODE", "ARG_OF_PERICENTER", "MEAN_ANOMALY")]
            except (KeyError, TypeError, ValueError):
                continue
            if sid in seen or ep is None or vals[0] <= 0:
                continue
            # Elementer eldre enn 30 døgn gir for unøyaktige posisjoner
            if NOW.timestamp() - ep > 30 * 86400:
                continue
            seen.add(sid)
            mm, e, inc, raan, argp, m = vals
            sats.append([sid, (o.get("OBJECT_NAME") or "").strip()[:28], code, ep,
                         round(mm, 8), round(e, 7), round(inc, 4), round(raan, 4), round(argp, 4), round(m, 4)])
            n += 1
        counts[code] = n
        log(f"{group}: {len(rows)} → {n}")
    return {
        "generated": NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": "CelesTrak",
        "count": len(sats),
        "groups": counts,
        "fields": FIELDS,
        "sats": sats,
        "errors": errors,
    }


def load(path: str | None) -> dict | None:
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if d.get("sats") else None
    except (OSError, ValueError, AttributeError):
        return None


def age_min(d: dict) -> float:
    try:
        g = dt.datetime.strptime(d["generated"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        return (NOW - g).total_seconds() / 60
    except (KeyError, ValueError):
        return 1e9


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--previous")
    ap.add_argument("--max-age-min", type=float, default=180.0)
    a = ap.parse_args()

    prev = load(a.previous)
    if prev and age_min(prev) < a.max_age_min:
        log(f"Satellittdata er {age_min(prev):.0f} min gamle – gjenbrukes")
        result = prev
    else:
        result = build()
        if result["count"] < 100 and prev:
            prev["errors"] = result["errors"]
            result = prev
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, separators=(",", ":"))
    log("Satellitter:", result.get("count"), result.get("groups"), "feil:", result.get("errors"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
