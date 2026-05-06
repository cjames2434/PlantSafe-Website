"""FastAPI entry point.

Two route layers:
  * HTML pages (server-rendered Jinja2 shells)
  * JSON API (consumed by the page JS and external callers)

Run: uvicorn main:app --reload
"""

import hashlib
import io
import json
import logging
import os
import re
import secrets
import time
import threading
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Query, Request, Response as FastAPIResponse
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

import services
from services import UserInputs

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("plantsafe")

BASE_DIR = Path(__file__).resolve().parent

# Bumping these dates invalidates prior client-side acknowledgments and re-prompts users.
TOS_EFFECTIVE_DATE = "2026-04-29"
PRIVACY_EFFECTIVE_DATE = "2026-04-29"

# Short, machine-readable disclaimer attached to every API response so
# downstream/API users can't claim they never saw it.
API_DISCLAIMER = (
    "PlantSafe output is heuristic decision-support, not professional advice or any "
    "guarantee of outcome. Third-party data may be unavailable, delayed, or inaccurate. "
    "You are solely responsible for planting decisions. See /terms and /privacy."
)

CONSENT_LOG = BASE_DIR / "consent_log.jsonl"
EVAL_COUNT_FILE = BASE_DIR / "eval_count.json"
SUBSCRIBERS_FILE = BASE_DIR / "subscribers.jsonl"
ANALYTICS_FILE = BASE_DIR / "analytics.jsonl"
USERS_FILE = BASE_DIR / "users.jsonl"
SESSIONS_FILE = BASE_DIR / "sessions.jsonl"
WEBHOOKS_FILE = BASE_DIR / "webhooks.jsonl"

app = FastAPI(
    title="Crop Planting Predictor",
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
)


# ----- Rate limiter -------------------------------------------------------
# Simple sliding-window per-IP rate limit on /api/evaluate.

RATE_LIMIT_PER_MIN = int(os.getenv("PLANTSAFE_RATE_LIMIT", "30"))

_rate_buckets: dict[str, list[float]] = defaultdict(list)
_rate_lock = threading.Lock()


def _is_rate_limited(ip: str) -> bool:
    now = time.time()
    with _rate_lock:
        hits = _rate_buckets[ip]
        # Purge entries older than 60s
        _rate_buckets[ip] = [t for t in hits if now - t < 60]
        if len(_rate_buckets[ip]) >= RATE_LIMIT_PER_MIN:
            return True
        _rate_buckets[ip].append(now)
        return False


# ----- Eval counter -------------------------------------------------------

_eval_count_lock = threading.Lock()


def _read_eval_count() -> int:
    try:
        data = json.loads(EVAL_COUNT_FILE.read_text("utf-8"))
        return int(data.get("count", 0))
    except (OSError, json.JSONDecodeError, ValueError):
        return 0


def _increment_eval_count() -> int:
    with _eval_count_lock:
        count = _read_eval_count() + 1
        try:
            EVAL_COUNT_FILE.write_text(json.dumps({"count": count}), "utf-8")
        except OSError:
            pass
        return count


# ----- Simple analytics ---------------------------------------------------

_analytics_lock = threading.Lock()


def _log_pageview(path: str, ip: str, ua: str):
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "path": path,
        "ip_hash": hashlib.sha256(ip.encode()).hexdigest()[:12] if ip else "",
        "ua": ua[:200],
    }
    with _analytics_lock:
        try:
            with ANALYTICS_FILE.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
        except OSError:
            pass


app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")
templates.env.globals["tos_version"] = TOS_EFFECTIVE_DATE
templates.env.globals["privacy_version"] = PRIVACY_EFFECTIVE_DATE


# ----- HTML pages --------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def page_index(request: Request):
    corn_brands = sorted(services.SEED_CATALOG.get("corn", {}).keys())
    soy_brands = sorted(services.SEED_CATALOG.get("soybeans", {}).keys())
    return templates.TemplateResponse(
        request,
        "index.html",
        {"active": "home", "corn_brands": corn_brands, "soy_brands": soy_brands},
    )


@app.get("/results", response_class=HTMLResponse)
def page_results(request: Request):
    """Results page is a thin shell — it fetches its own data via the JSON API."""
    corn_brands = sorted(services.SEED_CATALOG.get("corn", {}).keys())
    soy_brands = sorted(services.SEED_CATALOG.get("soybeans", {}).keys())
    return templates.TemplateResponse(
        request,
        "results.html",
        {"active": "home", "corn_brands": corn_brands, "soy_brands": soy_brands},
    )


@app.get("/map", response_class=HTMLResponse)
def page_map(request: Request):
    return templates.TemplateResponse(request, "map.html", {"active": "map"})


