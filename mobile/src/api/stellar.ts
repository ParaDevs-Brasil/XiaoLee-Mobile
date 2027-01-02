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

/** `/v1/stellar/escrows` routes (`backend/server/stellar_escrow_routes.py`). */
const ESCROWS = '/v1/stellar/escrows';
/** The account comes from a route parameter; encoded, it cannot point to another route. */
const escrowPath = (account: string) => `${ESCROWS}/${encodeURIComponent(account)}`;

/** `approve` stores the brand's confirmation; `release` is the creator receiving the money. */
export type EscrowAction = 'fund' | 'approve' | 'release';
/** `expired`: never funded and the deadline passed. `closed`: closed in a way we do not recognize. */
export type EscrowStatus = 'created' | 'funded' | 'released' | 'refunded' | 'expired' | 'closed';

export interface EscrowView {
  escrow_account: string;
  brand_account: string;
  creator_account: string;
  /** `USDC:<issuer>` */
  asset: string;
  /** Decimal string, up to 7 decimals. Never convert it to a number. */
  amount: string;
  /** ISO 8601, UTC. */
  deadline: string;
  status: EscrowStatus;
  approved: boolean;
  refund_xdr: string;
  refund_hash: string;
  setup_tx_hashes: string[];
  fund_tx_hash: string | null;
  close_tx_hash: string | null;
  explorer_url: string;
}

export const escrowApi = {
  list: () => apiFetch<EscrowView[]>(ESCROWS),

  get: (account: string) => apiFetch<EscrowView>(escrowPath(account)),

  // Two transactions confirmed on the network, one after the other.
  create: (input: { creator_account: string; amount: string; deadline: number }) =>
    apiFetch<EscrowView>(ESCROWS, { method: 'POST', json: input, timeoutMs: 180_000 }),

  // The backend reads several accounts on the network before answering.
  tx: (account: string, action: EscrowAction) =>
    apiFetch<{ unsigned_xdr: string; network_passphrase: string }>(`${escrowPath(account)}/tx`, {
      method: 'POST',
      json: { action },
      timeoutMs: 30_000,
    }),

  submit: (account: string, action: EscrowAction, signedXdr: string) =>
    apiFetch<EscrowView>(`${escrowPath(account)}/submit`, {
      method: 'POST',
      json: { action, signed_xdr: signedXdr },
      timeoutMs: 90_000,
    }),
};

export type EscrowApi = typeof escrowApi;
