"""Loads iFreelance.org content.

Source of truth is the iFreelance Google Sheet (one tab per content type).
If the Sheet can't be reached (local testing, outage), the bundled CSVs in
app/seed/ are used, so the site never goes blank. New YouTube uploads are
pulled from the channel's public feed and merged in automatically.
"""
import csv, io, os, re, json, time, logging, threading, datetime as dt
import xml.etree.ElementTree as ET
import requests, markdown

log = logging.getLogger("content")
SHEET_ID = os.environ.get("SHEET_ID", "").strip()
CACHE_SECONDS = int(os.environ.get("CACHE_SECONDS", "600"))
SEED_DIR = os.environ.get("SEED_DIR") or os.path.join(os.path.dirname(__file__), "seed")
TABS = ["Settings", "Courses", "Videos", "Articles", "Research", "Testimonials"]
SITE = "https://www.ifreelance.org"

DEFAULT_SETTINGS = {
    "google_tag_id": "GTM-N9ZJLC7Q",
    "youtube_url": "https://www.youtube.com/@ifreelanceorg",
    "youtube_channel_id": "",
    "contact_email": "ifreelance.org@gmail.com",
    "udemy_url": "", "linkedin_url": "", "x_url": "", "instagram_url": "",
}

_lock = threading.Lock()
_cache = {"at": 0.0, "data": None}
_sheets = None


def slugify(text):
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:80] or "item"


def _lines(v):
    return [x.strip(" •-\t") for x in (v or "").splitlines() if x.strip(" •-\t")]


def _md(text):
    return markdown.markdown(text or "", extensions=["extra", "sane_lists"])


def _visible(row):
    return (row.get("status") or "live").strip().lower() not in ("hidden", "draft", "off", "no")


# ── reading the Sheet ────────────────────────────────────────────────────
def _sheets_service():
    global _sheets
    if _sheets is None:
        import google.auth
        from googleapiclient.discovery import build
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/spreadsheets"])
        _sheets = build("sheets", "v4", credentials=creds, cache_discovery=False)
    return _sheets


def _rows_from_values(values):
    if not values:
        return []
    head = [h.strip().lower().replace(" ", "_") for h in values[0]]
    out = []
    for r in values[1:]:
        r = list(r) + [""] * (len(head) - len(r))
        row = {h: (str(v).strip() if v is not None else "") for h, v in zip(head, r) if h}
        if any(row.values()):
            out.append(row)
    return out


def _read_sheet():
    svc = _sheets_service()
    res = svc.spreadsheets().values().batchGet(
        spreadsheetId=SHEET_ID, ranges=[f"'{t}'!A1:Z1000" for t in TABS]).execute()
    return {t: _rows_from_values(vr.get("values", [])) for t, vr in zip(TABS, res["valueRanges"])}


def _read_seed():
    data = {}
    for t in TABS:
        p = os.path.join(SEED_DIR, f"{t}.csv")
        with open(p, newline="", encoding="utf-8") as f:
            data[t] = _rows_from_values(list(csv.reader(f)))
    return data


def append_lead(row):
    """Adds one lead to the Leads tab. Returns True if saved to the Sheet."""
    if not SHEET_ID:
        log.warning("No SHEET_ID; lead only logged: %s", json.dumps(row))
        return False
    _sheets_service().spreadsheets().values().append(
        spreadsheetId=SHEET_ID, range="'Leads'!A1", valueInputOption="RAW",
        insertDataOption="INSERT_ROWS", body={"values": [row]}).execute()
    return True


# ── YouTube feed ─────────────────────────────────────────────────────────
def _youtube_feed(channel_id):
    if not channel_id:
        return []
    try:
        r = requests.get(f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}", timeout=6)
        r.raise_for_status()
        ns = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015",
              "media": "http://search.yahoo.com/mrss/"}
        root = ET.fromstring(r.content)
        vids = []
        for e in root.findall("a:entry", ns):
            vid = e.findtext("yt:videoId", "", ns)
            desc = e.find("media:group/media:description", ns)
            vids.append({"youtube_id": vid, "title": e.findtext("a:title", "", ns),
                         "description": desc.text if desc is not None and desc.text else "",
                         "published": (e.findtext("a:published", "", ns) or "")[:10], "_from_feed": "1"})
        return vids
    except Exception as ex:  # feed problems must never break the site
        log.warning("YouTube feed failed: %s", ex)
        return []


