import os, re, json, time, logging, datetime as dt
from collections import defaultdict, deque
from flask import Flask, render_template, request, redirect, abort, Response, jsonify
from content import get_content, append_lead, SITE

logging.basicConfig(level=logging.INFO)
app = Flask(__name__, static_folder="static", template_folder="templates")
ASSET_VERSION = str(int(time.time()))
REFRESH_KEY = os.environ.get("REFRESH_KEY", "")
ORG_JSONLD = json.dumps({"@context": "https://schema.org", "@type": "EducationalOrganization", "name": "iFreelance.org",
    "url": SITE, "description": "Institute of Freelancing helping professionals build sustainable freelance careers.",
    "founder": {"@type": "Person", "name": "Ashish Mishra"}})


@app.before_request
def canonical_host():
    host = request.headers.get("X-Forwarded-Host", request.host).split(":")[0].lower()
    if host == "ifreelance.org":
        return redirect(f"{SITE}{request.full_path.rstrip('?')}", 301)


def page(template, status=200, **ctx):
    data = get_content()
    path = request.path if request.path != "/" else "/"
    html = render_template(template, canonical=SITE + path, asset_version=ASSET_VERSION, org_jsonld=ORG_JSONLD,
                           year=dt.date.today().year, **data, **ctx)
    resp = Response(html, status=status)
    resp.headers["Cache-Control"] = "public, max-age=300"
    return resp


def find(items, slug):
    for x in items:
        if x["slug"] == slug:
            return x
    abort(404)


@app.route("/")
def home():
    return page("home.html")


@app.route("/courses/<slug>")
def course(slug):
    return page("course.html", c=find(get_content()["courses"], slug))


@app.route("/articles")
def articles():
    return page("list.html", kind="articles", items=get_content()["articles"], heading="Articles",
                lead="Practical, honest guides on building a freelance career — pricing, clients, proposals and more.")


@app.route("/articles/<slug>")
def article(slug):
    return page("article.html", a=find(get_content()["articles"], slug))


@app.route("/videos")
def videos():
    items = [v for v in get_content()["videos"] if v.get("youtube_id")]
    return page("list.html", kind="videos", items=items, heading="Videos",
                lead="Short, practical episodes on building a freelance career — straight from 18+ years in the field.")


@app.route("/videos/<slug>")
def video(slug):
    v = find(get_content()["videos"], slug)
    if not v.get("youtube_id"):
        abort(404)
    return page("video.html", v=v)


# Old addresses Google still knows
@app.route("/default.htm")
@app.route("/index.html")
def old_home():
    return redirect("/", 301)


@app.route("/office-hours")
def old_office_hours():
    return redirect("/#office-hours", 301)


@app.route("/robots.txt")
def robots():
    return Response(f"User-agent: *\nAllow: /\nDisallow: /api/\n\nSitemap: {SITE}/sitemap.xml\n", mimetype="text/plain")


@app.route("/sitemap.xml")
def sitemap():
    d = get_content()
    today = dt.date.today().isoformat()
    urls = [(f"{SITE}/", today), (f"{SITE}/articles", today), (f"{SITE}/videos", today)]
    urls += [(f"{SITE}/courses/{c['slug']}", today) for c in d["courses"]]
    urls += [(f"{SITE}/articles/{a['slug']}", a.get("date") or today) for a in d["articles"]]
    urls += [(f"{SITE}/videos/{v['slug']}", v.get("published") or today) for v in d["videos"] if v.get("youtube_id")]
    body = "".join(f"  <url><loc>{u}</loc><lastmod>{m[:10]}</lastmod></url>\n" for u, m in urls)
    xml = f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{body}</urlset>\n'
    return Response(xml, mimetype="application/xml")


# ── leads ────────────────────────────────────────────────────────────────
_hits = defaultdict(deque)
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@app.route("/api/lead", methods=["POST"])
def lead():
    ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()
    q = _hits[ip]; now = time.time()
    while q and now - q[0] > 3600:
        q.popleft()
    if len(q) >= 10:
        return jsonify(ok=False, error="Too many requests"), 429
    d = request.get_json(silent=True) or {}
    if d.get("website"):          # honeypot filled in = bot; pretend success
        return jsonify(ok=True)
    clip = lambda k, n=500: str(d.get(k) or "").strip()[:n]
    name, email = clip("name", 120), clip("email", 200)
    if not name or not EMAIL_RE.match(email):
        return jsonify(ok=False, error="Name and a valid email are needed"), 400
    q.append(now)
    row = [dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), clip("form", 40), name, email, clip("topic", 300),
           clip("message", 4000), clip("page", 300), clip("utm_source", 100), clip("utm_medium", 100),
           clip("utm_campaign", 100), "New"]
    try:
        append_lead(row)
    except Exception:
        logging.exception("Could not save lead: %s", json.dumps(row))
        return jsonify(ok=False), 500
    return jsonify(ok=True)


# Lets you (or a scheduler) force an immediate refresh after editing the Sheet
@app.route("/api/refresh")
def refresh():
    if not REFRESH_KEY or request.args.get("key") != REFRESH_KEY:
        abort(404)
    d = get_content(force=True)
    return jsonify(ok=True, source=d["source"], courses=len(d["courses"]), videos=len(d["videos"]), articles=len(d["articles"]))


@app.route("/healthz")
def healthz():
    return "ok"


@app.errorhandler(404)
def not_found(e):
    return page("404.html", status=404)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), debug=bool(os.environ.get("DEBUG")))
