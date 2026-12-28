/**
 * What the app agrees to sign in the Stellar wallet. Run with:
 *   node --experimental-strip-types src/lib/stellar/tx.test.ts
 */
import assert from 'node:assert/strict';

import * as S from '@stellar/stellar-sdk/base';

import './test-resolve.ts';

const { signChallenge, signSetup, TxRefused, USDC_ISSUER, HOME_DOMAIN } = await import('./tx.ts');
const { Operation: Op } = S;

function test(name: string, fn: () => void) {
  fn();
  console.log(`ok - ${name}`);
}

const NOW = 1_800_000_000;
const us = S.Keypair.random();
const server = S.Keypair.random();
const other = S.Keypair.random();
const U = us.publicKey();
const NET = S.Networks.TESTNET;
const usdc = new S.Asset('USDC', USDC_ISSUER);
const nonce = Buffer.alloc(48, 7).toString('base64');
const muxedUs = new S.MuxedAccount(new S.Account(U, '0'), '1').accountId();

interface Opts {
  ops: any[];
  seq?: string;
  source?: string;
  min?: number;
  max?: number;
  net?: string;
  tweak?: (b: any) => void;
}
function build(o: Opts) {
  const src = o.source ?? server.publicKey();
  const account = src.startsWith('M') ? S.MuxedAccount.fromAddress(src, o.seq ?? '41') : new S.Account(src, o.seq ?? '41');
  const b = new S.TransactionBuilder(account, {
    fee: '100',
    networkPassphrase: o.net ?? NET,
    timebounds: { minTime: o.min ?? 0, maxTime: o.max ?? NOW + 300 },
  });
  o.ops.forEach((op) => b.addOperation(op));
  o.tweak?.(b);
  const tx = b.build();
  tx.sign(server);
  return tx;
}
const wrap = (tx: { toXDR(): string }) => ({ xdr: tx.toXDR(), network_passphrase: NET });

const setupOps = () => [
  Op.beginSponsoringFutureReserves({ sponsoredId: U }),
  Op.createAccount({ destination: U, startingBalance: '0' }),
  Op.changeTrust({ asset: usdc, source: U }),
  Op.endSponsoringFutureReserves({ source: U }),
];
const chOps = (domain = HOME_DOMAIN, source = U, value = nonce) => [
  Op.manageData({ name: `${domain} auth`, value, source }),
  Op.manageData({ name: 'web_auth_domain', value: HOME_DOMAIN, source: server.publicKey() }),
];
const ch = (o: Partial<Opts> = {}) => build({ ops: chOps(), seq: '-1', min: NOW, ...o });
const swap = (i: number, ...op: any[]) => {
  const ops = setupOps();
  ops.splice(i, 1, ...op);
  return ops;
};

function signedByUs(xdr: string) {
  const tx = S.TransactionBuilder.fromXDR(xdr, NET);
  return tx.signatures.length === 2 && us.verify(tx.hash(), tx.signatures[1].signature.toBytes());
}

test('signs the expected challenge and setup, keeping the server signature', () => {
  assert.ok(signedByUs(signChallenge(wrap(ch()), us, NOW)));
  assert.ok(signedByUs(signSetup(wrap(build({ ops: setupOps() })), us, NOW)));
});

test('accepts an explicit sponsor source and a small clock difference', () => {
  const s = server.publicKey();
  const ops = [
    Op.beginSponsoringFutureReserves({ sponsoredId: U, source: s }),
    Op.createAccount({ destination: U, startingBalance: '0', source: s }),
    ...setupOps().slice(2),
  ];
  assert.ok(signSetup(wrap(build({ ops })), us, NOW));
  assert.ok(signChallenge(wrap(ch({ min: NOW + 60, max: NOW + 360 })), us, NOW));
});

test('account already opened by someone else: accepts the setup without "create account"', () => {
  const [begin, , trust, end] = setupOps();
  assert.ok(signedByUs(signSetup(wrap(build({ ops: [begin, trust, end] })), us, NOW)));
});

const feeBump = () =>
  S.TransactionBuilder.buildFeeBumpTransaction(server.publicKey(), '200', build({ ops: setupOps() }), NET);

