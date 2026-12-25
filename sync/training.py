"""Trainingsplan-Logik: FTP aus Runden/Leistungsdaten, VO2max-Schätzung,
Trainingsbelastung (CTL/ATL/TSB), Erholung und wochenweise Steigerung.

Grundlage ist der Wintertrainingsplan "Thüringer Wald Kletterer" (PDF):
Mo Schwelle · Di Ruhe · Mi Grundlage · Do Ruhe · Fr VO2max · Sa Rennsimulation · So Ruhe.
Alle Wattangaben aus dem PDF (Basis-FTP 290 W) werden als %FTP übernommen und
auf die aktuell geschätzte FTP umgerechnet.
"""
import math
from datetime import date, datetime, timedelta

PDF_FTP = 290
PDF_WEIGHT = 69.0
PLAN_START = date(2026, 12, 7)          # Montag der ersten Planwoche
FTP_SET = [(date(2026, 12, 21), 296)]   # FTP vom Nutzer festgelegt (gilt ab dieser Woche, danach weiter Steigerung)
MAX_LEVEL = 6
RIDE_TYPES = {"Ride", "VirtualRide", "MountainBikeRide", "GravelRide", "EBikeRide", "EMountainBikeRide", "Velomobile"}
MMP_DURS = [5, 15, 30, 60, 120, 180, 300, 480, 600, 720, 900, 1200, 1500, 1800, 2700, 3600, 5400]
PW_V = 2  # Version der Leistungskurve (2: mit 15 s und 2 min für „Leistungsfähigkeiten“)

# ---------------------------------------------------------------- Streams


