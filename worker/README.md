# CaptionMitra processing worker

This service is intended to run on the user's own Ubuntu VPS, not inside a Vercel Function. It downloads private Blob media, uses FFmpeg to extract mono audio and split it into 10-minute MP3 chunks, transcribes each chunk with Whisper timestamps, translates the subtitle segments, and exposes job status for polling.

## Required environment variables

- `CAPTION_WORKER_SECRET`: long random secret shared only with the Vercel app.
- `OPENAI_API_KEY`: OpenAI API key.
- The worker does **not** need `BLOB_READ_WRITE_TOKEN`. Vercel creates a temporary, GET-only signed URL for each uploaded file; it expires after 24 hours.
- `APP_BASE_URL`: the HTTPS base URL of the CaptionMitra Vercel app; the worker calls its authenticated cleanup endpoint when a job finishes.
- `JOB_DB_PATH`: optional SQLite path; Docker defaults to `/data/jobs.sqlite3`.

## Run with Docker

Build with `docker build -t captionmitra-worker ./worker` and run with a persistent volume mounted at `/data`. Publish port 8000 behind HTTPS and a reverse proxy. Do not expose the service without setting `CAPTION_WORKER_SECRET`.

The worker is not deployed by this repository change. It must be configured on a VPS and tested before enabling large-file processing in production.
