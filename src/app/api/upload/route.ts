import { NextResponse } from "next/server";

export const runtime = "nodejs";
const MAX_FILE_SIZE = 200 * 1024 * 1024;
const TYPES: Record<string, string> = {
  "video/mp4": ".mp4",
  "video/quicktime": ".mov",
  "audio/mpeg": ".mp3",
  "audio/wav": ".wav",
  "audio/x-wav": ".wav",
};

async function verifyTurnstile(token: string, request: Request) {
  const secret = process.env.TURNSTILE_SECRET_KEY;
  if (!secret) throw new Error("Turnstile Secret Key is not configured.");
  const ip = request.headers.get("x-forwarded-for")?.split(",")[0]?.trim();
  const response = await fetch("https://challenges.cloudflare.com/turnstile/v0/siteverify", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ secret, response: token, remoteip: ip }),
  });
  const responseBody = await response.text();
  let result: { success?: boolean };
  try {
    result = JSON.parse(responseBody);
  } catch {
    const preview = responseBody.slice(0, 160).replace(/\s+/g, " ");
    throw new Error(
      `Turnstile verification returned non-JSON (HTTP ${response.status}): ${preview || "(empty response)"}`
    );
  }
  if (!response.ok) return false;
  return result.success === true;
}

export async function GET() {
  const siteKey = process.env.SITE_KEY;
  if (!siteKey) return NextResponse.json({ error: "Cloudflare Site Key is missing." }, { status: 500 });
  return NextResponse.json({ siteKey }, { headers: { "Cache-Control": "no-store" } });
}

export async function POST(request: Request) {
  try {
    const body = await request.json() as {
      filename?: string; contentType?: string; size?: number; turnstileToken?: string;
    };
    const filename = String(body.filename || "").trim();
    const contentType = String(body.contentType || "").trim().toLowerCase();
    const size = Number(body.size);
    const token = String(body.turnstileToken || "");
    const extension = filename.includes(".") ? `.${filename.split(".").pop()!.toLowerCase()}` : "";

    if (!filename || filename.length > 255 || TYPES[contentType] !== extension)
      return NextResponse.json({ error: "Supported formats are MP4, MOV, MP3 and WAV." }, { status: 400 });
    if (!Number.isSafeInteger(size) || size <= 0 || size > MAX_FILE_SIZE)
      return NextResponse.json({ error: "File must be larger than 0 and no more than 200 MB." }, { status: 413 });
    if (!token) return NextResponse.json({ error: "Please complete the CAPTCHA first." }, { status: 400 });
    if (!(await verifyTurnstile(token, request)))
      return NextResponse.json({ error: "CAPTCHA verification failed. Please try again." }, { status: 403 });

    const workerUrl = process.env.CAPTION_WORKER_URL?.replace(/\/+$/, "");
    const workerSecret = process.env.CAPTION_WORKER_SECRET;
    if (!workerUrl || !workerSecret)
      return NextResponse.json({
        error: "Upload service is not configured.",
        diagnostic: {
          workerUrlPresent: Boolean(workerUrl),
          workerSecretPresent: Boolean(workerSecret),
        },
      }, { status: 500 });

    const response = await fetch(`${workerUrl}/uploads/tickets`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Worker-Key": workerSecret },
      body: JSON.stringify({ filename, content_type: contentType, expected_size: size }),
      signal: AbortSignal.timeout(20000),
    });
    const ticket = await response.json().catch(() => ({})) as {
      uploadId?: string; uploadToken?: string; detail?: string;
    };
    if (!response.ok || !ticket.uploadId || !ticket.uploadToken) {
      console.error("[api/upload] Worker ticket request failed:", response.status);
      return NextResponse.json({ error: ticket.detail || "Could not authorize upload." }, { status: response.ok ? 502 : response.status });
    }
    return NextResponse.json({
      uploadId: ticket.uploadId,
      uploadToken: ticket.uploadToken,
      uploadUrl: `${workerUrl}/uploads/${ticket.uploadId}`,
    });
  } catch (error) {
    const message = error instanceof Error ? error.message : "Upload authorization failed.";
    console.error("[api/upload] Authorization failed:", message);
    return NextResponse.json({ error: message }, { status: 500 });
  }
}
