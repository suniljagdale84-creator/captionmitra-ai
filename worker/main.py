import json
import os
import sqlite3
import subprocess
import tempfile
import uuid
from pathlib import Path
from contextlib import contextmanager
from threading import Lock

import requests
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException
from openai import OpenAI
from pydantic import BaseModel, Field

app = FastAPI(title="CaptionMitra Processing Worker")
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
    conn.commit()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


class JobRequest(BaseModel):
    blob_url: str
    filename: str = Field(min_length=1, max_length=255)
    language: str = Field(pattern="^(Hindi|Marathi|Hinglish|English)$")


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


def process_job(job_id, blob_url, filename, language):
    temp_dir = None
    try:
        api_key = os.getenv("OPENAI_API_KEY")
        blob_token = os.getenv("BLOB_READ_WRITE_TOKEN")
        if not api_key or not blob_token:
            raise RuntimeError("Worker is missing OPENAI_API_KEY or BLOB_READ_WRITE_TOKEN.")

        client = OpenAI(api_key=api_key)
        temp_dir = tempfile.mkdtemp(prefix="captionmitra-")
        source = Path(temp_dir) / Path(filename).name
        headers = {"Authorization": f"Bearer {blob_token}"}
        update_job(job_id, status="downloading", progress=5, message="Downloading uploaded file")

        with requests.get(blob_url, headers=headers, stream=True, timeout=(30, 300)) as response:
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
    except Exception as error:
        update_job(job_id, status="failed", progress=100, message="Processing failed", error=str(error))
    finally:
        if temp_dir:
            import shutil
            shutil.rmtree(temp_dir, ignore_errors=True)
        app_base_url = os.getenv("APP_BASE_URL", "").rstrip("/")
        worker_secret = os.getenv("CAPTION_WORKER_SECRET")
        if app_base_url and worker_secret:
            try:
                requests.post(
                    f"{app_base_url}/api/captions/cleanup",
                    json={"blobUrl": blob_url},
                    headers={"X-Worker-Key": worker_secret},
                    timeout=20,
                )
            except requests.RequestException:
                pass


def authorize(provided):
    expected = os.getenv("CAPTION_WORKER_SECRET")
    if not expected or provided != expected:
        raise HTTPException(status_code=401, detail="Unauthorized")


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
    if not os.getenv("BLOB_READ_WRITE_TOKEN") or not os.getenv("OPENAI_API_KEY"):
        raise HTTPException(status_code=503, detail="Worker environment is incomplete.")
    job_id = str(uuid.uuid4())
    with lock, db() as conn:
        conn.execute(
            "INSERT INTO jobs (id,status,progress,message,blob_url) VALUES (?,?,?,?,?)",
            (job_id, "queued", 0, "Waiting to start", payload.blob_url),
        )
        conn.commit()
    background_tasks.add_task(
        process_job, job_id, payload.blob_url, payload.filename, payload.language
    )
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
