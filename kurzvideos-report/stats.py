"""Read channel statistics from YouTube and TikTok (read-only) and keep a log.

Files (all in ../data/):
  uploads.jsonl    one line per uploaded video (written by daily.py)
  snapshots.jsonl  running totals (views, followers), taken at every daily run
  learnings.json   what the weekly report learned (read by daily.py / make_video.py)

    python stats.py --login-youtube   # one-time sign-in with read-only statistics access
    python stats.py --snapshot        # take a snapshot now and print it
"""
import argparse
import datetime
import json
import os
import re
import zlib

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
CRED = os.path.join(ROOT, "credentials")
DATA = os.path.join(ROOT, "data")
UPLOADS = os.path.join(DATA, "uploads.jsonl")
SNAPS = os.path.join(DATA, "snapshots.jsonl")
LEARN = os.path.join(DATA, "learnings.json")
RET_CACHE = os.path.join(DATA, "retention_cache.json")

YT_SECRET = os.path.join(CRED, "youtube_client_secret.json")
YT_TOKEN = os.path.join(CRED, "youtube_stats_token.json")
YT_SCOPES = ["https://www.googleapis.com/auth/youtube.readonly",
             "https://www.googleapis.com/auth/yt-analytics.readonly"]
VOICES = ["am_fenrir", "am_puck", "af_bella"]  # same order as make_video.VOICES

TOPIC_LABELS = {
    "space": "Weltraum-Mix", "black-holes": "Schwarze Löcher", "moon": "Mond", "sun": "Sonne",
    "weird-planets": "Seltsame Planeten", "space-and-you": "Weltall & du", "mars": "Mars",
    "saturn": "Saturn", "universe-scale": "Größe des Universums", "jupiter": "Jupiter",
    "star": "Sterne", "earth": "Erde", "asteroid": "Asteroiden", "venus-mercury": "Venus & Merkur",
    "space-mysteries": "Rätsel des Alls", "strange-moons": "Seltsame Monde",
}
VOICE_LABELS = {"am_fenrir": "Fenrir", "am_puck": "Puck", "af_bella": "Bella"}
# A/B tests: scripts carry "experiment": <name> and "variant": <name> at top level
EXPERIMENT_LABELS = {"cta-mitte": "Aufruf zum Teilen und Kommentieren mitten im Video"}
VARIANT_LABELS = {"mit": "Mit Aufruf", "ohne": "Ohne Aufruf"}


# ---------- small helpers ----------
def topic_of(script):
    """Topic key of a script: its "topic" field, else its id without -facts / -02."""
    if script.get("topic"):
        return script["topic"]
    t = re.sub(r"-\d+$", "", script.get("id", ""))
    return re.sub(r"-facts$", "", t) or "space"


def topic_label(t):
    return TOPIC_LABELS.get(t, t.replace("-", " ").capitalize())


