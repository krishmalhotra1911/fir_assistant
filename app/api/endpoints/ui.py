"""
app/api/endpoints/ui.py
-----------------------
Serves the Citizen & Officer Web UI at GET /.
"""

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse, HTMLResponse

router = APIRouter()

_INDEX_FILE = Path(__file__).resolve().parents[2] / "static" / "index.html"


@router.get("/", include_in_schema=False)
async def web_ui() -> FileResponse:
    return FileResponse(_INDEX_FILE, media_type="text/html")


@router.get("/privacy", include_in_schema=False)
async def privacy_policy() -> HTMLResponse:
    return HTMLResponse(
        "<html><body><h1>FIR Assistant Privacy Policy</h1>"
        "<p>Complaint details submitted via WhatsApp or Web UI are used solely "
        "to generate structured FIR drafts for citizen assistance.</p></body></html>"
    )
