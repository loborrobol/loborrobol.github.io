"""Publish the posting plan for the iPhone widget: the next upload slots and
which video each one will most likely get.

    python widget_feed.py          # build and upload if it changed
    python widget_feed.py --dry    # only print the plan

daily.py calls update() at every hourly run. The file goes to the GitHub repo
(widget/next.json), the widget reads it from raw.githubusercontent.com.
Only video titles and times are in it: nothing private.
"""
import base64
import datetime
import glob
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
DATA, CRED = os.path.join(ROOT, "data"), os.path.join(ROOT, "credentials")
QUEUE = os.path.join(ROOT, "scripts", "queue")
LOCAL = os.path.join(DATA, "widget_next.json")
REMOTE_PATH = "widget/next.json"
DAYS_AHEAD = 4


def cycle():
    sys.path.insert(0, HERE)
    from daily import DEFAULT_CYCLE
    sched = os.path.join(DATA, "schedule.json")
    if os.path.exists(sched):
        return json.load(open(sched, encoding="utf-8")).get("cycle") or DEFAULT_CYCLE
    return DEFAULT_CYCLE


def upcoming_slots(now):
    """Slots from now on (and today's not yet posted ones still in their window)."""
    from daily import SLOT_WINDOW_MIN
    cyc = cycle()
    done_path = os.path.join(DATA, "slots_done.json")
    done = json.load(open(done_path, encoding="utf-8")) if os.path.exists(done_path) else {}
    out = []
    for d in range(DAYS_AHEAD + 1):
        day = now.date() + datetime.timedelta(days=d)
        for sl in cyc[day.toordinal() % len(cyc)]:
            h, m = map(int, sl.split(":"))
            start = datetime.datetime.combine(day, datetime.time(h, m))
            if sl in done.get(f"{day:%Y-%m-%d}", []):
                continue
            if start + datetime.timedelta(minutes=SLOT_WINDOW_MIN) <= now:
                continue
            out.append(start)
    return out


def predicted_order(n):
    """Simulate daily.pick_next for the next n uploads."""
    queue = sorted(glob.glob(os.path.join(QUEUE, "*.json")))
    scripts = [json.load(open(p, encoding="utf-8")) for p in queue]
    try:
        import stats
        scores = stats.learnings().get("topic_scores") or {}
        ups = stats.uploads()
        last = ups[-1].get("topic") if ups else None
        topic_of, label = stats.topic_of, stats.topic_label
    except Exception:
        scores, last, topic_of = {}, None, lambda s: s.get("id", "")
        label = lambda t: t.replace("-", " ").capitalize()
    order = []
    while scripts and len(order) < n:
        if scores:
            cands = [(topic_of(s) == last, -scores.get(topic_of(s), 1.0), i) for i, s in enumerate(scripts[:5])]
            i = min(cands)[2]
        else:
            i = 0
        s = scripts.pop(i)
        last = topic_of(s)
        s = dict(s, _topic=label(last))
        order.append(s)
    return order, len(queue)


# ---------- open steps for Robin ----------
DUE_MIN = {"tiktok": 60, "youtube": 180, "comment": 360}   # after this the widget says "im Verzug"
RECENT_DAYS = 3


def _ms(dt):
    return int(dt.timestamp() * 1000)


def _api_key():
    """The YouTube API key that kommentare_einrichten.bat saved (any credentials/*.json value that looks like one)."""
    import re
    for path in sorted(glob.glob(os.path.join(CRED, "*.json"))):
        try:
            txt = open(path, encoding="utf-8").read()
        except Exception:
            continue
        m = re.search(r"AIza[0-9A-Za-z_\-]{35}", txt)
        if m:
            return m.group(0)
    return None