def _read_jsonl(path):
    if not os.path.exists(path):
        return []
    out = []
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def _append_jsonl(path, obj):
    os.makedirs(DATA, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def learnings():
    try:
        return json.load(open(LEARN, encoding="utf-8"))
    except Exception:
        return {}


def hook_of(script):
    """The first spoken line: the hook."""
    try:
        return script["scenes"][0]["lines"][0]
    except (KeyError, IndexError, TypeError):
        return ""


def record_upload(script_path, script, voice, title, results):
    _append_jsonl(UPLOADS, {
        "script": os.path.basename(script_path), "id": script.get("id", ""),
        "topic": topic_of(script), "voice": voice, "title": title,
        "experiment": script.get("experiment"), "variant": script.get("variant"),
        "slot": script.get("slot"), "hook": hook_of(script),
        "posted": f"{datetime.datetime.now():%Y-%m-%d %H:%M}",
        "yt": results.get("YouTube"), "tt_publish": results.get("TikTok")})


def uploads():
    """All uploads: uploads.jsonl plus older ones recovered from logs/daily.log."""
    known = _read_jsonl(UPLOADS)
    seen = {u["script"] for u in known}
    log = os.path.join(ROOT, "logs", "daily.log")
    if os.path.exists(log):
        cur = None
        for line in open(log, encoding="utf-8", errors="ignore"):
            m = re.match(r"(\d{4}-\d\d-\d\d \d\d:\d\d) (Rendering (\S+)|YouTube OK: (\S+)|TikTok OK: (\S+))", line)
            if not m:
                continue
            if m.group(3):
                cur = {"script": m.group(3), "posted": m.group(1)}
            elif cur and m.group(4):
                cur["yt"] = m.group(4)
            elif cur and m.group(5):
                cur["tt_publish"] = m.group(5)
            if cur and cur["script"] not in seen and ("yt" in cur or "tt_publish" in cur):
                path = os.path.join(ROOT, "scripts", "done", cur["script"])
                try:
                    s = json.load(open(path, encoding="utf-8"))
                except Exception:
                    s = {"id": re.sub(r"^\d+-|\.json$", "", cur["script"])}
                cur.update(id=s.get("id", ""), topic=topic_of(s), title=s.get("title", cur["script"]),
                           experiment=s.get("experiment"), variant=s.get("variant"), hook=hook_of(s),
                           voice=s.get("voice") if s.get("voice") in VOICES
                           else VOICES[zlib.crc32(s.get("id", "").encode()) % len(VOICES)])
                known.append(cur)
                seen.add(cur["script"])
    for u in known:  # older log lines have no hook yet
        if "hook" not in u:
            try:
                u["hook"] = hook_of(json.load(open(os.path.join(ROOT, "scripts", "done", u["script"]), encoding="utf-8")))
            except Exception:
                u["hook"] = ""
    return sorted(known, key=lambda u: u["posted"])


# ---------- YouTube ----------
def yt_creds(interactive=False):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    creds = None
    if os.path.exists(YT_TOKEN):
        creds = Credentials.from_authorized_user_file(YT_TOKEN, YT_SCOPES)
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except Exception:
            creds = None
    if not creds or not creds.valid:
        if not interactive:
            raise RuntimeError("YouTube-Statistik: nicht angemeldet (bericht_einrichten.bat starten)")
        from google_auth_oauthlib.flow import InstalledAppFlow
        flow = InstalledAppFlow.from_client_secrets_file(YT_SECRET, YT_SCOPES)
        creds = flow.run_local_server(port=0, prompt="consent")
    with open(YT_TOKEN, "w") as f:
        f.write(creds.to_json())
    return creds


def _iso_dur(s):
    m = re.match(r"P(?:\d+D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", s or "")
    return sum(int(x or 0) * k for x, k in zip(m.groups(), (3600, 60, 1))) if m else None


def youtube(video_ids):
    """{"subs", "videos": {id: {views, likes, comments, shares, retention, duration, avg_dur,
    watch_min, engaged, curve}}, "error"?}  curve: [(share of video 0-1, audienceWatchRatio)]"""
    from googleapiclient.discovery import build
    c = yt_creds()
    yt = build("youtube", "v3", credentials=c, cache_discovery=False)
    ch = yt.channels().list(part="statistics", mine=True).execute()["items"][0]["statistics"]
    out = {"subs": int(ch.get("subscriberCount", 0)), "videos": {}}
    ids = [i for i in video_ids if i]
    for i in range(0, len(ids), 50):
        r = yt.videos().list(part="statistics,contentDetails,snippet", id=",".join(ids[i:i + 50])).execute()
        for it in r.get("items", []):
            s = it["statistics"]
            out["videos"][it["id"]] = {"views": int(s.get("viewCount", 0)), "likes": int(s.get("likeCount", 0)),
                                       "comments": int(s.get("commentCount", 0)), "retention": None, "shares": 0,
                                       "duration": _iso_dur(it.get("contentDetails", {}).get("duration")),
                                       "published": it.get("snippet", {}).get("publishedAt", "")[:10],
                                       "avg_dur": None, "watch_min": None, "engaged": None, "curve": None}
    try:  # share of the video watched; YouTube Analytics lags 1-3 days
        ya = build("youtubeAnalytics", "v2", credentials=c, cache_discovery=False)
        r = ya.reports().query(ids="channel==MINE", startDate="2026-12-01",
                               endDate=f"{datetime.date.today():%Y-%m-%d}",
                               metrics="views,averageViewPercentage,shares,averageViewDuration,estimatedMinutesWatched",
                               dimensions="video", sort="-views", maxResults=200).execute()
        for vid, _views, pct, shares, avd, mins in r.get("rows", []):
            if vid in out["videos"]:
                out["videos"][vid].update(retention=round(float(pct), 1), shares=int(shares),
                                          avg_dur=round(float(avd), 1), watch_min=round(float(mins), 1))
    except Exception as e:
        out["error"] = f"YouTube Analytics: {e}"
        return out
    try:  # Shorts: views that were watched, not swiped away (metric may not exist for every channel)
        r = ya.reports().query(ids="channel==MINE", startDate="2026-12-01", endDate=f"{datetime.date.today():%Y-%m-%d}",
                               metrics="views,engagedViews", dimensions="video", sort="-views", maxResults=200).execute()
        for vid, views, eng in r.get("rows", []):
            if vid in out["videos"] and views:
                out["videos"][vid]["engaged"] = round(float(eng) / float(views) * 100, 1)
    except Exception as e:
        out.setdefault("notes", []).append(f"engagedViews nicht verfügbar: {str(e)[:150]}")
    # audience retention curve per video (cached; refetched until the video is 14 days old)
    try:
        cache = json.load(open(RET_CACHE, encoding="utf-8"))
    except Exception:
        cache = {}
    today = datetime.date.today()
    for vid, v in out["videos"].items():
        c = cache.get(vid)
        if not c or (not c.get("final") and c.get("fetched") != f"{today}"):
            try:
                r = ya.reports().query(ids="channel==MINE", startDate="2026-12-01", endDate=f"{today}",
                                       metrics="audienceWatchRatio", dimensions="elapsedVideoTimeRatio",
                                       filters=f"video=={vid}").execute()
                pts = [(round(float(a), 3), round(float(b), 4)) for a, b in r.get("rows", [])]
                if pts:
                    age = (today - datetime.date.fromisoformat(v["published"])).days if v["published"] else 0
                    cache[vid] = c = {"pts": pts, "fetched": f"{today}", "final": age >= 14}
            except Exception as e:
                out.setdefault("notes", []).append(f"Zuschauerkurve {vid}: {str(e)[:150]}")
        if c:
            v["curve"] = c["pts"]
    os.makedirs(DATA, exist_ok=True)
    json.dump(cache, open(RET_CACHE, "w", encoding="utf-8"))
    return out


# ---------- TikTok ----------
def tiktok():
    """{"followers", "videos": [{id, text, created, views, likes, comments, shares}]}"""
    import upload_tiktok as t
    h = {"Authorization": f"Bearer {t.access_token()}"}
    u = requests.get(f"{t.API}/v2/user/info/", params={"fields": "follower_count,likes_count,video_count"},
                     headers=h, timeout=30).json()
    if u.get("error", {}).get("code") not in ("ok", None):
        raise RuntimeError(f"TikTok user/info: {u['error']}")
    vids, cursor = [], None
    for _ in range(25):
        body = {"max_count": 20}
        if cursor:
            body["cursor"] = cursor
        r = requests.post(f"{t.API}/v2/video/list/", json=body, timeout=30, headers=h, params={
            "fields": "id,title,video_description,create_time,view_count,like_count,comment_count,share_count"}).json()
        if r.get("error", {}).get("code") not in ("ok", None):
            raise RuntimeError(f"TikTok video/list: {r['error']}")
        d = r.get("data", {})
        for v in d.get("videos", []):
            vids.append({"id": v["id"], "text": f"{v.get('title', '')} {v.get('video_description', '')}",
                         "created": int(v.get("create_time", 0)), "views": int(v.get("view_count", 0)),
                         "likes": int(v.get("like_count", 0)), "comments": int(v.get("comment_count", 0)),
                         "shares": int(v.get("share_count", 0))})
        if not d.get("has_more"):
            break
        cursor = d.get("cursor")
    return {"followers": int(u.get("data", {}).get("user", {}).get("follower_count", 0)), "videos": vids}


def _norm(s):
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def match_tiktok(ups, tt_videos):
    """Map upload script -> TikTok video. Robin posts from the inbox with our caption,
    so match on the title first, then by posting order."""
    out, used = {}, set()
    for u in ups:
        key = _norm(u.get("title", ""))[:30]
        if not key:
            continue
        for v in tt_videos:
            if v["id"] not in used and key in _norm(v["text"]):
                out[u["script"]] = v
                used.add(v["id"])
                break
    rest_u = [u for u in ups if u["script"] not in out]
    rest_v = sorted((v for v in tt_videos if v["id"] not in used), key=lambda v: v["created"])
    for u in rest_u:
        t0 = datetime.datetime.strptime(u["posted"], "%Y-%m-%d %H:%M").timestamp() - 3600
        for v in rest_v:
            if v["id"] not in used and t0 <= v["created"] <= t0 + 3 * 86400:
                out[u["script"]] = v
                used.add(v["id"])
                break
    return out


# ---------- snapshot ----------
def collect():
    """Fetch everything. Never raises: failures go into "errors"."""
    ups = uploads()
    res = {"uploads": ups, "yt": None, "tt": None, "errors": []}
    try:
        res["yt"] = youtube([u.get("yt") for u in ups])
        res["notes"] = res["yt"].get("notes", [])
        if res["yt"].get("error"):
            res["errors"].append(res["yt"]["error"])
    except Exception as e:
        res["errors"].append(f"YouTube: {e}")
    try:
        res["tt"] = tiktok()
    except BaseException as e:  # upload_tiktok raises SystemExit on API errors
        res["errors"].append(f"TikTok: {e}")
    return res


def snapshot(res=None):
    res = res or collect()
    snap = {"ts": f"{datetime.datetime.now():%Y-%m-%dT%H:%M}"}
    if res["yt"]:
        snap.update(yt_views=sum(v["views"] for v in res["yt"]["videos"].values()), yt_subs=res["yt"]["subs"])
    if res["tt"]:
        snap.update(tt_views=sum(v["views"] for v in res["tt"]["videos"]), tt_followers=res["tt"]["followers"])
    if len(snap) > 1:
        _append_jsonl(SNAPS, snap)
    return snap


def snapshots():
    return _read_jsonl(SNAPS)


if __name__ == "__main__":
    import sys
    sys.path.insert(0, HERE)
    ap = argparse.ArgumentParser()
    ap.add_argument("--login-youtube", action="store_true")
    ap.add_argument("--snapshot", action="store_true")
    a = ap.parse_args()
    if a.login_youtube:
        yt_creds(interactive=True)
        print("YouTube-Statistik verbunden.")
    if a.snapshot:
        r = collect()
        print(snapshot(r))
        for e in r["errors"]:
            print("FEHLER:", e)
