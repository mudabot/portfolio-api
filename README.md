# Portfolio API

Small FastAPI service behind the portfolio website. It handles the contact form
and reads certificates, career photos and projects from Google Drive and GitHub.

| Endpoint | What it does |
|---|---|
| `GET /health` | Returns `{"status": "ok"}` |
| `POST /api/contact` | Saves a message, emails it to you, limits each visitor to a few per hour |
| `GET /api/projects` | GitHub repos tagged with the `portfolio` topic |
| `GET /api/certificates` | Files in the certificates Drive folder |
| `GET /api/career` | Photos in the career Drive folder, grouped by sub-folder |

## Run it locally

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # then fill in your values
uvicorn main:app --reload
```

The site expects it at `http://127.0.0.1:8000` (see `assets/config.js` in the website repo).

## Settings

Everything is set with environment variables. See `.env.example` for the full list.
The important ones:

- `SMTP_USER`, `SMTP_APP_PASSWORD`, `EMAIL_TO`: where contact emails go. Without them messages are only saved to the database.
- `GOOGLE_DRIVE_API_KEY`: needed for `/api/certificates` and `/api/career`.
- `GITHUB_TOKEN` (optional): raises GitHub's rate limit from 60 to 5000 requests an hour.
- `ALLOWED_ORIGINS`: the website addresses allowed to call the API.
- `DB_PATH`: where `contacts.db` lives. **Use a persistent disk when deployed**, because many hosts erase the disk on each deploy.
- `TRUST_PROXY=1`: only when the API runs behind a proxy you control, so rate limiting sees the visitor's real IP.

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

## Docker

```bash
docker build -t portfolio-api .
docker run -p 8000:8000 --env-file .env -v portfolio-data:/data portfolio-api
```
