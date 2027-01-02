/**
 * Checks a reserved payment on the phone before the person confirms it: the account on the network against what the
 * screen shows, and then the transaction. Port of `check_escrow_account` and `check_refund_tx` in
 * `backend/server/integrations/stellar_escrow.py`, plus the states that would block closing the account.
 *
 * The backend is treated as possibly malicious. The account records come straight from Horizon, and every transaction
 * is rebuilt here: the refund and the release from the `EscrowView` alone, the deposit with the hash check of `tx.ts`.
 * No React Native imports: runs under `node --experimental-strip-types`.
 */
import {
  Account,
  Asset,
  type Keypair,
  Operation,
  StrKey,
  type Transaction,
  TransactionBuilder,
} from '@stellar/stellar-sdk/base';

import type { EscrowAction, EscrowView } from '@/api/stellar';

import { toHex } from './bytes';
import { deadlineSeconds, FUNDING_MARGIN_S } from './escrow-view';
import {
  check,
  checkWindow,
  decode,
  NETWORK_PASSPHRASE,
  requireSameHash,
  TxRefused,
  type UnsignedTx,
  USDC_ISSUER,
} from './tx';

const USDC = new Asset('USDC', USDC_ISSUER);
/** Per operation, in stroops. Part of the hash of the refund and of the release: must match the backend. */
const BASE_FEE = '100';

/** The fields we read from Horizon's `/accounts/{id}`. */
export interface HorizonAccount {
  account_id: string;
  sequence: string;
  /** Ledger where `sequence` last moved. Missing while the account has never sent anything. */
  sequence_ledger?: number;
  /** Ledger this record describes: Horizon's `Latest-Ledger` header, added by `device.ts`. */
  latest_ledger: number;
  subentry_count: number;
  last_modified_ledger: number;
  num_sponsoring: number;
  thresholds: { low_threshold: number; med_threshold: number; high_threshold: number };
  flags: Record<string, boolean>;
  signers: { key: string; weight: number }[];
  balances: {
    asset_type: string;
    asset_code?: string;
    asset_issuer?: string;
    balance: string;
    limit?: string;
    buying_liabilities?: string;
    is_authorized?: boolean;
    last_modified_ledger?: number;
  }[];
}

/**
 * The three accounts of a reserved payment, as read from Horizon; `null` = it does not exist.
 * The brand must be read BEFORE the escrow: see `checkChain`.
 */
export interface Chain {
  brand: unknown;
  creator: unknown;
  escrow: unknown;
}

/** Refusals that have an innocent explanation, so the screen can say what to do. Everything else is `TxRefused`. */
export type Blocked = 'moved' | 'foreign_deposit' | 'creator_not_ready' | 'brand_missing';
export class EscrowBlocked extends TxRefused {
  readonly why: Blocked;
  constructor(why: Blocked) {
    super(why);
    this.why = why;
  }
}
function expect(ok: boolean, why: Blocked): asserts ok {
  if (!ok) throw new EscrowBlocked(why);
}

/** Exact amount in the smallest unit (7 decimals). Never goes through `number`. */
export function toStroops(amount: unknown): bigint {
  const match = typeof amount === 'string' ? /^(0|[1-9]\d{0,11})(?:\.(\d{1,7}))?$/.exec(amount) : null;
  check(match !== null, 'amount');
  return BigInt(match[1] + (match[2] ?? '').padEnd(7, '0'));
}

/** Only `G...`: an `M...` address could be one of the parties in disguise. */
export const isAccount = (address: string): boolean => StrKey.isValidEd25519PublicKey(address);

/** What can be checked without the network: the numbers on the screen make sense. */
export function checkView(escrow: EscrowView): void {
  const { escrow_account, brand_account, creator_account } = escrow;
  const accounts = [escrow_account, brand_account, creator_account];
  check(accounts.every(isAccount) && new Set(accounts).size === 3, 'accounts');
  check(escrow.asset === `USDC:${USDC_ISSUER}`, 'asset');
  check(toStroops(escrow.amount) > BigInt(0), 'amount');
  check(deadlineSeconds(escrow) > 0, 'deadline');
}