@app.get("/methodology", response_class=HTMLResponse)
def page_methodology(request: Request):
    """Full reference page — explains the survival math and every risk evaluator.
    Linked from the topnav and from the info popover on each risk card."""
    return templates.TemplateResponse(
        request,
        "methodology.html",
        {"active": "methodology", "methodology": services.get_methodology()},
    )


@app.get("/terms", response_class=HTMLResponse)
def page_terms(request: Request):
    return templates.TemplateResponse(
        request,
        "terms.html",
        {"active": "terms", "effective_date": TOS_EFFECTIVE_DATE},
    )


@app.get("/privacy", response_class=HTMLResponse)
def page_privacy(request: Request):
    return templates.TemplateResponse(
        request,
        "privacy.html",
        {"active": "privacy", "effective_date": PRIVACY_EFFECTIVE_DATE},
    )


@app.get("/faq", response_class=HTMLResponse)
def page_faq(request: Request):
    return templates.TemplateResponse(request, "faq.html", {"active": "faq"})


@app.get("/blog", response_class=HTMLResponse)
def page_blog(request: Request):
    posts = [
        {
            "slug": "2026-michigan-planting-outlook",
            "date": "May 1, 2026",
            "tag": "Seasonal Outlook",
            "title": "2026 Michigan Planting Outlook",
            "body": (
                "<p>Spring 2026 is shaping up to be a tale of two halves across Michigan's "
                "Corn Belt. Northern Thumb counties are tracking 80–120 GDD behind the "
                "10-year average heading into May, while the southern tier is running close "
                "to normal.</p>"
                "<p><strong>What this means for planting:</strong></p>"
                "<ul>"
                "<li>In the northern Thumb (Huron, Sanilac, Tuscola), soil temps at 2″ "
                "are still hovering around 46–48°F. Wait for a sustained 50°F "
                "reading before dropping corn seed.</li>"
                "<li>Southern Michigan (Lenawee, Monroe, Hillsdale) hit the 50°F "
                "threshold in late April. If you haven't planted yet, the next dry window "
                "looks favorable.</li>"
                "<li>Soybean growers everywhere should monitor for Phytophthora risk—"
                "wet April soils plus cool temps are textbook conditions for damping-off.</li>"
                "</ul>"
                "<p>PlantSafe's 14-factor model is updated hourly. Enter your ZIP code on "
                "the <a href='/'>dashboard</a> for a field-level recommendation.</p>"
            ),
        },
        {
            "slug": "when-to-plant-corn-michigan",
            "date": "April 20, 2026",
            "tag": "Agronomic Tips",
            "title": "When to Plant Corn in Michigan: The Soil Temperature Rule",
            "body": (
                "<p>The single best predictor of corn emergence success is consistent soil "
                "temperature at seeding depth. University research across the Corn Belt "
                "converges on the same threshold: <strong>wait for 50°F at 2″ "
                "depth, sustained for 3+ days</strong>.</p>"
                "<p>Why does this matter so much?</p>"
                "<ul>"
                "<li><strong>Imbibitional chilling:</strong> Corn seed absorbs water "
                "rapidly in the first 24–48 hours. If soil temps dip below 50°F "
                "during this window, cell membranes can rupture—permanently reducing "
                "stand.</li>"
                "<li><strong>Pythium risk:</strong> Cold, wet soils favor Pythium damping-off. "
                "Seed treatments help, but they don't replace warm soil.</li>"
                "<li><strong>Uneven emergence:</strong> A 48-hour cold snap after planting "
                "can stagger emergence by 1–2 leaf stages—costing yield at every "
                "plant that comes up late.</li>"
                "</ul>"
                "<p>PlantSafe checks this threshold automatically, cross-referencing "
                "Open-Meteo forecast soil temps against NWS and NASA POWER reanalysis. "
                "See your field's status on the <a href='/'>dashboard</a>.</p>"
            ),
        },
        {
            "slug": "understanding-seedcorn-maggot-risk",
            "date": "April 10, 2026",
            "tag": "Pest Intelligence",
            "title": "Understanding Seedcorn Maggot Risk: GDD Models and Field Scouting",
            "body": (
                "<p>Seedcorn maggot (<em>Delia platura</em>) is one of the most "
                "underestimated early-season pests in the Corn Belt. Adults emerge when "
                "soil GDD (base 39°F) accumulates past ~200, and they're attracted "
                "to freshly disturbed soil with decaying organic matter.</p>"
                "<p><strong>High-risk conditions:</strong></p>"
                "<ul>"
                "<li>Recently applied manure (especially fresh, unincorporated)</li>"
                "<li>Heavy crop residue from a previous cover crop</li>"
                "<li>No-till fields with green-bridge vegetation</li>"
                "<li>Cool, wet springs that slow seedling emergence (longer exposure window)</li>"
                "</ul>"
                "<p>PlantSafe integrates ISU's pheromone-trap biofix network with a "
                "location-specific GDD accumulation model to estimate your field's "
                "maggot pressure for each planting day in the 14-day forecast window.</p>"
                "<p>If you're in a high-risk field, consider a neonicotinoid seed "
                "treatment or delay planting until the first adult flight peaks and "
                "declines (usually around 450 GDD base 39°F).</p>"
            ),
        },
    ]
    return templates.TemplateResponse(
        request, "blog.html", {"active": "blog", "posts": posts},
    )


