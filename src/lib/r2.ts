import { S3Client } from "@aws-sdk/client-s3";

const required = ["R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME"] as const;

export function getR2Config() {
  const missing = required.filter((name) => !process.env[name]);
  if (missing.length) {
    throw new Error(`R2 configuration is incomplete: ${missing.join(", ")}`);
  }
  return {
    accountId: process.env.R2_ACCOUNT_ID!,
    bucket: process.env.R2_BUCKET_NAME!,
  };
}

let client: S3Client | undefined;

export function getR2Client() {
  const { accountId } = getR2Config();
  if (!client) {
    client = new S3Client({
      region: "auto",
      endpoint: `https://${accountId}.r2.cloudflarestorage.com`,
      forcePathStyle: true,
      credentials: {
        accessKeyId: process.env.R2_ACCESS_KEY_ID!,
        secretAccessKey: process.env.R2_SECRET_ACCESS_KEY!,
      },
    });
  }
  return client;
}

export function isValidUploadKey(value: unknown): value is string {
  return typeof value === "string" &&
    value.startsWith("uploads/") &&
    value.length <= 512 &&
    !value.includes("..") &&
    !value.includes("\\") &&
    !value.includes("?") &&
    !value.includes("#");
}
