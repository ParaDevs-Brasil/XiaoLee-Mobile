/**
 * Passkey with the PRF extension: a 32-byte secret that only exists after biometrics and that Apple/Google
 * sync across the person's devices. The PRF output never goes into a log or an error message.
 * No React Native imports at runtime: the wiring is in `device.ts`.
 */
import type * as NativePasskeys from 'react-native-passkeys';

import { PRF_BYTES } from './backup';
import { fromBase64Url, toBase64Url } from './bytes';

/** `no_provider`: no password manager is on in the phone settings (default on some Xiaomi phones). The person can fix it. */
export type PasskeyFailure = 'cancelled' | 'unsupported' | 'no_provider' | 'not_found' | 'failed';
/** `prf: null` = the passkey was created, but the provider only hands over the secret on a following `get`. */
export type PasskeyCreate = { status: 'ok'; credentialId: string; prf: Uint8Array | null } | { status: PasskeyFailure };
export type PasskeyGet = { status: 'ok'; prf: Uint8Array } | { status: PasskeyFailure };

export interface Passkeys {
  isSupported(): boolean;
  create(input: { userHandle: Uint8Array; name: string; salt: Uint8Array }): Promise<PasskeyCreate>;
  get(input: { credentialId: string; salt: Uint8Array }): Promise<PasskeyGet>;
}

type Native = Pick<typeof NativePasskeys, 'isSupported' | 'create' | 'get'>;
type PrfOutput = { enabled?: boolean | null; results?: { first?: string | null } | null } | null | undefined;

function classify(error: unknown): PasskeyFailure {
  const { code, message } = (error ?? {}) as { code?: unknown; message?: unknown };
  const text = `${String(code)} ${String(message)}`;
  // iOS also answers 1001 (cancelled) when it cannot find the passkey; from there the two cannot be told apart.
  if (/cancell?ed|NotAllowedError|error 1001/i.test(text)) return 'cancelled';
  if (/NoCredentials/.test(text)) return 'not_found';
  if (/NoCreateOption|NO_CREATE_OPTION/.test(text)) return 'no_provider';
  if (/NotSupported|NOT_SUPPORTED|not supported|Biometrics must be enabled|\bNotConfigured\b/.test(text)) return 'unsupported';
  return 'failed';
}

function readPrf(output: PrfOutput): Uint8Array | null {
  const first = output?.results?.first;
  return first ? fromBase64Url(first, PRF_BYTES) : null;
}

export function createPasskeys(
  native: Native,
  rpId: string,
  randomBytes: (length: number) => Promise<Uint8Array>,
): Passkeys {
  return {
    isSupported: () => native.isSupported(),

    async create({ userHandle, name, salt }) {
      try {
        const created = await native.create({
          rp: { id: rpId, name: 'XiaoLee' },
          user: { id: toBase64Url(userHandle), name, displayName: name },
          // Nobody verifies the WebAuthn response: the passkey here only yields the secret, no backend authentication.
          challenge: toBase64Url(await randomBytes(32)),
          pubKeyCredParams: [
            { type: 'public-key', alg: -7 },
            { type: 'public-key', alg: -257 },
          ],
          authenticatorSelection: {
            authenticatorAttachment: 'platform',
            residentKey: 'required',
            requireResidentKey: true,
            userVerification: 'required',
          },
          attestation: 'none',
          extensions: { prf: { eval: { first: toBase64Url(salt) } } },
        });
        if (!created?.id) return { status: 'failed' };
        const output = created.clientExtensionResults?.prf as PrfOutput;
        if (output?.enabled === false) return { status: 'unsupported' };
        return { status: 'ok', credentialId: created.id, prf: readPrf(output) };
      } catch (error) {
        return { status: classify(error) };
      }
    },

    async get({ credentialId, salt }) {
      try {
        const got = await native.get({
          rpId,
          challenge: toBase64Url(await randomBytes(32)),
          allowCredentials: [{ type: 'public-key', id: credentialId }],
          userVerification: 'required',
          extensions: { prf: { eval: { first: toBase64Url(salt) } } },
        });
        if (got?.id !== credentialId) return { status: 'failed' };
        const prf = readPrf(got.clientExtensionResults?.prf as PrfOutput);
        return prf ? { status: 'ok', prf } : { status: 'unsupported' };
      } catch (error) {
        return { status: classify(error) };
      }
    },
  };
}
