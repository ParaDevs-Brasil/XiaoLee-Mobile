/** Wires the Stellar wallet and reserved payment flows to the device. The only file here that imports native modules. */
import * as Crypto from 'expo-crypto';
import * as SecureStore from 'expo-secure-store';
import { Platform } from 'react-native';
import * as NativePasskeys from 'react-native-passkeys';

import { escrowApi, stellarApi } from '@/api/stellar';
import { getSession } from '@/lib/session';

import { createEscrowFlow, type EscrowFlow } from './escrow-flow';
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

const keys = createKeyStore(SecureStore, randomBytes);
const currentUserId = async () => (await getSession())?.twitterUserId ?? null;
const nowSeconds = () => Math.floor(Date.now() / 1000);

export const stellarFlow = createStellarFlow({
  api: stellarApi,
  keys,
  passkeys: createPasskeys(NativePasskeys, RP_ID, randomBytes),
  currentUserId,
  canUseBiometrics: () => Platform.OS !== 'web' && SecureStore.canUseBiometricAuthentication(),
  randomBytes,
  nowSeconds,
});

/** A constant on purpose: the check is only worth something if the backend cannot choose who answers it. */
const HORIZON_URL = 'https://horizon-testnet.stellar.org';
const HORIZON_TIMEOUT_MS = 15_000;

async function readAccount(address: string): Promise<unknown> {
  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), HORIZON_TIMEOUT_MS);
  try {
    const response = await fetch(`${HORIZON_URL}/accounts/${encodeURIComponent(address)}`, {
      headers: { Accept: 'application/json' },
      signal: controller.signal,
    });
    if (response.status === 404) return null;
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    // Several servers answer, not always at the same ledger: the checks need to know which one this record shows.
    return { ...(await response.json()), latest_ledger: Number(response.headers.get('Latest-Ledger')) };
  } finally {
    clearTimeout(timeoutId);
  }
}

export const escrowFlow: EscrowFlow = createEscrowFlow({
  api: escrowApi,
  getWallet: stellarApi.getWallet,
  keys,
  readAccount,
  currentUserId,
  nowSeconds,
});