# ----- SEO files ----------------------------------------------------------

@app.get("/robots.txt", response_class=PlainTextResponse)
def robots_txt():
    return (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /api/\n"
        "\n"
        "Sitemap: https://plantsafe.app/sitemap.xml\n"
    )


@app.get("/sitemap.xml")
def sitemap_xml():
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    pages = [
        ("/", "daily", "1.0"),
        ("/map", "daily", "0.9"),
        ("/methodology", "weekly", "0.7"),
        ("/blog", "weekly", "0.8"),
        ("/faq", "monthly", "0.6"),
        ("/terms", "monthly", "0.3"),
        ("/privacy", "monthly", "0.3"),
    ]
    urls = "\n".join(
        f"  <url><loc>https://plantsafe.app{p}</loc>"
        f"<lastmod>{today}</lastmod>"
        f"<changefreq>{freq}</changefreq>"
        f"<priority>{pri}</priority></url>"
        for p, freq, pri in pages
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{urls}\n"
        "</urlset>"
    )
    return Response(content=xml, media_type="application/xml")


# ----- JSON API ----------------------------------------------------------

def _build_inputs(tillage, residue, manure_recent, previous_grass, herbicide) -> UserInputs:
    return UserInputs.from_query(
        tillage=tillage,
        residue=residue,
        manure_recent=(manure_recent in ("1", "true", "yes", "on")) if manure_recent else None,
        previous_grass=(previous_grass in ("1", "true", "yes", "on")) if previous_grass else None,
        herbicide_last_season=herbicide,
    )


@app.get("/api/evaluate")
def api_evaluate(
    request: Request,
    zip_code: str | None = Query(None, alias="zip"),
    lat: float | None = None,
    lon: float | None = None,
    crop: str = Query("corn"),
    tillage: str | None = None,
    residue: str | None = None,
    manure_recent: str | None = None,
    previous_grass: str | None = None,
    herbicide: str | None = None,
    seed_brand: str | None = Query(None),
    seed_cultivar: str | None = Query(None),
):
    """Evaluate planting conditions by either zip code or coordinates."""
    client_ip = (request.client.host if request.client else "") or "unknown"
    if _is_rate_limited(client_ip):
        return JSONResponse(
            {"error": "Rate limit exceeded. Try again in a minute."},
            status_code=429,
        )
    _increment_eval_count()
    log.info("evaluate zip=%s lat=%s lon=%s crop=%s", zip_code, lat, lon, crop)
    inputs = _build_inputs(tillage, residue, manure_recent, previous_grass, herbicide)
    seed_kw = {"seed_brand": seed_brand, "seed_cultivar": seed_cultivar}
    if lat is not None and lon is not None:
        place = services.reverse_geocode(lat, lon)
        result = services.evaluate(lat, lon, place, crop=crop, inputs=inputs, **seed_kw)
    elif zip_code:
        rlat, rlon, place = services.get_coordinates(zip_code)
        result = services.evaluate(rlat, rlon, place, crop=crop, inputs=inputs, **seed_kw)
    else:
        return JSONResponse({"error": "Provide ?zip=... or ?lat=&lon="}, status_code=400)
    result["disclaimer"] = API_DISCLAIMER
    result["legal"] = {
        "terms_url": "/terms",
        "privacy_url": "/privacy",
        "terms_effective": TOS_EFFECTIVE_DATE,
        "privacy_effective": PRIVACY_EFFECTIVE_DATE,
    }
    return result


@app.get("/api/methodology")
def api_methodology():
    """Methodology payload for the in-card popover. Cached client-side after first fetch."""
    return services.get_methodology()


