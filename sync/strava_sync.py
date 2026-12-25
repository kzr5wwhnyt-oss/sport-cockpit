#!/usr/bin/env python3
"""Holt Strava-Daten und schreibt sie verschlüsselt nach data/.

Läuft in GitHub Actions. Logs sind öffentlich, deshalb werden keine
persönlichen Daten ausgegeben, nur Status-Zeilen.

Strava-Limits (Vorgabe): höchstens 100 Abrufe je 15 Minuten und 1000 am Tag.
Das Skript zählt selbst mit (state.enc) UND liest Stravas Zähler aus den Antworten.
Sicherheitsabstand: 90 je 15 min, 950 am Tag.

Dateien (AES-256-GCM, Schlüssel per PBKDF2 aus APP_PASSWORT):
  data/data.enc   -> wird an die App ausgeliefert
  data/state.enc  -> nur intern (Refresh-Token, Zähler), nie ausgeliefert
"""
import base64, hashlib, json, os, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import training  # noqa: E402

try:
    from zoneinfo import ZoneInfo
    BERLIN = ZoneInfo("Europe/Berlin")
except Exception:  # pragma: no cover
    BERLIN = timezone(timedelta(hours=1))

ITER = 250_000
DATA = "data/data.enc"
EINGABEN = "data/eingaben.enc"          # Eingaben aus der App (Gewicht, nachgetragener Puls)
STATE = "data/state.enc"
API = "https://www.strava.com/api/v3"
LIMIT_15, LIMIT_DAY = 90, 950            # Vorgabe 100 / 1000, mit Sicherheitsabstand
APP_RUNS_DAY = 60                         # höchstens so viele von der App ausgelöste Strava-Abrufe pro Tag
APP_MIN_GAP = 60                          # Sekunden Mindestabstand zwischen zwei Strava-Abrufen
DETAIL_V = 2                             # Version der Detail-Daten (2 = mit Rundenwatt)
STREAM_DAYS = 3650                       # Leistungskurven für alle Fahrten mit Wattmessung (neueste zuerst)
RIDE_TYPES = training.RIDE_TYPES


# ---------- Krypto (kompatibel zu WebCrypto im Browser) ----------
def _key(pw, salt, it=ITER):
    return PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=it).derive(pw.encode())


def encrypt(obj, pw):
    salt, iv = os.urandom(16), os.urandom(12)
    ct = AESGCM(_key(pw, salt)).encrypt(iv, json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode(), None)
    b = lambda x: base64.b64encode(x).decode()
    return json.dumps({"v": 1, "iter": ITER, "salt": b(salt), "iv": b(iv), "ct": b(ct)})


def decrypt(text, pw):
    d = json.loads(text)
    k = _key(pw, base64.b64decode(d["salt"]), d.get("iter", ITER))
    return json.loads(AESGCM(k).decrypt(base64.b64decode(d["iv"]), base64.b64decode(d["ct"]), None))


def load(path, pw):
    try:
        with open(path) as f:
            return decrypt(f.read(), pw)
    except FileNotFoundError:
        return None
    except Exception:
        print(f"::warning::{path} konnte nicht entschlüsselt werden (Passwort geändert?) – starte neu.")
        return None


# ---------- Abruf-Budget ----------
class Budget(Exception):
    pass


class Strava:
    def __init__(self, state):
        self.state = state
        self.calls = 0
        now = datetime.now(timezone.utc)
        self.day = now.strftime("%Y-%m-%d")
        self.win = now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0).isoformat()
        c = state.get("calls") or {}
        if c.get("day") != self.day:
            c = {"day": self.day, "n_day": 0}
        if c.get("win") != self.win:
            c["win"], c["n_win"] = self.win, 0
        state["calls"] = c
        self.token = None
        self.blocked = False

    @property
    def left(self):
        if getattr(self, "blocked", False):
            return 0
        c = self.state["calls"]
        return max(0, min(LIMIT_15 - c["n_win"], LIMIT_DAY - c["n_day"]))

    def _count(self, headers):
        c = self.state["calls"]
        c["n_win"] += 1
        c["n_day"] += 1
        self.calls += 1
        use = headers.get("X-ReadRateLimit-Usage") or headers.get("X-RateLimit-Usage")
        if use:   # Stravas eigene Zähler sind maßgeblich, wenn höher
            try:
                a, b = [int(x) for x in use.split(",")[:2]]
                c["n_win"], c["n_day"] = max(c["n_win"], a), max(c["n_day"], b)
            except ValueError:
                pass

    def get(self, path):
        if self.left <= 0:
            raise Budget()
        r = urllib.request.Request(API + path, headers={"Authorization": f"Bearer {self.token}"})
        for versuch in range(3):
            try:
                with urllib.request.urlopen(r, timeout=60) as resp:
                    self._count(resp.headers)
                    return json.loads(resp.read())
            except urllib.error.HTTPError as e:
                self._count(e.headers)
                if e.code == 429:
                    self.state["calls"]["n_win"] = LIMIT_15
                    raise Budget()
                if e.code >= 500 and versuch < 2:
                    time.sleep(5)
                    continue
                raise
            except urllib.error.URLError:
                if versuch < 2:
                    time.sleep(5)
                    continue
                raise


