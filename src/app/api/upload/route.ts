import { PutObjectCommand } from "@aws-sdk/client-s3";
import { getSignedUrl } from "@aws-sdk/s3-request-presigner";
import { NextResponse } from "next/server";
import { getR2Client, getR2Config } from "@/lib/r2";

export const runtime = "nodejs";
const MAX_FILE_SIZE = 200 * 1024 * 1024;
const ALLOWED_CONTENT_TYPES = new Set(["video/mp4","video/quicktime","video/webm","video/x-msvideo","video/x-matroska","audio/mpeg","audio/mp3","audio/wav","audio/x-wav","audio/mp4","audio/aac","audio/ogg","audio/flac","audio/webm","application/octet-stream"]);

async function verifyTurnstile(token: string, request: Request) {
  const secret = process.env.TURNSTILE_SECRET_KEY;
  if (!secret) throw new Error("Turnstile Secret Key is not configured.");
  const ip = request.headers.get("x-forwarded-for")?.split(",")[0]?.trim();
  const response = await fetch("https://challenges.cloudflare.com/turnstile/v0/siteverify", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ secret, response: token, remoteip: ip }), cache: "no-store",
  });
  if (!response.ok) return false;
  const result = await response.json() as { success?: boolean };
  return result.success === true;
}

export async function GET() {
  try {
    const siteKey = process.env.SITE_KEY;
    if (!siteKey) return NextResponse.json({ error: "Cloudflare Site Key is missing." }, { status: 500 });
    // The landing page only needs the public Turnstile site key. Keep it available
    // for preview deployments even when private R2 credentials are not configured yet.
    return NextResponse.json({ siteKey }, { headers: { "Cache-Control": "no-store" } });
  } catch (error) {
    const message = error instanceof Error ? error.message : "Upload service is not configured.";
    return NextResponse.json({ error: message }, { status: 503 });
  }
}

export async function POST(request: Request) {
  try {
    const body = await request.json() as { filename?: string; contentType?: string; size?: number; turnstileToken?: string };
    const filename = String(body.filename || "media-file").slice(0, 255);
    const contentType = String(body.contentType || "application/octet-stream").toLowerCase();
    const size = Number(body.size);
    if (!Number.isSafeInteger(size) || size <= 0 || size > MAX_FILE_SIZE)
      return NextResponse.json({ error: "Choose a file up to 200 MB." }, { status: 413 });
    if (!ALLOWED_CONTENT_TYPES.has(contentType))
      return NextResponse.json({ error: "This video or audio file type is not supported." }, { status: 415 });
    if (!body.turnstileToken || !(await verifyTurnstile(body.turnstileToken, request)))
      return NextResponse.json({ error: "CAPTCHA verification failed. Please try again." }, { status: 403 });

    const safeName = filename.replace(/[^a-zA-Z0-9._-]/g, "_").slice(-120) || "media-file";
    const objectKey = `uploads/${crypto.randomUUID()}-${safeName}`;
    const { bucket } = getR2Config();
    const uploadUrl = await getSignedUrl(getR2Client(), new PutObjectCommand({
      Bucket: bucket, Key: objectKey, ContentType: contentType,
    }), { expiresIn: 15 * 60 });

    return NextResponse.json({ objectKey, uploadUrl, headers: { "Content-Type": contentType } },
      { headers: { "Cache-Control": "no-store" } });
  } catch (error) {
    const message = error instanceof Error ? error.message : "Could not prepare secure upload.";
    console.error("[api/upload] Upload authorization failed:", message);
    return NextResponse.json({ error: message }, { status: 500 });
  }
}
