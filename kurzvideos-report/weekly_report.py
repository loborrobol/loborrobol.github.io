"""Weekly report: fetch stats, learn what works, publish the dashboard, notify.

    python weekly_report.py               # full run (Sunday 19:00 via Task Scheduler)
    python weekly_report.py --no-publish  # only build report/data.js locally
    python weekly_report.py --no-notify   # build + publish, no phone message
    python weekly_report.py --refresh     # daily: update numbers only (no texts, no learnings, no message)

What it does:
 1. reads views/likes/retention for every uploaded video (YouTube + TikTok)
 2. works out which topics and voices do best (videos at least 2 days old)
 3. writes data/learnings.json: daily.py then posts strong topics first and
    make_video.py gives the best voice more videos
 4. builds the dashboard (report/index.html + report/data.js), uploads it to
    the GitHub page and sends a phone notification that opens it.
Log: ../logs/weekly.log
"""
import argparse
import base64
import datetime as dt
import json
import os
import re
import secrets
import sys
import traceback

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import stats  # noqa: E402

ROOT, DATA, CRED = stats.ROOT, stats.DATA, stats.CRED
HISTORY = os.path.join(DATA, "report_history.json")
REPORT_DIR = os.path.join(ROOT, "report")
DAY = dt.timedelta(days=1)


def log(msg):
    os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M} {msg}"
    print(line)
    with open(os.path.join(ROOT, "logs", "weekly.log"), "a", encoding="utf-8") as f:
        f.write(line + "\n")


def num(n):
    n = round(n)
    return f"{n / 1000:.1f} Tsd.".replace(".", ",", 1) if n >= 10000 else f"{n:,}".replace(",", ".")


def pct(x):
    return "–" if x is None else f"{round(x)} %"


def mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


# ---------- time series from snapshots ----------
def cum(snaps, key, t):
    """Running total at time t, linear between snapshots."""
    pts = [(dt.datetime.strptime(s["ts"], "%Y-%m-%dT%H:%M"), s[key]) for s in snaps if s.get(key) is not None]
    if not pts:
        return None
    pts.sort()
    if t <= pts[0][0]:
        return pts[0][1]
    for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
        if t <= t1:
            return v0 + (v1 - v0) * (t - t0).total_seconds() / max(1, (t1 - t0).total_seconds())
    return pts[-1][1]


def gain(snaps, key, t0, t1):
    a, b = cum(snaps, key, t0), cum(snaps, key, t1)
    return 0 if a is None or b is None else max(0, round(b - a))


# ---------- videos ----------
def curve_stats(curve, duration):
    """YouTube audience curve -> (21 points every 5 % of the video, % still watching after 3 s).
    Both relative to the start (100 = everyone who started)."""
    if not curve:
        return None, None
    pts = sorted(curve)
    base = pts[0][1] or 1

    def at(x):
        if x <= pts[0][0]:
            return pts[0][1]
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            if x <= x1:
                return y0 + (y1 - y0) * (x - x0) / max(1e-9, x1 - x0)
        return pts[-1][1]
    c21 = [round(min(150.0, at(i / 20) / base * 100), 1) for i in range(21)]
    hook = round(min(100.0, at(3 / duration if duration else 0.05) / base * 100), 1)
    return c21, hook