const badSetup: Record<string, () => { xdr: string; network_passphrase: string }> = {
  'fee bump': () => wrap(feeBump()),
  'invalid xdr': () => ({ xdr: 'AAAA', network_passphrase: NET }),
  'different declared network': () => ({ ...wrap(build({ ops: setupOps() })), network_passphrase: S.Networks.PUBLIC }),
  'source is our account': () => wrap(build({ ops: setupOps(), source: U })),
  'source is our muxed account': () => wrap(build({ ops: setupOps(), source: muxedUs })),
  'sponsors another account': () => wrap(build({ ops: swap(0, Op.beginSponsoringFutureReserves({ sponsoredId: other.publicKey() })) })),
  'sponsorship coming from us': () => wrap(build({ ops: swap(0, Op.beginSponsoringFutureReserves({ sponsoredId: U, source: U })) })),
  'creates another account': () => wrap(build({ ops: swap(1, Op.createAccount({ destination: other.publicKey(), startingBalance: '0' })) })),
  'creates the account with a balance': () => wrap(build({ ops: swap(1, Op.createAccount({ destination: U, startingBalance: '1' })) })),
  'creates the account from us': () => wrap(build({ ops: swap(1, Op.createAccount({ destination: U, startingBalance: '0', source: U })) })),
  'USDC from another issuer': () => wrap(build({ ops: swap(2, Op.changeTrust({ asset: new S.Asset('USDC', other.publicKey()), source: U })) })),
  'another asset': () => wrap(build({ ops: swap(2, Op.changeTrust({ asset: new S.Asset('USDT', USDC_ISSUER), source: U })) })),
  'reduced USDC limit': () => wrap(build({ ops: swap(2, Op.changeTrust({ asset: usdc, limit: '1', source: U })) })),
  'USDC without source': () => wrap(build({ ops: swap(2, Op.changeTrust({ asset: usdc })) })),
  'payment in place of USDC': () => wrap(build({ ops: swap(2, Op.payment({ destination: other.publicKey(), asset: usdc, amount: '1', source: U })) })),
  'hidden signer change': () => wrap(build({ ops: swap(3, Op.setOptions({ masterWeight: 0, source: U })) })),
  'extra operation': () => wrap(build({ ops: swap(3, Op.setOptions({ masterWeight: 0, source: U }), setupOps()[3]) })),
  'missing operation': () => wrap(build({ ops: setupOps().slice(0, 3) })),
  'no create account, another issuer': () =>
    wrap(build({ ops: [setupOps()[0], Op.changeTrust({ asset: new S.Asset('USDC', other.publicKey()), source: U }), setupOps()[3]] })),
  'no create account, payment instead': () =>
    wrap(build({ ops: [setupOps()[0], Op.payment({ destination: other.publicKey(), asset: usdc, amount: '1', source: U }), setupOps()[3]] })),
  'only begins and ends the sponsorship': () => wrap(build({ ops: [setupOps()[0], setupOps()[3]] })),
  'swapped order': () => wrap(build({ ops: setupOps().reverse() })),
  memo: () => wrap(build({ ops: setupOps(), tweak: (b) => b.addMemo(S.Memo.text('oi')) })),
  'extra precondition': () => wrap(build({ ops: setupOps(), tweak: (b) => b.setLedgerbounds(1, 2) })),
  expired: () => wrap(build({ ops: setupOps(), max: NOW - 301 })),
  'no deadline': () => wrap(build({ ops: setupOps(), max: 0 })),
  'deadline too far': () => wrap(build({ ops: setupOps(), max: NOW + 86_400 })),
  'not yet valid': () => wrap(build({ ops: setupOps(), min: NOW + 400, max: NOW + 500 })),
  'challenge in place of setup': () => wrap(ch()),
};
for (const [name, make] of Object.entries(badSetup)) {
  test(`setup, rejects: ${name}`, () => assert.throws(() => signSetup(make(), us, NOW), TxRefused));
}

const badChallenge: Record<string, () => { xdr: string; network_passphrase: string }> = {
  'sequence that would execute on the network': () => wrap(ch({ seq: '0' })),
  'another domain': () => wrap(ch({ ops: chOps('evil.com') })),
  "someone else's account": () => wrap(ch({ ops: chOps(HOME_DOMAIN, other.publicKey()) })),
  'value that is not a nonce': () => wrap(ch({ ops: chOps(HOME_DOMAIN, U, 'I authorize all') })),
  'source is our account': () => wrap(ch({ source: U })),
  'payment alongside': () => wrap(ch({ ops: [chOps()[0], Op.payment({ destination: other.publicKey(), asset: usdc, amount: '1', source: U })] })),
  'extra data in our name': () => wrap(ch({ ops: [chOps()[0], Op.manageData({ name: 'web_auth_domain', value: HOME_DOMAIN, source: U })] })),
  'extra operation': () => wrap(ch({ ops: [...chOps(), Op.manageData({ name: 'x', value: 'y', source: U })] })),
  memo: () => wrap(ch({ tweak: (b) => b.addMemo(S.Memo.text('oi')) })),
  expired: () => wrap(ch({ min: NOW - 900, max: NOW - 301 })),
  'different declared network': () => ({ ...wrap(ch()), network_passphrase: S.Networks.PUBLIC }),
  'fee bump': () => wrap(feeBump()),
  'setup in place of challenge': () => wrap(build({ ops: setupOps() })),
};
for (const [name, make] of Object.entries(badChallenge)) {
  test(`challenge, rejects: ${name}`, () => assert.throws(() => signChallenge(make(), us, NOW), TxRefused));
}
