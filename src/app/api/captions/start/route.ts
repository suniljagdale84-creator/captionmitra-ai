import { head, del, issueSignedToken, presignUrl } from "@vercel/blob";
import { NextResponse } from "next/server";

export const runtime = "nodejs";
export const maxDuration = 30;

const MAX_FILE_SIZE = 200 * 1024 * 1024;
const allowedLanguages = new Set(["Hindi", "Marathi", "Hinglish", "English"]);

function inspectPrivateBlob(value: string) {
  const configuredStoreId = process.env.BLOB_STORE_ID || "";
  // Vercel Blob hostnames are lowercase and omit the "store_" identifier prefix.
  const normalizedStoreId = configuredStoreId
    .replace(/^store_/i, "")
    .toLowerCase();
  const expectedHosts = normalizedStoreId
    ? [`${normalizedStoreId}.private.blob.vercel-storage.com`]
    : [];

  try {
    const url = new URL(value);
    const valid =
      url.protocol === "https:" &&
      !url.username &&
      !url.password &&
      !url.port &&
      !url.hash &&
      expectedHosts.includes(url.hostname);

    return {
      valid,
      receivedHost: url.hostname,
      expectedHosts,
      storeIdConfigured: Boolean(configuredStoreId),
    };
  } catch {
    return {
      valid: false,
      receivedHost: "unparseable-url",
      expectedHosts,
      storeIdConfigured: Boolean(configuredStoreId),
    };
  }
}

function isOurPrivateBlob(value: string) {
  return inspectPrivateBlob(value).valid;
}

export async function POST(request: Request) {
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

    const blobCheck = inspectPrivateBlob(blobUrl);
    if (!blobCheck.valid) {
      console.error("[captions/start] Private Blob host validation failed:", {
        receivedHost: blobCheck.receivedHost,
        expectedHosts: blobCheck.expectedHosts,
        storeIdConfigured: blobCheck.storeIdConfigured,
      });
      return NextResponse.json({
        error: "Invalid private upload reference.",
        diagnostic: {
          receivedHost: blobCheck.receivedHost,
          expectedHosts: blobCheck.expectedHosts,
          storeIdConfigured: blobCheck.storeIdConfigured,
        },
      }, { status: 400 });
    }
    if (!allowedLanguages.has(language)) {
      throw new Error("Unsupported output language.");
    }

    const metadata = await head(blobUrl);
    if (metadata.size > MAX_FILE_SIZE) {
      throw new Error("File is larger than 200 MB.");
    }

    // Give the VPS worker temporary GET-only access to this one private Blob.
    // The URL expires after 24 hours and does not expose the store credentials.
    const validUntil = Date.now() + 24 * 60 * 60 * 1000;
    const signedToken = await issueSignedToken({
      pathname: metadata.pathname,
      operations: ["get"],
      validUntil,
    });
    const { presignedUrl } = await presignUrl(signedToken, {
      pathname: metadata.pathname,
      operation: "get",
      access: "private",
      validUntil,
    });

    const workerUrl = process.env.CAPTION_WORKER_URL?.replace(/\/$/, "");
    const workerSecret = process.env.CAPTION_WORKER_SECRET;
    if (!workerUrl || !workerSecret) {
      await del(blobUrl).catch(() => undefined);
      return NextResponse.json(
        { error: "Upload is ready, but the processing worker is not connected yet. The temporary upload has been deleted." },
        { status: 503 }
      );
    }

    const response = await fetch(`${workerUrl}/jobs`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Worker-Key": workerSecret,
      },
      body: JSON.stringify({ blob_url: presignedUrl, cleanup_blob_url: blobUrl, filename, language }),
      signal: AbortSignal.timeout(20000),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(data.detail || data.error || "Could not start the processing job.");
    }

    return NextResponse.json({ jobId: data.jobId, status: data.status }, { status: 202 });
  } catch (error) {
    if (blobUrl && isOurPrivateBlob(blobUrl)) {
      await del(blobUrl).catch(() => undefined);
    }
    const message = error instanceof Error ? error.message : "Could not start processing.";
    const status = message.includes("200 MB") ? 413 : 502;
    return NextResponse.json({ error: message }, { status });
  }
}