@app.get("/api/seeds")
def api_seeds(crop: str = Query("corn")):
    """Seed-brand catalog for the picker. Returns a flat list of brand+cultivar
    entries with display labels, search keywords, and the trait fields the
    server uses to tailor risk thresholds. The frontend renders this as a
    searchable, scrollable combo on the dashboard."""
    return {"crop": crop, "items": services.list_seed_catalog(crop)}


@app.get("/api/legal")
def api_legal():
    """Returns the current effective dates so the client can decide whether to re-prompt."""
    return {
        "terms_effective": TOS_EFFECTIVE_DATE,
        "privacy_effective": PRIVACY_EFFECTIVE_DATE,
        "disclaimer": API_DISCLAIMER,
    }


class ConsentRecord(BaseModel):
    terms_version: str
    privacy_version: str
    accepted_at: str  # ISO 8601, client-supplied for UX; server timestamp wins for evidence


@app.post("/api/consent")
async def api_consent(body: ConsentRecord, request: Request):
    """Append-only click-wrap log. Records that a user accepted a specific Terms/Privacy
    version. IP is hashed (not stored in the clear) — enough for evidentiary linking
    without keeping a raw identifier list around."""
    raw_ip = (request.client.host if request.client else "") or ""
    ip_hash = hashlib.sha256(raw_ip.encode("utf-8")).hexdigest()[:16] if raw_ip else ""
    record = {
        "server_ts": datetime.now(timezone.utc).isoformat(),
        "client_ts": body.accepted_at,
        "terms_version": body.terms_version,
        "privacy_version": body.privacy_version,
        "user_agent": request.headers.get("user-agent", "")[:300],
        "ip_hash": ip_hash,
    }
    try:
        with CONSENT_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    except OSError:
        # Don't block the user if the log is unwritable; surface a soft error.
        return JSONResponse({"ok": False, "error": "log unavailable"}, status_code=500)
    return {"ok": True}


# ----- Stats / subscribe / analytics / cache clear ------------------------

@app.get("/api/stats")
def api_stats():
    return {"eval_count": _read_eval_count()}


class SubscribeRequest(BaseModel):
    email: str


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@app.post("/api/subscribe")
async def api_subscribe(body: SubscribeRequest, request: Request):
    email = body.email.strip().lower()
    if not EMAIL_RE.match(email):
        return JSONResponse({"ok": False, "error": "Invalid email address."}, status_code=400)
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "email": email,
        "ip_hash": hashlib.sha256(
            ((request.client.host if request.client else "") or "").encode()
        ).hexdigest()[:16],
    }
    try:
        with SUBSCRIBERS_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    except OSError:
        return JSONResponse({"ok": False, "error": "Could not save subscription."}, status_code=500)
    log.info("new subscriber: %s", email)
    return {"ok": True}


@app.post("/api/pageview")
async def api_pageview(request: Request):
    body = await request.json()
    path = str(body.get("path", "/"))[:200]
    ip = (request.client.host if request.client else "") or ""
    ua = request.headers.get("user-agent", "")
    _log_pageview(path, ip, ua)
    return {"ok": True}


@app.post("/api/cache/clear")
async def api_cache_clear():
    count = services._cache.size
    services._cache.clear()
    log.info("cache cleared: %d entries", count)
    return {"cleared": count}


# ----- User accounts -------------------------------------------------------

_users_lock = threading.Lock()
_sessions_lock = threading.Lock()

def _hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    if salt is None:
        salt = secrets.token_hex(16)
    hashed = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200_000).hex()
    return hashed, salt

def _find_user(email: str) -> dict | None:
    try:
        for line in USERS_FILE.read_text("utf-8").splitlines():
            if not line.strip():
                continue
            user = json.loads(line)
            if user.get("email") == email:
                return user
    except (OSError, json.JSONDecodeError):
        pass
    return None

def _create_session(user_id: str) -> str:
    token = secrets.token_urlsafe(32)
    record = {
        "token": token,
        "user_id": user_id,
        "created": datetime.now(timezone.utc).isoformat(),
    }
    with _sessions_lock:
        try:
            with SESSIONS_FILE.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
        except OSError:
            pass
    return token

def _get_session_user(request: Request) -> dict | None:
    token = request.cookies.get("ps_session")
    if not token:
        return None
    try:
        for line in SESSIONS_FILE.read_text("utf-8").splitlines():
            if not line.strip():
                continue
            sess = json.loads(line)
            if sess.get("token") == token:
                return _find_user_by_id(sess["user_id"])
    except (OSError, json.JSONDecodeError):
        pass
    return None

def _find_user_by_id(user_id: str) -> dict | None:
    try:
        for line in USERS_FILE.read_text("utf-8").splitlines():
            if not line.strip():
                continue
            user = json.loads(line)
            if user.get("id") == user_id:
                return user
    except (OSError, json.JSONDecodeError):
        pass
    return None


