import hashlib
import json
import os
import secrets
import shutil
import time
import sqlite3
import subprocess
import tempfile
import uuid
from pathlib import Path
from contextlib import contextmanager
from threading import Lock, Thread

import requests
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from openai import OpenAI
from pydantic import BaseModel, Field

app = FastAPI(title="CaptionMitra Processing Worker")
app.add_middleware(CORSMiddleware, allow_origins=["https://cerulean-tiramisu-4692ba.netlify.app"], allow_credentials=False, allow_methods=["GET", "POST", "PUT", "OPTIONS"], allow_headers=["Content-Type", "X-Upload-Token"])
DB_PATH = os.getenv("JOB_DB_PATH", "/data/jobs.sqlite3")
MAX_BYTES = 200 * 1024 * 1024
CHUNK_SECONDS = 600
lock = Lock()


@contextmanager
def db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY, status TEXT NOT NULL, progress INTEGER NOT NULL,
        message TEXT NOT NULL, result TEXT, error TEXT, blob_url TEXT NOT NULL
    )""")
    conn.execute("CREATE TABLE IF NOT EXISTS uploads (id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, filename TEXT NOT NULL, content_type TEXT NOT NULL, expected_size INTEGER NOT NULL, status TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL, file_path TEXT)")
    job_columns = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()}
    if "upload_id" not in job_columns:
        conn.execute("ALTER TABLE jobs ADD COLUMN upload_id TEXT")
    conn.commit()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def recover_interrupted_jobs():
    active = ("queued", "downloading", "extracting", "transcribing", "translating")
    with lock, db() as conn:
        conn.execute("UPDATE jobs SET status=?, progress=?, message=?, error=? WHERE status IN (?,?,?,?,?)", ("failed", 100, "Worker restarted before processing finished.", "Processing was interrupted by a worker restart.", *active))
        rows = conn.execute("SELECT u.id,u.file_path,j.status AS job_status FROM uploads u LEFT JOIN jobs j ON j.upload_id=u.id WHERE u.status=?", ("processing",)).fetchall()
        upload_dir = Path(os.getenv("UPLOAD_DIR", "/data/uploads")).resolve()
        for row in rows:
            file_path = row["file_path"]
            if file_path:
                try:
                    candidate = Path(file_path).resolve()
                    if candidate.parent == upload_dir and candidate.name == row["id"] + ".bin":
                        candidate.unlink(missing_ok=True)
                        file_path = None
                except (OSError, ValueError):
                    pass
            final_status = "completed" if row["job_status"] == "completed" else "failed"
            conn.execute("UPDATE uploads SET status=?,file_path=? WHERE id=? AND status=?", (final_status, file_path, row["id"], "processing"))
    return len(rows)


def cleanup_expired_uploads():
    now = time.time()
    old_upload_cutoff = now - 1800
    with lock, db() as conn:
        rows = conn.execute(
            "SELECT id,status,file_path FROM uploads WHERE (status=? AND expires_at<?) OR (status IN (?,?,?) AND created_at<?)",
            ("issued", now, "uploaded", "failed", "completed", old_upload_cutoff),
        ).fetchall()
        removed = 0
        for row in rows:
            if row["file_path"]:
                try:
                    upload_dir = Path(os.getenv("UPLOAD_DIR", "/data/uploads")).resolve()
                    file_path = Path(row["file_path"]).resolve()
                    if file_path.parent != upload_dir or file_path.name != row["id"] + ".bin":
                        continue
                    file_path.unlink(missing_ok=True)
                except (OSError, ValueError):
                    continue
            conn.execute(
                "DELETE FROM uploads WHERE id=? AND status=?",
                (row["id"], row["status"]),
            )
            removed += 1
    return removed


def upload_cleanup_loop():
    while True:
        try:
            cleanup_expired_uploads()
        except Exception:
            pass
        time.sleep(300)


@app.on_event("startup")
def start_upload_cleanup():
    recover_interrupted_jobs()
    Thread(target=upload_cleanup_loop, daemon=True).start()


class JobRequest(BaseModel):
    blob_url: str | None = None
    cleanup_blob_url: str | None = None
    upload_id: str | None = None
    filename: str = Field(min_length=1, max_length=255)
    language: str = Field(pattern="^(Hindi|Marathi|Hinglish|English)$")


class UploadTicketRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    content_type: str = Field(min_length=1, max_length=100)
    expected_size: int = Field(gt=0, le=MAX_BYTES)


def update_job(job_id, **values):
    allowed = {"status", "progress", "message", "result", "error"}
    values = {key: value for key, value in values.items() if key in allowed}
    if not values:
        return
    columns = ", ".join(f"{key}=?" for key in values)
    with lock, db() as conn:
        conn.execute(
            f"UPDATE jobs SET {columns} WHERE id=?",
            [*values.values(), job_id],
        )
        conn.commit()


def translate_segments(client, segments, language):
    translated = []
    batch_size = 40
    for start in range(0, len(segments), batch_size):
        batch = segments[start:start + batch_size]
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            response_format={"type": "json_object"},
            messages=[
                {
                    "role": "system",
                    "content": (
                        f"Translate each subtitle segment into {language}. "
                        "Keep meaning natural and concise. Return JSON only as "
                        '{"segments":[{"text":"..."}]}. Preserve exactly one '
                        "output item per input item and do not merge segments."
                    ),
                },
                {"role": "user", "content": json.dumps(
                    [{"text": item["text"]} for item in batch],
                    ensure_ascii=False,
                )},
            ],
        )
        payload = json.loads(response.choices[0].message.content or "{}")
        items = payload.get("segments", [])
        for index, original in enumerate(batch):
            text = items[index].get("text") if index < len(items) else None
            translated.append({
                "start": original["start"],
                "end": original["end"],
                "text": text or original["text"],
            })
    return translated


def process_job(job_id, blob_url, cleanup_blob_url, filename, language, local_path=None, upload_id=None):
    temp_dir = None
    final_status = "failed"
    try:
        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("Worker is missing OPENAI_API_KEY.")

        client = OpenAI(api_key=api_key)
        temp_dir = tempfile.mkdtemp(prefix="captionmitra-")
        source = Path(local_path) if local_path else Path(temp_dir) / Path(filename).name
        if local_path:
            if not source.is_file():
                raise RuntimeError("Uploaded file is missing from VPS storage.")
            if source.stat().st_size > MAX_BYTES:
                raise RuntimeError("Uploaded file exceeds the 200 MB limit.")
            update_job(job_id, status="downloading", progress=5, message="Preparing uploaded file")
        else:
            update_job(job_id, status="downloading", progress=5, message="Downloading uploaded file")
            with requests.get(blob_url, stream=True, timeout=(30, 300)) as response:
                response.raise_for_status()
                content_length = int(response.headers.get("content-length", "0"))
                if content_length > MAX_BYTES:
                    raise RuntimeError("Uploaded file exceeds the 200 MB limit.")
                total = 0
                with source.open("wb") as output:
                    for part in response.iter_content(chunk_size=1024 * 1024):
                        if not part:
                            continue
                        total += len(part)
                        if total > MAX_BYTES:
                            raise RuntimeError("Uploaded file exceeds the 200 MB limit.")
                        output.write(part)

        update_job(job_id, status="extracting", progress=15, message="Extracting and splitting audio")
        pattern = str(Path(temp_dir) / "chunk_%04d.mp3")
        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(source), "-vn", "-ac", "1", "-ar", "16000",
            "-b:a", "48k", "-f", "segment", "-segment_time",
            str(CHUNK_SECONDS), "-reset_timestamps", "1", pattern,
        ]
        completed = subprocess.run(command, capture_output=True, text=True, timeout=1800)
        if completed.returncode != 0:
            raise RuntimeError("Could not read this media file. Please try MP4, MOV, MP3 or WAV.")

        chunks = sorted(Path(temp_dir).glob("chunk_*.mp3"))
        if not chunks:
            raise RuntimeError("No audio track or speech could be found in this file.")

        all_segments = []
        for index, chunk in enumerate(chunks):
            update_job(
                job_id, status="transcribing",
                progress=min(75, 20 + int((index / len(chunks)) * 50)),
                message=f"Transcribing audio part {index + 1} of {len(chunks)}",
            )
            with chunk.open("rb") as audio:
                transcription = client.audio.transcriptions.create(
                    file=audio,
                    model="whisper-1",
                    response_format="verbose_json",
                    timestamp_granularities=["segment"],
                )
            offset = index * CHUNK_SECONDS
            for segment in getattr(transcription, "segments", []) or []:
                all_segments.append({
                    "start": float(segment.start) + offset,
                    "end": float(segment.end) + offset,
                    "text": str(segment.text).strip(),
                })

        if not all_segments:
            raise RuntimeError("No speech segments were detected in this file.")

        update_job(job_id, status="translating", progress=80, message="Translating subtitles")
        translated = translate_segments(client, all_segments, language)
        update_job(
            job_id, status="completed", progress=100,
            message="Captions are ready",
            result=json.dumps({"segments": translated}, ensure_ascii=False),
        )
        final_status = "completed"
    except Exception as error:
        update_job(job_id, status="failed", progress=100, message="Processing failed", error=str(error))
    finally:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)
        if local_path:
            try:
                Path(local_path).unlink(missing_ok=True)
            except OSError:
                pass
        if upload_id:
            try:
                with lock, db() as conn:
                    conn.execute(
                        "UPDATE uploads SET status=?,file_path=NULL WHERE id=?",
                        (final_status, upload_id),
                    )
            except Exception:
                pass
        app_base_url = os.getenv("APP_BASE_URL", "").rstrip("/")
        worker_secret = os.getenv("CAPTION_WORKER_SECRET")
        if cleanup_blob_url and app_base_url and worker_secret:
            try:
                requests.post(
                    f"{app_base_url}/api/captions/cleanup",
                    json={"blobUrl": cleanup_blob_url},
                    headers={"X-Worker-Key": worker_secret},
                    timeout=20,
                )
            except requests.RequestException:
                pass


def authorize(provided):
    expected = os.getenv("CAPTION_WORKER_SECRET")
    if not expected or provided != expected:
        raise HTTPException(status_code=401, detail="Unauthorized")


@app.post("/uploads/tickets", status_code=201)
def create_upload_ticket(
    payload: UploadTicketRequest,
    x_worker_key: str | None = Header(default=None),
):
    authorize(x_worker_key)
    allowed_extensions = {
        "video/mp4": {".mp4"},
        "video/quicktime": {".mov"},
        "audio/mpeg": {".mp3"},
        "audio/wav": {".wav"},
        "audio/x-wav": {".wav"},
    }
    extension = Path(payload.filename).suffix.lower()
    if extension not in allowed_extensions.get(payload.content_type.lower(), set()):
        raise HTTPException(status_code=400, detail="Unsupported file type.")
    upload_id = str(uuid.uuid4())
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    created_at = time.time()
    expires_at = created_at + 600
    with lock, db() as conn:
        conn.execute(
            "INSERT INTO uploads (id,token_hash,filename,content_type,expected_size,status,created_at,expires_at,file_path) VALUES (?,?,?,?,?,?,?,?,?)",
            (upload_id, token_hash, payload.filename, payload.content_type.lower(), payload.expected_size, "issued", created_at, expires_at, None),
        )
    return {"uploadId": upload_id, "uploadToken": token, "expiresAt": expires_at}


@app.put("/uploads/{upload_id}")
async def receive_upload(
    upload_id: str,
    request: Request,
    x_upload_token: str | None = Header(default=None),
):
    if not x_upload_token:
        raise HTTPException(status_code=401, detail="Upload token required.")
    token_hash = hashlib.sha256(x_upload_token.encode()).hexdigest()
    with lock, db() as conn:
        row = conn.execute("SELECT * FROM uploads WHERE id=?", (upload_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Upload ticket not found.")
        if not secrets.compare_digest(row["token_hash"], token_hash):
            raise HTTPException(status_code=401, detail="Invalid upload token.")
        if row["status"] != "issued" or row["expires_at"] < time.time():
            raise HTTPException(status_code=409, detail="Upload ticket expired or already used.")
        changed = conn.execute(
            "UPDATE uploads SET status=? WHERE id=? AND status=? AND expires_at>?",
            ("uploading", upload_id, "issued", time.time()),
        ).rowcount
        if changed != 1:
            raise HTTPException(status_code=409, detail="Upload ticket unavailable.")
        expected_size = row["expected_size"]
        expected_content_type = row["content_type"]
    upload_dir = Path(os.getenv("UPLOAD_DIR", "/data/uploads"))
    upload_path = upload_dir / (upload_id + ".bin")
    received = 0
    try:
        request_content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if request_content_type != expected_content_type:
            raise HTTPException(status_code=415, detail="Content type does not match upload ticket.")
        upload_dir.mkdir(parents=True, exist_ok=True)
        with upload_path.open("xb") as output:
            async for chunk in request.stream():
                if not chunk:
                    continue
                received += len(chunk)
                if received > expected_size or received > MAX_BYTES:
                    raise HTTPException(status_code=413, detail="Upload exceeds allowed size.")
                output.write(chunk)
        if received != expected_size:
            raise HTTPException(status_code=400, detail="Uploaded file size does not match ticket.")
        with lock, db() as conn:
            conn.execute(
                "UPDATE uploads SET status=?,file_path=? WHERE id=? AND status=?",
                ("uploaded", str(upload_path), upload_id, "uploading"),
            )
    except Exception:
        try:
            upload_path.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            with lock, db() as conn:
                conn.execute(
                    "UPDATE uploads SET status=?,file_path=NULL WHERE id=? AND status=?",
                    ("failed", upload_id, "uploading"),
                )
        except Exception:
            pass
        raise
    return {"uploadId": upload_id, "status": "uploaded", "size": received}


@app.get("/health")
def health():
    return {"ok": True, "service": "captionmitra-worker"}


@app.post("/jobs", status_code=202)
def create_job(
    payload: JobRequest,
    background_tasks: BackgroundTasks,
    x_worker_key: str | None = Header(default=None),
):
    authorize(x_worker_key)
    if not os.getenv("OPENAI_API_KEY"):
        raise HTTPException(status_code=503, detail="Worker environment is incomplete.")

    has_upload_id = bool(payload.upload_id)
    has_blob_url = bool(payload.blob_url)
    if has_upload_id == has_blob_url:
        raise HTTPException(status_code=400, detail="Provide exactly one of upload_id or blob_url.")
    if has_blob_url and not payload.cleanup_blob_url:
        raise HTTPException(status_code=400, detail="cleanup_blob_url is required for URL uploads.")

    local_path = None
    if has_upload_id:
        with lock, db() as conn:
            row = conn.execute("SELECT * FROM uploads WHERE id=?", (payload.upload_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Upload not found.")
            if row["status"] != "uploaded":
                raise HTTPException(status_code=409, detail="Upload is not available for processing.")
            if row["filename"] != payload.filename:
                raise HTTPException(status_code=400, detail="Filename does not match uploaded file.")
            local_path = row["file_path"]
            if not local_path:
                raise HTTPException(status_code=404, detail="Uploaded file is missing.")
            upload_dir = Path(os.getenv("UPLOAD_DIR", "/data/uploads")).resolve()
            resolved_path = Path(local_path).resolve()
            if resolved_path.parent != upload_dir or resolved_path.name != payload.upload_id + ".bin":
                raise HTTPException(status_code=400, detail="Uploaded file path is invalid.")
            local_path = str(resolved_path)
            if not Path(local_path).is_file():
                raise HTTPException(status_code=404, detail="Uploaded file is missing.")
            if Path(local_path).stat().st_size != row["expected_size"]:
                raise HTTPException(status_code=400, detail="Uploaded file size verification failed.")
            changed = conn.execute(
                "UPDATE uploads SET status=? WHERE id=? AND status=?",
                ("processing", payload.upload_id, "uploaded"),
            ).rowcount
            if changed != 1:
                raise HTTPException(status_code=409, detail="Upload is already in use.")

    job_id = str(uuid.uuid4())
    try:
        with lock, db() as conn:
            conn.execute(
                "INSERT INTO jobs (id,status,progress,message,blob_url,upload_id) VALUES (?,?,?,?,?,?)",
                (job_id, "queued", 0, "Waiting to start", payload.cleanup_blob_url or "", payload.upload_id),
            )
        background_tasks.add_task(
            process_job, job_id, payload.blob_url, payload.cleanup_blob_url,
            payload.filename, payload.language, local_path, payload.upload_id
        )
    except Exception:
        if has_upload_id:
            with lock, db() as conn:
                conn.execute(
                    "UPDATE uploads SET status=? WHERE id=? AND status=?",
                    ("uploaded", payload.upload_id, "processing"),
                )
        raise

    return {"jobId": job_id, "status": "queued"}


@app.get("/jobs/{job_id}")
def get_job(job_id: str, x_worker_key: str | None = Header(default=None)):
    authorize(x_worker_key)
    with db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    result = json.loads(row["result"]) if row["result"] else None
    return {
        "jobId": row["id"], "status": row["status"],
        "progress": row["progress"], "message": row["message"],
        "result": result, "error": row["error"], "blobUrl": row["blob_url"],
    }
