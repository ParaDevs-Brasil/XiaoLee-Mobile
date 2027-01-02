/**
 * Only for the node tests: a reserved payment as the backend and Horizon would describe it, with random keys.
 * The transactions are built here on purpose, without the code under test.
 */
import * as S from '@stellar/stellar-sdk/base';

import type { EscrowView } from '@/api/stellar';

import { toHex } from './bytes';

export const NOW = 1_800_000_000;
export const NET = S.Networks.TESTNET;
export const ISSUER = 'GBBD47IF6LWK7P7MDEVSCWR7DPUWV3NY3DTQEVFL4NAT4AQH3ZLLFLA5';
export const USDC = new S.Asset('USDC', ISSUER);
export const { Operation: Op } = S;
const SEQ = '27433519487647746';
/** Sequence of the brand before the deposit. */
const BRAND_SEQ = '77';

export interface TxOpts {
  source: string;
  /** Sequence of the account before this transaction. */
  seq: string;
  ops: any[];
  min?: number;
  max: number;
  fee?: string;
  net?: string;
  tweak?: (b: any) => void;
}
export function buildTx(o: TxOpts) {
  const b = new S.TransactionBuilder(new S.Account(o.source, o.seq), {
    fee: o.fee ?? '100',
    networkPassphrase: o.net ?? NET,
    timebounds: { minTime: o.min ?? 0, maxTime: o.max },
  });
  o.ops.forEach((op) => b.addOperation(op));
  o.tweak?.(b);
  return b.build();
}

export const closeOps = (payTo: string, amount: string, asset = USDC) => [
  Op.payment({ destination: payTo, asset, amount }),
  Op.changeTrust({ asset, limit: '0' }),
  Op.accountMerge({ destination: payTo }),
];

/** Same shape as a real `GET /accounts/{id}` of an escrow on Testnet, without the fields nobody reads. */
export function horizonAccount(
  e: { escrow: string; brand: string; creator: string; amount: string; sequence: string; refundHash: Uint8Array },
  balance: string,
): any {
  const opened = Number(BigInt(e.sequence) >> BigInt(32));
  return {
    id: e.escrow,
    account_id: e.escrow,
    sequence: e.sequence,
    subentry_count: 4,
    last_modified_ledger: opened + 3,
    latest_ledger: opened + 200,
    thresholds: { low_threshold: 2, med_threshold: 2, high_threshold: 2 },
    flags: { auth_required: false, auth_revocable: false, auth_immutable: false, auth_clawback_enabled: false },
    balances: [
      {
        balance, limit: e.amount, last_modified_ledger: opened + (Number(balance) ? 100 : 1), buying_liabilities: '0.0000000', selling_liabilities: '0.0000000',
        is_authorized: true, asset_type: 'credit_alphanum4', asset_code: 'USDC', asset_issuer: ISSUER,
      },
      { balance: '0.0000000', asset_type: 'native' },
    ],
    signers: [
      { weight: 1, key: e.brand, type: 'ed25519_public_key' },
      { weight: 1, key: e.creator, type: 'ed25519_public_key' },
      { weight: 2, key: S.StrKey.encodePreAuthTx(e.refundHash as any), type: 'preauth_tx' },
      { weight: 0, key: e.escrow, type: 'ed25519_public_key' },
    ],
    data: {},
    num_sponsoring: 0,
    num_sponsored: 6,
  };
}

/** A party's wallet. `escrow`: to place it in time, before or after the deposit arrived. */
export function walletAccount(address: string, escrow: any, deposited: boolean): any {
  const [line] = escrow.balances;
  return {
    account_id: address,
    sequence: deposited ? (BigInt(BRAND_SEQ) + BigInt(1)).toString() : BRAND_SEQ,
    sequence_ledger: deposited ? line.last_modified_ledger : line.last_modified_ledger - 50,
    latest_ledger: escrow.latest_ledger,
    balances: [
      {
        balance: '5.0000000', limit: '922337203685.4775807', buying_liabilities: '0.0000000', is_authorized: true,
        asset_type: 'credit_alphanum4', asset_code: 'USDC', asset_issuer: ISSUER,
      },
      { balance: '0.0000000', asset_type: 'native' },
    ],
  };
}

export function scenario(amount = '12.5', deadline = NOW + 86_400) {
  const [brand, creator, escrow] = [0, 1, 2].map(() => S.Keypair.random());
  const [B, C, E] = [brand, creator, escrow].map((k) => k.publicKey());
  const refund = buildTx({ source: E, seq: SEQ, ops: closeOps(B, amount), min: deadline, max: 0 });
  const view: EscrowView = {
    escrow_account: E, brand_account: B, creator_account: C, asset: `USDC:${ISSUER}`, amount,
    deadline: new Date(deadline * 1000).toISOString().replace('.000Z', 'Z'),
    status: 'created', approved: false,
    refund_xdr: refund.toXDR(), refund_hash: toHex(refund.hash()),
    setup_tx_hashes: ['a', 'b'], fund_tx_hash: null, close_tx_hash: null,
    explorer_url: `https://stellar.expert/explorer/testnet/account/${E}`,
  };
  const account = (balance: string) =>
    horizonAccount({ escrow: E, brand: B, creator: C, amount, sequence: SEQ, refundHash: refund.hash() }, balance);
  const chain = (funded: boolean) => {
    const record = account(funded ? amount : '0.0000000');
    return { brand: walletAccount(B, record, funded), creator: walletAccount(C, record, false), escrow: record };
  };
  return {
    brand, creator, escrow, B, C, E, amount, deadline, view,
    /** What Horizon shows before and after the deposit. */
    empty: chain(false),
    full: chain(true),
    /** What the backend should send; each test changes one thing. */
    fundTx: (o: Partial<TxOpts> = {}) =>
      buildTx({ source: B, seq: BRAND_SEQ, ops: [Op.payment({ destination: E, asset: USDC, amount })], max: NOW + 300, ...o }),
    releaseTx: (o: Partial<TxOpts> = {}) =>
      buildTx({ source: E, seq: SEQ, ops: closeOps(C, amount), max: deadline, ...o }),
  };
}

export const wrap = (tx: { toXDR(): string }) => ({ xdr: tx.toXDR(), network_passphrase: NET as string });