class RegisterRequest(BaseModel):
    email: str
    password: str
    name: str = ""

class LoginRequest(BaseModel):
    email: str
    password: str


@app.post("/api/register")
async def api_register(body: RegisterRequest):
    email = body.email.strip().lower()
    if not EMAIL_RE.match(email):
        return JSONResponse({"ok": False, "error": "Invalid email address."}, status_code=400)
    if len(body.password) < 8:
        return JSONResponse({"ok": False, "error": "Password must be at least 8 characters."}, status_code=400)
    with _users_lock:
        if _find_user(email):
            return JSONResponse({"ok": False, "error": "An account with this email already exists."}, status_code=409)
        hashed, salt = _hash_password(body.password)
        user = {
            "id": secrets.token_urlsafe(16),
            "email": email,
            "name": body.name.strip()[:100],
            "password_hash": hashed,
            "salt": salt,
            "created": datetime.now(timezone.utc).isoformat(),
            "saved_fields": [],
        }
        try:
            with USERS_FILE.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(user) + "\n")
        except OSError:
            return JSONResponse({"ok": False, "error": "Could not create account."}, status_code=500)
    token = _create_session(user["id"])
    resp = JSONResponse({"ok": True, "user": {"id": user["id"], "email": email, "name": user["name"]}})
    resp.set_cookie("ps_session", token, httponly=True, samesite="lax", max_age=30 * 86400)
    return resp


@app.post("/api/login")
async def api_login(body: LoginRequest):
    email = body.email.strip().lower()
    user = _find_user(email)
    if not user:
        return JSONResponse({"ok": False, "error": "Invalid email or password."}, status_code=401)
    hashed, _ = _hash_password(body.password, user["salt"])
    if hashed != user["password_hash"]:
        return JSONResponse({"ok": False, "error": "Invalid email or password."}, status_code=401)
    token = _create_session(user["id"])
    resp = JSONResponse({"ok": True, "user": {"id": user["id"], "email": user["email"], "name": user.get("name", "")}})
    resp.set_cookie("ps_session", token, httponly=True, samesite="lax", max_age=30 * 86400)
    return resp


@app.post("/api/logout")
async def api_logout(request: Request):
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("ps_session")
    return resp


@app.get("/api/me")
async def api_me(request: Request):
    user = _get_session_user(request)
    if not user:
        return JSONResponse({"ok": False, "error": "Not logged in."}, status_code=401)
    return {
        "ok": True,
        "user": {
            "id": user["id"],
            "email": user["email"],
            "name": user.get("name", ""),
            "saved_fields": user.get("saved_fields", []),
        },
    }


@app.post("/api/me/fields")
async def api_save_field(request: Request):
    user = _get_session_user(request)
    if not user:
        return JSONResponse({"ok": False, "error": "Not logged in."}, status_code=401)
    body = await request.json()
    field_data = {
        "lat": body.get("lat"),
        "lon": body.get("lon"),
        "place": str(body.get("place", ""))[:200],
        "crop": str(body.get("crop", "corn"))[:20],
        "savedAt": datetime.now(timezone.utc).isoformat(),
    }
    with _users_lock:
        lines = []
        try:
            lines = USERS_FILE.read_text("utf-8").splitlines()
        except OSError:
            pass
        updated = []
        for line in lines:
            if not line.strip():
                continue
            u = json.loads(line)
            if u["id"] == user["id"]:
                fields = u.get("saved_fields", [])
                fields.append(field_data)
                u["saved_fields"] = fields[-50:]
            updated.append(json.dumps(u))
        try:
            USERS_FILE.write_text("\n".join(updated) + "\n", "utf-8")
        except OSError:
            return JSONResponse({"ok": False, "error": "Could not save."}, status_code=500)
    return {"ok": True}


# ----- Webhook subscriptions -----------------------------------------------

_webhooks_lock = threading.Lock()


class WebhookRegister(BaseModel):
    url: str
    events: list[str] = ["condition_change"]
    zip_code: str | None = None
    lat: float | None = None
    lon: float | None = None


