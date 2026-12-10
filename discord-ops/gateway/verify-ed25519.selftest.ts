#!/usr/bin/env node
/**
 * Self-test for Discord Interactions Ed25519 verify (tweetnacl).
 * Does not touch live secrets or network.
 *
 *   npx --yes tsx gateway/verify-ed25519.selftest.ts
 */
import nacl from "tweetnacl";
import { Buffer } from "node:buffer";

function normalizeHex(hex: string): string {
  return hex.trim().toLowerCase().replace(/^0x/, "");
}

function isHexOfLength(hex: string, bytes: number): boolean {
  return hex.length === bytes * 2 && /^[0-9a-f]+$/.test(hex);
}

function verifyDiscordSignature(
  publicKeyHex: string,
  signatureHex: string,
  timestamp: string,
  rawBody: string
): boolean {
  try {
    const keyHex = normalizeHex(publicKeyHex);
    const sigHex = normalizeHex(signatureHex);
    if (!isHexOfLength(keyHex, 32) || !isHexOfLength(sigHex, 64)) {
      return false;
    }
    return nacl.sign.detached.verify(
      Buffer.from(timestamp + rawBody),
      Buffer.from(sigHex, "hex"),
      Buffer.from(keyHex, "hex")
    );
  } catch {
    return false;
  }
}

/** Buggy SPKI prefix that shipped in prior gateway builds (extra 0x70). */
const BUG_SPKI = Buffer.from("302a300506032b657070032100", "hex");
const GOOD_SPKI = Buffer.from("302a300506032b6570032100", "hex");

function assert(cond: boolean, msg: string) {
  if (!cond) {
    console.error(`[fail] ${msg}`);
    process.exit(1);
  }
  console.log(`[ok] ${msg}`);
}

const kp = nacl.sign.keyPair();
const publicKeyHex = Buffer.from(kp.publicKey).toString("hex");
const timestamp = "1700000000";
const rawBody = JSON.stringify({ type: 1, id: "ping-selftest" });
const message = Buffer.from(timestamp + rawBody);
const signature = nacl.sign.detached(message, kp.secretKey);
const signatureHex = Buffer.from(signature).toString("hex");

assert(
  verifyDiscordSignature(publicKeyHex, signatureHex, timestamp, rawBody),
  "valid signature verifies"
);
assert(
  !verifyDiscordSignature(publicKeyHex, signatureHex, "1700000001", rawBody),
  "wrong timestamp rejects"
);
assert(
  !verifyDiscordSignature(publicKeyHex, signatureHex, timestamp, '{"type":1}'),
  "tampered body rejects"
);
assert(
  !verifyDiscordSignature(publicKeyHex, "ab".repeat(64), timestamp, rawBody),
  "random signature rejects"
);
assert(
  !verifyDiscordSignature("00".repeat(32), signatureHex, timestamp, rawBody),
  "wrong public key rejects"
);
assert(BUG_SPKI.length === 13, "buggy SPKI prefix length is 13 (extra 0x70)");
assert(GOOD_SPKI.length === 12, "correct SPKI prefix length is 12");
assert(
  BUG_SPKI.toString("hex") !== GOOD_SPKI.toString("hex"),
  "buggy vs correct SPKI prefixes differ"
);

console.log("[ok] verify-ed25519.selftest passed");