def oauth(data):
    r = urllib.request.Request("https://www.strava.com/oauth/token", data=urllib.parse.urlencode(data).encode())
    with urllib.request.urlopen(r, timeout=60) as resp:
        return json.loads(resp.read())


# ---------- Datenaufbereitung ----------
def slim(a):
    m = a.get("map") or {}
    out = {
        "id": a["id"], "name": a.get("name") or "", "type": a.get("sport_type") or a.get("type") or "Workout",
        "start": a.get("start_date_local"), "utc": a.get("start_date"),
        "dist": round(a.get("distance") or 0, 1), "mov": a.get("moving_time") or 0,
        "elap": a.get("elapsed_time") or 0, "elev": round(a.get("total_elevation_gain") or 0),
        "spd": a.get("average_speed") or 0, "vmax": a.get("max_speed") or 0,
        "hr": a.get("average_heartrate"), "hrmax": a.get("max_heartrate"),
        "watts": a.get("average_watts"), "np": a.get("weighted_average_watts"), "pm": bool(a.get("device_watts")),
        "kj": a.get("kilojoules"),
        "kudos": a.get("kudos_count") or 0, "prs": a.get("pr_count") or 0,
        "ach": a.get("achievement_count") or 0, "trainer": bool(a.get("trainer")),
        "commute": bool(a.get("commute")), "poly": m.get("summary_polyline") or "",
        "cad": a.get("average_cadence"),
    }
    return {k: v for k, v in out.items() if v not in (None, "", False)}


def detail_slim(d):
    splits = [{"d": round(s.get("distance") or 0), "t": s.get("moving_time") or 0,
               "e": s.get("elevation_difference"), "hr": s.get("average_heartrate")}
              for s in (d.get("splits_metric") or [])]
    best = [{"n": b.get("name"), "t": b.get("moving_time") or b.get("elapsed_time"),
             "d": b.get("distance"), "pr": b.get("pr_rank")}
            for b in (d.get("best_efforts") or [])]
    laps = [{k: v for k, v in {"n": l.get("name"), "d": round(l.get("distance") or 0), "t": l.get("moving_time") or 0,
                               "spd": l.get("average_speed"), "hr": l.get("average_heartrate"),
                               "w": round(l["average_watts"]) if l.get("average_watts") and l.get("device_watts", True) else None,
                               "cad": l.get("average_cadence")}.items() if v is not None}
            for l in (d.get("laps") or [])]
    out = {"v": DETAIL_V, "splits": splits, "best": best, "laps": laps if len(laps) > 1 else [],
           "cal": d.get("calories"), "desc": d.get("description") or "",
           "dev": d.get("device_name") or "", "poly": (d.get("map") or {}).get("polyline") or ""}
    return {k: v for k, v in out.items() if v not in (None, "", [], 0)}