@app.post("/api/webhooks")
async def api_webhook_register(body: WebhookRegister, request: Request):
    if not body.url.startswith("https://"):
        return JSONResponse({"ok": False, "error": "Webhook URL must use HTTPS."}, status_code=400)
    valid_events = {"condition_change", "frost_alert", "optimal_window", "severe_weather"}
    for ev in body.events:
        if ev not in valid_events:
            return JSONResponse(
                {"ok": False, "error": f"Unknown event '{ev}'. Valid: {', '.join(sorted(valid_events))}"},
                status_code=400,
            )
    hook_id = secrets.token_urlsafe(12)
    secret = secrets.token_urlsafe(24)
    record = {
        "id": hook_id,
        "url": body.url,
        "events": body.events,
        "zip_code": body.zip_code,
        "lat": body.lat,
        "lon": body.lon,
        "secret": secret,
        "created": datetime.now(timezone.utc).isoformat(),
        "ip_hash": hashlib.sha256(
            ((request.client.host if request.client else "") or "").encode()
        ).hexdigest()[:16],
    }
    with _webhooks_lock:
        try:
            with WEBHOOKS_FILE.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
        except OSError:
            return JSONResponse({"ok": False, "error": "Could not register webhook."}, status_code=500)
    log.info("webhook registered: %s -> %s", hook_id, body.url)
    return {
        "ok": True,
        "id": hook_id,
        "secret": secret,
        "events": body.events,
        "note": "Include this secret to verify payloads. We sign each delivery with HMAC-SHA256 in the X-PlantSafe-Signature header.",
    }


@app.get("/api/webhooks")
async def api_webhook_list(request: Request):
    hooks = []
    try:
        for line in WEBHOOKS_FILE.read_text("utf-8").splitlines():
            if not line.strip():
                continue
            h = json.loads(line)
            hooks.append({"id": h["id"], "url": h["url"], "events": h["events"], "created": h["created"]})
    except (OSError, json.JSONDecodeError):
        pass
    return {"webhooks": hooks}


@app.delete("/api/webhooks/{hook_id}")
async def api_webhook_delete(hook_id: str):
    with _webhooks_lock:
        lines = []
        try:
            lines = WEBHOOKS_FILE.read_text("utf-8").splitlines()
        except OSError:
            pass
        remaining = [l for l in lines if l.strip() and json.loads(l).get("id") != hook_id]
        if len(remaining) == len(lines):
            return JSONResponse({"ok": False, "error": "Webhook not found."}, status_code=404)
        try:
            WEBHOOKS_FILE.write_text("\n".join(remaining) + "\n", "utf-8")
        except OSError:
            return JSONResponse({"ok": False, "error": "Could not delete webhook."}, status_code=500)
    return {"ok": True}


# ----- PDF export ----------------------------------------------------------

