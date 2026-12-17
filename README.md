# CaptionMitra AI

AI-assisted video transcription and subtitle translation for Hindi, Marathi, Hinglish and English.

## Netlify + Cloudflare R2 deployment

This branch replaces Vercel Blob with private Cloudflare R2 object storage. The browser uploads directly to R2 using a short-lived signed URL. Netlify API routes verify Cloudflare Turnstile, issue upload/download URLs and communicate with the existing VPS worker.

### Netlify environment variables

Set these for the Netlify deploy context:

- `SITE_KEY` — Cloudflare Turnstile site key (public site key).
- `TURNSTILE_SECRET_KEY` — Turnstile secret key.
- `R2_ACCOUNT_ID` — Cloudflare account ID.
- `R2_ACCESS_KEY_ID` — R2 S3 API access key ID.
- `R2_SECRET_ACCESS_KEY` — R2 S3 API secret access key.
- `R2_BUCKET_NAME` — private R2 bucket name.
- `CAPTION_WORKER_URL` — HTTPS base URL of the VPS worker.
- `CAPTION_WORKER_SECRET` — same fresh worker shared secret configured on the VPS.

Do not add R2 credentials to client-side variables or commit them to Git.

### R2 bucket CORS

Configure the bucket CORS policy to allow the Netlify site origin(s) to upload with a signed PUT request. Example (replace origins with the exact Netlify production and deploy-preview origins):

```json
[
  {
    "AllowedOrigins": [
      "https://YOUR-SITE.netlify.app",
      "https://YOUR-DEPLOY-PREVIEW.netlify.app"
    ],
    "AllowedMethods": ["PUT", "HEAD", "GET"],
    "AllowedHeaders": ["Content-Type"],
    "ExposeHeaders": ["ETag"],
    "MaxAgeSeconds": 3600
  }
]
```

The bucket must remain private. Do not enable public bucket access.

### VPS worker

Keep the existing worker service and its `CAPTION_WORKER_SECRET` and `OPENAI_API_KEY`. Update `APP_BASE_URL` in the worker environment to the final Netlify site origin so the worker can call the authenticated cleanup API after processing. Restart the worker after changing it.

### Local development

1. Run `npm install`.
2. Set the environment variables above in `.env.local`.
3. Run `npm run dev`.

The upload limit is 200 MB. R2 direct PUT supports this size without routing the video through Netlify functions. OpenAI transcription and translation usage can incur separate API charges.
