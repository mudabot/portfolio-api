import os
import re
import sqlite3
from datetime import datetime, timezone
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

load_dotenv()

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


class ContactPayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    email: str = Field(..., min_length=3, max_length=254)
    service: str = Field(default="", max_length=120)
    message: str = Field(..., min_length=1, max_length=5000)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/api/contact")
def submit_contact(payload: ContactPayload):
    email = payload.email.strip()
    if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
        raise HTTPException(status_code=422, detail="Invalid email address.")

    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO messages (name, email, service, message, created_at) VALUES (?, ?, ?, ?, ?)",
            (payload.name.strip(), email, payload.service.strip(), payload.message.strip(), now),
        )

    return {"ok": True, "message": "Message received."}
