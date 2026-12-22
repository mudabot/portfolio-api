import asyncio
import logging
import os
import re
import smtplib
import sqlite3
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager, closing
from datetime import datetime, timezone
from email.message import EmailMessage

import httpx
from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, EmailStr, Field

load_dotenv()

logger = logging.getLogger("portfolio-api")

# --------------------------------------------------------------------------
# Settings (all from environment variables, see .env.example)
# --------------------------------------------------------------------------
ORIGINS = [
    o.strip()
    for o in os.getenv(
        "ALLOWED_ORIGINS",
        "https://mudabot.github.io,http://127.0.0.1:5500,http://localhost:5500",
    ).split(",")
    if o.strip()
]

# On most free hosts the disk is wiped on every deploy. Point DB_PATH at a
# persistent volume (for example /data/contacts.db) or messages will be lost.
DB_PATH = os.getenv("DB_PATH", "contacts.db")

SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_APP_PASSWORD = os.getenv("SMTP_APP_PASSWORD", "")
EMAIL_TO = os.getenv("EMAIL_TO", SMTP_USER)

DRIVE_API_KEY = os.getenv("GOOGLE_DRIVE_API_KEY", "")
DRIVE_CAREER_FOLDER_ID = os.getenv("DRIVE_CAREER_FOLDER_ID", "1QunlBivfojz-RrQF9Ityl51slqdWbbeT")
DRIVE_CERTS_FOLDER_ID = os.getenv("DRIVE_CERTS_FOLDER_ID", "1H_jLEw7t_hKypAp5DSeWTxkZvBluFmVA")
CACHE_SECONDS = int(os.getenv("DRIVE_CACHE_SECONDS", "300"))

GITHUB_USERNAME = os.getenv("GITHUB_USERNAME", "mudabot")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")

# Contact form limits: at most CONTACT_RATE_LIMIT messages per IP per window.
CONTACT_RATE_LIMIT = int(os.getenv("CONTACT_RATE_LIMIT", "5"))
CONTACT_RATE_WINDOW = int(os.getenv("CONTACT_RATE_WINDOW_SECONDS", "3600"))
# Set TRUST_PROXY=1 only when running behind a proxy you control (Render, Fly,
# nginx...) so the real visitor IP is read from X-Forwarded-For.
TRUST_PROXY = os.getenv("TRUST_PROXY", "0") == "1"

MAX_PAGES = 10  # safety cap for paginated Google / GitHub calls


# --------------------------------------------------------------------------
# App
# --------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    async with httpx.AsyncClient(timeout=15) as client:
        app.state.http = client
        yield


app = FastAPI(title="Portfolio API", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ORIGINS,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Accept"],
)


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------
def init_db() -> None:
    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL,
                service TEXT DEFAULT '',
                message TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )


def save_message(name: str, email: str, service: str, message: str, created_at: str) -> None:
    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.execute(
            "INSERT INTO messages (name, email, service, message, created_at) VALUES (?, ?, ?, ?, ?)",
            (name, email, service, message, created_at),
        )


# --------------------------------------------------------------------------
# Cache: fresh for CACHE_SECONDS, one refresh at a time per key, and the last
# good copy is served if a refresh fails (Drive or GitHub having a bad minute).
# --------------------------------------------------------------------------
_cache: dict[str, tuple[float, dict]] = {}
_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


async def cached(key: str, loader):
    entry = _cache.get(key)
    if entry and time.time() - entry[0] < CACHE_SECONDS:
        return entry[1]
    async with _locks[key]:
        entry = _cache.get(key)  # another request may have refreshed it while we waited
        if entry and time.time() - entry[0] < CACHE_SECONDS:
            return entry[1]
        try:
            result = await loader()
        except HTTPException:
            if entry:
                logger.warning("Refresh of %s failed; serving the last good copy.", key)
                return entry[1]
            raise
        _cache[key] = (time.time(), result)
        return result


async def get_json(url: str, params: dict | None = None, headers: dict | None = None):
    """One HTTP GET returning JSON. Kept separate so tests can replace it."""
    try:
        resp = await app.state.http.get(url, params=params, headers=headers)
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        logger.exception("Request to %s failed.", url)
        raise HTTPException(status_code=502, detail="Could not reach the upstream service.") from exc


# --------------------------------------------------------------------------
# Google Drive
# --------------------------------------------------------------------------
async def drive_list(query: str, fields: str = "files(id,name,mimeType)") -> list[dict]:
    if not DRIVE_API_KEY:
        raise HTTPException(status_code=503, detail="GOOGLE_DRIVE_API_KEY is not configured.")

    files: list[dict] = []
    page_token = None
    for _ in range(MAX_PAGES):
        params = {
            "q": query,
            "fields": f"nextPageToken,{fields}",
            "orderBy": "name",
            "pageSize": 100,
            "key": DRIVE_API_KEY,
        }
        if page_token:
            params["pageToken"] = page_token
        data = await get_json("https://www.googleapis.com/drive/v3/files", params=params)
        files.extend(data.get("files", []))
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return files


def _thumb(file_id: str) -> str:
    return f"https://drive.google.com/thumbnail?id={file_id}&sz=w1000"


@app.get("/api/career")
async def get_career_photos():
    async def load():
        subfolders = await drive_list(
            f"'{DRIVE_CAREER_FOLDER_ID}' in parents and trashed=false "
            "and mimeType = 'application/vnd.google-apps.folder'"
        )
        # One call per sub-folder, all at the same time instead of one after another.
        listings = await asyncio.gather(
            *(
                drive_list(f"'{f['id']}' in parents and trashed=false and mimeType contains 'image/'")
                for f in subfolders
            )
        )
        items, categories = [], []
        for folder, photos in zip(subfolders, listings):
            category = folder["name"].strip().lower()
            categories.append(category)
            for photo in photos:
                title = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", photo["name"])
                title = re.sub(r"[_-]+", " ", title).strip() or category.title()
                items.append(
                    {"id": photo["id"], "name": title, "category": category, "thumb": _thumb(photo["id"])}
                )
        return {"categories": categories, "items": items}

    return await cached("career", load)