def video_rows(res):
    ytv = res["yt"]["videos"] if res["yt"] else {}
    ttm = stats.match_tiktok(res["uploads"], res["tt"]["videos"]) if res["tt"] else {}
    rows = []
    for u in res["uploads"]:
        y, t = ytv.get(u.get("yt"), {}), ttm.get(u["script"], {})
        when = dt.datetime.strptime(u["posted"], "%Y-%m-%d %H:%M")
        c21, hook = curve_stats(y.get("curve"), y.get("duration"))
        rows.append({
            "title": u.get("title", u["script"]), "topic": stats.topic_label(u.get("topic", "space")),
            "voice": stats.VOICE_LABELS.get(u.get("voice"), u.get("voice") or "?"),
            "date": f"{when:%Y-%m-%d}", "time": f"{when:%H:%M}",
            "url": f"https://youtube.com/shorts/{u['yt']}" if u.get("yt") else None,
            "yt": {"views": y.get("views", 0), "likes": y.get("likes", 0), "comments": y.get("comments", 0),
                   "shares": y.get("shares", 0), "retention": y.get("retention"),
                   "duration": y.get("duration"), "avg_dur": y.get("avg_dur"), "watch_min": y.get("watch_min"),
                   "engaged": y.get("engaged"), "hook": hook, "curve": c21},
            "hook_text": u.get("hook") or "",
            "tt": {"views": t.get("views", 0), "likes": t.get("likes", 0), "comments": t.get("comments", 0),
                   "shares": t.get("shares", 0)},
            "variant": stats.VARIANT_LABELS.get(u.get("variant"), u.get("variant")) if u.get("experiment") else None,
            "_dt": when, "_topic": u.get("topic", "space"), "_voice": u.get("voice"),
            "_exp": u.get("experiment"), "_var": u.get("variant"),
            "_tt_dt": dt.datetime.fromtimestamp(t["created"]) if t.get("created") else None,
            "_slot_h": int(u["slot"][:2]) if str(u.get("slot") or "")[:2].isdigit() else when.hour})
    return rows


def public(r):
    return {k: v for k, v in r.items() if not k.startswith("_")}


def total(r):
    return r["yt"]["views"] + r["tt"]["views"]


def group(rows, key, val):
    g = {}
    for r in rows:
        g.setdefault(r[key], []).append(val(r))
    return g


# ---------- experiments (A/B) ----------
def experiments(elig):
    """Compare variants of every experiment: views, comments and shares per 1,000 views, retention."""
    out = []
    for name in sorted({r["_exp"] for r in elig if r["_exp"]}):
        groups = group([r for r in elig if r["_exp"] == name and r["_var"]], "_var", lambda r: r)
        if len(groups) < 2:
            continue
        vs = []
        for var, rs in sorted(groups.items(), key=lambda kv: kv[0] != "mit"):
            views = sum(total(r) for r in rs)
            vs.append({"key": var, "label": stats.VARIANT_LABELS.get(var, var), "n": len(rs),
                       "views": round(views / len(rs)),
                       "comments": round(sum(r["yt"]["comments"] + r["tt"]["comments"] for r in rs) / max(1, views) * 1000, 2),
                       "shares": round(sum(r["yt"]["shares"] + r["tt"]["shares"] for r in rs) / max(1, views) * 1000, 2),
                       "retention": None if mean([r["yt"]["retention"] for r in rs]) is None
                       else round(mean([r["yt"]["retention"] for r in rs]), 1)})
        a, b = vs[0], vs[1]
        lab = f"„{a['label']}“"
        n = min(v["n"] for v in vs)
        inter = lambda v: v["comments"] + v["shares"]
        ret_drop = (b["retention"] or 0) - (a["retention"] or 0) if a["retention"] is not None and b["retention"] is not None else 0
        if n < 3:
            verdict = f"Noch zu früh: erst {n} {'Video' if n == 1 else 'Videos'} pro Variante. Ab etwa 5 wird es aussagekräftig."
        elif ret_drop > 3:
            verdict = f"{lab} kostet Zuschauerbindung ({round(ret_drop)} Punkte weniger). Eher weglassen oder später im Video bringen."
        elif inter(a) > inter(b) * 1.15:
            verdict = (f"{lab} bringt {round((inter(a) / max(0.01, inter(b)) - 1) * 100)} % mehr Kommentare und Shares "
                       f"pro 1.000 Aufrufe, ohne Zuschauer zu verlieren. Lohnt sich.")
        elif inter(a) < inter(b) * 0.87:
            verdict = f"{lab} bringt sogar weniger Kommentare und Shares. Eher weglassen."
        else:
            verdict = "Noch kein klarer Unterschied zwischen den Varianten. Das Experiment läuft weiter."
        if n < 5 and n >= 3:
            verdict += f" (Vorläufig, {n} Videos pro Variante.)"
        out.append({"key": name, "label": stats.EXPERIMENT_LABELS.get(name, name), "variants": vs, "verdict": verdict})
    return out


