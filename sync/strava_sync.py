#!/usr/bin/env python3
"""Holt Strava-Daten und schreibt sie verschlüsselt nach data/.

Läuft in GitHub Actions. Logs sind öffentlich, deshalb werden keine
persönlichen Daten ausgegeben, nur Status-Zeilen.

Dateien (alle AES-256-GCM, Schlüssel per PBKDF2 aus APP_PASSWORT):
  data/data.enc   -> wird an die App ausgeliefert
  data/state.enc  -> nur intern (aktuelles Refresh-Token, Hash), nie ausgeliefert
"""
import base64, hashlib, json, os, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

ITER = 250_000
DATA = "data/data.enc"
STATE = "data/state.enc"
MAX_DETAILS = int(os.environ.get("MAX_DETAILS", "60"))   # Detail-Abrufe pro Lauf
API = "https://www.strava.com/api/v3"


# ---------- Krypto (kompatibel zu WebCrypto im Browser) ----------
def _key(pw, salt):
    return PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=ITER).derive(pw.encode())


def encrypt(obj, pw):
    salt, iv = os.urandom(16), os.urandom(12)
    ct = AESGCM(_key(pw, salt)).encrypt(iv, json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode(), None)
    b = lambda x: base64.b64encode(x).decode()
    return json.dumps({"v": 1, "iter": ITER, "salt": b(salt), "iv": b(iv), "ct": b(ct)})


def decrypt(text, pw):
    d = json.loads(text)
    k = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=base64.b64decode(d["salt"]),
                   iterations=d.get("iter", ITER)).derive(pw.encode())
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


# ---------- Strava ----------
class RateLimit(Exception):
    pass


def req(url, data=None, token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    body = urllib.parse.urlencode(data).encode() if data else None
    r = urllib.request.Request(url, data=body, headers=headers)
    for versuch in range(3):
        try:
            with urllib.request.urlopen(r, timeout=60) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            if e.code == 429:
                raise RateLimit()
            if e.code >= 500 and versuch < 2:
                time.sleep(5)
                continue
            raise
        except urllib.error.URLError:
            if versuch < 2:
                time.sleep(5)
                continue
            raise


def slim(a):
    """Nur Felder, die die App braucht."""
    m = a.get("map") or {}
    out = {
        "id": a["id"], "name": a.get("name") or "", "type": a.get("sport_type") or a.get("type") or "Workout",
        "start": a.get("start_date_local"), "utc": a.get("start_date"),
        "dist": round(a.get("distance") or 0, 1), "mov": a.get("moving_time") or 0,
        "elap": a.get("elapsed_time") or 0, "elev": round(a.get("total_elevation_gain") or 0),
        "spd": a.get("average_speed") or 0, "vmax": a.get("max_speed") or 0,
        "hr": a.get("average_heartrate"), "hrmax": a.get("max_heartrate"),
        "watts": a.get("average_watts"), "kj": a.get("kilojoules"),
        "kudos": a.get("kudos_count") or 0, "prs": a.get("pr_count") or 0,
        "ach": a.get("achievement_count") or 0, "trainer": bool(a.get("trainer")),
        "commute": bool(a.get("commute")), "poly": m.get("summary_polyline") or "",
        "cad": a.get("average_cadence"), "tz": a.get("timezone"),
    }
    return {k: v for k, v in out.items() if v not in (None, "", False)}


def detail_slim(d):
    splits = [{"d": round(s.get("distance") or 0), "t": s.get("moving_time") or 0,
               "e": s.get("elevation_difference"), "hr": s.get("average_heartrate")}
              for s in (d.get("splits_metric") or [])]
    best = [{"n": b.get("name"), "t": b.get("moving_time") or b.get("elapsed_time"),
             "d": b.get("distance"), "pr": b.get("pr_rank")}
            for b in (d.get("best_efforts") or [])]
    laps = [{"n": l.get("name"), "d": round(l.get("distance") or 0), "t": l.get("moving_time") or 0,
             "spd": l.get("average_speed"), "hr": l.get("average_heartrate")}
            for l in (d.get("laps") or [])] if len(d.get("laps") or []) > 1 else []
    out = {"splits": splits, "best": best, "laps": laps,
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

    # Token holen (neuestes Refresh-Token aus state bevorzugen)
    token = None
    for rt in [state.get("refresh_token"), zugang["refresh_token"]]:
        if not rt:
            continue
        try:
            t = req("https://www.strava.com/oauth/token", {
                "client_id": zugang["client_id"], "client_secret": zugang["client_secret"],
                "grant_type": "refresh_token", "refresh_token": rt})
            token = t["access_token"]
            state["refresh_token"] = t["refresh_token"]
            break
        except urllib.error.HTTPError:
            continue
    if not token:
        print("::error::Strava-Anmeldung fehlgeschlagen. Verbindung bitte neu einrichten (strava_verbinden.py).")
        sys.exit(1)

    rate_limited = False
    try:
        athlete = req(f"{API}/athlete", token=token)
        acts, page = [], 1
        while page <= 60:
            batch = req(f"{API}/athlete/activities?per_page=200&page={page}", token=token)
            if not batch:
                break
            acts += batch
            page += 1
        activities = [slim(a) for a in acts]
    except RateLimit:
        print("::warning::Strava-Limit erreicht, nehme vorhandene Daten.")
        rate_limited = True
        athlete = alt.get("athlete_raw") or {}
        activities = alt.get("activities", [])

    ids = {a["id"] for a in activities}
    details = {k: v for k, v in details.items() if int(k) in ids}

    # Details (Splits, Bestzeiten) nachladen: neueste zuerst, begrenzt
    geholt = 0
    if not rate_limited:
        todo = [a for a in sorted(activities, key=lambda a: a.get("start") or "", reverse=True)
                if str(a["id"]) not in details and a.get("dist", 0) > 0]
        for a in todo[:MAX_DETAILS]:
            try:
                details[str(a["id"])] = detail_slim(req(f"{API}/activities/{a['id']}", token=token))
                geholt += 1
            except RateLimit:
                print("::warning::Strava-Limit beim Nachladen erreicht, Rest beim nächsten Lauf.")
                break
            except urllib.error.HTTPError:
                details[str(a["id"])] = {}

    ath = {k: athlete.get(k) for k in ("firstname", "lastname", "profile", "city", "sex", "weight") if athlete.get(k)}
    payload = {"athlete": ath, "activities": activities, "details": details}
    h = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    neu = h != state.get("hash")
    payload["generated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    payload["details_pending"] = sum(1 for a in activities if str(a["id"]) not in details and a.get("dist", 0) > 0)
    payload["athlete_raw"] = ath
    state["hash"] = h
    state["checked"] = payload["generated"]

    with open(DATA, "w") as f:
        f.write(encrypt(payload, pw))
    with open(STATE, "w") as f:
        f.write(encrypt(state, pw))

    # Selbsttest: lässt sich entschlüsseln?
    assert load(DATA, pw)["activities"] is not None
    print(f"OK · Details nachgeladen: {geholt} · geändert: {'ja' if neu else 'nein'}")
    with open(os.environ.get("GITHUB_OUTPUT", os.devnull), "a") as f:
        f.write(f"changed={'true' if neu else 'false'}\n")


if __name__ == "__main__":
    main()
