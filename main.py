import asyncio
import json
import os
import sys
import io
import zipfile
import time
from collections import defaultdict
from functools import wraps
import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from dotenv import load_dotenv
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

# When running as a PyInstaller bundle, resolve paths to bundled data
if getattr(sys, '_MEIPASS', None):
    os.chdir(sys._MEIPASS)
    if sys._MEIPASS not in sys.path:
        sys.path.insert(0, sys._MEIPASS)

load_dotenv()
load_dotenv(".local.env", override=True)

from reader import fetch_article, fetch_article_metadata
from tts import (
    generate_audio, hash_url, is_cached, is_model_installed, download_model, KOKORO_SIZE_MB,
    are_packages_installed, install_packages, PACKAGES_SIZE_MB,
)

# Rate limiter setup
limiter = Limiter(key_func=get_remote_address)
app = FastAPI(title="Distillery")
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# CORS for Chrome extension communication
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["POST", "GET", "OPTIONS"],
    allow_headers=["Content-Type"],
)

# Chrome Private Network Access: extensions fetching localhost must receive this
# header on preflight responses, otherwise Chrome blocks the request silently.
@app.middleware("http")
async def private_network_access(request: Request, call_next):
    response = await call_next(request)
    if request.method == "OPTIONS":
        response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response

app.mount("/static", StaticFiles(directory="static"), name="static")

# Simple in-memory rate limiting for TTS (per IP)
# Stores: ip -> list of timestamps
tts_request_log = defaultdict(list)
TTS_RATE_LIMIT = 100  # requests
TTS_RATE_WINDOW = 3600  # 1 hour in seconds

# Progress queues keyed by url_hash
tts_progress: dict[str, asyncio.Queue] = {}


class FetchRequest(BaseModel):
    url: str


class SummarizeRequest(BaseModel):
    text: str


class TTSRequest(BaseModel):
    text: str
    url_hash: str


class ModelRequest(BaseModel):
    model: str


class ApiKeyRequest(BaseModel):
    api_key: str


@app.get("/")
async def index():
    return FileResponse("static/index.html")


@app.get("/health")
async def health():
    return {"status": "ok", "version": "1.0.0"}


@app.get("/extension-download")
async def extension_download():
    # Resolve extension directory path for both dev and PyInstaller bundle
    if getattr(sys, '_MEIPASS', None):
        ext_dir = os.path.join(sys._MEIPASS, "extension")
    else:
        ext_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "extension")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, files in os.walk(ext_dir):
            for file in files:
                filepath = os.path.join(root, file)
                arcname = os.path.relpath(filepath, ext_dir)
                zf.write(filepath, arcname)
    buf.seek(0)
    return StreamingResponse(buf, media_type="application/zip", headers={
        "Content-Disposition": "attachment; filename=distillery-extension.zip"
    })


@app.get("/models")
async def list_models():
    """
    Fetch models from OpenRouter using a demo/fallback approach.
    Client will provide their own API key for actual usage.
    """
    # Use environment key if available (for server admin), otherwise return popular models
    api_key = os.getenv("OPENROUTER_API_KEY")
    
    if api_key:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                "https://openrouter.ai/api/v1/models",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=10,
            )
        if resp.status_code == 200:
            data = resp.json()
            models = sorted(
                [{"id": m["id"], "name": m.get("name", m["id"])} for m in data.get("data", [])],
                key=lambda m: m["name"].lower(),
            )
            return {"models": models, "source": "openrouter"}
    
    # Fallback: return popular free/cheap models
    fallback_models = [
        {"id": "google/gemini-2.0-flash-001", "name": "Google Gemini 2.0 Flash (Free)"},
        {"id": "meta-llama/llama-3.1-8b-instruct", "name": "Meta Llama 3.1 8B (Cheap)"},
        {"id": "mistralai/mistral-7b-instruct", "name": "Mistral 7B Instruct (Cheap)"},
    ]
    return {"models": fallback_models, "source": "fallback"}


@app.post("/settings/model")
async def set_model(req: ModelRequest):
    """
    DEPRECATED: Model selection now happens client-side.
    This endpoint kept for backward compatibility but does nothing server-side.
    """
    return {"message": "Model selection is now client-side. Set it in the browser.", "model": req.model}


@app.get("/settings/api-key")
async def get_api_key():
    """
    DEPRECATED: API keys are now stored client-side only.
    Returns empty to indicate no server-side key storage.
    """
    return {"api_key": "", "has_key": False, "message": "API keys are now stored client-side only"}