# ---------- posting times ----------
def posting_times(elig):
    """Average views per video by hour of posting. YouTube: planned slot (else upload time).
    TikTok: when Robin actually posted it from the inbox."""
    def slots(rs, hour, views):
        g = {}
        for r in rs:
            if hour(r) is not None:
                g.setdefault(hour(r), []).append(views(r))
        return [{"slot": f"{h} Uhr", "hour": h, "n": len(v), "views": round(sum(v) / len(v))} for h, v in sorted(g.items())]
    delays = sorted((r["_tt_dt"] - r["_dt"]).total_seconds() / 60 for r in elig if r["_tt_dt"])
    return {"yt": slots(elig, lambda r: r["_slot_h"] if r.get("url") else None, lambda r: r["yt"]["views"]),
            "tt": slots(elig, lambda r: r["_tt_dt"] and r["_tt_dt"].hour, lambda r: r["tt"]["views"]),
            "delay_min": round(delays[len(delays) // 2]) if delays else None}


def best_slot(sl):
    """Best hour with >= 2 videos, only if it beats the runner-up by 10 %."""
    ok = sorted((x for x in sl if x["n"] >= 2), key=lambda x: x["views"], reverse=True)
    return ok[0] if len(ok) >= 2 and ok[0]["views"] >= 1.1 * ok[1]["views"] else None


# ---------- hook and watch time (YouTube) ----------
def hook_type(text):
    if "?" in text:
        return "Frage"
    if re.match(r"\s*(\d|one|two|three|four|five|six|seven|eight|nine|ten)\b", text, re.I):
        return "Zahl am Anfang"
    return "Aussage"


def hook_analysis(elig, findings, changes):
    """Adds findings about watch time and hooks; returns hook learnings for new scripts."""
    out = {}
    wt = [r for r in elig if r["yt"]["avg_dur"] is not None and r["yt"]["duration"]]
    if len(wt) >= 3:
        ad, du = mean([r["yt"]["avg_dur"] for r in wt]), mean([r["yt"]["duration"] for r in wt])
        mins = sum(r["yt"]["watch_min"] or 0 for r in wt)
        findings.append({"k": "Watchtime", "t": f"Im Schnitt schauen die Leute {round(ad)} von {round(du)} Sekunden "
                         f"({pct(ad / du * 100)}). Zusammen sind das {num(mins / 60) if mins >= 120 else num(mins)} "
                         f"{'Stunden' if mins >= 120 else 'Minuten'} Watchtime."})
    hv = [r for r in elig if r["yt"]["hook"] is not None and r["hook_text"]]
    if len(hv) < 4:
        return out
    hs = sorted(hv, key=lambda r: r["yt"]["hook"], reverse=True)
    findings.append({"k": "Hook (erste 3 Sekunden)", "t": f"Nach 3 Sekunden schauen im Schnitt noch "
                     f"{pct(mean([r['yt']['hook'] for r in hv]))} zu. Am stärksten: „{hs[0]['hook_text']}“ "
                     f"({pct(hs[0]['yt']['hook'])}), am schwächsten: „{hs[-1]['hook_text']}“ ({pct(hs[-1]['yt']['hook'])})."})
    types = {}
    for r in hv:
        types.setdefault(hook_type(r["hook_text"]), []).append(r["yt"]["hook"])
    types = {k: mean(v) for k, v in types.items() if len(v) >= 3}
    if len(types) >= 2:
        tb, tw = max(types, key=types.get), min(types, key=types.get)
        if types[tb] - types[tw] >= 3:
            findings.append({"k": "Hook-Art", "t": f"Hooks mit {tb} halten nach 3 Sekunden {pct(types[tb])}, "
                             f"Hooks mit {tw} nur {pct(types[tw])}."})
    cv = [r["yt"]["curve"] for r in elig if r["yt"]["curve"]]
    if len(cv) >= 3:
        avg = [mean([c[i] for c in cv]) for i in range(21)]
        drops = [(avg[i] - avg[i + 1], i) for i in range(1, 20)]
        d, i = max(drops)
        if d >= 3:
            du = mean([r["yt"]["duration"] for r in elig if r["yt"]["curve"] and r["yt"]["duration"]]) or 60
            findings.append({"k": "Absprung", "t": f"Nach dem Hook verlieren die Videos die meisten Zuschauer bei "
                             f"{i * 5} bis {(i + 1) * 5} % der Länge, also etwa ab Sekunde {round(i * du / 20)}. "
                             f"Dort lohnt sich ein stärkerer Übergang."})
    if hs[0]["yt"]["hook"] - hs[-1]["yt"]["hook"] >= 8:
        changes.append(f"Neue Skripte bekommen Hooks im Stil von „{hs[0]['hook_text']}“, nicht wie „{hs[-1]['hook_text']}“.")
    out = {"best_hooks": [r["hook_text"] for r in hs[:3]], "weak_hooks": [r["hook_text"] for r in hs[-3:]],
           "hook_types": {k: round(v, 1) for k, v in types.items()}}
    return out


# ---------- analysis ----------
def analyze(rows, now, errors):
    findings, changes = [], []
    for e in errors:
        if e.startswith("TikTok"):
            findings.append({"k": "TikTok-Zahlen fehlen", "t": "TikTok hat keine Statistik geliefert. "
                             "Wahrscheinlich ist die Anmeldung abgelaufen: starte bericht_einrichten.bat."})
        elif e.startswith("YouTube Analytics"):
            findings.append({"k": "Zuschauerbindung fehlt", "t": "YouTube liefert die Zuschauerbindung erst "
                             "1 bis 3 Tage später oder die Freigabe fehlt. Die Aufrufe sind trotzdem da."})
        elif e.startswith("YouTube"):
            findings.append({"k": "YouTube-Zahlen fehlen", "t": "YouTube hat keine Statistik geliefert. "
                             "Starte bericht_einrichten.bat und melde dich neu an."})

    elig = [r for r in rows if now - r["_dt"] >= 2 * DAY]
    recent = [r for r in elig if now - r["_dt"] <= 28 * DAY]
    if len(recent) >= 6:
        elig = recent
    if len(elig) < 6:
        findings.append({"k": "Noch zu wenig Daten", "t": f"Erst {len(elig)} Videos sind mindestens 2 Tage alt. "
                         "Ab etwa 6 Videos werden die Empfehlungen verlässlich."})
        changes.append("Noch keine Änderungen: Themen und Stimmen laufen erst mal gleichmäßig weiter.")
        return findings, changes, None

    overall = mean([total(r) for r in elig]) or 1
    # topics: average views per video, pulled towards the overall average when a topic has few videos
    tg = group(elig, "_topic", total)
    tavg = {k: sum(v) / len(v) for k, v in tg.items()}
    scores = {k: round((sum(v) + overall) / (len(v) + 1) / overall, 2) for k, v in tg.items()}
    ranked = sorted(tavg, key=tavg.get, reverse=True)
    best, worst = ranked[0], ranked[-1]
    L = stats.topic_label
    if len(ranked) >= 2:
        times = f"{tavg[best] / tavg[worst]:.1f}-mal so viel wie „{L(worst)}“".replace(".", ",") if tavg[worst] else \
            f"während „{L(worst)}“ kaum Aufrufe bekam"
        findings.append({"k": "Stärkstes Thema", "t": f"„{L(best)}“ holt im Schnitt {num(tavg[best])} Aufrufe pro Video, {times}."})
    top = [k for k in ranked[:2] if scores[k] > 1.05]
    weak = [k for k in ranked[-2:] if scores[k] < 0.9 and k not in top]
    if top:
        changes.append("Videos zu " + " und ".join(f"„{L(k)}“" for k in top) + " kommen in der Warteschlange nach vorne.")
        changes.append("Wenn ich neue Skripte schreibe, nehme ich mehr davon"
                       + (" und weniger " + " und ".join(f"„{L(k)}“" for k in weak) if weak else "") + ".")

    # voices: retention if YouTube has it for every voice, else views
    vg = {k: v for k, v in group(elig, "_voice", lambda r: r).items() if len(v) >= 2 and k in stats.VOICES}
    weights = {}
    if len(vg) >= 2:
        use_ret = all(sum(r["yt"]["retention"] is not None for r in v) >= 2 for v in vg.values())
        m = {k: mean([r["yt"]["retention"] if use_ret else total(r) for r in v]) for k, v in vg.items()}
        base = mean(list(m.values())) or 1
        weights = {k: round(min(1.6, max(0.6, (m[k] / base) ** 3)), 2) for k in m}
        vr = sorted(m, key=m.get, reverse=True)
        V = stats.VOICE_LABELS
        if use_ret:
            findings.append({"k": "Beste Stimme", "t": f"{V[vr[0]]} hält die Zuschauer am längsten ({pct(m[vr[0]])} "
                             f"des Videos angesehen), {V[vr[-1]]} am kürzesten ({pct(m[vr[-1]])})."})
        else:
            findings.append({"k": "Beste Stimme", "t": f"Videos mit {V[vr[0]]} holen im Schnitt {num(m[vr[0]])} Aufrufe, "
                             f"mit {V[vr[-1]]} {num(m[vr[-1]])}."})
        full = {v: weights.get(v, 1.0) for v in stats.VOICES}
        s = sum(full.values())
        if weights[vr[0]] / weights[vr[-1]] > 1.15:
            changes.append(f"{V[vr[0]]} spricht ab jetzt etwa {round(full[vr[0]] / s * 100)} % der Videos, "
                           f"{V[vr[-1]]} nur noch etwa {round(full[vr[-1]] / s * 100)} %.")

    # platforms and posting time
    yt, tt = sum(r["yt"]["views"] for r in elig), sum(r["tt"]["views"] for r in elig)
    if yt == 0:
        findings.append({"k": "YouTube gegen TikTok", "t": "YouTube zeigt noch keine Aufrufe. Vermutlich sind die "
                         "Uploads noch privat, bis Google die App geprüft hat."})
    elif tt == 0:
        findings.append({"k": "YouTube gegen TikTok", "t": "Von TikTok kommen noch keine Aufrufe an. Hast du die "
                         "Videos aus dem TikTok-Postfach gepostet?"})
    else:
        a, b, big = (tt, yt, "TikTok") if tt >= yt else (yt, tt, "YouTube")
        findings.append({"k": "YouTube gegen TikTok", "t": f"{big} bringt {a / b:.1f}-mal so viele Aufrufe wie "
                         f"{'YouTube' if big == 'TikTok' else 'TikTok'}.".replace(".", ",", 1)})
    pt = posting_times(elig)
    by, bt = best_slot(pt["yt"]), best_slot(pt["tt"])
    if by or bt:
        parts = ([f"auf YouTube um {by['slot']} ({num(by['views'])} Aufrufe im Schnitt)"] if by else []) + \
                ([f"auf TikTok um {bt['slot']} ({num(bt['views'])})"] if bt else [])
        findings.append({"k": "Beste Uhrzeit", "t": "Am besten laufen Videos " + " und ".join(parts) + "."})
    elif sum(len([x for x in pt[k] if x["n"] >= 2]) >= 2 for k in ("yt", "tt")):
        findings.append({"k": "Beste Uhrzeit", "t": "Zwischen den Uhrzeiten gibt es noch keinen klaren Unterschied."})

    hooks = hook_analysis(elig, findings, changes)

    if not changes:
        changes.append("Alles läuft ähnlich gut. Ich ändere diese Woche nichts.")
    learn = {**hooks, "updated": f"{now:%Y-%m-%d %H:%M}", "videos_analyzed": len(elig), "topic_scores": scores,
             "voice_weights": weights, "top_topics": top, "weak_topics": weak,
             "best_hours": {"yt": by and by["hour"], "tt": bt and bt["hour"]}}
    return findings, changes, learn


# ---------- publishing ----------
GH_PATHS = ["gh", r"C:\Program Files\GitHub CLI\gh.exe"]


def gh_token():
    """Token of the GitHub CLI login (bericht_einrichten.bat signs in once)."""
    import subprocess
    for exe in GH_PATHS:
        try:
            t = subprocess.run([exe, "auth", "token"], capture_output=True, text=True, timeout=30).stdout.strip()
        except OSError:
            continue
        if t:
            return t
    raise RuntimeError("Nicht bei GitHub angemeldet (bericht_einrichten.bat starten)")


def publish(files, label):
    conf_path = os.path.join(CRED, "github.json")
    c = json.load(open(conf_path)) if os.path.exists(conf_path) else {}
    if not c.get("token"):
        c["token"] = gh_token()
    repo, branch = c.get("repo", "loborrobol/loborrobol.github.io"), c.get("branch", "main")
    rp = os.path.join(CRED, "report.json")
    if not os.path.exists(rp):
        json.dump({"path": "bericht-" + secrets.token_hex(6)}, open(rp, "w"))
    path = json.load(open(rp))["path"]
    h = {"Authorization": f"Bearer {c['token']}", "Accept": "application/vnd.github+json"}
    for name, content in files.items():
        url = f"https://api.github.com/repos/{repo}/contents/{path}/{name}"
        g = requests.get(url, headers=h, params={"ref": branch}, timeout=30)
        body = {"message": f"Wochenbericht {label}: {name}", "branch": branch,
                "content": base64.b64encode(content).decode()}
        if g.status_code == 200:
            body["sha"] = g.json()["sha"]
        r = requests.put(url, headers=h, json=body, timeout=60)
        if r.status_code not in (200, 201):
            raise RuntimeError(f"GitHub-Upload {name}: {r.status_code} {r.text[:300]}")
        sha = r.json().get("commit", {}).get("sha")
    wait_for_pages(repo, sha, h)
    owner, name = repo.split("/")
    site = f"https://{owner}.github.io" + ("" if name.lower() == f"{owner.lower()}.github.io" else f"/{name}")
    return f"{site}/{path}/"


def wait_for_pages(repo, sha, h, limit=300):
    """Wait until GitHub Pages has deployed this commit, so the phone link works
    right away. Gives up quietly after `limit` seconds."""
    import time
    t0 = time.time()
    while time.time() - t0 < limit:
        time.sleep(15)
        try:
            deps = requests.get(f"https://api.github.com/repos/{repo}/deployments", headers=h, timeout=30,
                                params={"sha": sha, "environment": "github-pages"}).json()
            for d in deps if isinstance(deps, list) else []:
                st = requests.get(d["statuses_url"], headers=h, timeout=30).json()
                if any(x.get("state") == "success" for x in st):
                    return True
        except Exception:
            pass
    log("GitHub Pages deploy not confirmed, sending the notification anyway")
    return False


# ---------- main ----------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-publish", action="store_true")
    ap.add_argument("--no-notify", action="store_true")
    ap.add_argument("--refresh", action="store_true",
                    help="daily update: fresh numbers for the current week, keeps Sunday's texts, no message")
    a = ap.parse_args()
    import daily  # for notify() and keep_awake()

    daily.keep_awake(True)
    try:
        return run(a, daily)
    finally:
        daily.keep_awake(False)


def run(a, daily):
    now = dt.datetime.now().replace(second=0, microsecond=0)
    today = now.date()
    # The week containing today (Mon-Sun). On a Monday (catch-up after the PC
    # was off on Sunday) the report is for the week that just ended.
    start_day = today - dt.timedelta(days=today.weekday() + (7 if today.weekday() == 0 and not a.refresh else 0))
    end_day = start_day + dt.timedelta(days=6)
    t_start = dt.datetime.combine(start_day, dt.time())
    t_end = min(now, dt.datetime.combine(end_day + DAY, dt.time()))
    iso = start_day.isocalendar()
    key, label = f"{iso[0]}-W{iso[1]:02d}", f"KW {iso[1]}"
    log(f"{'Refresh' if a.refresh else 'Report'} {label} ({start_day} - {end_day})")

    res = stats.collect()
    for e in res["errors"]:
        log(f"Stats problem: {e}")
    for n in res.get("notes", []):
        log(f"Stats note: {n}")
    stats.snapshot(res)
    snaps = stats.snapshots()
    rows = video_rows(res)
    week_rows = [r for r in rows if t_start <= r["_dt"] < t_end]

    hist = json.load(open(HISTORY, encoding="utf-8")) if os.path.exists(HISTORY) else []
    old = next((w for w in hist if w["key"] == key), None)
    if a.refresh:
        learn = None
        if old and old.get("final"):  # Sunday's report exists: keep its texts, only the numbers move
            findings, changes = old["findings"], old["changes"]
        else:
            findings = [{"k": "Zwischenstand", "t": f"Stand {now:%d.%m.} um {now:%H:%M} Uhr. Aufrufe, Likes und "
                         "Follower werden jeden Tag aktualisiert. Die Auswertung mit Empfehlungen kommt am Sonntag um 19 Uhr."}]
            changes = []
            findings += [f for f in analyze(rows, now, res["errors"])[0] if f["k"].endswith("fehlen")]
    else:
        findings, changes, learn = analyze(rows, now, res["errors"])
    exps = experiments([r for r in rows if now - r["_dt"] >= 2 * DAY])
    times = posting_times([r for r in rows if now - r["_dt"] >= 2 * DAY])
    if learn:
        os.makedirs(DATA, exist_ok=True)
        json.dump(learn, open(stats.LEARN, "w", encoding="utf-8"), ensure_ascii=False, indent=2)

    daily_pts = []
    for i in range(7):
        d0 = t_start + i * DAY
        d1 = min(d0 + DAY, t_end)
        daily_pts.append({"date": f"{d0:%Y-%m-%d}", "yt": gain(snaps, "yt_views", d0, d1) if d0 < t_end else 0,
                          "tt": gain(snaps, "tt_views", d0, d1) if d0 < t_end else 0})
    week = {
        "key": key, "id": label, "start": f"{start_day}", "end": f"{end_day}",
        "daily": daily_pts,
        "views": {"yt": max(gain(snaps, "yt_views", t_start, t_end), sum(r["yt"]["views"] for r in week_rows)),
                  "tt": max(gain(snaps, "tt_views", t_start, t_end), sum(r["tt"]["views"] for r in week_rows))},
        "followers": {"yt": round(cum(snaps, "yt_subs", t_end) or 0), "tt": round(cum(snaps, "tt_followers", t_end) or 0)},
        "findings": findings, "changes": changes, "experiments": exps, "times": times,
        "final": (not a.refresh) or bool(old and old.get("final"))}

    hist = [w for w in hist if w["key"] != key] + [week]
    hist.sort(key=lambda w: w["key"])
    os.makedirs(DATA, exist_ok=True)
    json.dump(hist, open(HISTORY, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    weeks = []
    for w in hist:
        s = dt.datetime.fromisoformat(w["start"])
        weeks.append({**w, "videos": [public(r) for r in rows if s <= r["_dt"] < s + 7 * DAY]})
    payload = {"updated": f"{now:%d.%m.%Y %H:%M}", "weeks": weeks}
    data_js = ("window.REPORT_DATA=" + json.dumps(payload, ensure_ascii=False) + ";\n").encode("utf-8")
    page = open(os.path.join(REPORT_DIR, "index.html"), encoding="utf-8").read()
    page = page.replace('src="data.js"', f'src="data.js?v={now:%Y%m%d%H%M}"').encode("utf-8")
    with open(os.path.join(REPORT_DIR, "data.js"), "wb") as f:
        f.write(data_js)

    url = None
    if not a.no_publish:
        try:
            url = publish({"index.html": page, "data.js": data_js}, label)
            log(f"Published {url}")
        except Exception:
            log(f"Publish FAILED:\n{traceback.format_exc()}")

    views = week["views"]["yt"] + week["views"]["tt"]
    prev = hist[-2] if len(hist) >= 2 and hist[-1]["key"] == key else None
    nf = week["followers"]["yt"] + week["followers"]["tt"] - (prev["followers"]["yt"] + prev["followers"]["tt"] if prev else 0)
    trend = ""
    if prev:
        pv = prev["views"]["yt"] + prev["views"]["tt"]
        if pv:
            trend = f" ({'+' if views >= pv else '-'}{abs(round((views - pv) / pv * 100))} % zur Vorwoche)"
    best = max(week_rows, key=total, default=None)
    body = f"{num(views)} Aufrufe{trend}, {num(max(0, nf))} neue Follower."
    if best:
        body += f" Bestes Video: {best['title']} ({num(total(best))})."
    if url:
        body += " Tippe hier für den ganzen Bericht."
    elif not a.no_publish:
        body += " Der Bericht konnte nicht hochgeladen werden, Details in logs\\weekly.log."
    if a.refresh:
        log("Refresh done (no notification)")
        return 0
    if not a.no_notify:
        daily.notify(f"Wochenbericht {label}", body, click=(url + "#woche") if url else None)
    log("Done: " + body)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log(f"Weekly report FAILED:\n{traceback.format_exc()}")
        try:
            import daily
            daily.notify("Wochenbericht fehlgeschlagen", "Der Wochenbericht konnte nicht erstellt werden. Details in logs\\weekly.log. Sag Claude Bescheid.")
        except Exception:
            pass
        sys.exit(1)