@app.get("/api/export/pdf")
def api_export_pdf(
    request: Request,
    zip_code: str | None = Query(None, alias="zip"),
    lat: float | None = None,
    lon: float | None = None,
    crop: str = Query("corn"),
    tillage: str | None = None,
    residue: str | None = None,
    manure_recent: str | None = None,
    previous_grass: str | None = None,
    herbicide: str | None = None,
    seed_brand: str | None = Query(None),
    seed_cultivar: str | None = Query(None),
):
    inputs = _build_inputs(tillage, residue, manure_recent, previous_grass, herbicide)
    seed_kw = {"seed_brand": seed_brand, "seed_cultivar": seed_cultivar}
    if lat is not None and lon is not None:
        place = services.reverse_geocode(lat, lon)
        result = services.evaluate(lat, lon, place, crop=crop, inputs=inputs, **seed_kw)
    elif zip_code:
        rlat, rlon, place = services.get_coordinates(zip_code)
        result = services.evaluate(rlat, rlon, place, crop=crop, inputs=inputs, **seed_kw)
    else:
        return JSONResponse({"error": "Provide ?zip=... or ?lat=&lon="}, status_code=400)

    pdf_bytes = _generate_pdf(result)
    filename = f"plantsafe-{result.get('location', {}).get('place', 'report').replace(', ', '-')}-{datetime.now().strftime('%Y%m%d')}.pdf"
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _generate_pdf(data: dict) -> bytes:
    from fpdf import FPDF

    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=20)
    pdf.add_page()

    pdf.set_font("Helvetica", "B", 24)
    pdf.cell(0, 14, "PlantSafe Assessment", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)

    loc = data.get("location", {})
    pdf.set_font("Helvetica", "", 12)
    pdf.cell(0, 8, f"Location: {loc.get('place', 'N/A')}", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 8, f"Crop: {data.get('crop', {}).get('label', 'N/A')}", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 8, f"Date: {datetime.now().strftime('%B %d, %Y at %I:%M %p')}", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(6)

    pdf.set_font("Helvetica", "B", 18)
    rec = data.get("recommendation", "N/A")
    pdf.cell(0, 12, f"Recommendation: {rec}", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)
    pdf.set_font("Helvetica", "", 11)
    detail = data.get("verdict_detail", "")
    if detail:
        pdf.multi_cell(0, 6, detail)
    pdf.ln(4)

    summary = data.get("summary", {})
    if summary:
        pdf.set_font("Helvetica", "B", 14)
        pdf.cell(0, 10, "Summary", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 11)
        soil = summary.get("min_soil_temp_f")
        if soil is not None:
            pdf.cell(0, 7, f"Min soil temp (48h): {soil:.1f} F", new_x="LMARGIN", new_y="NEXT")
        precip = summary.get("total_precip_in_48h")
        if precip is not None:
            pdf.cell(0, 7, f"Total precip (48h): {precip:.2f} in", new_x="LMARGIN", new_y="NEXT")
        uv = summary.get("max_uv_48h")
        if uv is not None:
            pdf.cell(0, 7, f"Peak UV (48h): {uv:.1f}", new_x="LMARGIN", new_y="NEXT")
        pdf.ln(4)

    risks = data.get("risks", [])
    if risks:
        pdf.set_font("Helvetica", "B", 14)
        pdf.cell(0, 10, "Risk Factors", new_x="LMARGIN", new_y="NEXT")
        pdf.ln(2)
        for r in risks:
            level = r.get("level", "low").upper()
            name = r.get("name", "")
            headline = r.get("headline", "")
            metric = r.get("metric", "")
            pdf.set_font("Helvetica", "B", 11)
            pdf.cell(0, 7, f"[{level}] {name}", new_x="LMARGIN", new_y="NEXT")
            pdf.set_font("Helvetica", "", 10)
            if headline:
                pdf.multi_cell(0, 5, f"  {headline}")
            if metric:
                pdf.cell(0, 5, f"  Metric: {metric}", new_x="LMARGIN", new_y="NEXT")
            pdf.ln(2)

    plant_days = data.get("plant_days", [])
    if plant_days:
        pdf.add_page()
        pdf.set_font("Helvetica", "B", 14)
        pdf.cell(0, 10, "Best Days to Plant", new_x="LMARGIN", new_y="NEXT")
        pdf.ln(2)
        for pd in plant_days[:14]:
            label = pd.get("label", "")
            score = pd.get("survival_pct")
            verdict = pd.get("verdict", "")
            score_str = f"{score:.0f}%" if score is not None else "N/A"
            pdf.set_font("Helvetica", "", 11)
            pdf.cell(0, 7, f"{label}: {score_str} - {verdict}", new_x="LMARGIN", new_y="NEXT")
        pdf.ln(4)

    pdf.set_font("Helvetica", "I", 9)
    pdf.ln(8)
    pdf.multi_cell(0, 5, (
        "DISCLAIMER: PlantSafe output is heuristic decision-support, not professional advice "
        "or any guarantee of outcome. Third-party data may be unavailable, delayed, or inaccurate. "
        "You are solely responsible for planting decisions. See plantsafe.app/terms."
    ))

    return pdf.output()


# ----- County pest pressure ------------------------------------------------

COUNTY_PEST_TIERS = {
    "black_cutworm": {
        "label": "Black Cutworm",
        "source": "ISU ICM pheromone-trap network",
        "high": ["Huron, MI", "Sanilac, MI", "Tuscola, MI", "Hancock, OH", "Seneca, OH",
                 "Champaign, IL", "Macon, IL", "Vermilion, IL", "Tippecanoe, IN"],
        "moderate": ["Lenawee, MI", "Monroe, MI", "Hillsdale, MI", "St. Joseph, MI",
                     "Defiance, OH", "Fulton, OH", "Henry, OH", "Putnam, OH",
                     "Benton, IN", "White, IN", "Warren, IN"],
        "low": [],
    },
    "wireworm": {
        "label": "Wireworm",
        "source": "Extension survey aggregates (MSU, OSU, Purdue)",
        "high": ["Huron, MI", "Sanilac, MI", "St. Joseph, MI",
                 "Defiance, OH", "Paulding, OH"],
        "moderate": ["Tuscola, MI", "Lenawee, MI", "Monroe, MI", "Hillsdale, MI",
                     "Hancock, OH", "Seneca, OH", "Fulton, OH",
                     "Tippecanoe, IN", "Benton, IN"],
        "low": [],
    },
    "slugs": {
        "label": "Slugs",
        "source": "Extension survey aggregates — high risk correlates with heavy residue + poorly drained soils",
        "high": ["Seneca, OH", "Hancock, OH", "Huron, MI"],
        "moderate": ["Sanilac, MI", "Tuscola, MI", "Lenawee, MI",
                     "Defiance, OH", "Fulton, OH", "Henry, OH",
                     "Tippecanoe, IN", "White, IN"],
        "low": [],
    },
    "seedcorn_maggot": {
        "label": "Seedcorn Maggot",
        "source": "ISU ICM GDD model + manure/residue risk overlay",
        "high": ["Huron, MI", "Sanilac, MI", "Tuscola, MI",
                 "Hancock, OH", "Seneca, OH", "Champaign, IL"],
        "moderate": ["Lenawee, MI", "Monroe, MI", "Hillsdale, MI",
                     "Defiance, OH", "Fulton, OH", "Putnam, OH",
                     "Tippecanoe, IN", "Benton, IN", "White, IN"],
        "low": [],
    },
}


@app.get("/api/pest-pressure")
def api_pest_pressure(
    lat: float | None = None,
    lon: float | None = None,
    zip_code: str | None = Query(None, alias="zip"),
):
    if lat is not None and lon is not None:
        place = services.reverse_geocode(lat, lon)
    elif zip_code:
        _, _, place = services.get_coordinates(zip_code)
    else:
        return JSONResponse({"error": "Provide ?zip=... or ?lat=&lon="}, status_code=400)

    results = {}
    for pest_key, pest in COUNTY_PEST_TIERS.items():
        tier = "low"
        for county in pest.get("high", []):
            if county.lower() in place.lower():
                tier = "high"
                break
        if tier == "low":
            for county in pest.get("moderate", []):
                if county.lower() in place.lower():
                    tier = "moderate"
                    break
        results[pest_key] = {
            "label": pest["label"],
            "tier": tier,
            "source": pest["source"],
        }

    return {"location": place, "pests": results}


# ----- Health check -------------------------------------------------------

@app.get("/api/health")
def api_health():
    """Lightweight probe for uptime monitors and container orchestrators.

    Checks reachability of each upstream data source with a fast, minimal
    request. Returns per-source status so operators can see exactly which
    layer is degraded.
    """
    import httpx as _hx

    checks: dict[str, str] = {}
    sources = {
        "open_meteo_forecast": ("GET", services.FORECAST_URL, {"latitude": 43.52, "longitude": -83.06, "hourly": "temperature_2m", "forecast_days": 1, "temperature_unit": "fahrenheit"}),
        "open_meteo_archive": ("GET", services.ARCHIVE_URL, {"latitude": 43.52, "longitude": -83.06, "start_date": "2026-01-01", "end_date": "2026-01-02", "daily": "temperature_2m_min", "temperature_unit": "fahrenheit"}),
        "usda_ssurgo": ("POST", services.SSURGO_URL, None),
        "nws": ("GET", "https://api.weather.gov/points/43.52,-83.06", None),
        "usgs_water": ("GET", services.USGS_WATER_URL, {"format": "json", "sites": "04159492", "parameterCd": "00065", "period": "PT1H"}),
        "iem": ("GET", f"{services.IEM_API_URL}/station_list.json", {"network": "ISUSM"}),
        "scan_awdb": ("GET", services.SCAN_AWDB_URL, {"action": "getStations", "networkCds": "SCAN", "minLatitude": "43", "maxLatitude": "44", "minLongitude": "-84", "maxLongitude": "-83", "returnFields": "stationTriplet"}),
        "cropscape": ("GET", services.CROPSCAPE_URL, {"a": "GetCDLValue", "year": "2024", "x": "-83.06", "y": "43.52"}),
        "msu_enviroweather": ("GET", f"{services.MSU_ENVIRO_URL}/weather/stations.json", None),
    }
    for name, (method, url, params) in sources.items():
        try:
            if method == "POST":
                r = _hx.post(url, json={"query": "SELECT TOP 1 mukey FROM mapunit", "format": "JSON"}, timeout=5)
            else:
                r = _hx.get(url, params=params, headers={"User-Agent": services.NWS_USER_AGENT}, timeout=5, follow_redirects=True)
            checks[name] = "ok" if r.status_code == 200 else f"http_{r.status_code}"
        except _hx.HTTPError as e:
            checks[name] = f"error: {type(e).__name__}"

    all_ok = all(v == "ok" for v in checks.values())
    return JSONResponse(
        {"status": "healthy" if all_ok else "degraded", "upstreams": checks,
         "cache_entries": services._cache.size},
        status_code=200 if all_ok else 503,
    )


# Backwards-compatible legacy endpoint
@app.get("/evaluate-planting/{zip_code}")
def legacy_evaluate(zip_code: str, crop: str = "corn"):
    lat, lon, place = services.get_coordinates(zip_code)
    result = services.evaluate(lat, lon, place, crop=crop)
    result["disclaimer"] = API_DISCLAIMER
    return result
