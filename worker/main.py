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
from fastapi.responses import FileResponse
from openai import OpenAI
from pydantic import BaseModel, Field

app = FastAPI(title="CaptionMitra Processing Worker")
app.add_middleware(CORSMiddleware, allow_origins=["https://cerulean-tiramisu-4692ba.netlify.app", "https://feature-direct-vps-upload--cerulean-tiramisu-4692ba.netlify.app"], allow_credentials=False, allow_methods=["GET", "POST", "PUT", "OPTIONS"], allow_headers=["Content-Type", "X-Upload-Token"])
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
    conn.execute("""CREATE TABLE IF NOT EXISTS renders (
        id TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        progress INTEGER NOT NULL DEFAULT 0,
        message TEXT NOT NULL,
        error TEXT,
        file_path TEXT,
        download_token_hash TEXT,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL
    )""")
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
            cleanup_expired_renders()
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


class RenderWord(BaseModel):
    start: float = Field(ge=0, le=86400)
    end: float = Field(gt=0, le=86400)
    text: str = Field(max_length=200)


class RenderSegment(BaseModel):
    start: float = Field(ge=0, le=86400)
    end: float = Field(gt=0, le=86400)
    text: str = Field(max_length=2000)
    words: list[RenderWord] = Field(default_factory=list, max_length=3000)
    source_words: list[RenderWord] = Field(default_factory=list, max_length=3000)


class RenderRequest(BaseModel):
    upload_id: str
    segments: list[RenderSegment] = Field(min_length=1, max_length=10000)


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


def build_word_timings(text, start, end):
    import re
    tokens = re.findall(r"\S+", str(text).strip())
    if not tokens or end <= start:
        return []
    weights = [max(1, len(token)) for token in tokens]
    total = sum(weights)
    duration = end - start
    words = []
    cursor = start
    for index, (token, weight) in enumerate(zip(tokens, weights)):
        word_end = end if index == len(tokens) - 1 else cursor + duration * weight / total
        words.append({"start": round(cursor, 3), "end": round(word_end, 3), "text": token})
        cursor = word_end
    return words


