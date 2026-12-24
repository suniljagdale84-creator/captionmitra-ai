import { NextResponse } from "next/server";

export const runtime = "nodejs";
export const maxDuration = 30;

const allowedLanguages = new Set(["Hindi", "Marathi", "Hinglish", "English"]);

export async function POST(request: Request) {
  try {
    const body = await request.json() as {
      uploadId?: string;
      filename?: string;
      language?: string;
    };

    const uploadId = String(body.uploadId || "").trim();
    const filename = String(body.filename || "").trim();
    const language = String(body.language || "Hindi");

    if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(uploadId)) {
      return NextResponse.json({ error: "Invalid upload ID." }, { status: 400 });
    }

    if (!filename || filename.length > 255) {
      return NextResponse.json({ error: "Invalid filename." }, { status: 400 });
    }

    if (!allowedLanguages.has(language)) {
      return NextResponse.json({ error: "Unsupported language." }, { status: 400 });
    }

    const workerUrl = process.env.CAPTION_WORKER_URL?.replace(/\/+$/, "");
    const workerSecret = process.env.CAPTION_WORKER_SECRET;

    if (!workerUrl || !workerSecret) {
      return NextResponse.json({ error: "Processing service is not configured." }, { status: 503 });
    }

    const response = await fetch(`${workerUrl}/jobs`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Worker-Key": workerSecret,
      },
      body: JSON.stringify({ upload_id: uploadId, filename, language }),
      signal: AbortSignal.timeout(20000),
    });

    const data = await response.json().catch(() => ({})) as {
      jobId?: string;
      job_id?: string;
      status?: string;
      detail?: string;
    };

    const jobId = data.jobId || data.job_id;

    if (!response.ok || !jobId) {
      console.error("[captions/start] Worker job request failed:", response.status);
      return NextResponse.json(
        { error: data.detail || "Could not start processing." },
        { status: response.ok ? 502 : response.status }
      );
    }

    return NextResponse.json({ jobId, status: data.status || "queued" }, { status: 202 });
  } catch (error) {
    const message = error instanceof Error ? error.message : "Could not start processing.";
    console.error("[captions/start] Request failed:", message);
    return NextResponse.json({ error: message }, { status: 500 });
  }
}
