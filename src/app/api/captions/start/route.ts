import { head, del } from "@vercel/blob";
import { NextResponse } from "next/server";

export const runtime = "nodejs";
export const maxDuration = 30;

const MAX_FILE_SIZE = 200 * 1024 * 1024;
const allowedLanguages = new Set(["Hindi", "Marathi", "Hinglish", "English"]);

function isOurPrivateBlob(value: string) {
  try {
    const url = new URL(value);
    const storeId = process.env.BLOB_STORE_ID?.replace(/^store_/, "");
    return (
      url.protocol === "https:" &&
      !url.username &&
      !url.password &&
      !url.port &&
      !url.search &&
      !url.hash &&
      Boolean(storeId) &&
      url.hostname === `${storeId}.private.blob.vercel-storage.com`
    );
  } catch {
    return false;
  }
}

export async function POST(request: Request) {
  const workerUrl = process.env.CAPTION_WORKER_URL?.replace(/\/$/, "");
  const workerSecret = process.env.CAPTION_WORKER_SECRET;
  if (!workerUrl || !workerSecret) {
    return NextResponse.json(
      { error: "Large-file processing worker is not connected yet. Your upload cannot be processed right now." },
      { status: 503 }
    );
  }

  let blobUrl = "";
  try {
    const body = await request.json() as {
      blobUrl?: string;
      filename?: string;
      language?: string;
    };
    blobUrl = String(body.blobUrl || "");
    const filename = String(body.filename || "media-file").slice(0, 255);
    const language = String(body.language || "Hindi");

    if (!isOurPrivateBlob(blobUrl)) {
      return NextResponse.json({ error: "Invalid private upload reference." }, { status: 400 });
    }
    if (!allowedLanguages.has(language)) {
      return NextResponse.json({ error: "Unsupported output language." }, { status: 400 });
    }

    const metadata = await head(blobUrl, { access: "private" });
    if (metadata.size > MAX_FILE_SIZE) {
      await del(blobUrl, { access: "private" }).catch(() => undefined);
      return NextResponse.json({ error: "File is larger than 200 MB." }, { status: 413 });
    }

    const response = await fetch(`${workerUrl}/jobs`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Worker-Key": workerSecret,
      },
      body: JSON.stringify({ blob_url: blobUrl, filename, language }),
      signal: AbortSignal.timeout(20000),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(data.detail || data.error || "Could not start the processing job.");
    }

    return NextResponse.json({ jobId: data.jobId, status: data.status }, { status: 202 });
  } catch (error) {
    if (blobUrl && isOurPrivateBlob(blobUrl)) {
      await del(blobUrl, { access: "private" }).catch(() => undefined);
    }
    const message = error instanceof Error ? error.message : "Could not start processing.";
    return NextResponse.json({ error: message }, { status: 502 });
  }
}
