# 🚔 FIR Assistant India — Voice-First AI Legal Case Workspace

An end-to-end **AI-Powered Voice & Multilingual FIR Assistant** for Indian citizens, supporting **English, Hindi, and Hinglish** across a modern **Bento Case Workspace Web UI** and **WhatsApp Bot** (Meta Cloud API, Twilio, and QR Bridge).

---

## Key Features

- **Dark Indigo-Violet Bento Case Workspace (`/`):**
  - **Voice Note & Transcript:** Real browser microphone recording with live audio waveform visualizer, playback controls, audio file upload, and local offline transcription via **`faster-whisper` (`small` model + Silero VAD)** (or OpenAI Whisper when `OPENAI_API_KEY` is set).
  - **Legal Codes Mapping (IPC & BNS 2023):** Extracts structured FIR fields, maps **IPC & Bharatiya Nyaya Sanhita (BNS) 2023** sections with **Possible Punishments**, match scores, and expandable details.
  - **Nearest Police Station & Directions:** Finds the nearest police station via **Google Maps Places API** or free **OpenStreetMap (Nominatim + Overpass)** fallback, with one-click **Google Maps Directions** links.
  - **Printable Official FIR PDF:** Download formatted FIR drafts (`GET /api/v1/fir/{id}/pdf`).
  - **User ID / Mobile + Password Auth & Privacy:** PBKDF2-salted password accounts (`/api/v1/auth/register`, `/login`), signed bearer tokens, 2-minute exit/inactivity session timeout, and strict per-user FIR isolation (view, download, confirm, or delete only your own cases).
  - **Analytics, My Cases & WhatsApp Simulator:** Case breakdown metrics, case management (`Download PDF` & `Remove`), and an in-browser WhatsApp Bot Simulator.
- **WhatsApp Bot Integration:**
  - **Meta WhatsApp Cloud API** (`GET/POST /webhook/meta`) with native 1-tap **`Send Location`** and quick-reply buttons (**Confirm FIR**, **Online Guide**, **New FIR**).
  - **Twilio WhatsApp Webhook** (`POST /webhook/whatsapp`).
  - **Baileys QR-Scan Bridge** (`whatsapp_bridge/`) for zero-approval local demos.
  - **Online e-FIR Guidance:** Direct step-by-step instructions and links to `digitalpolice.gov.in` and `cybercrime.gov.in` (Helpline **1930**).

---

## Project Structure

```
fir_assistant/
├── app/
│   ├── api/
│   │   ├── endpoints/
│   │   │   ├── auth.py          # User ID/Password & OTP auth
│   │   │   ├── fir.py           # FIR generate, audio-to-FIR, PDF, confirm, delete
│   │   │   ├── health.py        # Liveness / readiness probes
│   │   │   ├── ui.py            # Web UI (/) & Privacy Policy (/privacy)
│   │   │   └── webhook.py       # Meta Cloud API, Twilio, & /webhook/chat
│   │   └── router.py
│   ├── core/
│   │   ├── auth.py              # PBKDF2 hashing & HMAC bearer tokens
│   │   ├── config.py            # Pydantic BaseSettings
│   │   ├── logging.py
│   │   └── rate_limiter.py      # Sliding-window per-IP rate limiting
│   ├── db/
│   │   ├── base.py
│   │   ├── base_class.py
│   │   └── session.py           # Async SQLAlchemy (PostgreSQL / local SQLite)
│   ├── models/                  # Complaint, FIR, Conversation, User
│   ├── schemas/                 # Pydantic request/response schemas
│   ├── services/
│   │   ├── fir_extractor.py     # OpenRouter LLM + Hinglish/English rule-based fallback
│   │   ├── fir_service.py       # Multi-turn WhatsApp chatbot orchestration
│   │   ├── location.py          # Google Maps + OpenStreetMap police station lookup
│   │   ├── pdf_generator.py     # fpdf2 printable FIR draft generator
│   │   ├── speech_to_text.py    # OpenAI Whisper + local faster-whisper (PyAV)
│   │   └── whatsapp.py          # Meta Cloud API, Twilio, & interactive buttons
│   ├── static/
│   │   └── index.html           # Bento Case Workspace Web UI
│   └── main.py
├── alembic/                     # Database migrations
├── tests/                       # 36 unit & integration tests
├── whatsapp_bridge/             # Optional Baileys QR-scan WhatsApp bridge
├── Dockerfile
├── docker-compose.yml
├── render.yaml                  # 1-click Render deployment blueprint
├── Procfile                     # Process file for Railway / Render / PaaS
├── requirements.txt
└── .env.example
```

---

## Quick Start (Local)

```bash
# 1. Clone & install
git clone https://github.com/krishmalhotra1911/fir_assistant.git
cd fir_assistant
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 2. Configure environment
cp .env.example .env
# Optional: set DATABASE_URL=sqlite+aiosqlite:///./fir_local.db for zero-DB local dev

# 3. Start server
uvicorn app.main:app --host 0.0.0.0 --port 8001 --reload
```

Open **http://127.0.0.1:8001** (Web UI) or **http://127.0.0.1:8001/docs** (Swagger API).

---

## Running Tests

```bash
pytest tests/ -v
```

---

## Cloud Deployment (Render / Railway / Docker)

> **Why not Vercel?** Vercel serverless functions have a 250 MB bundle limit and read-only filesystem, which cannot run `faster-whisper` (`ctranslate2` / `onnxruntime`) or persistent WebSocket/Docker workloads. **Render** or **Railway** with the included `Dockerfile` / `render.yaml` is recommended.

### Option 1: Deploy on Render (Recommended — Blueprint Included)
1. Push your repo to GitHub (`git push origin main`).
2. Go to [dashboard.render.com](https://dashboard.render.com) → **New +** → **Blueprint** → select `fir_assistant`.
3. Render automatically reads `render.yaml`, provisions PostgreSQL + the Docker web service, and gives you a live `https://...onrender.com` URL.
4. Set your optional secrets (`OPENROUTER_API_KEY`, `META_ACCESS_TOKEN`, `META_PHONE_NUMBER_ID`) in Render Environment Variables.

### Option 2: Deploy on Railway
1. Go to [railway.app](https://railway.app) → **New Project** → **Deploy from GitHub repo**.
2. Add a **PostgreSQL** service and link `DATABASE_URL`.
3. Railway detects `Dockerfile` / `Procfile` and deploys automatically.

### Option 3: Docker Compose (Self-Hosted)
```bash
docker-compose up --build
```