def translate_segments(client, segments, language):
    translated = []
    batch_size = 40
    for start in range(0, len(segments), batch_size):
        batch = segments[start:start + batch_size]
        response = client.chat.completions.create(
            model="openai/gpt-oss-120b",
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
            final_text = text or original["text"]
            translated.append({
                "start": original["start"],
                "end": original["end"],
                "text": final_text,
                "words": build_word_timings(
                    final_text, original["start"], original["end"]
                ),
                "source_words": original.get("source_words", []),
            })
    return translated


def process_job(job_id, blob_url, cleanup_blob_url, filename, language, local_path=None, upload_id=None):
    temp_dir = None
    final_status = "failed"
    try:
        api_key = os.getenv("GROQ_API_KEY")
        if not api_key:
            raise RuntimeError("Worker is missing GROQ_API_KEY.")

        client = OpenAI(api_key=api_key, base_url="https://api.groq.com/openai/v1")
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
                    model="whisper-large-v3-turbo",
                    response_format="verbose_json",
                    timestamp_granularities=["word", "segment"],
                )
            offset = index * CHUNK_SECONDS
            transcription_words = getattr(transcription, "words", []) or []
            for segment in getattr(transcription, "segments", []) or []:
                segment_start = float(segment.start) + offset
                segment_end = float(segment.end) + offset
                source_words = []
                for word in transcription_words:
                    word_start = float(word.start)
                    word_end = float(word.end)
                    if word_end > float(segment.start) and word_start < float(segment.end):
                        source_words.append({
                            "start": round(word_start + offset, 3),
                            "end": round(word_end + offset, 3),
                            "text": str(word.word).strip(),
                        })
                all_segments.append({
                    "start": segment_start,
                    "end": segment_end,
                    "text": str(segment.text).strip(),
                    "source_words": source_words,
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



def update_render(render_id, **values):
    allowed = {"status", "progress", "message", "error", "file_path"}
    values = {k: v for k, v in values.items() if k in allowed}
    if not values:
        return
    columns = ", ".join(f"{k}=?" for k in values)
    with lock, db() as conn:
        conn.execute(
            f"UPDATE renders SET {columns} WHERE id=?",
            [*values.values(), render_id],
        )


def ass_timestamp(seconds):
    centiseconds = max(0, int(round(seconds * 100)))
    hours, remainder = divmod(centiseconds, 360000)
    minutes, remainder = divmod(remainder, 6000)
    whole_seconds, fraction = divmod(remainder, 100)
    return f"{hours}:{minutes:02d}:{whole_seconds:02d}.{fraction:02d}"


def ass_escape(value):
    value = str(value).replace("\\", "\\\\")
    value = value.replace("{", "\\{").replace("}", "\\}")
    return value.replace("\r\n", "\n").replace("\r", "\n").replace("\n", r"\N")


def render_video(render_id, upload_id, source_path, segments):
    temp_dir = None
    final_status = "failed"
    output_path = Path(os.getenv("RENDER_DIR", "/data/renders")) / f"{render_id}.mp4"

    try:
        update_render(render_id, status="rendering", progress=5,
                      message="Preparing edited captions")

        temp_dir = Path(tempfile.mkdtemp(prefix="captionmitra-render-"))
        subtitle_path = temp_dir / "captions.ass"

        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=s=x:p=0",
             str(source_path)],
            capture_output=True, text=True, timeout=30, check=True,
        )
        video_width, video_height = map(int, probe.stdout.strip().split("x"))

        lines = [
            "[Script Info]",
            "ScriptType: v4.00+",
            f"PlayResX: {video_width}",
            f"PlayResY: {video_height}",
            "WrapStyle: 0",
            "",
            "[V4+ Styles]",
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
            f"Style: Default,Noto Sans Devanagari,{max(44, min(68, round(video_height * 0.06)))},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,0,1,2,1,2,180,180,42,1",
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        ]

        total = len(segments)
        for index, segment in enumerate(segments):
            start = float(segment["start"])
            end = float(segment["end"])
            raw_text = str(segment["text"]).strip()
            tokens = raw_text.split()
            if end <= start or not tokens:
                continue

            timings = segment.get("words") or []
            valid_timings = (
                len(timings) == len(tokens)
                and all(
                    str(item.get("text", "")).strip() == token
                    and float(item.get("end", 0)) > float(item.get("start", 0))
                    for item, token in zip(timings, tokens)
                )
            )
            if not valid_timings:
                timings = build_word_timings(raw_text, start, end)

            # Whisper word intervals can overlap slightly. Each event draws
            # the complete subtitle line, so overlapping events duplicate
            # glyphs. Preserve word starts while capping each event at the
            # next word start to ensure only one full-line event is visible.
            normalized = []
            for word_index, timing in enumerate(timings):
                word_start = max(start, float(timing["start"]))
                word_end = min(end, float(timing["end"]))
                if word_index + 1 < len(timings):
                    next_start = max(start, float(timings[word_index + 1]["start"]))
                    word_end = min(word_end, next_start)
                if normalized:
                    word_start = max(word_start, normalized[-1][1])
                if word_end <= word_start:
                    continue
                normalized.append((word_start, word_end, word_index))

            for word_start, word_end, word_index in normalized:
                rendered_tokens = []
                for token_index, token in enumerate(tokens):
                    escaped = ass_escape(token)
                    if token_index == word_index:
                        rendered_tokens.append(
                            r"{\\b1\\c&H0000D7FF&}" + escaped +
                            r"{\\b0\\c&H00FFFFFF&}"
                        )
                    else:
                        rendered_tokens.append(escaped)

                highlighted_line = " ".join(rendered_tokens)
                lines.append(
                    f"Dialogue: 0,{ass_timestamp(word_start)},{ass_timestamp(word_end)},Default,,0,0,0,,{highlighted_line}"
                )
            if index % 100 == 0:
                update_render(
                    render_id,
                    progress=10 + int(index / max(total, 1) * 10),
                    message=f"Preparing captions {index + 1} of {total}",
                )

        if len(lines) <= 10:
            raise RuntimeError("No valid caption segments were supplied.")

        subtitle_path.write_text("\ufeff" + "\n".join(lines), encoding="utf-8")
        source = Path(source_path).resolve()
        if not source.is_file() or source.stat().st_size > MAX_BYTES:
            raise RuntimeError("Uploaded video is missing or exceeds the file limit.")

        output_path.parent.mkdir(parents=True, exist_ok=True)
        if output_path.exists():
            raise RuntimeError("Render output already exists.")

        # Escape the temporary subtitle path for FFmpeg's filter syntax.
        filter_path = str(subtitle_path).replace("\\", "\\\\")
        filter_path = filter_path.replace(":", "\\:").replace("'", "\\'")
        update_render(render_id, progress=25, message="Burning captions into video")

        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(source),
            "-vf", f"subtitles='{filter_path}'",
            "-map", "0:v:0", "-map", "0:a?",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            "-pix_fmt", "yuv420p",
            str(output_path),
        ]
        completed = subprocess.run(
            command, capture_output=True, text=True, timeout=3600
        )
        if completed.returncode != 0:
            output_path.unlink(missing_ok=True)
            raise RuntimeError("FFmpeg could not render this video. Please try another MP4 or MOV file.")

        if not output_path.is_file() or output_path.stat().st_size == 0:
            raise RuntimeError("The captioned video output is empty.")

        with lock, db() as conn:
            conn.execute(
                "UPDATE renders SET status=?,progress=100,message=?,file_path=? WHERE id=?",
                ("completed", "Captioned MP4 is ready", str(output_path), render_id),
            )
        final_status = "completed"

    except Exception as error:
        output_path.unlink(missing_ok=True)
        update_render(render_id, status="failed", progress=100,
                      message="Video rendering failed", error=str(error))
    finally:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)
        try:
            Path(source_path).unlink(missing_ok=True)
        except OSError:
            pass
        try:
            with lock, db() as conn:
                conn.execute(
                    "UPDATE uploads SET status=?,file_path=NULL WHERE id=? AND status=?",
                    (final_status, upload_id, "rendering"),
                )
        except Exception:
            pass