@app.post("/settings/api-key")
async def set_api_key(req: ApiKeyRequest):
    """
    DEPRECATED: API keys are now stored client-side only.
    Client should store in localStorage and use directly with OpenRouter.
    """
    raise HTTPException(
        status_code=410, 
        detail="Server-side API key storage is deprecated. Store your key in browser localStorage and call OpenRouter directly from the client."
    )


@app.post("/settings/refresh-api-key")
async def refresh_api_key():
    """DEPRECATED: No longer needed with client-side API calls."""
    return {"success": True, "message": "Client-side API usage - no server refresh needed"}


@app.post("/queue")
async def queue(req: FetchRequest):
    """Fetch article metadata for the reading list (title, author, date only — lightweight)."""
    loop = asyncio.get_event_loop()
    try:
        article = await loop.run_in_executor(None, fetch_article_metadata, req.url)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Unexpected error fetching metadata: {e}")

    return {
        "title": article.title,
        "author": article.author,
        "date": article.date,
        "url": req.url,
    }


@app.post("/fetch")
async def fetch(req: FetchRequest):
    loop = asyncio.get_event_loop()
    try:
        article = await loop.run_in_executor(None, fetch_article, req.url)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Unexpected error fetching article: {e}")

    return {
        "title": article.title,
        "author": article.author,
        "date": article.date,
        "text": article.text,
        "word_count": article.word_count,
    }


@app.post("/summarize")
@limiter.limit("10/minute")
async def summarize(req: SummarizeRequest, request: Request):
    """
    DEPRECATED: Summarization now happens client-side.
    This endpoint is rate-limited and returns an error directing users to the new flow.
    """
    raise HTTPException(
        status_code=410,
        detail="Server-side summarization is deprecated. The client now calls OpenRouter directly using your API key. Please update your app or use the web interface."
    )


def check_tts_rate_limit(client_ip: str) -> bool:
    """Check if client has exceeded TTS rate limit."""
    now = time.time()
    # Clean old entries outside the window
    tts_request_log[client_ip] = [
        ts for ts in tts_request_log[client_ip] 
        if now - ts < TTS_RATE_WINDOW
    ]
    # Check limit
    if len(tts_request_log[client_ip]) >= TTS_RATE_LIMIT:
        return False
    # Log this request
    tts_request_log[client_ip].append(now)
    return True


# Progress queues keyed by "model-download"
model_download_progress: dict[str, asyncio.Queue] = {}


@app.get("/tts/model-status")
async def tts_model_status():
    """Check if Kokoro TTS model weights and packages are installed."""
    loop = asyncio.get_event_loop()
    packages_ok, model_ok = await asyncio.gather(
        loop.run_in_executor(None, are_packages_installed),
        loop.run_in_executor(None, is_model_installed),
    )
    return {
        "packages_installed": packages_ok,
        "packages_size_mb": PACKAGES_SIZE_MB,
        "installed": model_ok,
        "size_mb": KOKORO_SIZE_MB,
    }


# Progress queue for package installation
pkg_install_progress: dict[str, asyncio.Queue] = {}


async def _stream_task_progress(task, queue: asyncio.Queue, finish_event: dict | None = None):
    """Yield SSE lines for a run_in_executor task that reports via a queue.

    Polls instead of blocking forever so a crashed install/download surfaces its
    exception to the browser immediately rather than after a long timeout.
    """
    while True:
        try:
            item = await asyncio.wait_for(queue.get(), timeout=1.0)
        except asyncio.TimeoutError:
            if not task.done():
                continue
            exc = task.exception()
            if exc:
                yield f"data: {json.dumps({'error': str(exc)})}\n\n"
            elif finish_event is not None:
                yield f"data: {json.dumps(finish_event)}\n\n"
            break
        yield f"data: {json.dumps(item)}\n\n"
        if item.get("pct", 0) >= 100:
            break


@app.post("/tts/install-packages")
async def tts_install_packages():
    """Install TTS engine packages (torch, kokoro, spacy, etc.). Streams SSE progress."""
    if pkg_install_progress.get("active") is not None:
        raise HTTPException(status_code=409, detail="TTS engine installation is already running.")

    queue: asyncio.Queue = asyncio.Queue()
    pkg_install_progress["active"] = queue

    loop = asyncio.get_event_loop()

    def progress_cb(message: str, pct: int):
        loop.call_soon_threadsafe(queue.put_nowait, {"message": message, "pct": pct})

    async def event_stream():
        install_task = loop.run_in_executor(None, install_packages, progress_cb)
        try:
            async for line in _stream_task_progress(install_task, queue):
                yield line
        finally:
            pkg_install_progress.pop("active", None)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/tts/download-model")
