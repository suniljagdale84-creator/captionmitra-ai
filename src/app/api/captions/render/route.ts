import { NextResponse } from "next/server";

export const runtime = "nodejs";
export const maxDuration = 30;

export async function POST(request: Request) {
  try {
    const body = await request.json() as {
      uploadId?: string;
      segments?: {
        start: number;
        end: number;
        text: string;
        words?: { start: number; end: number; text: string }[];
        source_words?: { start: number; end: number; text: string }[];
      }[];
    };

    const uploadId = String(body.uploadId || "").trim();
    const segments = body.segments;

    if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(uploadId)) {
      return NextResponse.json({ error: "Invalid upload ID." }, { status: 400 });
    }

    if (!Array.isArray(segments) || segments.length < 1 || segments.length > 10000) {
      return NextResponse.json({ error: "Invalid caption segments." }, { status: 400 });
    }

    for (const segment of segments) {
      if (
        !Number.isFinite(segment.start) ||
        !Number.isFinite(segment.end) ||
        segment.start < 0 ||
        segment.end <= segment.start ||
        segment.end > 86400 ||
        typeof segment.text !== "string" ||
        segment.text.length > 2000
      ) {
        return NextResponse.json({ error: "One or more caption segments are invalid." }, { status: 400 });
      }
    }

    const workerUrl = process.env.CAPTION_WORKER_URL?.replace(/\/+$/, "");
    const workerSecret = process.env.CAPTION_WORKER_SECRET;

    if (!workerUrl || !workerSecret) {
      return NextResponse.json({ error: "Processing service is not configured." }, { status: 503 });
    }

    const response = await fetch(`${workerUrl}/renders`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Worker-Key": workerSecret,
      },
      body: JSON.stringify({ upload_id: uploadId, segments }),
      signal: AbortSignal.timeout(20000),
    });

    const data = await response.json().catch(() => ({})) as {
      renderId?: string;
      downloadToken?: string;
      status?: string;
      detail?: string;
    };

    if (!response.ok || !data.renderId || !data.downloadToken) {
      console.error("[captions/render] Worker request failed:", response.status);
      return NextResponse.json(
        { error: data.detail || "Could not start video rendering." },
        { status: response.ok ? 502 : response.status }
      );
    }

    const downloadUrl =
      `${workerUrl}/renders/${encodeURIComponent(data.renderId)}/download?token=${encodeURIComponent(data.downloadToken)}`;

    return NextResponse.json({
      renderId: data.renderId,
      status: data.status || "queued",
      downloadUrl,
    }, { status: 202 });
  } catch (error) {
    const message = error instanceof Error ? error.message : "Could not start video rendering.";
    console.error("[captions/render] Request failed:", message);
    return NextResponse.json({ error: message }, { status: 500 });
  }
}