def cleanup_expired_renders():
    now = time.time()
    render_dir = Path(os.getenv("RENDER_DIR", "/data/renders")).resolve()
    with lock, db() as conn:
        rows = conn.execute(
            "SELECT id,file_path FROM renders WHERE expires_at<? AND status IN (?,?)",
            (now, "completed", "failed"),
        ).fetchall()
        for row in rows:
            if row["file_path"]:
                try:
                    candidate = Path(row["file_path"]).resolve()
                    if candidate.parent == render_dir and candidate.name == row["id"] + ".mp4":
                        candidate.unlink(missing_ok=True)
                except OSError:
                    pass
            conn.execute("DELETE FROM renders WHERE id=?", (row["id"],))


@app.post("/renders", status_code=202)
def create_render(
    payload: RenderRequest,
    background_tasks: BackgroundTasks,
    x_worker_key: str | None = Header(default=None),
):
    authorize(x_worker_key)

    try:
        upload_uuid = str(uuid.UUID(payload.upload_id))
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid upload ID.")

    for segment in payload.segments:
        if not (float("-inf") < segment.start < float("inf")):
            raise HTTPException(status_code=400, detail="Invalid caption start time.")
        if not (float("-inf") < segment.end < float("inf")) or segment.end <= segment.start:
            raise HTTPException(status_code=400, detail="Invalid caption end time.")

    with lock, db() as conn:
        row = conn.execute("SELECT * FROM uploads WHERE id=?", (upload_uuid,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Uploaded video not found.")
        if row["status"] != "uploaded":
            raise HTTPException(status_code=409, detail="Uploaded video is not available.")
        if row["content_type"] not in ("video/mp4", "video/quicktime"):
            raise HTTPException(status_code=415, detail="Only MP4 and MOV videos can be rendered.")
        source_path = row["file_path"]
        if not source_path:
            raise HTTPException(status_code=404, detail="Uploaded video file is missing.")
        upload_dir = Path(os.getenv("UPLOAD_DIR", "/data/uploads")).resolve()
        resolved = Path(source_path).resolve()
        if resolved.parent != upload_dir or resolved.name != upload_uuid + ".bin":
            raise HTTPException(status_code=400, detail="Uploaded video path is invalid.")
        if not resolved.is_file() or resolved.stat().st_size != row["expected_size"]:
            raise HTTPException(status_code=400, detail="Uploaded video verification failed.")

        changed = conn.execute(
            "UPDATE uploads SET status=? WHERE id=? AND status=?",
            ("rendering", upload_uuid, "uploaded"),
        ).rowcount
        if changed != 1:
            raise HTTPException(status_code=409, detail="Uploaded video is already in use.")

        render_id = str(uuid.uuid4())
        download_token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(download_token.encode()).hexdigest()
        created_at = time.time()
        expires_at = created_at + 3600

        conn.execute(
            """INSERT INTO renders
            (id,status,progress,message,error,file_path,download_token_hash,created_at,expires_at)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (render_id, "queued", 0, "Waiting to render video", None, None,
             token_hash, created_at, expires_at),
        )

    background_tasks.add_task(
        render_video, render_id, upload_uuid, str(resolved),
        [segment.model_dump() for segment in payload.segments],
    )
    return {
        "renderId": render_id,
        "downloadToken": download_token,
        "status": "queued",
    }


@app.get("/renders/{render_id}")
def get_render(render_id: str, x_worker_key: str | None = Header(default=None)):
    authorize(x_worker_key)
    with db() as conn:
        row = conn.execute("SELECT * FROM renders WHERE id=?", (render_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Render job not found.")
    return {
        "renderId": row["id"],
        "status": row["status"],
        "progress": row["progress"],
        "message": row["message"],
        "error": row["error"],
    }


@app.get("/renders/{render_id}/download")
def download_render(render_id: str, token: str):
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    with db() as conn:
        row = conn.execute("SELECT * FROM renders WHERE id=?", (render_id,)).fetchone()
    if row is None or row["expires_at"] < time.time():
        raise HTTPException(status_code=404, detail="Download link has expired.")
    if not secrets.compare_digest(row["download_token_hash"] or "", token_hash):
        raise HTTPException(status_code=403, detail="Invalid download token.")
    if row["status"] != "completed" or not row["file_path"]:
        raise HTTPException(status_code=409, detail="Captioned video is not ready.")
    render_dir = Path(os.getenv("RENDER_DIR", "/data/renders")).resolve()
    output = Path(row["file_path"]).resolve()
    if output.parent != render_dir or output.name != render_id + ".mp4" or not output.is_file():
        raise HTTPException(status_code=404, detail="Rendered video file is unavailable.")
    return FileResponse(
        str(output),
        media_type="video/mp4",
        filename="captionmitra-captioned.mp4",
    )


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
    if not os.getenv("GROQ_API_KEY"):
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