@app.get("/api/certificates")
async def get_certificates():
    async def load():
        files = await drive_list(
            f"'{DRIVE_CERTS_FOLDER_ID}' in parents and trashed=false "
            "and mimeType != 'application/vnd.google-apps.folder'"
        )
        return {
            "files": [
                {
                    "id": f["id"],
                    "name": f["name"],
                    "mimeType": f.get("mimeType", ""),
                    "thumb": _thumb(f["id"]),
                    "preview": f"https://drive.google.com/file/d/{f['id']}/preview",
                }
                for f in files
            ]
        }

    return await cached("certificates", load)


# --------------------------------------------------------------------------
# GitHub projects
# --------------------------------------------------------------------------
_PROJECT_CATEGORY_MAP = {
    "hardware": "hardware",
    "uiux": "uiux",
    "ui-ux": "uiux",
    "graphic-design": "graphic-design",
    "graphic": "graphic-design",
}
_CONTROL_TOPICS = {"portfolio", "featured", *_PROJECT_CATEGORY_MAP.keys()}


@app.get("/api/projects")
async def get_github_projects():
    async def load():
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "portfolio-api"}
        if GITHUB_TOKEN:
            headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"

        repos: list[dict] = []
        for page in range(1, MAX_PAGES + 1):
            batch = await get_json(
                f"https://api.github.com/users/{GITHUB_USERNAME}/repos",
                params={"per_page": 100, "sort": "updated", "page": page},
                headers=headers,
            )
            repos.extend(batch)
            if len(batch) < 100:
                break

        projects = []
        for repo in repos:
            topics = [t.lower() for t in repo.get("topics", [])]
            if "portfolio" not in topics:
                continue
            category = next((_PROJECT_CATEGORY_MAP[t] for t in topics if t in _PROJECT_CATEGORY_MAP), "software")
            tags = [repo["language"]] if repo.get("language") else []
            tags += [t.replace("-", " ").title() for t in topics if t not in _CONTROL_TOPICS]
            name = repo["name"]
            projects.append(
                {
                    "name": name,
                    "title": re.sub(r"[_-]+", " ", name).strip().title(),
                    "description": repo.get("description")
                    or "Built with open-source tools and documented on GitHub.",
                    "url": repo["html_url"],
                    "image": f"https://opengraph.githubassets.com/1/{GITHUB_USERNAME}/{name}",
                    "category": category,
                    "featured": "featured" in topics,
                    "tags": tags[:6],
                }
            )
        return {"projects": projects}

    return await cached("projects", load)


# --------------------------------------------------------------------------
# Contact form
# --------------------------------------------------------------------------
class ContactPayload(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str = Field(..., min_length=1, max_length=120)
    email: EmailStr
    service: str = Field(default="", max_length=120)
    message: str = Field(..., min_length=1, max_length=5000)
    # Hidden "honeypot" field: real visitors never fill it in, bots usually do.
    gotcha: str = Field(default="", alias="_gotcha", max_length=500)


_hits: dict[str, deque] = defaultdict(deque)


def client_ip(request: Request) -> str:
    if TRUST_PROXY:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def check_rate_limit(ip: str) -> None:
    now = time.time()
    hits = _hits[ip]
    while hits and now - hits[0] > CONTACT_RATE_WINDOW:
        hits.popleft()
    if len(hits) >= CONTACT_RATE_LIMIT:
        retry = int(CONTACT_RATE_WINDOW - (now - hits[0])) + 1
        raise HTTPException(
            status_code=429,
            detail="Too many messages. Please try again later.",
            headers={"Retry-After": str(retry)},
        )
    hits.append(now)


def one_line(value: str) -> str:
    """Remove line breaks and control characters so a value is safe inside an email header."""
    return re.sub(r"[\x00-\x1f\x7f]+", " ", value).strip()


def send_contact_email(name: str, email: str, service: str, message: str, created_at: str) -> None:
    if not (SMTP_USER and SMTP_APP_PASSWORD and EMAIL_TO):
        logger.warning("SMTP credentials not configured; message saved to SQLite only.")
        return

    msg = EmailMessage()
    suffix = f": {one_line(service)}" if service else ""
    msg["Subject"] = f"Portfolio Contact{suffix} — {one_line(name)}"
    msg["From"] = SMTP_USER
    msg["To"] = EMAIL_TO
    msg["Reply-To"] = email
    msg.set_content(
        f"New portfolio message\n\n"
        f"Name: {name}\n"
        f"Email: {email}\n"
        f"Service: {service or 'Not specified'}\n"
        f"Time (UTC): {created_at}\n\n"
        f"Message:\n{message}\n"
    )

    try:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=15) as server:
            server.login(SMTP_USER, SMTP_APP_PASSWORD)
            server.send_message(msg)
    except Exception:
        logger.exception("Failed to send contact notification email.")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/api/contact")
def submit_contact(payload: ContactPayload, request: Request, background_tasks: BackgroundTasks):
    if payload.gotcha:  # bot: pretend it worked, store nothing
        return {"ok": True, "message": "Message received."}

    check_rate_limit(client_ip(request))

    name, service, message = payload.name.strip(), payload.service.strip(), payload.message.strip()
    email = str(payload.email)
    now = datetime.now(timezone.utc).isoformat()

    save_message(name, email, service, message, now)
    background_tasks.add_task(send_contact_email, name, email, service, message, now)
    return {"ok": True, "message": "Message received."}