def stream_metrics(s):
    """Kennzahlen aus einem Strava-Stream (time/watts/heartrate). Nur Zahlen, keine Rohdaten."""
    t = (s.get("time") or {}).get("data") or []
    w = (s.get("watts") or {}).get("data") or []
    h = (s.get("heartrate") or {}).get("data") or []
    if len(t) < 60 or len(w) != len(t):
        return {"v": PW_V, "nopw": 1}
    n = int(t[-1]) + 1
    P = [0.0] * n
    H = [0.0] * n
    hasH = len(h) == len(t)
    prev = 0
    for i, ti in enumerate(t):
        ti = int(ti)
        wi = float(w[i] or 0)
        hi = float(h[i] or 0) if hasH else 0.0
        gap = ti - prev
        lo = prev + 1 if 0 < gap <= 5 else ti   # kurze Aufzeichnungslücken auffüllen
        for k in range(max(lo, 0), ti + 1):
            P[k] = wi
            H[k] = hi
        prev = ti
    pre = [0.0]
    for v in P:
        pre.append(pre[-1] + v)
    mmp = {}
    for d in MMP_DURS:
        if d <= n:
            mmp[str(d)] = round(max(pre[i + d] - pre[i] for i in range(n - d + 1)) / d)
    np_ = None
    if n >= 60:
        roll = [(pre[i + 30] - pre[i]) / 30 for i in range(n - 29)]
        np_ = round((sum(r ** 4 for r in roll) / len(roll)) ** 0.25)
    hist = [0] * 61
    for v in P:
        if v > 0:
            hist[min(60, int(v // 10))] += 1
    out = {"v": PW_V, "np": np_, "mmp": mmp, "hist": hist, "dur": sum(1 for v in P if v > 0)}
    if hasH:
        idx = [i for i in range(n) if P[i] > 0 and H[i] > 40]
        if len(idx) > 1200:
            half = len(idx) // 2
            a, b = idx[:half], idx[half:]
            r1 = (sum(P[i] for i in a) / len(a)) / (sum(H[i] for i in a) / len(a))
            r2 = (sum(P[i] for i in b) / len(b)) / (sum(H[i] for i in b) / len(b))
            out["dec"] = round((r1 - r2) / r1 * 100, 1)
        if idx:
            hr = sum(H[i] for i in idx) / len(idx)
            out["hr"] = round(hr)
            if np_:
                out["ef"] = round(np_ / hr, 3)
    return out


# ---------------------------------------------------------------- Hilfen


def _d(s):
    return datetime.fromisoformat(str(s)[:19])


def _monday(d):
    return d - timedelta(days=d.weekday())


def _w(ftp, p):
    return int(round(ftp * p / 5.0) * 5)


def _mmp(det, dur):
    pw = (det or {}).get("pw") or {}
    return (pw.get("mmp") or {}).get(str(dur))


# ---------------------------------------------------------------- FTP


def ftp_candidates(acts, details, hrmax=None):
    """Kandidaten (Datum, Wert, Text, Aktivität) aus Leistungskurve und Rundenwatt."""
    out = []
    for a in acts:
        if a["type"] not in RIDE_TYPES:
            continue
        det = details.get(str(a["id"])) or {}
        d = _d(a["start"])
        m = (det.get("pw") or {}).get("mmp") or {}
        if m.get("3600"):
            out.append((d, m["3600"], f"60-min-Bestleistung {m['3600']} W", a["id"]))
        if m.get("1200"):
            out.append((d, 0.95 * m["1200"], f"20-min-Bestleistung {m['1200']} W × 0,95", a["id"]))
        for lap in det.get("laps") or []:
            lw, lt, lh = lap.get("w"), lap.get("t") or 0, lap.get("hr")
            if not lw or lt < 600:
                continue
            if lt >= 3000:
                out.append((d, lw, f"{round(lt/60)}-min-Runde mit {round(lw)} W", a["id"]))
            elif lt >= 1080:
                out.append((d, 0.95 * lw, f"{round(lt/60)}-min-Runde mit {round(lw)} W × 0,95", a["id"]))
            # Schwellen-Runde: 10–30 min bei Puls ≥ 88 % HFmax -> nahe an der FTP
            if hrmax and lh and lh >= 0.88 * hrmax and lt <= 1800:
                f = 1.0 if lt >= 1200 else 0.97
                out.append((d, f * lw, f"{round(lt/60)}-min-Runde mit {round(lw)} W bei Puls {round(lh)} (Schwellenbereich)", a["id"]))
    return out


def hr_regression(acts, details, hrmax, today, days=42):
    """Leistung bei Schwellenpuls (90 % HFmax) aus gleichmäßigen Runden ≥ 5 min."""
    if not hrmax:
        return None
    pts = []
    for a in acts:
        if a["type"] not in RIDE_TYPES or (today - _d(a["start"]).date()).days > days:
            continue
        for l in (details.get(str(a["id"])) or {}).get("laps") or []:
            if l.get("w") and l.get("hr") and (l.get("t") or 0) >= 300 and l["hr"] > 100:
                pts.append((l["hr"], l["w"]))
    if len(pts) < 6:
        return None
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    if max(xs) - min(xs) < 15:
        return None
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    syy = sum((y - my) ** 2 for y in ys)
    if sxx == 0 or syy == 0:
        return None
    b = sxy / sxx
    r2 = sxy * sxy / (sxx * syy)
    if b <= 0 or r2 < 0.6:
        return None
    lthr = 0.9 * hrmax
    return {"v": my + b * (lthr - mx), "n": len(pts), "lthr": round(lthr), "r2": round(r2, 2)}


def estimate_ftp(acts, details, today, hrmax=None):
    c = ftp_candidates(acts, details, hrmax)
    recent = [x for x in c if (today - x[0].date()).days <= 42]
    older = [x for x in c if 42 < (today - x[0].date()).days <= 90]
    best = max(recent, key=lambda x: x[1]) if recent else None
    best_old = max(older, key=lambda x: x[1]) if older else None
    v, src, act, dd = None, None, None, None
    if best and (not best_old or best[1] >= 0.97 * best_old[1]):
        v, src, act, dd = best[1], best[2], best[3], best[0].date().isoformat()
    elif best_old:
        v, src, act, dd = 0.97 * best_old[1], best_old[2] + " (älter, −3 %)", best_old[3], best_old[0].date().isoformat()
    reg = hr_regression(acts, details, hrmax, today)
    if reg and (v is None or reg["v"] > v) and (v is None or reg["v"] <= 1.25 * v):
        v, act, dd = reg["v"], None, today.isoformat()
        src = f"Leistung bei Schwellenpuls {reg['lthr']} bpm, berechnet aus {reg['n']} Runden der letzten 6 Wochen"
    hist = {}
    for d, val, _, _ in c:        # Verlauf: bester Wert je Monat
        k = d.strftime("%Y-%m")
        hist[k] = max(hist.get(k, 0), int(round(val)))
    out = {"pdf": PDF_FTP, "hist": [{"m": k, "v": hist[k]} for k in sorted(hist)[-12:]]}
    if v is None:
        out.update({"value": PDF_FTP, "src": "Basis-FTP aus deinem Trainingsplan (noch keine Leistungsdaten)"})
    elif v < PDF_FTP:
        out.update({"value": PDF_FTP, "data": int(round(v)), "below": True, "src": src, "date": dd, "act": act})
    else:
        out.update({"value": int(round(v)), "src": src, "date": dd, "act": act})
    return out


# ---------------------------------------------------------------- VO2max


def estimate_vo2(acts, details, weight, today):
    """VO2max ≈ 10,8 × P5min / kg + 7 (ACSM-Formel Radfahren)."""
    rows = []
    for a in acts:
        if a["type"] not in RIDE_TYPES:
            continue
        det = details.get(str(a["id"])) or {}
        p5 = _mmp(det, 300)
        if not p5:   # Ersatz: 5–8-min-Runden
            laps = [l["w"] for l in det.get("laps") or [] if l.get("w") and 300 <= (l.get("t") or 0) <= 600]
            p5 = max(laps) if laps else None
        if p5:
            rows.append((_d(a["start"]).date(), p5, a["id"]))
    if not rows:
        return None
    f = lambda p: round(10.8 * p / weight + 7, 1)
    rec = [r for r in rows if (today - r[0]).days <= 60] or [max(rows, key=lambda r: r[0])]
    b = max(rec, key=lambda r: r[1])
    hist = {}
    for d, p, _ in rows:
        k = d.strftime("%Y-%m")
        hist[k] = max(hist.get(k, 0), p)
    return {"value": f(b[1]), "p5": b[1], "date": b[0].isoformat(), "act": b[2],
            "hist": [{"m": k, "v": f(hist[k])} for k in sorted(hist)[-12:]]}


# ---------------------------------------------------------------- Belastung


def tss_of(a, det, ftp, lthr):
    dur = a.get("mov") or 0
    if not dur:
        return 0.0
    np_ = ((det or {}).get("pw") or {}).get("np") or a.get("np")
    if np_ and a["type"] in RIDE_TYPES:
        IF = np_ / ftp
        return dur / 3600 * IF * IF * 100
    if a.get("hr") and lthr:
        r = a["hr"] / lthr
        return dur / 3600 * r * r * 100
    return dur / 3600 * 45


def load_series(acts, details, ftp, lthr, today, extra=None):
    if not acts and not extra:
        return [], {}
    daily = dict(extra or {})
    tss_by = {}
    for a in acts:
        t = tss_of(a, details.get(str(a["id"])), ftp, lthr)
        tss_by[a["id"]] = round(t)
        k = _d(a["start"]).date()
        daily[k] = daily.get(k, 0) + t
    start = min(daily)
    ctl = atl = 0.0
    ser = []
    d = start
    while d <= today:
        t = daily.get(d, 0)
        ctl += (t - ctl) / 42
        atl += (t - atl) / 7
        ser.append({"d": d.isoformat(), "tss": round(t), "ctl": round(ctl, 1), "atl": round(atl, 1), "tsb": round(ctl - atl, 1)})
        d += timedelta(days=1)
    return ser, tss_by


# ---------------------------------------------------------------- Einheiten


WDN = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
DAY_UNIT = {0: "U1", 2: "U2", 4: "U3", 5: "U4"}      # Mo, Mi, Fr, Sa (Vorschlag aus dem PDF)
MAIN_UNITS = ("U1", "U2", "U3", "U4")                 # zählen für die Wochenauswertung
ALL_UNITS = ("U0",) + MAIN_UNITS                      # U0 = locker rollen (zählt nicht)


def schedule(wk, cfg):
    """Wochenplan {Wochentag: Einheit}. Eigene Planung aus der App geht vor:
    1) diese Woche gezielt geändert, 2) eigener Standard ab einem Datum, 3) Vorschlag."""
    cfg = cfg or {}
    key = wk.isoformat()

    def ok(v):
        return v in ALL_UNITS or (isinstance(v, dict) and isinstance(v.get("blocks"), list) and v["blocks"])

    def clean(m):
        return {int(k): v for k, v in (m or {}).items() if str(k).isdigit() and 0 <= int(k) <= 6 and ok(v)}
    if key in (cfg.get("weeks") or {}):
        return clean(cfg["weeks"][key]), "week"
    defs = sorted([d for d in (cfg.get("defaults") or []) if (d.get("from") or "") <= key], key=lambda d: d["from"])
    if defs:
        return clean(defs[-1].get("s")), "default"
    return dict(DAY_UNIT), None
REST = {1: "Regeneration & Mobility", 3: "Regeneration", 6: "Freies Rollen draußen (optional)"}

S_LV = {1: (3, 12, 5, .90, .93), 2: (3, 14, 5, .90, .93), 3: (3, 15, 4, .91, .94),
        4: (2, 20, 5, .91, .94), 5: (3, 18, 4, .92, .95), 6: (2, 25, 5, .93, .96)}
GA_LV = {1: 90, 2: 105, 3: 120, 4: 120, 5: 135, 6: 150}
V_LV = {1: (3, 5, 6), 2: (3, 6, 6), 3: (4, 5, 5), 4: (4, 6, 5), 5: (5, 5, 4), 6: (5, 6, 4)}
SIM_LV = {1: 120, 2: 135, 3: 150, 4: 150, 5: 165, 6: 180}

NUTRI = {
    "U1": {"drink": "1× 750 ml: Wasser + Sirup + 1 Prise Salz", "carbs": "2 Bananen (~55 g)", "timing": "1 Banane 30 min vor Start, 1 Banane direkt nach dem ersten Block."},
    "U2": {"drink": "2× 750 ml: klares Wasser + je 1 Prise Salz", "carbs": "0 Bananen", "timing": "Bewusster Verzicht – Fettstoffwechsel. Erst nach dem Training essen."},
    "U3": {"drink": "1× 750 ml: Wasser + stärkere Sirup-Mischung + 1 Prise Salz", "carbs": "1,5 Bananen (~45 g)", "timing": "1 reife Banane 45 min vor Start, ½ Banane direkt nach dem Warm-up."},
    "U4": {"drink": "3× 750 ml: Wasser + Sirup + je 1 Prise Salz", "carbs": "4–5 Bananen (~130 g)", "timing": "Jede halbe Stunde ½ Flasche, alle 45 min eine Banane, die letzte vor dem Schlusssprint."},
}


def session(unit, lv, ftp, deload=False):
    W = lambda p: _w(ftp, p)
    if unit == "U0":
        mins = 30 if deload else 45
        return {"unit": "U0", "title": "Locker rollen", "focus": "Aktive Erholung",
                "mode": "ERG-Modus oder flach draußen, hohe Trittfrequenz",
                "goal": f"{mins} min bei {W(.45)}–{W(.55)} W", "target": {"min": mins},
                "steps": [{"k": "base", "min": mins, "lo": W(.45), "hi": W(.55), "t": "Ganz locker, Puls niedrig halten"}],
                "nutri": {"drink": "1× 750 ml Wasser", "carbs": "nichts nötig", "timing": "Zählt als Erholung, nicht als Training."}}
    if unit == "U1":
        reps, mins, rest, lo, hi = (2, 10, 5, .88, .90) if deload else S_LV[lv]
        steps = [{"k": "warm", "min": 15, "lo": W(.55), "hi": W(.69), "t": "Einfahren, progressiv"}]
        for i in range(reps):
            steps.append({"k": "work", "min": mins, "lo": W(lo), "hi": W(hi), "t": f"Block {i+1} · TF 85–90"})
            if i < reps - 1:
                steps.append({"k": "rest", "min": rest, "lo": W(.45), "hi": W(.45), "t": "Pause locker"})
        steps.append({"k": "cool", "min": 10, "lo": W(.45), "hi": W(.55), "t": "Ausfahren"})
        return {"unit": "U1", "title": "Kletterer-Schwelle", "focus": "Schwelle / Kraftausdauer",
                "mode": "Widerstands-Modus (ERG aus), großes Kettenblatt",
                "goal": f"{reps}× {mins} min bei {W(lo)}–{W(hi)} W", "target": {"dur": mins * 60, "w": W(lo)},
                "steps": steps, "nutri": NUTRI["U1"]}
    if unit == "U2":
        mins = 75 if deload else GA_LV[lv]
        lo, hi = (.62, .69)
        steps = [{"k": "base", "min": mins, "lo": W(lo), "hi": W(hi), "t": "Konstant, alle 20 min 1 min Wiegetritt"}]
        if lv >= 4 and not deload:
            steps = [{"k": "base", "min": mins - 20, "lo": W(lo), "hi": W(hi), "t": "Konstant, alle 20 min 1 min Wiegetritt"},
                     {"k": "base2", "min": 20, "lo": W(.70), "hi": W(.74), "t": "Obere Grundlage zum Schluss"}]
        return {"unit": "U2", "title": "Fettstoffwechsel-Grundlage", "focus": "Grundlage GA1",
                "mode": "ERG-Modus", "goal": f"{mins} min bei {W(lo)}–{W(hi)} W", "target": {"min": mins},
                "steps": steps, "nutri": NUTRI["U2"]}
    if unit == "U3":
        sets, mins, rest = (2, 4, 6) if deload else V_LV[lv]
        steps = [{"k": "warm", "min": 15, "lo": W(.55), "hi": W(.69), "t": "Warm-up inkl. 3× 30 s > " + str(W(1.21)) + " W"}]
        for i in range(sets):
            for j in range(mins):
                steps.append({"k": "over" if j % 2 == 0 else "under", "min": 1,
                              "lo": W(1.07) if j % 2 == 0 else W(.83), "hi": W(1.07) if j % 2 == 0 else W(.83),
                              "t": "Over" if j % 2 == 0 else "Under", "set": i + 1})
            if i < sets - 1:
                steps.append({"k": "rest", "min": rest, "lo": W(.45), "hi": W(.45), "t": "Pause locker"})
        steps.append({"k": "cool", "min": 10, "lo": W(.45), "hi": W(.55), "t": "Ausfahren"})
        return {"unit": "U3", "title": "VO2max-Rhythmuswechsel", "focus": "Harte Rhythmuswechsel",
                "mode": "Widerstands-Modus (ERG aus), TF 95+",
                "goal": f"{sets}× {mins} min Over-Unders ({W(1.07)} / {W(.83)} W)", "target": {"dur": 300, "w": W(.95)},
                "steps": steps, "nutri": NUTRI["U3"]}
    mins = 90 if deload else SIM_LV[lv]
    hlo, hhi = (.75, .80) if deload else ((.85, .90) if lv >= 4 else (.83, .88))
    return {"unit": "U4", "title": "Virtueller Rennsteig", "focus": "Rennsimulation / Hügel",
            "mode": "Simulations-Modus, hügelige Zwift-Strecke (Innsbruck, Schottland)",
            "goal": f"{mins} min: flach {W(.62)}–{W(.66)} W, Hügel {W(hlo)}–{W(hhi)} W", "target": {"min": mins},
            "steps": [{"k": "base", "min": mins, "lo": W(.62), "hi": W(.66), "t": f"Flach rollen · Hügel {W(hlo)}–{W(hhi)} W"}],
            "nutri": NUTRI["U4"]}


def week_sessions(lv, ftp, deload):
    return {str(d): session(u, lv, ftp, deload) for d, u in DAY_UNIT.items()}


def unit_sessions(lv, ftp, deload):
    return {u: session(u, lv, ftp, deload) for u in ALL_UNITS}


# ---------------------------------------------------------------- Eigene Workouts (Blocksystem)
# {"c":1, "name":…, "abs":bool, "blocks":[{"t":"ramp","s":600,"a":.5,"b":.7}, {"t":"steady","s":720,"p":.9},
#   {"t":"int","n":4,"on":300,"onp":1.05,"off":180,"offp":.5}]}  – Werte in Anteil FTP (abs: in Watt)


def _cw(w, x, ftp):
    return float(x or 0) if w.get("abs") else float(x or 0) * ftp


def custom_parts(w, ftp):
    """-> Liste (Sekunden, Watt) der Belastungsabschnitte (für Bewertung)."""
    out = []
    for b in w.get("blocks") or []:
        t = b.get("t")
        if t == "ramp":
            out.append((int(b.get("s") or 0), max(_cw(w, b.get("a"), ftp), _cw(w, b.get("b"), ftp)), "ramp"))
        elif t == "steady":
            out.append((int(b.get("s") or 0), _cw(w, b.get("p"), ftp), "steady"))
        elif t == "int":
            for _ in range(int(b.get("n") or 0)):
                out.append((int(b.get("on") or 0), _cw(w, b.get("onp"), ftp), "on"))
                out.append((int(b.get("off") or 0), _cw(w, b.get("offp"), ftp), "off"))
    return out


def custom_total(w, ftp):
    return sum(s for s, _, _ in custom_parts(w, ftp))


def custom_key(w, ftp):
    """Härtester Abschnitt, der sich mit der Leistungskurve prüfen lässt: (Sekunden, Watt) oder None."""
    c = [(s, x) for s, x, k in custom_parts(w, ftp) if k in ("steady", "on") and s >= 30 and x >= 0.88 * ftp]
    return max(c, key=lambda v: (v[1], v[0])) if c else None


def custom_is_recovery(w, ftp):
    parts = custom_parts(w, ftp)
    return bool(parts) and max(x for _, x, _ in parts) < 0.6 * ftp and custom_total(w, ftp) <= 75 * 60


def evaluate_custom(w, a, det, ftp, tol=0.98):
    pw = (det or {}).get("pw") or {}
    mins = (a.get("mov") or 0) / 60
    key = custom_key(w, ftp)
    if key:
        dur, watt = key
        cand = [d for d in MMP_DURS if d <= dur]
        val = (pw.get("mmp") or {}).get(str(max(cand))) if cand else None
        if val is None:
            laps = [l["w"] for l in (det or {}).get("laps") or [] if l.get("w") and (l.get("t") or 0) >= dur * 0.9]
            val = max(laps) if laps else None
        if val is None:
            return None, "keine Leistungsdaten"
        lab = f"{round(dur / 60)}-min" if dur >= 60 else f"{dur}-s"
        return val >= round(watt) * tol, f"{lab}-Leistung {val} W (Ziel {round(watt)} W, {round((1 - tol) * 100)} % Toleranz)"
    tot = custom_total(w, ftp) / 60
    return mins >= tot * 0.9, f"{round(mins)} min von {round(tot)}"


def is_main(u, ftp):
    return u in MAIN_UNITS or (isinstance(u, dict) and not custom_is_recovery(u, ftp))


def is_hard(u, ftp):
    return u in ("U1", "U3") or (isinstance(u, dict) and custom_key(u, ftp) is not None)


# ---------------------------------------------------------------- Bewertung


def evaluate(unit, a, det, ftp, sess, tol=0.98, drift=6):
    """Prüft eine gefahrene Einheit gegen das Ziel. -> (hit: bool|None, Text)"""
    pw = (det or {}).get("pw") or {}
    mins = (a.get("mov") or 0) / 60
    if unit == "U1":
        dur, w = sess["target"]["dur"], sess["target"]["w"]
        cand = [d for d in MMP_DURS if d <= dur]
        val = (pw.get("mmp") or {}).get(str(max(cand))) if cand else None
        if val is None:
            laps = [l["w"] for l in (det or {}).get("laps") or [] if l.get("w") and (l.get("t") or 0) >= dur * 0.9]
            val = max(laps) if laps else None
        if val is None:
            return None, "keine Leistungsdaten"
        return val >= w * tol, f"{round(dur/60)}-min-Leistung {val} W (Ziel {w} W, {round((1 - tol) * 100)} % Toleranz)"
    if unit == "U3":
        v5 = (pw.get("mmp") or {}).get("300")
        if v5 is None:
            return None, "keine Leistungsdaten"
        return v5 >= sess["target"]["w"] * tol, f"5-min-Leistung {v5} W (Ziel {sess['target']['w']} W, {round((1 - tol) * 100)} % Toleranz)"
    if unit == "U0":
        return None, f"{round(mins)} min locker"
    if unit == "U2":
        ok = mins >= sess["target"]["min"] * 0.9
        dec = pw.get("dec")
        txt = f"{round(mins)} min von {sess['target']['min']}"
        if dec is not None:
            txt += f" · Puls-Drift {str(dec).replace('.', ',')} %"
            ok = ok and dec <= drift
        return ok, txt
    ok = mins >= sess["target"]["min"] * 0.9
    return ok, f"{round(mins)} min von {sess['target']['min']}"


def initial_level(acts, details, ftp, today):
    """Startstufe: längste Runde/Leistung ≥ 90 % FTP in den letzten 4 Wochen."""
    best = 0
    for a in acts:
        if a["type"] not in RIDE_TYPES or (today - _d(a["start"]).date()).days > 28:
            continue
        det = details.get(str(a["id"])) or {}
        for l in det.get("laps") or []:
            if l.get("w") and l["w"] >= 0.9 * ftp:
                best = max(best, (l.get("t") or 0) / 60)
        m = (det.get("pw") or {}).get("mmp") or {}
        for d in (720, 900, 1200):
            if m.get(str(d)) and m[str(d)] >= 0.9 * ftp:
                best = max(best, d / 60)
    lv = 4 if best >= 20 else 3 if best >= 15 else 2 if best >= 14 else 1
    return lv, round(best)


GYM_TYPES = ("WeightTraining", "Workout", "Crossfit", "Yoga", "Pilates", "HighIntensityIntervalTraining")
RUN_TYPES = ("Run", "TrailRun", "VirtualRun")


def clean_marks(marks, acts, today):
    """Selbst als erledigt markierte Einheiten: {datum: {r: 1|0, rt: tss, gym: tss, run: tss}}.
    Zählt nur, wenn an dem Tag keine passende Strava-Aktivität existiert (sonst doppelt)."""
    out, extra = {}, {}
    if not isinstance(marks, dict):
        return out, extra
    for k, m in marks.items():
        try:
            d = date.fromisoformat(str(k)[:10])
        except ValueError:
            continue
        if d > today or not isinstance(m, dict):
            continue
        day_acts = [a for a in acts if _d(a["start"]).date() == d]
        o = {}
        if m.get("r") in (0, 1) and not any(a["type"] in RIDE_TYPES for a in day_acts):
            o["r"] = m["r"]
            o["rt"] = max(0, min(400, float(m.get("rt") or 0)))
        for t, ty in (("gym", GYM_TYPES), ("run", RUN_TYPES)):
            if m.get(t) and not any(a["type"] in ty for a in day_acts):
                o[t] = max(0, min(300, float(m[t] or 0)))
        if o:
            out[d] = o
            extra[d] = o.get("rt", 0) + o.get("gym", 0) + o.get("run", 0)
    return out, extra


def sched_x(wk, cfg):
    """Geplantes Gym/Laufen einer Woche {Wochentag: [extras]}."""
    cfg = cfg or {}
    key = wk.isoformat()
    m = None
    if key in (cfg.get("weeks") or {}):
        m = cfg["weeks"][key]
    else:
        defs = sorted([d for d in (cfg.get("defaults") or []) if (d.get("from") or "") <= key], key=lambda d: d["from"])
        m = defs[-1].get("s") if defs else None
    x = (m or {}).get("x") or {}
    return {int(k): v for k, v in x.items() if str(k).isdigit() and isinstance(v, list)}


XN = {"gym": "Gym", "run": "Laufen"}


def pre_strain(dday, acts, tss_by, marks, cfg):
    """Vorbelastung durch Gym/Laufen am Vortag -> (Belastung, Text) oder (0, None)."""
    prev = dday - timedelta(days=1)
    items = {}
    for a in acts:
        if _d(a["start"]).date() == prev and a["type"] not in RIDE_TYPES and (a.get("mov") or 0) >= 600:
            t = "run" if a["type"] in RUN_TYPES else "gym"
            items[t] = items.get(t, 0) + tss_by.get(a["id"], 0)
    m = marks.get(prev, {})
    for t in ("gym", "run"):
        if m.get(t) and t not in items:
            items[t] = m[t]
    if not items:
        return 0, None
    xs = sched_x(_monday(prev), cfg).get(prev.weekday(), [])
    legs = any(x.get("t") == "gym" and (x.get("f") == "legs" or (x.get("i") == 3 and x.get("f") != "upper")) for x in xs)
    tot = sum(items.values())
    if tot < 35 and not legs and "run" not in items:
        return 0, None
    parts = [XN[t] + (" (Beine)" if t == "gym" and legs else "") for t in items]
    return tot + (20 if legs else 0), " + ".join(parts) + " am Vortag"


def build_plan(acts, details, athlete, today=None, plan_cfg=None, marks=None):
    today = today or date.today()
    acts = sorted(acts, key=lambda a: a.get("start") or "")
    weight = float(athlete.get("weight") or 0) or PDF_WEIGHT
    hrmax = max([a.get("hrmax") or 0 for a in acts if (today - _d(a["start"]).date()).days <= 365] or [0]) or None
    ftpi = estimate_ftp(acts, details, today, hrmax)
    ftp = ftpi["value"]
    lthr = round(hrmax * 0.9) if hrmax else None
    marks, mark_tss = clean_marks(marks, acts, today)
    ser, tss_by = load_series(acts, details, ftp, lthr, today, mark_tss)
    tsb_on = {s["d"]: s["tsb"] for s in ser}
    vo2 = estimate_vo2(acts, details, weight, today)

    # Wochen simulieren
    pre = [a for a in acts if _d(a["start"]).date() < PLAN_START]
    ftp_start = estimate_ftp(pre, details, PLAN_START, hrmax)["value"] if pre else ftp
    ftp_w = min(ftp_start, ftp) if today >= PLAN_START else ftp
    lv0, best_min = initial_level(pre or acts, details, ftp_w, min(today, PLAN_START))
    weeks = []
    lv, kind, streak = lv0, "load", 0
    reasons = [f"Startstufe {lv0}: " + (f"deine längste Runde ≥ 90 % FTP der letzten 4 Wochen war {best_min} min."
                                         if best_min else "noch keine längeren Schwellen-Runden gefunden.")]
    decision = "start"
    wk = PLAN_START
    cur_mon = _monday(today)
    while wk <= cur_mon:
        deload = kind == "deload"
        for d0, v in FTP_SET:
            if wk <= d0 < wk + timedelta(days=7):
                ftp_w = v
                reasons = reasons + [f"FTP von dir auf {v} W festgelegt – alle Watt-Vorgaben ab dieser Woche darauf."]
        if wk == cur_mon:
            ftp_w = max(ftp_w, ftp)      # neue Messwerte heben die Plan-FTP sofort an
        sess = unit_sessions(lv, ftp_w, deload)
        sched, custom = schedule(wk, plan_cfg)
        days = []
        wacts = [a for a in acts if wk <= _d(a["start"]).date() < wk + timedelta(days=7) and a["type"] in RIDE_TYPES]
        used = set()
        for wd in range(7):
            dday = wk + timedelta(days=wd)
            entry = {"d": dday.isoformat(), "wd": wd}
            if wd in sched:
                u = sched[wd]
                cu = u if isinstance(u, dict) else None
                if cu:
                    u = "C"
                    entry["name"] = str(cu.get("name") or "Eigenes Workout")[:40]
                    entry["hard"] = is_hard(cu, ftp_w)
                    entry["main"] = is_main(cu, ftp_w)
                entry["unit"] = u
                cand = [a for a in wacts if _d(a["start"]).date() == dday and a["id"] not in used]
                if not cand and u != "U0" and not (cu and not entry.get("main")):   # an einem Ruhetag nachgeholt?
                    cand = [a for a in wacts if _d(a["start"]).weekday() not in sched and a["id"] not in used
                            and abs((_d(a["start"]).date() - dday).days) <= 1]
                pst, ptxt = pre_strain(dday, acts, tss_by, marks, plan_cfg)
                if ptxt:
                    entry["pre"] = ptxt
                tol, drift = (0.95, 8) if ptxt else (0.98, 6)
                if cand:
                    a = max(cand, key=lambda x: x.get("mov") or 0)
                    used.add(a["id"])
                    if cu:
                        hit, txt = evaluate_custom(cu, a, details.get(str(a["id"])), ftp_w, tol)
                    else:
                        hit, txt = evaluate(u, a, details.get(str(a["id"])), ftp_w, sess[u], tol, drift)
                    if ptxt:
                        txt += f" – nach {ptxt.replace(' am Vortag', '')} am Vortag milder bewertet"
                    entry.update({"act": a["id"], "hit": hit, "txt": txt, "tss": tss_by.get(a["id"])})
                elif "r" in marks.get(dday, {}):
                    r = marks[dday]["r"]
                    entry.update({"man": 1, "hit": bool(r), "tss": round(marks[dday]["rt"]),
                                  "txt": "selbst als erledigt markiert" + ("" if r else " – Ziel knapp verfehlt")})
                elif dday < today and u != "U0" and not (cu and not entry["main"]):
                    entry["miss"] = True
            else:
                entry["rest"] = REST.get(wd, "Regeneration") if not custom else "Erholung"
                extra = [a for a in wacts if _d(a["start"]).date() == dday and a["id"] not in used]
                if extra:
                    entry["extra"] = extra[0]["id"]
                    entry["tss"] = tss_by.get(extra[0]["id"])
            days.append(entry)
        w = {"start": wk.isoformat(), "level": lv, "kind": kind, "decision": decision, "reasons": reasons,
             "days": days, "n": len(weeks) + 1, "ftp": ftp_w,
             "sched": {str(k): (v if isinstance(v, str) else "C") for k, v in sched.items()}, "custom": custom}
        weeks.append(w)
        if wk == cur_mon:
            break
        # --- Woche auswerten -> nächste Woche
        done = [d for d in days if (d.get("act") or d.get("man")) and (d.get("unit") in MAIN_UNITS or d.get("main"))]
        planned = [u for u in sched.values() if is_main(u, ftp_w)]
        need = len(planned) if len(planned) <= 2 else len(planned) - 1   # eine Einheit darf ausfallen
        enough = len(planned) >= 2 and len(done) >= need
        inter = [d for d in done if (d["unit"] in ("U1", "U3") or d.get("hard")) and d.get("hit") is not None]
        inter_ok = all(d["hit"] for d in inter) and len(inter) >= 1
        ga = [d for d in done if d["unit"] == "U2"]
        dlim = [(((details.get(str(d.get("act"))) or {}).get("pw") or {}).get("dec"), 8 if d.get("pre") else 6) for d in ga]
        dlim = [x for x in dlim if x[0] is not None]
        decs = [x[0] for x in dlim]
        drift_ok = all(x <= l for x, l in dlim)
        tsb_end = tsb_on.get((wk + timedelta(days=6)).isoformat())
        # Effizienz (Leistung pro Herzschlag) ggü. den 4 Wochen davor
        def ef_of(a):
            pw = (details.get(str(a["id"])) or {}).get("pw") or {}
            if pw.get("ef") and not a.get("hr_man"):
                return pw["ef"]
            np_ = pw.get("np") or a.get("np")
            return np_ / a["hr"] if np_ and a.get("hr") else None   # auch mit nachgetragenem Puls

        def ef_avg(a0, a1):
            v = [ef_of(a) for a in acts if a["type"] in RIDE_TYPES and a0 <= _d(a["start"]).date() < a1]
            v = [x for x in v if x]
            return sum(v) / len(v) if v else None
        ef_now, ef_before = ef_avg(wk, wk + timedelta(days=7)), ef_avg(wk - timedelta(days=28), wk)
        ef_change = (ef_now / ef_before - 1) * 100 if ef_now and ef_before else None
        nman = sum(1 for d in done if d.get("man"))
        reasons = [f"Woche {w['n']}: {len(done)} von {len(planned)} Einheiten gefahren"
                   + (f" ({nman} davon selbst als erledigt markiert)" if nman else "")
                   + (" (Woche selbst geplant)." if custom else ".")]
        xt = [a for a in acts if wk <= _d(a["start"]).date() < wk + timedelta(days=7) and a["type"] not in RIDE_TYPES
              and (a.get("mov") or 0) >= 600]
        if xt:
            runs = sum(1 for a in xt if a["type"] in ("Run", "TrailRun", "VirtualRun"))
            gyms = len(xt) - runs
            parts = ([f"{gyms}× Gym/Kraft u. a."] if gyms else []) + ([f"{runs}× Laufen"] if runs else [])
            reasons.append("Dazu " + " und ".join(parts) + f" (Belastung {sum(tss_by.get(a['id'], 0) for a in xt)}) – fließt in Form und Erholung ein.")
        if len(planned) < 2:
            reasons.append("Weniger als 2 Trainingseinheiten geplant – zum Steigern zu wenig Reiz.")
        elif not any(is_hard(u, ftp_w) for u in planned):
            reasons.append("Keine Schwelle oder VO2max geplant – ohne harte Einheit wird nicht gesteigert.")
        for d in inter:
            reasons.append(("✓ " if d["hit"] else "✗ ") + ("Schwelle: " if d["unit"] == "U1" else "VO2max: " if d["unit"] == "U3" else f"Workout „{d.get('name')}“: ") + d["txt"])
        if dlim:
            x, l = max(dlim, key=lambda z: z[0] - z[1])
            reasons.append(("✓ " if drift_ok else "✗ ") + f"Grundlage: Puls-Drift {str(x).replace('.', ',')} % (gut ≤ {l} %"
                           + (", mehr erlaubt wegen Vorbelastung)" if l > 6 else ")"))
        for d in days:
            if d.get("pre") and (d.get("act") or d.get("man")):
                reasons.append(f"ℹ {WDN[d['wd']]}: {d['pre']} – die Einheit war vorbelastet und wurde milder bewertet.")
        if ef_change is not None:
            reasons.append(("✓ " if ef_change > -3 else "✗ ") + f"Leistung pro Herzschlag {'+' if ef_change >= 0 else '−'}{abs(ef_change):.1f}".replace(".", ",") + " % ggü. den 4 Wochen davor")
        if tsb_end is not None:
            reasons.append(f"Form (TSB) am Sonntag: {tsb_end:+.0f}".replace("-", "−"))
        fatigue = (tsb_end is not None and tsb_end < -30) or (ef_change is not None and ef_change < -5)
        # Puls in den Schwellen-Blöcken: bleibt er unter 92 % HFmax, darf die Wattzahl steigen
        work_hr = []
        for d in done:
            if d["unit"] == "U1" or (d["unit"] == "C" and d.get("hard")):
                for l in (details.get(str(d.get("act"))) or {}).get("laps") or []:
                    if l.get("w") and l.get("hr") and l["w"] >= 0.88 * ftp_w and (l.get("t") or 0) >= 300:
                        work_hr.append(l["hr"])
        hr_src = "Puls in den Schwellen-Blöcken"
        if not work_hr:   # kein Rundenpuls: Max-Puls der Schwellen-Einheit (auch nachgetragen)
            byid = {a["id"]: a for a in acts}
            for d in done:
                a = byid.get(d.get("act")) or {}
                if (d["unit"] == "U1" or (d["unit"] == "C" and d.get("hard"))) and a.get("hrmax"):
                    work_hr.append(a["hrmax"])
                    hr_src = "Max-Puls der Schwellen-Einheit" + (" (nachgetragen)" if a.get("hr_man") else "")
        hr_ok = None
        hr_lim = 0.94 if any(d.get("pre") for d in done if d["unit"] == "U1" or (d["unit"] == "C" and d.get("hard"))) else 0.92
        if work_hr and hrmax:
            hr_ok = max(work_hr) <= hr_lim * hrmax
            reasons.append(("✓ " if hr_ok else "✗ ") + f"{hr_src} max. {round(max(work_hr))} bpm "
                           f"({round(max(work_hr) / hrmax * 100)} % HFmax, Grenze {round(hr_lim * 100)} %"
                           + (" wegen Vorbelastung)" if hr_lim > 0.92 else ")"))
        if kind == "deload":
            streak, kind = 0, "load"
            decision = "resume"
            reasons.append(f"Entlastungswoche vorbei – weiter mit Stufe {lv}.")
        else:
            streak += 1
            if fatigue:
                kind, decision = "deload", "deload"
                reasons.append("Ermüdungszeichen (Puls hoch bei gleicher Leistung oder Form sehr negativ) → Entlastungswoche.")
            elif enough and inter_ok and drift_ok and hr_ok is False:
                decision = "hold"
                reasons.append(f"Ziele erreicht, aber der Puls war hoch → Stufe {lv} und Watt werden gehalten, bis es leichter fällt.")
                if streak >= 3:
                    kind, decision = "deload", "deload"
                    reasons.append("Nach 3 Belastungswochen folgt eine Entlastungswoche.")
            elif enough and inter_ok and drift_ok:
                if hr_ok is not False:
                    step = 0.015 if hr_ok else 0.01
                    neu = int(round(ftp_w * (1 + step)))
                    reasons.append(f"Watt +{str(step * 100).replace('.', ',').rstrip('0').rstrip(',')} % → Plan-FTP {ftp_w} → {neu} W.")
                    ftp_w = neu
                if lv < MAX_LEVEL:
                    lv += 1
                    decision = "up"
                    reasons.append(f"Ziele erreicht → Steigerung auf Stufe {lv}.")
                else:
                    decision = "hold"
                    reasons.append("Höchste Stufe erreicht – halten.")
                if streak >= 3:
                    kind, decision = "deload", "deload"
                    reasons.append("Nach 3 Belastungswochen folgt eine Entlastungswoche (die Steigerung gilt danach).")
            else:
                decision = "hold"
                reasons.append(f"Noch nicht alle Ziele erreicht → Stufe {lv} wird wiederholt.")
                if streak >= 3:
                    kind, decision = "deload", "deload"
                    reasons.append("Nach 3 Belastungswochen folgt eine Entlastungswoche.")
        wk += timedelta(days=7)
    cur = weeks[-1] if weeks else None

    # Erholung: letzte harte Einheit
    hard = [a for a in acts if (tss_by.get(a["id"]) or 0) >= 80]
    rec = None
    if hard:
        a = hard[-1]
        t = tss_by[a["id"]]
        hrs = 12 if t < 100 else 24 if t < 150 else 36 if t < 250 else 48 if t < 350 else 72
        end = _d(a["start"]) + timedelta(seconds=a.get("elap") or a.get("mov") or 0)
        rec = {"act": a["id"], "tss": t, "hours": hrs, "ready": (end + timedelta(hours=hrs)).isoformat(timespec="minutes")}

    zones_p = [("Z1 Aktive Erholung", 0, .55), ("Z2 Grundlage", .56, .75), ("Z3 Tempo", .76, .90),
               ("Z4 Schwelle", .91, 1.05), ("Z5 VO2max", 1.06, 1.20), ("Z6 Anaerob", 1.21, 1.50), ("Z7 Sprint", 1.51, None)]
    hrz = None
    if hrmax:
        hrz = [{"n": n, "lo": round(hrmax * lo), "hi": round(hrmax * hi)} for n, lo, hi in
               [("Z1 sehr leicht", .50, .60), ("Z2 leicht", .60, .70), ("Z3 moderat", .70, .80), ("Z4 hart", .80, .90), ("Z5 maximal", .90, 1.0)]]

    fp = cur["ftp"] if cur else ftp
    levels = {str(l): week_sessions(l, fp, False) for l in range(1, MAX_LEVEL + 1)}
    levels["deload"] = week_sessions(cur["level"] if cur else 1, fp, True)
    units = {str(l): unit_sessions(l, fp, False) for l in range(1, MAX_LEVEL + 1)}
    units["deload"] = unit_sessions(cur["level"] if cur else 1, fp, True)
    zones, prev = [], -1
    for n, lo, hi in zones_p:
        zones.append({"n": n, "lo": prev + 1, "hi": round(fp * hi) if hi else None})
        prev = round(fp * hi) if hi else prev
    return {
        "ftp": ftpi, "ftp_plan": fp, "weight": weight, "wkg": round(fp / weight, 2), "vo2": vo2,
        "hrmax": hrmax, "zones": zones, "hrzones": hrz,
        "load": ser[-84:], "recovery": rec, "weeks": weeks, "levels": levels, "units": units,
        "default_sched": {str(k): v for k, v in DAY_UNIT.items()},
        "plan_start": PLAN_START.isoformat(), "max_level": MAX_LEVEL,
    }
