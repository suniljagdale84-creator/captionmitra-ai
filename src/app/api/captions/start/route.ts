import { DeleteObjectCommand, GetObjectCommand, HeadObjectCommand } from "@aws-sdk/client-s3";
import { getSignedUrl } from "@aws-sdk/s3-request-presigner";
import { NextResponse } from "next/server";
import { getR2Client, getR2Config, isValidUploadKey } from "@/lib/r2";

export const runtime = "nodejs";
export const maxDuration = 30;
const MAX_FILE_SIZE = 200 * 1024 * 1024;
const allowedLanguages = new Set(["Hindi", "Marathi", "Hinglish", "English"]);

async function deleteUpload(objectKey: string) {
  const { bucket } = getR2Config();
  await getR2Client().send(new DeleteObjectCommand({ Bucket: bucket, Key: objectKey }));
}

export async function POST(request: Request) {
  let pendingObjectKey: string | undefined;
  try {
    const body = await request.json() as { objectKey?: string; filename?: string; language?: string };
    const objectKey = body.objectKey;
    if (!isValidUploadKey(objectKey)) {
      return NextResponse.json({ error: "Invalid upload reference." }, { status: 400 });
    }
    pendingObjectKey = objectKey;

    const filename = String(body.filename || "media-file").slice(0, 255);
    const language = String(body.language || "Hindi");
    if (!allowedLanguages.has(language)) {
      await deleteUpload(objectKey);
      pendingObjectKey = undefined;
      return NextResponse.json({ error: "Unsupported output language." }, { status: 400 });
    }

    const { bucket } = getR2Config();
    const client = getR2Client();
    const metadata = await client.send(new HeadObjectCommand({ Bucket: bucket, Key: objectKey }));
    if (typeof metadata.ContentLength !== "number" || metadata.ContentLength <= 0 || metadata.ContentLength > MAX_FILE_SIZE) {
      await deleteUpload(objectKey);
      pendingObjectKey = undefined;
      return NextResponse.json({ error: "File is empty or larger than 200 MB." }, { status: 413 });
    }

    const workerUrl = process.env.CAPTION_WORKER_URL?.replace(/\/$/, "");
    const workerSecret = process.env.CAPTION_WORKER_SECRET;
    if (!workerUrl || !workerSecret) {
      await deleteUpload(objectKey);
      pendingObjectKey = undefined;
      return NextResponse.json({ error: "Upload is ready, but the processing worker is not connected yet." }, { status: 503 });
    }

    const blobUrl = await getSignedUrl(client, new GetObjectCommand({ Bucket: bucket, Key: objectKey }), { expiresIn: 24 * 60 * 60 });
    const response = await fetch(`${workerUrl}/jobs`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Worker-Key": workerSecret },
      body: JSON.stringify({ blob_url: blobUrl, cleanup_object_key: objectKey, filename, language }),
      signal: AbortSignal.timeout(20000),
    });
    const data = await response.json().catch(() => ({})) as { jobId?: string; status?: string; detail?: string; error?: string };
    if (!response.ok) throw new Error(data.detail || data.error || "Could not start the processing job.");
    if (!data.jobId || typeof data.jobId !== "string") throw new Error("Processing worker returned an invalid job reference.");

    pendingObjectKey = undefined; // The worker now owns cleanup after downloading the file.
    return NextResponse.json({ jobId: data.jobId, status: data.status || "queued" }, { status: 202 });
  } catch (error) {
    if (pendingObjectKey) {
      try {
        await deleteUpload(pendingObjectKey);
      } catch (cleanupError) {
        console.error("[captions/start] Could not clean up rejected upload:", cleanupError);
      }
    }
    const message = error instanceof Error ? error.message : "Could not start processing.";
    console.error("[captions/start] Could not start worker job:", message);
    return NextResponse.json({ error: message }, { status: 502 });
  }
}