def todos(now, log=print):
    """What Robin still has to do: post on TikTok, set YouTube videos public, answer comments.
    Each part is skipped quietly when its data can't be read, so the widget never claims a task it can't see."""
    import stats
    out = []
    cut = now - datetime.timedelta(days=RECENT_DAYS)
    ups = [u for u in stats.uploads() if datetime.datetime.strptime(u["posted"], "%Y-%m-%d %H:%M") >= cut]
    since = lambda u: _ms(datetime.datetime.strptime(u["posted"], "%Y-%m-%d %H:%M"))
    name = lambda u: stats.topic_label(u.get("topic")) if u.get("topic") else u.get("title", "")
    tt_ups = [u for u in ups if u.get("tt_publish")]
    if tt_ups:
        try:
            matched = stats.match_tiktok(tt_ups, stats.tiktok()["videos"])
            for u in tt_ups:
                if u["script"] not in matched:
                    out.append({"kind": "tiktok", "since": since(u), "due_min": DUE_MIN["tiktok"], "topic": name(u),
                                "title": u.get("title", ""), "url": "https://www.tiktok.com/"})
        except BaseException as e:
            log(f"Widget: TikTok check skipped: {str(e)[:200]}")
    yt_ups = [u for u in ups if u.get("yt")]
    cid = None
    try:
        from googleapiclient.discovery import build as gbuild
        yt = gbuild("youtube", "v3", credentials=stats.yt_creds(), cache_discovery=False)
        cid = yt.channels().list(part="id", mine=True).execute()["items"][0]["id"]
        if yt_ups:
            r = yt.videos().list(part="status", id=",".join(u["yt"] for u in yt_ups)).execute()
            st = {it["id"]: it.get("status", {}) for it in r.get("items", [])}
            for u in yt_ups:
                s = st.get(u["yt"])
                if s and s.get("privacyStatus") != "public" and not s.get("publishAt"):
                    out.append({"kind": "youtube", "since": since(u), "due_min": DUE_MIN["youtube"], "topic": name(u),
                                "title": u.get("title", ""), "url": f"https://studio.youtube.com/video/{u['yt']}/edit"})
    except Exception as e:
        log(f"Widget: YouTube check skipped: {str(e)[:200]}")
    if cid:
        try:
            import requests
            key = _api_key()
            params = {"part": "snippet,replies", "allThreadsRelatedToChannelId": cid, "maxResults": 50, "order": "time"}
            if key:
                params["key"] = key
                r = requests.get("https://www.googleapis.com/youtube/v3/commentThreads", params=params, timeout=30)
            else:
                tok = stats.yt_creds().token
                r = requests.get("https://www.googleapis.com/youtube/v3/commentThreads", params=params, timeout=30,
                                 headers={"Authorization": f"Bearer {tok}"})
            r.raise_for_status()
            open_at = []
            for th in r.json().get("items", []):
                top = th["snippet"]["topLevelComment"]["snippet"]
                if top.get("authorChannelId", {}).get("value") == cid:
                    continue
                at = datetime.datetime.fromisoformat(top["publishedAt"].replace("Z", "+00:00"))
                if at < cut.astimezone():
                    continue
                replies = th.get("replies", {}).get("comments", [])
                if any(c["snippet"].get("authorChannelId", {}).get("value") == cid for c in replies):
                    continue
                open_at.append(_ms(at))
            if open_at:
                out.append({"kind": "comment", "since": min(open_at), "due_min": DUE_MIN["comment"], "count": len(open_at),
                            "url": f"https://studio.youtube.com/channel/{cid}/comments/inbox"})
        except Exception as e:
            log(f"Widget: comment check skipped: {str(e)[:200]}")
    late = lambda t: t["since"] + t["due_min"] * 60000
    return sorted(out, key=late)


def build(now=None):
    now = now or datetime.datetime.now()
    slots = upcoming_slots(now)
    order, left = predicted_order(len(slots))
    items = []
    for i, start in enumerate(slots):
        s = order[i] if i < len(order) else None
        items.append({"at": int(start.astimezone().timestamp() * 1000), "time": f"{start:%H:%M}",
                      "title": s.get("title", "") if s else None, "topic": s["_topic"] if s else None})
    plan = {"slots": items, "queue_left": left, "window_min": 90}
    try:
        plan["todos"] = todos(now)
    except Exception as e:
        print(f"Widget: todos skipped: {str(e)[:200]}")
    return plan


def upload(text):
    from weekly_report import gh_token
    import requests
    conf_path = os.path.join(CRED, "github.json")
    c = json.load(open(conf_path)) if os.path.exists(conf_path) else {}
    token = c.get("token") or gh_token()
    repo, branch = c.get("repo", "loborrobol/loborrobol.github.io"), c.get("branch", "main")
    h = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    url = f"https://api.github.com/repos/{repo}/contents/{REMOTE_PATH}"
    g = requests.get(url, headers=h, params={"ref": branch}, timeout=30)
    body = {"message": "Widget: naechste Uploads", "branch": branch,
            "content": base64.b64encode(text.encode("utf-8")).decode()}
    if g.status_code == 200:
        body["sha"] = g.json()["sha"]
    r = requests.put(url, headers=h, json=body, timeout=60)
    if r.status_code not in (200, 201):
        raise RuntimeError(f"GitHub-Upload widget: {r.status_code} {r.text[:300]}")


def update(force=False):
    """Upload the plan when it changed since the last upload. Returns True if uploaded."""
    plan = build()
    text = json.dumps(plan, ensure_ascii=False, indent=1)
    old = open(LOCAL, encoding="utf-8").read() if os.path.exists(LOCAL) else None
    fresh = os.path.exists(LOCAL) and datetime.datetime.now().timestamp() - os.path.getmtime(LOCAL) < 3 * 3600
    if text == old and fresh and not force:
        return False
    plan["updated"] = _ms(datetime.datetime.now())   # the widget says "Stand ..." when this gets old (PC off)
    upload(json.dumps(plan, ensure_ascii=False, indent=1))
    os.makedirs(DATA, exist_ok=True)
    with open(LOCAL, "w", encoding="utf-8") as f:
        f.write(text)
    return True


if __name__ == "__main__":
    sys.path.insert(0, HERE)
    if "--dry" in sys.argv:
        print(json.dumps(build(), ensure_ascii=False, indent=1))
    else:
        print("hochgeladen" if update(force="--force" in sys.argv) else "unveraendert")
