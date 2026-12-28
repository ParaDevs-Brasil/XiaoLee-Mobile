import { apiFetch, ApiError } from '@/api/client';
import type { SignedStellarBackup, StellarBackup } from '@/lib/stellar/backup';

/** `/v1/stellar/wallet` routes (`backend/server/stellar_wallet_routes.py`). With the flag off, they all return 404. */
const BASE = '/v1/stellar/wallet';

export interface StellarWalletView {
  account: string | null;
  /** The account exists on the network and can already receive USDC. */
  ready: boolean;
  usdc: string | null;
  network: 'testnet';
}

export const stellarApi = {
  getWallet: () => apiFetch<StellarWalletView>(BASE),

  challenge: (account: string) =>
    apiFetch<{ xdr: string; network_passphrase: string }>(`${BASE}/challenge`, { method: 'POST', json: { account } }),

  link: (signedXdr: string) =>
    apiFetch<StellarWalletView>(`${BASE}/link`, { method: 'POST', json: { signed_xdr: signedXdr } }),

  setup: () => apiFetch<{ unsigned_xdr: string; network_passphrase: string }>(`${BASE}/setup`, { method: 'POST' }),

  // Waits for network confirmation, so it gets a longer timeout than the default.
  submitSetup: (signedXdr: string) =>
    apiFetch<StellarWalletView>(`${BASE}/setup/submit`, {
      method: 'POST',
      json: { signed_xdr: signedXdr },
      timeoutMs: 60_000,
    }),

  putBackup: async (backup: SignedStellarBackup): Promise<void> => {
    await apiFetch<null>(`${BASE}/backup`, { method: 'PUT', json: backup });
  },

  /** `null` = there was never a backup. Any other error propagates: a network failure is not "no backup". */
  getBackup: async (): Promise<StellarBackup | null> => {
    try {
      return await apiFetch<StellarBackup>(`${BASE}/backup`);
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) return null;
      throw error;
    }
  },
};

export type StellarApi = typeof stellarApi;
