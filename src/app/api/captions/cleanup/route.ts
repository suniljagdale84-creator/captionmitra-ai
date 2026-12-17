import { DeleteObjectCommand } from "@aws-sdk/client-s3";
import { NextResponse } from "next/server";
import { getR2Client, getR2Config, isValidUploadKey } from "@/lib/r2";
export const runtime = "nodejs";

export async function POST(request: Request) {
  const expected = process.env.CAPTION_WORKER_SECRET;
  if (!expected || request.headers.get("x-worker-key") !== expected)
    return NextResponse.json({ error: "Unauthorized." }, { status: 401 });
  try {
    const body = await request.json() as { objectKey?: string };
    if (!isValidUploadKey(body.objectKey))
      return NextResponse.json({ error: "Invalid upload reference." }, { status: 400 });
    const { bucket } = getR2Config();
    await getR2Client().send(new DeleteObjectCommand({ Bucket: bucket, Key: body.objectKey }));
    return NextResponse.json({ deleted: true });
  } catch (error) {
    const message = error instanceof Error ? error.message : "Cleanup failed.";
    console.error("[captions/cleanup] Cleanup failed:", message);
    return NextResponse.json({ error: message }, { status: 500 });
  }
}
