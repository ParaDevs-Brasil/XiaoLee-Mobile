/**
 * Stores the Stellar key in the Keychain (iOS) / Keystore (Android), behind biometrics.
 *
 * What the native code of `expo-secure-store` 57 does, and why this module is shaped this way:
 * - cancelling the prompt THROWS on both platforms; `null` only comes from a missing or unreadable item;
 * - re-enrolled biometrics invalidate the system key and the read returns `null`, same as "never existed".
 *   The pointer below (no biometrics) tells them apart: pointer present and no secret = `invalidated`;
 * - on Android, writing again after an invalidation deletes ALL biometric items of the same
 *   `keychainService`. That is why each user has their own;
 * - an error we do not recognize becomes `failed`, never `missing`.
 *
 * Each write uses a new item and only then swaps the pointer: an existing key is never overwritten, and
 * dying midway leaves at most one orphan item, for a key that has not yet been used for anything.
 * No React Native imports: the wiring to the device is in `device.ts`.
 */
import { Keypair } from '@stellar/stellar-sdk/base';
import type { SecureStoreOptions } from 'expo-secure-store';
import nacl from 'tweetnacl';

import { toHex, utf8 } from './bytes';

/** The part of `expo-secure-store` that we use. */
export interface SecureStoreLike {
  WHEN_UNLOCKED_THIS_DEVICE_ONLY: number;
  getItemAsync(key: string, options?: SecureStoreOptions): Promise<string | null>;
  setItemAsync(key: string, value: string, options?: SecureStoreOptions): Promise<void>;
  deleteItemAsync(key: string, options?: SecureStoreOptions): Promise<void>;
}

/** `unavailable`: the device has no usable biometrics right now. */
export type KeyFailure = 'cancelled' | 'unavailable' | 'failed';
export type KeyLoad = { status: 'ok'; key: Keypair } | { status: 'missing' | 'invalidated' | KeyFailure };
export type KeySave = { status: 'ok' | KeyFailure };

export interface KeyStore {
  /** Public key stored on this device, no prompt. Throws if storage fails. */
  publicKey(userId: string): Promise<string | null>;
  load(userId: string): Promise<KeyLoad>;
  save(userId: string, key: Keypair): Promise<KeySave>;
}

const POINTER = 'stellar_pointer';
const POINTER_FORMAT = /^(G[A-Z2-7]{55})\.([0-9a-f]{32})$/;

function classify(error: unknown): KeyFailure {
  const text = error instanceof Error ? error.message : String(error);
  // "code: 5" is Android's ERROR_CANCELED: the system closed the prompt (e.g. the app went to the background).
  if (/user cancell?ed|\(code: 5\)/i.test(text)) return 'cancelled';
  if (/no biometrics|no hardware|hardware not present|authentication is unsupported/i.test(text)) return 'unavailable';
  return 'failed';
}

export function createKeyStore(
  store: SecureStoreLike,
  randomBytes: (length: number) => Promise<Uint8Array>,
): KeyStore {
  // The id goes in hashed because SecureStore only accepts [A-Za-z0-9._-] and replacing characters would collide ids.
  const plain = (userId: string): SecureStoreOptions => {
    if (!userId.trim()) throw new Error('user id required');
    return {
      keychainService: `xiaolee_stellar_${toHex(nacl.hash(utf8(userId)).slice(0, 16))}`,
      keychainAccessible: store.WHEN_UNLOCKED_THIS_DEVICE_ONLY,
    };
  };
  const locked = (userId: string): SecureStoreOptions => ({
    ...plain(userId),
    requireAuthentication: true,
    authenticationPrompt: 'Confirm it’s you',
  });
  const itemName = (slot: string) => `stellar_key_${slot}`;

  async function pointer(userId: string): Promise<{ publicKey: string; slot: string } | null> {
    const raw = await store.getItemAsync(POINTER, plain(userId));
    if (raw === null) return null;
    const match = POINTER_FORMAT.exec(raw);
    if (!match) throw new Error('corrupted key pointer');
    return { publicKey: match[1], slot: match[2] };
  }

  return {
    publicKey: async (userId) => (await pointer(userId))?.publicKey ?? null,

    async load(userId) {
      try {
        const current = await pointer(userId);
        if (!current) return { status: 'missing' };
        const secret = await store.getItemAsync(itemName(current.slot), locked(userId));
        if (secret === null) return { status: 'invalidated' };
        const key = Keypair.fromSecret(secret);
        return key.publicKey() === current.publicKey ? { status: 'ok', key } : { status: 'failed' };
      } catch (error) {
        return { status: classify(error) };
      }
    },

    async save(userId, key) {
      try {
        const previous = await pointer(userId);
        const slot = toHex(await randomBytes(16));
        await store.setItemAsync(itemName(slot), key.secret(), locked(userId));
        await store.setItemAsync(POINTER, `${key.publicKey()}.${slot}`, plain(userId));
        // Same key written again (recovery): the old item is a copy. An item of a different key is not deleted.
        if (previous?.publicKey === key.publicKey()) {
          await store.deleteItemAsync(itemName(previous.slot), locked(userId)).catch(() => {});
        }
        return { status: 'ok' };
      } catch (error) {
        return { status: classify(error) };
      }
    },
  };
}
