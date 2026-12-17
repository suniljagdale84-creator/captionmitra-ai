import { NextResponse } from "next/server";
export const runtime = "nodejs";
export const maxDuration = 30;

export async function GET(_request: Request, context: { params: { jobId: string } }) {
  const workerUrl = process.env.CAPTION_WORKER_URL?.replace(/\/$/, "");
  const workerSecret = process.env.CAPTION_WORKER_SECRET;
  if (!workerUrl || !workerSecret) return NextResponse.json({ error: "Processing worker is not connected." }, { status: 503 });
  try {
    const response = await fetch(`${workerUrl}/jobs/${encodeURIComponent(context.params.jobId)}`, {
      headers: { "X-Worker-Key": workerSecret }, cache: "no-store", signal: AbortSignal.timeout(15000),
    });
    const data = await response.json().catch(() => ({})) as {
      jobId?: string; status?: string; progress?: number; message?: string; result?: unknown; error?: string;
    };
    if (!response.ok) return NextResponse.json({ error: data.error || "Could not check processing status." }, { status: response.status });
    return NextResponse.json({
      jobId: data.jobId, status: data.status, progress: data.progress,
      message: data.message, result: data.result, error: data.error,
    }, { headers: { "Cache-Control": "no-store" } });
  } catch (error) {
    const message = error instanceof Error ? error.message : "Could not check processing status.";
    return NextResponse.json({ error: message }, { status: 502 });
  }
}