def main():
    pw = os.environ["APP_PASSWORT"]
    zugang = json.loads(os.environ["STRAVA_ZUGANG"])
    os.makedirs("data", exist_ok=True)

    state = load(STATE, pw) or {}
    alt = load(DATA, pw) or {}
    details = alt.get("details", {})
    activities = alt.get("activities", [])
    athlete = alt.get("athlete", {})
    sv = Strava(state)

    # Schutz vor zu vielen Abrufen aus der App (Öffnen / Herunterziehen / Eingaben)
    now_ts = datetime.now(timezone.utc).timestamp()
    today0 = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    ar = state.get("app_runs") or {}
    if ar.get("day") != today0:
        ar = {"day": today0, "n": 0}
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        if ar["n"] >= APP_RUNS_DAY or now_ts - state.get("last_fetch", 0) < APP_MIN_GAP:
            sv.blocked = True
            print(f"Strava-Abruf übersprungen (App-Limit {ar['n']}/{APP_RUNS_DAY} heute oder letzter Abruf < {APP_MIN_GAP} s) – nur Plan neu berechnet.")
        else:
            ar["n"] += 1
    state["app_runs"] = ar
    if not sv.blocked:
        state["last_fetch"] = now_ts

    for rt in ([] if sv.blocked else [state.get("refresh_token"), zugang["refresh_token"]]):
        if not rt:
            continue
        try:
            t = oauth({"client_id": zugang["client_id"], "client_secret": zugang["client_secret"],
                       "grant_type": "refresh_token", "refresh_token": rt})
            sv.token = t["access_token"]
            state["refresh_token"] = t["refresh_token"]
            break
        except urllib.error.HTTPError:
            continue
    if not sv.token and not sv.blocked:
        print("::error::Strava-Anmeldung fehlgeschlagen. Verbindung bitte neu einrichten (strava_verbinden.py).")
        sys.exit(1)

    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    stats = {"neu": 0, "details": 0, "streams": 0}
    try:
        # 1) Profil (1× täglich)
        if state.get("athlete_day") != today_utc or not athlete:
            a = sv.get("/athlete")
            athlete = {k: a.get(k) for k in ("firstname", "profile", "city", "sex", "weight") if a.get(k)}
            state["athlete_day"] = today_utc
        # 2) Aktivitätenliste: 1× täglich komplett (Löschungen), sonst nur die neuesten 200
        full = state.get("full_day") != today_utc or not activities
        fresh, page = [], 1
        while page <= (60 if full else 1):
            batch = sv.get(f"/athlete/activities?per_page=200&page={page}")
            fresh += batch
            if len(batch) < 200:
                break
            page += 1
        fresh = [slim(a) for a in fresh]
        if full:
            known = {a["id"] for a in activities}
            stats["neu"] = sum(1 for a in fresh if a["id"] not in known)
            activities = fresh
            state["full_day"] = today_utc
        else:
            byid = {a["id"]: a for a in activities}
            stats["neu"] = sum(1 for a in fresh if a["id"] not in byid)
            for a in fresh:
                byid[a["id"]] = a
            activities = list(byid.values())
    except Budget:
        if not sv.blocked:
            print("::warning::Abruf-Budget erreicht – weiter beim nächsten Lauf.")

    ids = {a["id"] for a in activities}
    details = {k: v for k, v in details.items() if int(k) in ids}
    newest = sorted(activities, key=lambda a: a.get("start") or "", reverse=True)
    cutoff = (datetime.now() - timedelta(days=STREAM_DAYS)).isoformat()

    def need_detail(a):
        d = details.get(str(a["id"]))
        if d is None:
            return a.get("dist", 0) > 0 or a["type"] in RIDE_TYPES
        return a["type"] in RIDE_TYPES and d.get("v", 1) < DETAIL_V and not d.get("err")

    def need_stream(a):
        d = details.get(str(a["id"])) or {}
        pw_ = d.get("pw")
        old = pw_ is not None and not pw_.get("nopw") and pw_.get("v", 1) < training.PW_V
        return (a["type"] in RIDE_TYPES and a.get("pm") and (a.get("start") or "") >= cutoff
                and (pw_ is None or old) and str(a["id"]) in details)

    try:
        # 3) Neue Aktivitäten zuerst komplett (Details + Leistungskurve), dann ältere nachladen
        for a in newest:
            if sv.left <= 0:
                break
            if need_detail(a):
                try:
                    details[str(a["id"])] = {**(details.get(str(a["id"])) or {}), **detail_slim(sv.get(f"/activities/{a['id']}"))}
                except urllib.error.HTTPError:
                    details[str(a["id"])] = {"v": DETAIL_V, "err": 1}
                stats["details"] += 1
            if need_stream(a):
                try:
                    s = sv.get(f"/activities/{a['id']}/streams?keys=time,watts,heartrate&key_by_type=true")
                    details[str(a["id"])]["pw"] = training.stream_metrics(s)
                except urllib.error.HTTPError:
                    details[str(a["id"])]["pw"] = {"v": training.PW_V, "nopw": 1}
                stats["streams"] += 1
    except Budget:
        pass

    # 4) Eingaben aus der App übernehmen (Gewicht, nachgetragener Puls)
    ein = load(EINGABEN, pw) if os.path.exists(EINGABEN) and open(EINGABEN).read().strip() not in ("", "{}") else None
    ein = ein or {}
    for a in activities:
        o = (ein.get("hr") or {}).get(str(a["id"]))
        if o:
            if o.get("avg"):
                a["hr"], a["hr_man"] = o["avg"], 1
            if o.get("max"):
                a["hrmax"], a["hr_man"] = o["max"], 1
    if ein.get("weight"):
        athlete["weight"] = ein["weight"]
        athlete["weight_man"] = 1

    # 5) Trainingsplan & Kennzahlen
    today = datetime.now(BERLIN).date()
    plan = training.build_plan(activities, details, athlete, today, ein.get("plan"), ein.get("done"))

    payload = {"athlete": athlete, "activities": activities, "details": details, "plan": plan, "eingaben": ein}
    if os.environ.get("EINGABE_TOKEN"):
        payload["write"] = {"token": os.environ["EINGABE_TOKEN"].strip(), "repo": os.environ.get("GITHUB_REPOSITORY", "")}
    h = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    changed = h != state.get("hash")
    payload["generated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    payload["details_pending"] = sum(1 for a in activities if need_detail(a))
    payload["streams_pending"] = sum(1 for a in activities if need_stream(a))
    state["hash"] = h

    with open(DATA, "w") as f:
        f.write(encrypt(payload, pw))
    with open(STATE, "w") as f:
        f.write(encrypt(state, pw))
    assert load(DATA, pw)["activities"] is not None
    c = state["calls"]
    print(f"OK · Abrufe jetzt {sv.calls} · 15-min-Fenster {c['n_win']}/100 · heute {c['n_day']}/1000 · "
          f"Details {stats['details']} · Leistungskurven {stats['streams']} · offen {payload['details_pending']}/{payload['streams_pending']}")


if __name__ == "__main__":
    main()
