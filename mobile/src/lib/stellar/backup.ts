/**
 * Backup of the key, encrypted with a secret that only the person's passkey produces.
 * The backend stores the result and cannot open it.
 *
 * KDF: the PRF output is already 32 random bytes, so a domain-labeled hash is enough; slow hashes are
 * for passwords. No React Native imports.
 *
 * Known limit: JS strings are immutable and the garbage collector decides when they disappear. The bytes are
 * zeroed here; the `S...` form and the internals of `Keypair` merely go out of scope.
 */
import { Keypair } from '@stellar/stellar-sdk/base';
import nacl from 'tweetnacl';

import { fromBase64, toBase64, utf8 } from './bytes';

const LABEL = 'xiaolee-stellar-backup-v1';
export const PRF_BYTES = 32;
export const SALT_BYTES = 32;
export const NONCE_BYTES = nacl.secretbox.nonceLength;
const CIPHERTEXT_BYTES = 56 + nacl.secretbox.overheadLength;

/** Binary fields in standard base64; `credential_id` in base64url, as WebAuthn returns it. */
export interface StellarBackup {
  ciphertext: string;
  nonce: string;
  salt: string;
  credential_id: string;
  public_key: string;
}

export interface SignedStellarBackup extends StellarBackup {
  signature: string;
}

function backupKey(prf: Uint8Array): Uint8Array {
  if (prf.length !== PRF_BYTES) throw new Error('invalid prf length');
  const label = utf8(LABEL);
  const input = new Uint8Array(label.length + prf.length);
  input.set(label);
  input.set(prf, label.length);
  const digest = nacl.hash(input);
  const key = digest.slice(0, nacl.secretbox.keyLength);
  input.fill(0);
  digest.fill(0);
  return key;
}

/** What the key signs to authorize replacing the backup. No field may contain `\n`. */
export function backupMessage(b: StellarBackup): Uint8Array {
  return utf8(`${LABEL}\n${[b.public_key, b.credential_id, b.salt, b.nonce, b.ciphertext].join('\n')}`);
}

/** Checks the format and sizes of what came from the backend, before sending anything to the passkey. */
export function parseBackup(b: StellarBackup): { ciphertext: Uint8Array; nonce: Uint8Array; salt: Uint8Array } {
  if (!/^[A-Za-z0-9_-]{16,1400}$/.test(b.credential_id)) throw new Error('invalid credential id');
  return {
    ciphertext: fromBase64(b.ciphertext, CIPHERTEXT_BYTES),
    nonce: fromBase64(b.nonce, NONCE_BYTES),
    salt: fromBase64(b.salt, SALT_BYTES),
  };
}

export function encryptBackup(
  key: Keypair,
  prf: Uint8Array,
  opts: { credentialId: string; salt: Uint8Array; nonce: Uint8Array },
): SignedStellarBackup {
  const boxKey = backupKey(prf);
  const secret = utf8(key.secret());
  const ciphertext = nacl.secretbox(secret, opts.nonce, boxKey);
  boxKey.fill(0);
  secret.fill(0);
  const backup: StellarBackup = {
    ciphertext: toBase64(ciphertext),
    nonce: toBase64(opts.nonce),
    salt: toBase64(opts.salt),
    credential_id: opts.credentialId,
    public_key: key.publicKey(),
  };
  parseBackup(backup);
  return { ...backup, signature: toBase64(key.sign(backupMessage(backup))) };
}

/** Throws if the passkey does not open the backup or if the key inside is not the linked account's key. */
export function decryptBackup(backup: StellarBackup, prf: Uint8Array, linkedAccount: string): Keypair {
  if (backup.public_key !== linkedAccount) throw new Error('backup is for another account');
  const { ciphertext, nonce } = parseBackup(backup);
  const boxKey = backupKey(prf);
  const secret = nacl.secretbox.open(ciphertext, nonce, boxKey);
  boxKey.fill(0);
  if (!secret) throw new Error('backup does not open');
  const key = Keypair.fromSecret(new TextDecoder().decode(secret));
  secret.fill(0);
  if (key.publicKey() !== linkedAccount) throw new Error('backup holds another key');
  return key;
}
