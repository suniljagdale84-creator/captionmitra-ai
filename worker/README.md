# CaptionMitra Processing Worker

FastAPI worker for video/audio transcription and subtitle translation.

## Required environment

- `CAPTION_WORKER_SECRET` — shared secret used by the app and worker.
- `OPENAI_API_KEY` — OpenAI API key for Whisper transcription and translation.
- `APP_BASE_URL` — public HTTPS origin of the app (Netlify for this branch); used to call the authenticated upload cleanup endpoint.
- `JOB_DB_PATH` — optional SQLite path, defaults to `/data/jobs.sqlite3`.

The app supplies a short-lived, signed R2 download URL and the private R2 object key. The worker downloads the media, processes it, and asks the app to delete the temporary R2 object. The worker does not need R2 credentials.

## Build and run

```bash
docker build -t captionmitra-worker ./worker
docker run -d --name captionmitra-worker --restart unless-stopped \
  --env-file /opt/captionmitra-worker.env \
  -v /opt/captionmitra-data:/data \
  -p 127.0.0.1:8000:8000 \
  captionmitra-worker
```

Place the service behind an HTTPS reverse proxy. Do not expose port 8000 publicly. The `/health` endpoint is unauthenticated; job endpoints require `X-Worker-Key`.
