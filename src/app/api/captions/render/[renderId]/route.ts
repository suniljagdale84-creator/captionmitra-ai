import { NextResponse } from "next/server";

export const runtime = "nodejs";
export const maxDuration = 30;

export async function GET(
  _request: Request,
  context: { params: { renderId: string } }
) {
  const renderId = context.params.renderId;

  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(renderId)) {
    return NextResponse.json({ error: "Invalid render ID." }, { status: 400 });
  }

  const workerUrl = process.env.CAPTION_WORKER_URL?.replace(/\/+$/, "");
  const workerSecret = process.env.CAPTION_WORKER_SECRET;

  if (!workerUrl || !workerSecret) {
    return NextResponse.json({ error: "Processing worker is not connected." }, { status: 503 });
  }

  try {
    const response = await fetch(
      `${workerUrl}/renders/${encodeURIComponent(renderId)}`,
      {
        headers: { "X-Worker-Key": workerSecret },
        cache: "no-store",
        signal: AbortSignal.timeout(15000),
      }
    );

    const data = await response.json().catch(() => ({})) as {
      renderId?: string;
      status?: string;
      progress?: number;
      message?: string;
      error?: string;
      detail?: string;
    };

    if (!response.ok) {
      return NextResponse.json(
        { error: data.detail || "Could not check video rendering status." },
        { status: response.status }
      );
    }

    return NextResponse.json({
      renderId: data.renderId,
      status: data.status,
      progress: data.progress,
      message: data.message,
      error: data.error,
    }, { headers: { "Cache-Control": "no-store" } });
  } catch (error) {
    const message = error instanceof Error ? error.message : "Could not check rendering status.";
    return NextResponse.json({ error: message }, { status: 502 });
  }
}
