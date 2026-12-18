import json
import logging
import os
import re
import smtplib
import sqlite3
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.message import EmailMessage
from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

load_dotenv()

logger = logging.getLogger("portfolio-api")
app = FastAPI(title="Portfolio API")

origins = [
    o.strip()
    for o in os.getenv(
        "ALLOWED_ORIGINS",
        "https://mudabot.github.io,http://127.0.0.1:5500,http://localhost:5500",
    ).split(",")
    if o.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Accept"],
)

DB_PATH = "contacts.db"
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_APP_PASSWORD = os.getenv("SMTP_APP_PASSWORD", "")
EMAIL_TO = os.getenv("EMAIL_TO", SMTP_USER)

DRIVE_API_KEY = os.getenv("GOOGLE_DRIVE_API_KEY", "")
DRIVE_CAREER_FOLDER_ID = os.getenv("DRIVE_CAREER_FOLDER_ID", "1QunlBivfojz-RrQF9Ityl51slqdWbbeT")
DRIVE_CERTS_FOLDER_ID = os.getenv("DRIVE_CERTS_FOLDER_ID", "1H_jLEw7t_hKypAp5DSeWTxkZvBluFmVA")
DRIVE_CACHE_SECONDS = int(os.getenv("DRIVE_CACHE_SECONDS", "300"))

_drive_cache: dict[str, tuple[float, dict]] = {}


def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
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


init_db()


def _drive_list(query: str, fields: str = "files(id,name,mimeType)") -> list[dict]:
    if not DRIVE_API_KEY:
        raise HTTPException(status_code=503, detail="GOOGLE_DRIVE_API_KEY is not configured.")

    params = urllib.parse.urlencode(
        {
            "q": query,
            "fields": fields,
            "orderBy": "name",
            "pageSize": 100,
            "key": DRIVE_API_KEY,
        }
    )
    url = f"https://www.googleapis.com/drive/v3/files?{params}"
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data.get("files", [])
    except Exception as exc:
        logger.exception("Google Drive API request failed.")
        raise HTTPException(status_code=502, detail="Could not fetch files from Google Drive.") from exc


def _get_cached(key: str) -> dict | None:
    entry = _drive_cache.get(key)
    if entry and (time.time() - entry[0]) < DRIVE_CACHE_SECONDS:
        return entry[1]
    return None


class ContactPayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    email: str = Field(..., min_length=3, max_length=254)
    service: str = Field(default="", max_length=120)
    message: str = Field(..., min_length=1, max_length=5000)


def send_contact_email(name: str, email: str, service: str, message: str, created_at: str) -> None:
    if not (SMTP_USER and SMTP_APP_PASSWORD and EMAIL_TO):
        logger.warning("SMTP credentials not configured; message saved to SQLite only.")
        return

    msg = EmailMessage()
    subject_suffix = f": {service}" if service else ""
    msg["Subject"] = f"Portfolio Contact{subject_suffix} — {name}"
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
def submit_contact(payload: ContactPayload, background_tasks: BackgroundTasks):
    email = payload.email.strip()
    if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
        raise HTTPException(status_code=422, detail="Invalid email address.")

    name = payload.name.strip()
    service = payload.service.strip()
    message = payload.message.strip()
    now = datetime.now(timezone.utc).isoformat()

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO messages (name, email, service, message, created_at) VALUES (?, ?, ?, ?, ?)",
            (name, email, service, message, now),
        )

    background_tasks.add_task(send_contact_email, name, email, service, message, now)
    return {"ok": True, "message": "Message received."}


@app.get("/api/career")
def get_career_photos():
    cached = _get_cached("career")
    if cached:
        return cached

    subfolders = _drive_list(
        f"'{DRIVE_CAREER_FOLDER_ID}' in parents and trashed=false "
        "and mimeType = 'application/vnd.google-apps.folder'"
    )

    items = []
    categories = []
    for folder in subfolders:
        category = folder["name"].strip().lower()
        categories.append(category)
        photos = _drive_list(
            f"'{folder['id']}' in parents and trashed=false and mimeType contains 'image/'"
        )
        for photo in photos:
            clean_title = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", photo["name"])
            clean_title = re.sub(r"[_-]+", " ", clean_title).strip() or category.title()
            items.append(
                {
                    "id": photo["id"],
                    "name": clean_title,
                    "category": category,
                    "thumb": f"https://drive.google.com/thumbnail?id={photo['id']}&sz=w1000",
                }
            )

    result = {"categories": categories, "items": items}
    _drive_cache["career"] = (time.time(), result)
    return result


@app.get("/api/certificates")
def get_certificates():
    cached = _get_cached("certificates")
    if cached:
        return cached

    files = _drive_list(
        f"'{DRIVE_CERTS_FOLDER_ID}' in parents and trashed=false "
        "and mimeType != 'application/vnd.google-apps.folder'"
    )
    formatted = [
        {
            "id": f["id"],
            "name": f["name"],
            "mimeType": f.get("mimeType", ""),
            "thumb": f"https://drive.google.com/thumbnail?id={f['id']}&sz=w1000",
            "preview": f"https://drive.google.com/file/d/{f['id']}/preview",
        }
        for f in files
    ]
    result = {"files": formatted}
    _drive_cache["certificates"] = (time.time(), result)
    return result

GITHUB_USERNAME = os.getenv("GITHUB_USERNAME", "mudabot")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
_PROJECT_CATEGORY_MAP = {
    "hardware": "hardware",
    "uiux": "uiux",
    "ui-ux": "uiux",
    "graphic-design": "graphic-design",
    "graphic": "graphic-design",
}
_CONTROL_TOPICS = {"portfolio", "featured", *_PROJECT_CATEGORY_MAP.keys()}


@app.get("/api/projects")
def get_github_projects():
    cached = _get_cached("projects")
    if cached:
        return cached

    url = f"https://api.github.com/users/{GITHUB_USERNAME}/repos?per_page=100&sort=updated"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "portfolio-api",
    }
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"

    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            repos = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        logger.exception("GitHub API request failed.")
        raise HTTPException(status_code=502, detail="Could not fetch projects from GitHub.") from exc

    projects = []
    for repo in repos:
        topics = [t.lower() for t in repo.get("topics", [])]
        if "portfolio" not in topics:
            continue

        category = "software"
        for t in topics:
            if t in _PROJECT_CATEGORY_MAP:
                category = _PROJECT_CATEGORY_MAP[t]
                break

        tags = []
        if repo.get("language"):
            tags.append(repo["language"])
        for t in topics:
            if t not in _CONTROL_TOPICS:
                tags.append(t.replace("-", " ").title())

        name = repo["name"]
        title = re.sub(r"[_-]+", " ", name).strip().title()
        projects.append(
            {
                "name": name,
                "title": title,
                "description": repo.get("description") or "Built with open-source tools and documented on GitHub.",
                "url": repo["html_url"],
                "image": f"https://opengraph.githubassets.com/1/{GITHUB_USERNAME}/{name}",
                "category": category,
                "featured": "featured" in topics,
                "tags": tags[:6],
            }
        )

    result = {"projects": projects}
    _drive_cache["projects"] = (time.time(), result)
    return result
