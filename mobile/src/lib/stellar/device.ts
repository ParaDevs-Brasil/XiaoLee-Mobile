/** Wires the Stellar wallet flow to the device. The only file here that imports native modules. */
import * as Crypto from 'expo-crypto';
import * as SecureStore from 'expo-secure-store';
import { Platform } from 'react-native';
import * as NativePasskeys from 'react-native-passkeys';

import { stellarApi } from '@/api/stellar';
import { getSession } from '@/lib/session';

import { createStellarFlow } from './flow';
import { createKeyStore } from './key-store';
import { createPasskeys } from './passkey';

/** Passkey domain, fixed at build time. Never comes from the backend. Changing it makes old backups inaccessible. */
const RP_ID = process.env.EXPO_PUBLIC_STELLAR_RP_ID?.trim() || 'www.xiaolee.app';

/**
 * Must be the Async version: in a development build, `Crypto.getRandomBytes` falls back to `Math.random`
 * when `nativeCallSyncHook` does not exist, and on React Native's new architecture it never exists.
 */
const randomBytes = (length: number) => Crypto.getRandomBytesAsync(length);

export const stellarFlow = createStellarFlow({
  api: stellarApi,
  keys: createKeyStore(SecureStore, randomBytes),
  passkeys: createPasskeys(NativePasskeys, RP_ID, randomBytes),
  currentUserId: async () => (await getSession())?.twitterUserId ?? null,
  canUseBiometrics: () => Platform.OS !== 'web' && SecureStore.canUseBiometricAuthentication(),
  randomBytes,
  nowSeconds: () => Math.floor(Date.now() / 1000),
});