/** Pays the whole amount, removes the USDC line and closes the account into whoever was paid. */
function closeTx(escrow: EscrowView, payTo: string, account: HorizonAccount, min: number, max: number): Transaction {
  const builder = new TransactionBuilder(new Account(escrow.escrow_account, account.sequence), {
    fee: BASE_FEE,
    networkPassphrase: NETWORK_PASSPHRASE,
    timebounds: { minTime: min, maxTime: max },
  });
  return builder
    .addOperation(Operation.payment({ destination: payTo, asset: USDC, amount: escrow.amount }))
    .addOperation(Operation.changeTrust({ asset: USDC, limit: '0' }))
    .addOperation(Operation.accountMerge({ destination: payTo }))
    .build();
}

/** Valid from the deadline on, with no end. */
const refundTx = (escrow: EscrowView, account: HorizonAccount) =>
  closeTx(escrow, escrow.brand_account, account, deadlineSeconds(escrow), 0);

/** Same sequence as the refund, so only one of them can ever happen. Valid until the deadline. */
const releaseTx = (escrow: EscrowView, account: HorizonAccount) =>
  closeTx(escrow, escrow.creator_account, account, 0, deadlineSeconds(escrow));

function verify(account: HorizonAccount, escrow: EscrowView, funded: boolean, nowS: number): void {
  checkView(escrow);
  const amount = toStroops(escrow.amount);
  const deadline = deadlineSeconds(escrow);
  check(funded ? nowS < deadline : nowS + FUNDING_MARGIN_S <= deadline, 'deadline too close');
  check(account.account_id === escrow.escrow_account, 'another account');

  // The refund is rebuilt with the sequence the account has NOW: the same hash also proves that it can still be used.
  check(/^\d{1,19}$/.test(account.sequence), 'sequence');
  const hash = refundTx(escrow, account).hash();
  check(escrow.refund_hash === toHex(hash), 'refund hash');
  const published = decode({ xdr: escrow.refund_xdr, network_passphrase: NETWORK_PASSPHRASE });
  check(toHex(published.hash()) === toHex(hash), 'refund transaction');

  const expected = new Map([
    [escrow.brand_account, 1],
    [escrow.creator_account, 1],
    [StrKey.encodePreAuthTx(hash), 2],
  ]);
  const signers = account.signers.filter((signer) => signer.weight !== 0);
  check(
    signers.length === 3 &&
      new Set(signers.map((signer) => signer.key)).size === 3 &&
      signers.every((signer) => expected.get(signer.key) === signer.weight),
    'signers',
  );
  const { low_threshold, med_threshold, high_threshold } = account.thresholds;
  check(low_threshold === 2 && med_threshold === 2 && high_threshold === 2, 'thresholds');

  const lines = account.balances.filter((balance) => balance.asset_type !== 'native');
  check(lines.length === 1, 'balances');
  const [line] = lines;
  check(line.asset_code === 'USDC' && line.asset_issuer === USDC_ISSUER && line.is_authorized === true, 'USDC line');
  check(toStroops(line.limit) === amount, 'limit');
  check(toStroops(line.balance) === (funded ? amount : BigInt(0)), 'balance');

  // Both the release and the refund end by closing the account. Anything below makes that fail, and the money would
  // stay locked: extra entries (an offer, a data entry), a locked account, sponsoring others, a sequence in the future.
  check(account.subentry_count === 4, 'extra entries'); // 1 USDC line + 3 signers
  check(account.flags.auth_immutable === false, 'immutable account');
  check(account.num_sponsoring === 0, 'sponsors others');
  check(BigInt(account.sequence) >> BigInt(32) < BigInt(account.last_modified_ledger), 'sequence too high');
}

/**
 * Throws `TxRefused` unless the account on the network is exactly the reserved payment on the screen.
 * `funded`: it must hold the whole amount (approve, release) or nothing at all (deposit).
 */
export function verifyEscrow(
  account: unknown,
  escrow: EscrowView,
  funded: boolean,
  nowS: number,
): asserts account is HorizonAccount {
  refusing(() => verify(account as HorizonAccount, escrow, funded, nowS));
}

/** Records come as `unknown`: a missing field or a number that does not fit is a refusal, not a crash. */
function refusing(run: () => void): void {
  try {
    run();
  } catch (error) {
    if (error instanceof TxRefused) throw error;
    throw new TxRefused('malformed escrow or account');
  }
}

/** The account has an authorized USDC line with room for the whole amount. */
function canReceive(account: HorizonAccount, amount: bigint): boolean {
  const line = account.balances.find((b) => b.asset_code === 'USDC' && b.asset_issuer === USDC_ISSUER);
  if (!line || line.is_authorized !== true) return false;
  return toStroops(line.limit) - toStroops(line.balance) - toStroops(line.buying_liabilities) >= amount;
}