async def tts_download_model():
    """Download Kokoro TTS model weights. Streams SSE progress events."""
    if model_download_progress.get("active") is not None:
        raise HTTPException(status_code=409, detail="Voice model download is already running.")

    loop = asyncio.get_event_loop()
    packages_installed = await loop.run_in_executor(None, are_packages_installed)
    if not packages_installed:
        raise HTTPException(
            status_code=412,
            detail="TTS engine not installed. Install it first, then download the voice model.",
        )

    queue: asyncio.Queue = asyncio.Queue()
    model_download_progress["active"] = queue

    def progress_cb(downloaded_mb: float, total_mb: float):
        pct = round((downloaded_mb / total_mb) * 100) if total_mb else 0
        loop.call_soon_threadsafe(queue.put_nowait, {
            "downloaded_mb": round(downloaded_mb, 1),
            "total_mb": round(total_mb, 1),
            "pct": pct,
        })

    async def event_stream():
        download_task = loop.run_in_executor(None, download_model, progress_cb)
        finish_event = {
            "downloaded_mb": KOKORO_SIZE_MB,
            "total_mb": KOKORO_SIZE_MB,
            "pct": 100,
        }
        try:
            async for line in _stream_task_progress(download_task, queue, finish_event):
                yield line
        finally:
            model_download_progress.pop("active", None)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/tts/progress/{url_hash}")
async def tts_progress_sse(url_hash: str):
    """SSE stream of TTS generation progress for a given url_hash."""
    queue: asyncio.Queue = asyncio.Queue()
    tts_progress[url_hash] = queue

    async def event_stream():
        try:
            while True:
                item = await asyncio.wait_for(queue.get(), timeout=120)
                if item is None:
                    break
                done, total = item
                pct = round((done / total) * 100) if total else 100
                yield f"data: {json.dumps({'done': done, 'total': total, 'pct': pct})}\n\n"
                if done >= total:
                    break
        except asyncio.TimeoutError:
            pass
        finally:
            tts_progress.pop(url_hash, None)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/tts")
@limiter.limit("60/minute")
async def tts(req: TTSRequest, request: Request):
    """
    Generate TTS audio with rate limiting.
    Limited to 60 requests per minute per IP, max 100 articles per hour.
    Model must be explicitly downloaded by user first.
    """
    if not req.text or not req.text.strip():
        raise HTTPException(status_code=400, detail="Text is required.")

    # The TTS engine is an optional install — give an actionable error if absent
    loop = asyncio.get_event_loop()
    packages_installed = await loop.run_in_executor(None, are_packages_installed)
    if not packages_installed:
        raise HTTPException(
            status_code=412,
            detail="TTS engine not installed. Click Listen to install it, or run: pip install -r requirements-tts.txt",
        )

    # Ensure model is installed (prevents accidental auto-download)
    model_installed = await loop.run_in_executor(None, is_model_installed)
    if not model_installed:
        raise HTTPException(
            status_code=412,
            detail="TTS model not installed. Please download it first via the web interface."
        )

    # Additional per-IP rate limiting
    client_ip = get_remote_address(request)
    if not check_tts_rate_limit(client_ip):
        raise HTTPException(
            status_code=429,
            detail=f"TTS rate limit exceeded. Maximum {TTS_RATE_LIMIT} articles per hour. Please try again later."
        )

    url_hash = req.url_hash or hash_url(req.text[:200])

    def progress_cb(done: int, total: int):
        queue = tts_progress.get(url_hash)
        if queue:
            loop.call_soon_threadsafe(queue.put_nowait, (done, total))

    try:
        audio_path = await loop.run_in_executor(
            None, generate_audio, req.text, url_hash, progress_cb
        )
    except ImportError as e:
        raise HTTPException(
            status_code=412,
            detail=f"TTS engine is incomplete ({e}). Reinstall it from the Listen prompt.",
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"TTS generation failed: {e}")
    finally:
        queue = tts_progress.pop(url_hash, None)
        if queue:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    return FileResponse(audio_path, media_type="audio/mpeg", filename=f"{url_hash}.mp3")
