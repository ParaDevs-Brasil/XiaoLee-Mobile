/**
 * Checks and signs the only two transactions accepted to open the wallet: the key ownership challenge (SEP-10) and
 * the sponsored account setup. Reserved payments (`escrow.ts`) use the exported helpers. The backend is treated as
 * possibly malicious: network, domain and USDC issuer are constants defined here, never taken from the response.
 *
 * Besides checking the fields, each function rebuilds the expected transaction and requires the SAME hash. Whatever
 * we forgot to check (memo, preconditions, extra signers, trustline limit) changes the hash and is rejected.
 * No React Native imports: runs under `node --experimental-strip-types`.
 */
import {
  Account,
  Asset,
  FeeBumpTransaction,
  type Keypair,
  Networks,
  Operation,
  StrKey,
  type Transaction,
  TransactionBuilder,
  type xdr,
} from '@stellar/stellar-sdk/base';

import { fromBase64, toHex } from './bytes';

export const NETWORK_PASSPHRASE = Networks.TESTNET;
export const HOME_DOMAIN = 'xiaolee.app';
/** Circle's Testnet USDC, the same as in `backend/server/settings.py`. */
export const USDC_ISSUER = 'GBBD47IF6LWK7P7MDEVSCWR7DPUWV3NY3DTQEVFL4NAT4AQH3ZLLFLA5';

/** The phone's clock may be wrong; this is the same tolerance usually used for SEP-10. */
const CLOCK_SKEW_S = 300;
/** Maximum validity window accepted for either of the two. */
const MAX_WINDOW_S = 900;

/** What the backend returns from `/challenge` and `/setup`. */
export interface UnsignedTx {
  xdr: string;
  network_passphrase: string;
}

/** The transaction is not the expected one. The message is technical, for logs; it does not go to the screen. */
export class TxRefused extends Error {}

export function check(ok: boolean, reason: string): asserts ok {
  if (!ok) throw new TxRefused(reason);
}

/** Our network and a plain transaction; everything else about it is still unchecked. */
export function decode(input: UnsignedTx): Transaction {
  check(input.network_passphrase === NETWORK_PASSPHRASE, 'network');
  let tx: Transaction | FeeBumpTransaction;
  try {
    tx = TransactionBuilder.fromXDR(input.xdr, NETWORK_PASSPHRASE);
  } catch {
    throw new TxRefused('malformed');
  }
  check(!(tx instanceof FeeBumpTransaction), 'fee bump');
  return tx;
}

/** Valid now and only for a short time: a signed transaction must not be kept to be sent much later. */
export function checkWindow(tx: Transaction, nowS: number): void {
  const min = Number(tx.timeBounds?.minTime ?? NaN);
  const max = Number(tx.timeBounds?.maxTime ?? NaN);
  check(min <= nowS + CLOCK_SKEW_S, 'not valid yet');
  check(max >= nowS - CLOCK_SKEW_S, 'expired');
  check(max <= nowS + CLOCK_SKEW_S + MAX_WINDOW_S, 'valid for too long');
}

function parse(input: UnsignedTx, us: string, nowS: number): Transaction {
  const tx = decode(input);
  // Only a G... account: an M... one could be our own account in disguise.
  check(StrKey.isValidEd25519PublicKey(tx.source) && tx.source !== us, 'source');
  checkWindow(tx, nowS);
  return tx;
}

/** Rebuilds the transaction with only what is expected and requires a hash identical to the received one. */
export function requireSameHash(tx: Transaction, operations: xdr.Operation[]): void {
  let expected: string;
  try {
    const previous = (BigInt(tx.sequence) - BigInt(1)).toString();
    const builder = new TransactionBuilder(new Account(tx.source, previous), {
      fee: String(Number(tx.fee) / operations.length), // the builder multiplies by the number of operations
      networkPassphrase: NETWORK_PASSPHRASE,
      timebounds: { minTime: tx.timeBounds!.minTime, maxTime: tx.timeBounds!.maxTime },
    });
    for (const op of operations) builder.addOperation(op);
    expected = toHex(builder.build().hash());
  } catch {
    throw new TxRefused('cannot rebuild');
  }
  check(expected === toHex(tx.hash()), 'not the expected transaction');
}

/** SEP-10 challenge: sequence 0 (never executes on the network) and ManageData only. Returns the signed XDR. */
export function signChallenge(input: UnsignedTx, key: Keypair, nowS: number): string {
  const us = key.publicKey();
  const tx = parse(input, us, nowS);
  check(tx.sequence === '0', 'challenge sequence');
  check(tx.operations.length === 2, 'challenge operations');
  const [auth] = tx.operations;
  check(auth.type === 'manageData' && auth.value != null, 'challenge operation');
  const nonce = new TextDecoder().decode(auth.value);
  try {
    fromBase64(nonce, 48);
  } catch {
    throw new TxRefused('challenge nonce');
  }
  requireSameHash(tx, [
    Operation.manageData({ name: `${HOME_DOMAIN} auth`, value: nonce, source: us }),
    Operation.manageData({ name: 'web_auth_domain', value: HOME_DOMAIN, source: tx.source }),
  ]);
  tx.sign(key);
  return tx.toXDR();
}

/**
 * Account setup: sponsorship of our key, account with 0, Circle's USDC and end of sponsorship.
 * No "create account" when it already exists: anyone can open an account at our address, and rejecting
 * that case would leave the person stuck. It is the same transaction with one operation fewer.
 */
export function signSetup(input: UnsignedTx, key: Keypair, nowS: number): string {
  const us = key.publicKey();
  const tx = parse(input, us, nowS);
  const { length } = tx.operations;
  check(length === 4 || length === 3, 'setup operations');
  // In the sponsor's operations the source may come empty or repeated; the two forms are equivalent.
  const sponsorSource = (index: number): { source?: string } => {
    const { source } = tx.operations[index];
    check(source === undefined || source === tx.source, 'operation source');
    return source === undefined ? {} : { source };
  };
  const create =
    length === 4 ? [Operation.createAccount({ destination: us, startingBalance: '0', ...sponsorSource(1) })] : [];
  requireSameHash(tx, [
    Operation.beginSponsoringFutureReserves({ sponsoredId: us, ...sponsorSource(0) }),
    ...create,
    Operation.changeTrust({ asset: new Asset('USDC', USDC_ISSUER), source: us }),
    Operation.endSponsoringFutureReserves({ source: us }),
  ]);
  tx.sign(key);
  return tx.toXDR();
}