/**
 * Throws unless the escrow and both parties are ready for this action.
 *
 * Two signed deposits must never be usable at the same time: the backend could hold one back until this payment is
 * closed, open the address again with the key it kept, and send it there. Nothing is remembered on the phone, so this
 * also holds after a restart or on another phone:
 * - a deposit always uses the brand's next sequence (`checkEscrowTx`), so a retry replaces the previous one. If the
 *   previous one did land, the escrow, seen at that ledger or later, is not empty and we stop here;
 * - before approving, the brand's sequence must have moved when the money arrived or later. Otherwise somebody else
 *   deposited, and the brand's own signed deposit could still be waiting;
 * - after the deadline no deposit is valid (`checkEscrowTx`), so the refund has the same protection.
 */
function ready(action: EscrowAction, chain: Chain, escrow: EscrowView, nowS: number): void {
  verifyEscrow(chain.escrow, escrow, action !== 'fund', nowS);
  const brand = chain.brand as HorizonAccount | null;
  const creator = chain.creator as HorizonAccount | null;

  if (action === 'release') return readyToReceive(creator, escrow); // the brand has no part in it any more
  expect(brand !== null, 'brand_missing'); // the refund goes there
  check(brand.account_id === escrow.brand_account, 'another brand account');
  const arrived = Number(chain.escrow.balances.find((b) => b.asset_type !== 'native')?.last_modified_ledger);
  const moved = brand.sequence_ledger ?? 0;
  // Horizon is several servers, and one may be behind: each record must include what the other already shows.
  expect(chain.escrow.latest_ledger >= moved && brand.latest_ledger >= arrived, 'moved');
  if (action === 'approve') expect(moved >= arrived, 'foreign_deposit');

  readyToReceive(creator, escrow);
}

function readyToReceive(creator: HorizonAccount | null, escrow: EscrowView): void {
  // A release that fails inside a ledger uses up the sequence of the refund, and the money stays locked.
  expect(creator !== null, 'creator_not_ready');
  check(creator.account_id === escrow.creator_account, 'another creator account');
  expect(canReceive(creator, toStroops(escrow.amount)), 'creator_not_ready');
}

export function checkChain(action: EscrowAction, chain: Chain, escrow: EscrowView, nowS: number): void {
  refusing(() => ready(action, chain, escrow, nowS));
}

/** Verifies the accounts and then the received transaction. Returns what may be signed; throws `TxRefused` otherwise. */
export function checkEscrowTx(
  action: EscrowAction,
  input: UnsignedTx,
  chain: Chain,
  escrow: EscrowView,
  nowS: number,
): Transaction {
  checkChain(action, chain, escrow, nowS);
  const tx = decode(input);
  if (action !== 'fund') {
    // Approve and release are the same transaction, and nothing in it is the backend's choice.
    const release = releaseTx(escrow, chain.escrow as HorizonAccount);
    check(toHex(release.hash()) === toHex(tx.hash()), 'not the expected transaction');
    return release;
  }
  // Only the short validity is the backend's choice.
  check(tx.source === escrow.brand_account, 'source');
  const { sequence } = chain.brand as HorizonAccount;
  check(/^\d{1,19}$/.test(sequence), 'brand sequence');
  expect(BigInt(tx.sequence) === BigInt(sequence) + BigInt(1), 'moved');
  check(tx.fee === BASE_FEE, 'fee');
  checkWindow(tx, nowS);
  // Held back until the refund opens, the deposit could land when it was already spent on an empty account.
  check(Number(tx.timeBounds?.maxTime) < deadlineSeconds(escrow), 'valid at the deadline');
  requireSameHash(tx, [Operation.payment({ destination: escrow.escrow_account, asset: USDC, amount: escrow.amount })]);
  return tx;
}

/** Checks everything again and signs with the key of the party this action belongs to. Returns the signed XDR. */
export function signEscrowTx(
  action: EscrowAction,
  input: UnsignedTx,
  chain: Chain,
  escrow: EscrowView,
  key: Keypair,
  nowS: number,
): string {
  const tx = checkEscrowTx(action, input, chain, escrow, nowS);
  check(key.publicKey() === (action === 'release' ? escrow.creator_account : escrow.brand_account), 'another key');
  tx.sign(key);
  return tx.toXDR();
}
