import { del } from "@vercel/blob";
import { NextResponse } from "next/server";

export const runtime = "nodejs";

export async function POST(request: Request) {
  const expected = process.env.CAPTION_WORKER_SECRET;
  const supplied = request.headers.get("x-worker-key");
  if (!expected || supplied !== expected) {
    return NextResponse.json({ error: "Unauthorized." }, { status: 401 });
  }

  try {
    const body = await request.json() as { blobUrl?: string };
    const value = String(body.blobUrl || "");
    const url = new URL(value);
    const configuredStoreId = process.env.BLOB_STORE_ID || "";
    const normalizedStoreId = configuredStoreId.replace(/^store_/i, "").toLowerCase();
    const allowedHosts = normalizedStoreId
      ? new Set([`${normalizedStoreId}.private.blob.vercel-storage.com`])
      : new Set<string>();
    if (
      url.protocol !== "https:" ||
      !allowedHosts.has(url.hostname) ||
      url.username ||
      url.password ||
      url.port
    ) {
      return NextResponse.json({ error: "Invalid Blob reference." }, { status: 400 });
    }

    await del(value);
    return NextResponse.json({ deleted: true });
  } catch {
    // Cleanup is best-effort; an already deleted object is considered cleaned up.
    return NextResponse.json({ deleted: true });
  }
}