# ── building the view model ──────────────────────────────────────────────
def _build(raw):
    settings = dict(DEFAULT_SETTINGS)
    for r in raw.get("Settings", []):
        if r.get("key"):
            settings[r["key"].strip()] = r.get("value", "").strip()

    def order_key(r):
        try:
            return float(r.get("order") or 999)
        except ValueError:
            return 999

    courses = []
    for r in sorted([r for r in raw.get("Courses", []) if _visible(r) and r.get("title")], key=order_key):
        c = dict(r)
        c["slug"] = r.get("slug") or slugify(r["title"])
        c["learn_points"] = _lines(r.get("learn_points"))
        c["meta"] = _lines(r.get("meta"))
        url = (r.get("cta_url") or "").strip()
        c["cta_external"] = url.startswith("http")
        c["cta_url"] = url
        c["cta_href"] = url if c["cta_external"] else f"/courses/{c['slug']}#enrol"
        c["cta_label"] = r.get("cta_label") or ("Enrol now" if c["cta_external"] else "Register interest")
        c["primary"] = (r.get("badge") or "").lower() in ("free", "open", "live", "enrolling", "new")
        c["body_html"] = _md(r.get("description"))
        courses.append(c)
    by_course = {c["slug"]: c for c in courses}

    # Videos: Sheet rows (your titles, links to courses, planned episodes) + YouTube feed
    sheet_v = [r for r in raw.get("Videos", [])]
    hidden_ids = {r.get("youtube_id") for r in sheet_v if r.get("youtube_id") and not _visible(r)}
    sheet_by_id = {r["youtube_id"]: r for r in sheet_v if r.get("youtube_id") and _visible(r)}
    feed = _youtube_feed(settings.get("youtube_channel_id"))
    merged, seen = [], set()
    for f in feed:
        vid = f["youtube_id"]
        if not vid or vid in hidden_ids:
            continue
        row = dict(f)
        row.update({k: v for k, v in sheet_by_id.get(vid, {}).items() if v})
        merged.append(row); seen.add(vid)
    for vid, r in sheet_by_id.items():
        if vid not in seen:
            merged.append(dict(r)); seen.add(vid)
    # A planned episode (no YouTube ID yet) whose title matches an upload becomes that video
    norm = lambda t: re.sub(r"[^a-z0-9]+", "", (t or "").lower())
    planned_rows = [r for r in sheet_v if not r.get("youtube_id") and _visible(r) and r.get("title")]
    by_title = {norm(m["title"]): m for m in merged}
    planned = []
    for r in planned_rows:
        m = by_title.get(norm(r["title"]))
        if m:
            for k, v in r.items():
                if v and not m.get(k) or k in ("episode", "related_course_slug", "summary", "slug") and v:
                    m[k] = v
        else:
            planned.append(r)
    live = sorted(merged, key=lambda v: v.get("published") or "", reverse=True)
    planned = sorted(planned, key=order_key)
    videos = []
    for r in live + planned:
        v = dict(r)
        v["slug"] = r.get("slug") or slugify(r["title"])
        desc = r.get("description") or ""
        first = re.split(r"\n\s*\n", desc.strip())[0] if desc.strip() else ""
        v["short"] = r.get("summary") or (first[:180] + ("…" if len(first) > 180 else ""))
        v["description_html"] = _md(re.sub(r"(https?://\S+)", r"<\1>", desc))
        v["course"] = by_course.get(r.get("related_course_slug", ""))
        if v.get("youtube_id"):
            v["jsonld"] = json.dumps({"@context": "https://schema.org", "@type": "VideoObject", "name": v["title"],
                "description": v["short"] or v["title"], "uploadDate": v.get("published") or dt.date.today().isoformat(),
                "thumbnailUrl": f"https://i.ytimg.com/vi/{v['youtube_id']}/hqdefault.jpg",
                "embedUrl": f"https://www.youtube.com/embed/{v['youtube_id']}",
                "contentUrl": f"https://www.youtube.com/watch?v={v['youtube_id']}"})
        videos.append(v)
    for c in courses:
        c["videos"] = [v for v in videos if v.get("youtube_id") and v.get("related_course_slug") == c["slug"]]
        c["jsonld"] = json.dumps({"@context": "https://schema.org", "@type": "Course", "name": c["title"],
            "description": c.get("summary") or c["title"], "url": f"{SITE}/courses/{c['slug']}",
            "provider": {"@type": "Organization", "name": "iFreelance.org", "sameAs": SITE}})

    articles = []
    for r in [r for r in raw.get("Articles", []) if _visible(r) and r.get("title")]:
        a = dict(r)
        a["slug"] = r.get("slug") or slugify(r["title"])
        a["body_html"] = _md(r.get("body"))
        a["course"] = by_course.get(r.get("related_course_slug", ""))
        ext = r.get("external_url") or ""
        a["external_host"] = re.sub(r"^https?://(www\.)?([^/]+).*$", r"\2", ext) if ext else ""
        a["jsonld"] = json.dumps({"@context": "https://schema.org", "@type": "Article", "headline": a["title"],
            "description": a.get("summary") or "", "datePublished": a.get("date") or "",
            "author": {"@type": "Person", "name": "Ashish Mishra"},
            "publisher": {"@type": "Organization", "name": "iFreelance.org"},
            "mainEntityOfPage": f"{SITE}/articles/{a['slug']}"})
        articles.append(a)
    articles.sort(key=lambda a: a.get("date") or "", reverse=True)

    research, cats = [], {}
    for r in sorted([r for r in raw.get("Research", []) if _visible(r)], key=order_key):
        cat = r.get("category") or "Publications"
        if cat not in cats:
            cats[cat] = []; research.append((cat, cats[cat]))
        cats[cat].append(r)

    testimonials = sorted([r for r in raw.get("Testimonials", []) if _visible(r) and r.get("quote")], key=order_key)

    return {"settings": settings, "courses": courses, "videos": videos, "articles": articles,
            "research": research, "testimonials": testimonials,
            "has_live_videos": any(v.get("youtube_id") for v in videos)}


def get_content(force=False):
    with _lock:
        if not force and _cache["data"] and time.time() - _cache["at"] < CACHE_SECONDS:
            return _cache["data"]
        raw, source = None, "seed"
        if SHEET_ID:
            try:
                raw, source = _read_sheet(), "sheet"
            except Exception as ex:
                log.error("Sheet read failed, using last good copy or seed: %s", ex)
                if _cache["data"]:
                    _cache["at"] = time.time() - CACHE_SECONDS + 60  # retry in a minute
                    return _cache["data"]
        if raw is None:
            raw = _read_seed()
        data = _build(raw)
        data["source"] = source
        _cache.update(at=time.time(), data=data)
        return data
