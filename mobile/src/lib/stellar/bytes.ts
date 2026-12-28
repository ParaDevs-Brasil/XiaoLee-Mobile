import { Buffer } from 'buffer';

export const utf8 = (text: string): Uint8Array => new Uint8Array(Buffer.from(text, 'utf8'));

export const toBase64 = (bytes: Uint8Array): string => Buffer.from(bytes).toString('base64');

export const toBase64Url = (bytes: Uint8Array): string =>
  toBase64(bytes).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');

export const toHex = (bytes: Uint8Array): string => Buffer.from(bytes).toString('hex');

/**
 * Standard base64, with an exact length. `Buffer` silently ignores invalid characters; comparing with the
 * re-encoding rejects anything that is not the canonical form.
 */
export function fromBase64(text: string, length: number): Uint8Array {
  const bytes = new Uint8Array(Buffer.from(String(text), 'base64'));
  if (bytes.length !== length || toBase64(bytes) !== text) throw new Error('invalid base64 field');
  return bytes;
}

/** Accepts base64url (WebAuthn) with or without padding. */
export function fromBase64Url(text: string, length: number): Uint8Array {
  const body = String(text).replace(/=+$/, '').replace(/-/g, '+').replace(/_/g, '/');
  return fromBase64(body + '='.repeat((4 - (body.length % 4)) % 4), length);
}
