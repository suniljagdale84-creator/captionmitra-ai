import { del } from "@vercel/blob";
import { NextResponse } from "next/server";

export const runtime = "nodejs";
export const maxDuration = 30;

export async function GET(
  _request: Request,
  context: { params: { jobId: string } }
) {
  const workerUrl = process.env.CAPTION_WORKER_URL?.replace(/\/$/, "");
  const workerSecret = process.env.CAPTION_WORKER_SECRET;
  if (!workerUrl || !workerSecret) {
    return NextResponse.json({ error: "Processing worker is not connected." }, { status: 503 });
  }

  try {
    const response = await fetch(
      `${workerUrl}/jobs/${encodeURIComponent(context.params.jobId)}`,
      {
        headers: { "X-Worker-Key": workerSecret },
        cache: "no-store",
        signal: AbortSignal.timeout(15000),
      }
    );
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      return NextResponse.json(
        { error: data.detail || "Could not check processing status." },
        { status: response.status }
      );
    }

    if (["completed", "failed"].includes(data.status) && typeof data.blobUrl === "string") {
      const blob = new URL(data.blobUrl);
      const configuredStoreId = process.env.BLOB_STORE_ID;
      const allowedHosts = configuredStoreId
        ? new Set([
            configuredStoreId,
            configuredStoreId.replace(/^store_/, ""),
          ].map((id) => `${id}.private.blob.vercel-storage.com`))
        : new Set<string>();
      if (
        blob.protocol === "https:" &&
        allowedHosts.has(blob.hostname)
      ) {
        await del(data.blobUrl).catch(() => undefined);
      }
    }

    return NextResponse.json({
      jobId: data.jobId,
      status: data.status,
      progress: data.progress,
      message: data.message,
      result: data.result,
      error: data.error,
    }, { headers: { "Cache-Control": "no-store" } });
  } catch (error) {
    const message = error instanceof Error ? error.message : "Could not check processing status.";
    return NextResponse.json({ error: message }, { status: 502 });
  }
}
