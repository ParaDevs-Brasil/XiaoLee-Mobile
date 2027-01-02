/**
 * What the phone accepts as a reserved payment and agrees to sign. Run with:
 *   node --experimental-strip-types src/lib/stellar/escrow.test.ts
 */
import assert from 'node:assert/strict';

import * as S from '@stellar/stellar-sdk/base';

import './test-resolve.ts';

const { checkEscrowTx, EscrowBlocked, signEscrowTx, toStroops, verifyEscrow } = await import('./escrow.ts');
const { formatUsdc, nextAction, roleOf, shortAddress, statusLabel } = await import('./escrow-view.ts');
const { TxRefused } = await import('./tx.ts');
const { buildTx, closeOps, horizonAccount, ISSUER, NET, NOW, Op, scenario, USDC, walletAccount, wrap } =
  await import('./test-escrow.ts');

function test(name: string, fn: () => void) {
  fn();
  console.log(`ok - ${name}`);
}

const s = scenario();
const other = S.Keypair.random();
const O = other.publicKey();
const hex = (bytes: Uint8Array) => Buffer.from(bytes).toString('hex');
/** A copy with one thing changed. */
const but = <T>(value: T, change: (copy: any) => void): T => {
  const copy = structuredClone(value);
  change(copy);
  return copy;
};
const refuses = (fn: () => unknown) => assert.throws(fn, TxRefused);

/** Generated with the Python `stellar_sdk` from the release and refund definitions of the API contract. */
const PYTHON = [
  {
    escrow: 'GBRUIZ3VAVINUHWYD272YA6IWQH7H6CW4ETW3ECP4CQGGFJM27OF3PN7',
    brand: 'GBMFJC2HZSB5FOXGOASSFHLNRXSC4NMKRJHCGQLNKRPU776J76DQMQR6',
    creator: 'GDKEDGH665L7K6OPKIXV3TQGHUW47KOUFQ2JEWLVTAW2WZ7XBPKUUMRV',
    amount: '100',
    deadline: 1800086400,
    sequence: '27433519487647746',
    refund_hash: 'ac387f433598ca752b48e3acfaaa59a7efe28c3475fb2b7b8b01239768812c78',
    refund_xdr: 'AAAAAgAAAABjRGd1BVDaHtgev6wDyLQP8/hW4SdtkE/goGMVLNfcXQAAASwAYXakAAAAAwAAAAEAAAAAa0sjgAAAAAAAAAAAAAAAAAAAAAMAAAAAAAAAAQAAAABYVItHzIPSuuZwJSKdbY3kLjWKik4jQW1UX0//yf+HBgAAAAFVU0RDAAAAAEI+fQXy7K+/7BkrIVo/G+lq7bjY5wJUq+NBPgIH3layAAAAADuaygAAAAAAAAAABgAAAAFVU0RDAAAAAEI+fQXy7K+/7BkrIVo/G+lq7bjY5wJUq+NBPgIH3layAAAAAAAAAAAAAAAAAAAACAAAAABYVItHzIPSuuZwJSKdbY3kLjWKik4jQW1UX0//yf+HBgAAAAAAAAAA',
    release_hash: '90c2780bd4386810780069b99652ae2c7e73f34b27550286694036e356bb1cab',
    release_xdr: 'AAAAAgAAAABjRGd1BVDaHtgev6wDyLQP8/hW4SdtkE/goGMVLNfcXQAAASwAYXakAAAAAwAAAAEAAAAAAAAAAAAAAABrSyOAAAAAAAAAAAMAAAAAAAAAAQAAAADUQZj+91f1ec9SL13OBj0tz6nULDSSWXWYLatn9wvVSgAAAAFVU0RDAAAAAEI+fQXy7K+/7BkrIVo/G+lq7bjY5wJUq+NBPgIH3layAAAAADuaygAAAAAAAAAABgAAAAFVU0RDAAAAAEI+fQXy7K+/7BkrIVo/G+lq7bjY5wJUq+NBPgIH3layAAAAAAAAAAAAAAAAAAAACAAAAADUQZj+91f1ec9SL13OBj0tz6nULDSSWXWYLatn9wvVSgAAAAAAAAAA',
  },
  {
    escrow: 'GBRCYL56SW2CYW3HSBAUWPZJ2UDJNV6BGPZZGFGKK2I5CWIW5HSGJDTI',
    brand: 'GDRDNXVIKC3YLMWAORGQV5FM2ICQW37LZHXM2BDGDULVYVLMIFJYYOGJ',
    creator: 'GB6XDPIMYH2GM7VV7STEE2TL3PFH5TU5MI2RW5RRYCZEGA6GIZPPY55S',
    amount: '1234.5',
    deadline: 1800003600,
    sequence: '27433519487647746',
    refund_hash: 'fe74c8114d2f77539f5b1374b242cdbb2b531d1f1803e4d98ee232ce4ec46e75',
    refund_xdr: 'AAAAAgAAAABiLC++lbQsW2eQQUs/KdUGltfBM/OTFMpWkdFZFunkZAAAASwAYXakAAAAAwAAAAEAAAAAa0ngEAAAAAAAAAAAAAAAAAAAAAMAAAAAAAAAAQAAAADiNt6oULeFssB0TQr0rNIFC2/rye7NBGYdF1xVbEFTjAAAAAFVU0RDAAAAAEI+fQXy7K+/7BkrIVo/G+lq7bjY5wJUq+NBPgIH3layAAAAAt/RwEAAAAAAAAAABgAAAAFVU0RDAAAAAEI+fQXy7K+/7BkrIVo/G+lq7bjY5wJUq+NBPgIH3layAAAAAAAAAAAAAAAAAAAACAAAAADiNt6oULeFssB0TQr0rNIFC2/rye7NBGYdF1xVbEFTjAAAAAAAAAAA',
    release_hash: 'dee3b1bcd89dc08e0a9f4ccb4fca01448f7c9d4dd45f460f93e7d79c6730aab8',
    release_xdr: 'AAAAAgAAAABiLC++lbQsW2eQQUs/KdUGltfBM/OTFMpWkdFZFunkZAAAASwAYXakAAAAAwAAAAEAAAAAAAAAAAAAAABrSeAQAAAAAAAAAAMAAAAAAAAAAQAAAAB9cb0MwfRmfrX8pkJqa9vKfs6dYjUbdjHAskMDxkZe/AAAAAFVU0RDAAAAAEI+fQXy7K+/7BkrIVo/G+lq7bjY5wJUq+NBPgIH3layAAAAAt/RwEAAAAAAAAAABgAAAAFVU0RDAAAAAEI+fQXy7K+/7BkrIVo/G+lq7bjY5wJUq+NBPgIH3layAAAAAAAAAAAAAAAAAAAACAAAAAB9cb0MwfRmfrX8pkJqa9vKfs6dYjUbdjHAskMDxkZe/AAAAAAAAAAA',
  },
  {
    escrow: 'GAWAIYZMMYJ2VGXB3MGFSUMXIHCTZV7ESSSKVZCDF3DLHMROYJZNAOLA',
    brand: 'GC3IO65ESABUSPKSZ2ZYVXPJJLPQJZCOWDQM5YEYMSNGZFYRWW7ASPAP',
    creator: 'GCY5NBBAYC3S4DXLOLXGDO7ZJ2SBEFHAHMVUUV3D7RF54FXLZY7HQRCV',
    amount: '0.0000001',
    deadline: 1815000001,
    sequence: '1099511627778',
    refund_hash: 'ca4ff4db5e41fc2a1f0da9d0db8f4f7d37c003fd3b839bc2f79c9e9466a39e9f',
    refund_xdr: 'AAAAAgAAAAAsBGMsZhOqmuHbDFlRl0HFPNfklKSq5EMuxrOyLsJy0AAAASwAAAEAAAAAAwAAAAEAAAAAbC6zwQAAAAAAAAAAAAAAAAAAAAMAAAAAAAAAAQAAAAC2h3ukkANJPVLOs4rd6UrfBOROsODO4JhkmmyXEbW+CQAAAAFVU0RDAAAAAEI+fQXy7K+/7BkrIVo/G+lq7bjY5wJUq+NBPgIH3layAAAAAAAAAAEAAAAAAAAABgAAAAFVU0RDAAAAAEI+fQXy7K+/7BkrIVo/G+lq7bjY5wJUq+NBPgIH3layAAAAAAAAAAAAAAAAAAAACAAAAAC2h3ukkANJPVLOs4rd6UrfBOROsODO4JhkmmyXEbW+CQAAAAAAAAAA',
    release_hash: '79b54849bacce8e6a39e742e6dc22fcf9bd9f4995485a5afe536f982f88fda6c',
    release_xdr: 'AAAAAgAAAAAsBGMsZhOqmuHbDFlRl0HFPNfklKSq5EMuxrOyLsJy0AAAASwAAAEAAAAAAwAAAAEAAAAAAAAAAAAAAABsLrPBAAAAAAAAAAMAAAAAAAAAAQAAAACx1oQgwLcuDuty7mG7+U6kEhTgOytKV2P8S94W684+eAAAAAFVU0RDAAAAAEI+fQXy7K+/7BkrIVo/G+lq7bjY5wJUq+NBPgIH3layAAAAAAAAAAEAAAAAAAAABgAAAAFVU0RDAAAAAEI+fQXy7K+/7BkrIVo/G+lq7bjY5wJUq+NBPgIH3layAAAAAAAAAAAAAAAAAAAACAAAAACx1oQgwLcuDuty7mG7+U6kEhTgOytKV2P8S94W684+eAAAAAAAAAAA',
  },
];

test('refund and release have the same hash as the ones built in Python', () => {
  for (const f of PYTHON) {
    const view = {
      ...s.view, escrow_account: f.escrow, brand_account: f.brand, creator_account: f.creator, amount: f.amount,
      deadline: new Date(f.deadline * 1000).toISOString(), refund_xdr: f.refund_xdr, refund_hash: f.refund_hash,
    };
    const refundHash = Buffer.from(f.refund_hash, 'hex');
    const escrow = horizonAccount({ ...f, refundHash }, f.amount); // the refund is rebuilt and compared inside
    const chain = { escrow, brand: walletAccount(f.brand, escrow, true), creator: walletAccount(f.creator, escrow, false) };
    const tx = checkEscrowTx('release', { xdr: f.release_xdr, network_passphrase: NET }, chain, view, NOW);
    assert.equal(hex(tx.hash()), f.release_hash);
    assert.equal(tx.toXDR(), f.release_xdr);
  }
});

test('accepts the expected account: empty to deposit, full to approve and release', () => {
  verifyEscrow(s.empty.escrow, s.view, false, NOW);
  verifyEscrow(s.full.escrow, s.view, true, NOW);
  refuses(() => verifyEscrow(s.empty.escrow, s.view, true, NOW));
  refuses(() => verifyEscrow(s.full.escrow, s.view, false, NOW));
});

test('compares amounts as decimals, not as text or floats', () => {
  verifyEscrow(but(s.empty.escrow, (a) => { a.balances[0].limit = '12.5000000'; }), s.view, false, NOW);
  assert.equal(toStroops('922337203685.4775807'), BigInt('9223372036854775807'));
  assert.notEqual(toStroops('900719925.4740993'), toStroops('900719925.4740992'));
  for (const bad of ['', '1.', '.5', '01', '-1', '+1', '1e3', '1,5', ' 1', '1.00000001', 'NaN', 1, null, undefined]) {
    refuses(() => toStroops(bad));
  }
});

test('deadline margins', () => {
  verifyEscrow(s.empty.escrow, s.view, false, s.deadline - 600);
  refuses(() => verifyEscrow(s.empty.escrow, s.view, false, s.deadline - 599));
  verifyEscrow(s.full.escrow, s.view, true, s.deadline - 1);
  refuses(() => verifyEscrow(s.full.escrow, s.view, true, s.deadline));
});

const preAuth = () => S.StrKey.encodePreAuthTx(Buffer.alloc(32, 9) as any);
const badAccount: Record<string, (a: any) => void> = {
  'another account': (a) => { a.account_id = O; },
  'own key still active': (a) => { a.signers[3].weight = 1; },
  'extra signer': (a) => { a.signers.push({ key: O, weight: 1, type: 'ed25519_public_key' }); },
  'extra signer with negative weight': (a) => { a.signers.push({ key: O, weight: -1 }); },
  'brand replaced': (a) => { a.signers[0].key = O; },
  'creator replaced': (a) => { a.signers[1].key = O; },
  'brand twice, no creator': (a) => { a.signers[1].key = a.signers[0].key; },
  'brand weight 2': (a) => { a.signers[0].weight = 2; },
  'creator weight 2': (a) => { a.signers[1].weight = 2; },
  'creator removed': (a) => { a.signers.splice(1, 1); },
  'creator weight 0': (a) => { a.signers[1].weight = 0; },
  'refund not authorized': (a) => { a.signers.splice(2, 1); },
  'another transaction authorized': (a) => { a.signers[2].key = preAuth(); },
  'two transactions authorized': (a) => { a.signers.push({ key: preAuth(), weight: 2 }); },
  'refund weight 1': (a) => { a.signers[2].weight = 1; },
  'low threshold': (a) => { a.thresholds.low_threshold = 1; },
  'medium threshold': (a) => { a.thresholds.med_threshold = 1; },
  'high threshold': (a) => { a.thresholds.high_threshold = 3; },
  'sequence already used': (a) => { a.sequence = (BigInt(a.sequence) + BigInt(1)).toString(); },
  'sequence behind': (a) => { a.sequence = (BigInt(a.sequence) - BigInt(1)).toString(); },
  'sequence ahead of the ledger': (a) => { a.last_modified_ledger = Number(BigInt(a.sequence) >> BigInt(32)); },
  'USDC from another issuer': (a) => { a.balances[0].asset_issuer = O; },
  'another asset': (a) => { a.balances[0].asset_code = 'USDT'; },
  'no USDC line': (a) => { a.balances.splice(0, 1); },
  'second line': (a) => { a.balances.push({ ...a.balances[0], asset_code: 'EVIL' }); },
  'pool shares': (a) => { a.balances.push({ asset_type: 'liquidity_pool_shares', balance: '0', limit: '1' }); },
  'limit above the amount': (a) => { a.balances[0].limit = '12.5000001'; },
  'limit below the amount': (a) => { a.balances[0].limit = '12.4999999'; },
  'frozen line': (a) => { a.balances[0].is_authorized = false; },
  'dust already there': (a) => { a.balances[0].balance = '0.0000001'; },
  'extra entry (offer or data)': (a) => { a.subentry_count = 5; },
  'immutable account': (a) => { a.flags.auth_immutable = true; },
  'sponsors another account': (a) => { a.num_sponsoring = 1; },
  'no signers field': (a) => { delete a.signers; },
  'no entry count': (a) => { delete a.subentry_count; },
  'no flags': (a) => { delete a.flags; },
  'no ledger': (a) => { delete a.last_modified_ledger; },
};
for (const [name, change] of Object.entries(badAccount)) {
  test(`account, refuses: ${name}`, () => {
    const empty = but(s.empty, (c) => change(c.escrow));
    refuses(() => verifyEscrow(empty.escrow, s.view, false, NOW));
    refuses(() => signEscrowTx('fund', wrap(s.fundTx()), empty, s.view, s.brand, NOW));
    if (name === 'dust already there') return; // in the full account this is "less than the amount", below
    const full = but(s.full, (c) => change(c.escrow));
    refuses(() => signEscrowTx('approve', wrap(s.releaseTx()), full, s.view, s.brand, NOW));
    refuses(() => signEscrowTx('release', wrap(s.releaseTx()), full, s.view, s.creator, NOW));
  });
}
test('account, refuses: missing, or with less than the amount', () => {
  for (const bad of [null, undefined, {}, 'x', but(s.full.escrow, (a) => { a.balances[0].balance = '12.4999999'; })]) {
    refuses(() => signEscrowTx('approve', wrap(s.releaseTx()), { ...s.full, escrow: bad }, s.view, s.brand, NOW));
  }
});

/** A refund that differs in one thing, published and authorized on the account: everything agrees except the rules. */
const refundOf = (o: object = {}) =>
  buildTx({ source: s.E, seq: s.empty.escrow.sequence, ops: closeOps(s.B, s.amount), min: s.deadline, max: 0, ...o });
const [pay, line, merge] = closeOps(s.B, s.amount);
const badRefund: Record<string, () => any> = {
  'pays someone else': () => refundOf({ ops: closeOps(O, s.amount) }),
  'pays less': () => refundOf({ ops: closeOps(s.B, '12.4999999') }),
  'closes into someone else': () => refundOf({ ops: [...closeOps(s.B, s.amount).slice(0, 2), Op.accountMerge({ destination: O })] }),
  'pays another asset': () => refundOf({ ops: closeOps(s.B, s.amount, new S.Asset('USDC', O)) }),
  'keeps the USDC line': () => refundOf({ ops: [pay, merge] }),
  'extra operation': () => refundOf({ ops: [Op.bumpSequence({ bumpTo: '1' }), pay, line, merge] }),
  'another order': () => refundOf({ ops: [line, pay, merge] }),
  'another source': () => refundOf({ source: O }),
  'another sequence': () => refundOf({ seq: '5' }),
  'valid before the deadline': () => refundOf({ min: s.deadline - 1 }),
  'valid only after the deadline': () => refundOf({ min: s.deadline + 1 }),
  'expires one day': () => refundOf({ max: s.deadline + 86_400 }),
  'another fee': () => refundOf({ fee: '200' }),
  'has a memo': () => refundOf({ tweak: (b: any) => b.addMemo(S.Memo.text('hi')) }),
  'another network': () => refundOf({ net: S.Networks.PUBLIC }),
};
test('the refund helper of this file builds the good one', () => assert.equal(refundOf().toXDR(), s.view.refund_xdr));
for (const [name, make] of Object.entries(badRefund)) {
  test(`refund, refuses: ${name}`, () => {
    const refund = make();
    const view = { ...s.view, refund_xdr: refund.toXDR(), refund_hash: hex(refund.hash()) };
    const key = S.StrKey.encodePreAuthTx(refund.hash());
    refuses(() => verifyEscrow(but(s.empty.escrow, (a) => { a.signers[2].key = key; }), view, false, NOW));
    // Or the account is right and only what the backend publishes is not. The network is not part of the XDR.
    if (name !== 'another network') refuses(() => verifyEscrow(s.empty.escrow, { ...s.view, refund_xdr: refund.toXDR() }, false, NOW));
  });
}

const badView: Record<string, object> = {
  'another amount': { amount: '12.4' },
  'zero amount': { amount: '0' },
  'amount that is not a decimal': { amount: '12.5 ' },
  'another deadline': { deadline: new Date((s.deadline + 60) * 1000).toISOString() },
  'deadline without a time zone': { deadline: s.view.deadline.replace('Z', '') },
  'deadline with a fraction of a second': { deadline: s.view.deadline.replace('Z', '.500Z') },
  'deadline that is not a date': { deadline: 'soon' },
  'another asset': { asset: `USDC:${O}` },
  'another brand': { brand_account: O },
  'another creator': { creator_account: O },
  'brand is the creator': { creator_account: s.B },
  'creator is the account itself': { creator_account: s.E },
  'creator as M...': { creator_account: new S.MuxedAccount(new S.Account(s.C, '0'), '1').accountId() },
  'another account': { escrow_account: O },
  'another refund hash': { refund_hash: '0'.repeat(64) },
  'refund that is not a transaction': { refund_xdr: 'AAAA' },
  'missing field': { brand_account: undefined },
};
for (const [name, change] of Object.entries(badView)) {
  test(`view, refuses: ${name}`, () => {
    const view = { ...s.view, ...change } as typeof s.view;
    refuses(() => verifyEscrow(s.empty.escrow, view, false, NOW));
    refuses(() => signEscrowTx('fund', wrap(s.fundTx()), s.empty, view, s.brand, NOW));
    refuses(() => signEscrowTx('release', wrap(s.releaseTx()), s.full, view, s.creator, NOW));
  });
}

test('signs the deposit, the approval and the release, each with the right key', () => {
  for (const [action, tx, account, key] of [
    ['fund', s.fundTx(), s.empty, s.brand],
    ['approve', s.releaseTx(), s.full, s.brand],
    ['release', s.releaseTx(), s.full, s.creator],
  ] as const) {
    const signed = S.TransactionBuilder.fromXDR(signEscrowTx(action, wrap(tx), account, s.view, key, NOW), NET);
    assert.equal(hex(signed.hash()), hex(tx.hash()));
    assert.equal(signed.signatures.length, 1);
    assert.ok(key.verify(tx.hash(), signed.signatures[0].signature.toBytes()));
    for (const wrong of [other, s.escrow, key === s.brand ? s.creator : s.brand]) {
      refuses(() => signEscrowTx(action, wrap(tx), account, s.view, wrong, NOW));
    }
  }
});

test('the release never carries signatures that came from the backend', () => {
  const tx = s.releaseTx();
  tx.sign(other);
  const signed = signEscrowTx('release', wrap(tx), s.full, s.view, s.creator, NOW);
  assert.equal(S.TransactionBuilder.fromXDR(signed, NET).signatures.length, 1);
});

const payment = (o: object = {}) => Op.payment({ destination: s.E, asset: USDC, amount: s.amount, ...o });
const feeBump = (tx: any) => S.TransactionBuilder.buildFeeBumpTransaction(O, '200', tx, NET);
const badFund: Record<string, () => { xdr: string; network_passphrase: string }> = {
  'another destination': () => wrap(s.fundTx({ ops: [payment({ destination: O })] })),
  'larger amount': () => wrap(s.fundTx({ ops: [payment({ amount: '12.5000001' })] })),
  'another asset': () => wrap(s.fundTx({ ops: [payment({ asset: new S.Asset('USDC', O) })] })),
  'extra operation': () => wrap(s.fundTx({ ops: [payment(), Op.setOptions({ signer: { ed25519PublicKey: O, weight: 1 } })] })),
  'no operation in common': () => wrap(s.fundTx({ ops: [Op.accountMerge({ destination: O })] })),
  'another source': () => wrap(s.fundTx({ source: O })),
  'high fee': () => wrap(s.fundTx({ fee: '1000000' })),
  'no expiration': () => wrap(s.fundTx({ max: 0 })),
  'valid for too long': () => wrap(s.fundTx({ max: NOW + 1201 })),
  expired: () => wrap(s.fundTx({ max: NOW - 301 })),
  memo: () => wrap(s.fundTx({ tweak: (b) => b.addMemo(S.Memo.text('hi')) })),
  'extra precondition': () => wrap(s.fundTx({ tweak: (b) => b.setLedgerbounds(1, 2) })),
  'fee bump': () => wrap(feeBump(s.fundTx())),
  'another declared network': () => ({ ...wrap(s.fundTx()), network_passphrase: S.Networks.PUBLIC }),
  'not a transaction': () => ({ xdr: 'AAAA', network_passphrase: NET }),
  'release instead': () => wrap(s.releaseTx()),
};
for (const [name, make] of Object.entries(badFund)) {
  test(`deposit, refuses: ${name}`, () =>
    refuses(() => signEscrowTx('fund', make(), s.empty, s.view, s.brand, NOW)));
}
test('deposit, refuses: one that could still land when the refund opens', () => {
  const now = s.deadline - 700;
  assert.ok(signEscrowTx('fund', wrap(s.fundTx({ max: s.deadline - 1 })), s.empty, s.view, s.brand, now));
  refuses(() => signEscrowTx('fund', wrap(s.fundTx({ max: s.deadline })), s.empty, s.view, s.brand, now));
});

const blocked = (why: string, fn: () => unknown) =>
  assert.throws(fn, (error: any) => error instanceof EscrowBlocked && error.why === why);
const fund = (chain: any, tx = s.fundTx()) => signEscrowTx('fund', wrap(tx), chain, s.view, s.brand, NOW);
const approve = (chain: any) => signEscrowTx('approve', wrap(s.releaseTx()), chain, s.view, s.brand, NOW);
const release = (chain: any) => signEscrowTx('release', wrap(s.releaseTx()), chain, s.view, s.creator, NOW);

test('deposit: only with the next sequence of the brand, so a retry replaces the previous one', () => {
  for (const seq of ['0', '76', '78', '79', '900000000000000000']) blocked('moved', () => fund(s.empty, s.fundTx({ seq })));
  const later = but(s.empty, (c) => { c.brand.sequence = '78'; });
  blocked('moved', () => fund(later));
  assert.ok(fund(later, s.fundTx({ seq: '78' })));
  refuses(() => fund(but(s.empty, (c) => { c.brand.sequence = '0x4d'; })));
  refuses(() => fund(but(s.empty, (c) => { delete c.brand.sequence; })));
});

test('deposit: an escrow record older than the last move of the brand proves nothing', () => {
  const at = s.empty.brand.sequence_ledger;
  assert.ok(fund(but(s.empty, (c) => { c.escrow.latest_ledger = at; c.brand.latest_ledger = at + 60; })));
  blocked('moved', () => fund(but(s.empty, (c) => { c.escrow.latest_ledger = at - 1; })));
  for (const bad of [NaN, undefined]) blocked('moved', () => fund(but(s.empty, (c) => { c.escrow.latest_ledger = bad; })));
  assert.ok(fund(but(s.empty, (c) => { delete c.brand.sequence_ledger; }))); // never sent anything
});

test('approve: only when the deposit came from the brand, or its own one could still be waiting', () => {
  const arrived = s.full.escrow.balances[0].last_modified_ledger;
  assert.ok(approve(s.full));
  assert.ok(approve(but(s.full, (c) => { c.brand.sequence_ledger = arrived + 5; }))); // sent something else since
  blocked('foreign_deposit', () => approve(but(s.full, (c) => { c.brand.sequence_ledger = arrived - 1; })));
  blocked('foreign_deposit', () => approve(but(s.full, (c) => { delete c.brand.sequence_ledger; })));
  blocked('moved', () => approve(but(s.full, (c) => { c.brand.latest_ledger = arrived - 1; c.brand.sequence_ledger = arrived - 50; })));
  blocked('moved', () => approve(but(s.full, (c) => { delete c.escrow.balances[0].last_modified_ledger; })));
});

const badCreator: Record<string, (c: any) => void> = {
  'no account': (c) => { c.creator = null; },
  'no USDC line': (c) => { c.creator.balances.splice(0, 1); },
  'USDC from another issuer': (c) => { c.creator.balances[0].asset_issuer = O; },
  'another asset': (c) => { c.creator.balances[0].asset_code = 'USDT'; },
  'frozen line': (c) => { c.creator.balances[0].is_authorized = false; },
  'room for a little less': (c) => { c.creator.balances[0].limit = '17.4999999'; },
  'room taken by an offer': (c) => { Object.assign(c.creator.balances[0], { limit: '17.5', buying_liabilities: '0.0000001' }); },
};
for (const [name, change] of Object.entries(badCreator)) {
  test(`creator cannot receive, nothing is signed: ${name}`, () => {
    blocked('creator_not_ready', () => fund(but(s.empty, change)));
    blocked('creator_not_ready', () => approve(but(s.full, change)));
    blocked('creator_not_ready', () => release(but(s.full, change)));
  });
}
test('parties: exact room is enough; missing brand or somebody else is refused', () => {
  const exact = (c: any) => { c.creator.balances[0].limit = '17.5'; };
  assert.ok(fund(but(s.empty, exact)) && approve(but(s.full, exact)) && release(but(s.full, exact)));
  for (const change of [
    (c: any) => { c.brand = null; }, (c: any) => { c.brand.account_id = O; }, (c: any) => { c.creator.account_id = O; },
    (c: any) => { c.brand = undefined; }, (c: any) => { c.creator = {}; },
    (c: any) => { delete c.creator.balances[0].buying_liabilities; },
  ]) {
    refuses(() => fund(but(s.empty, change)));
    refuses(() => approve(but(s.full, change)));
  }
  for (const change of [
    (c: any) => { c.creator.account_id = O; }, (c: any) => { c.creator = {}; },
    (c: any) => { delete c.creator.balances[0].buying_liabilities; },
  ]) refuses(() => release(but(s.full, change)));
  blocked('brand_missing', () => approve(but(s.full, (c) => { c.brand = null; })));
  // The brand cannot undo an approval by closing its own account.
  assert.ok(release(but(s.full, (c) => { c.brand = null; })));
});

const badRelease: Record<string, () => { xdr: string; network_passphrase: string }> = {
  'pays someone else': () => wrap(s.releaseTx({ ops: closeOps(O, s.amount) })),
  'pays the brand': () => wrap(s.releaseTx({ ops: closeOps(s.B, s.amount) })),
  'pays less': () => wrap(s.releaseTx({ ops: closeOps(s.C, '12.4') })),
  'closes into someone else': () =>
    wrap(s.releaseTx({ ops: [...closeOps(s.C, s.amount).slice(0, 2), Op.accountMerge({ destination: O })] })),
  'closes into the brand': () =>
    wrap(s.releaseTx({ ops: [...closeOps(s.C, s.amount).slice(0, 2), Op.accountMerge({ destination: s.B })] })),
  'extra operation': () => wrap(s.releaseTx({ ops: [...closeOps(s.C, s.amount), payment()] })),
  'another sequence': () => wrap(s.releaseTx({ seq: '5' })),
  'valid after the deadline': () => wrap(s.releaseTx({ max: s.deadline + 1 })),
  'no expiration': () => wrap(s.releaseTx({ max: 0 })),
  'short validity': () => wrap(s.releaseTx({ max: NOW + 60 })),
  'another fee': () => wrap(s.releaseTx({ fee: '200' })),
  memo: () => wrap(s.releaseTx({ tweak: (b) => b.addMemo(S.Memo.text('hi')) })),
  'fee bump': () => wrap(feeBump(s.releaseTx())),
  'another declared network': () => ({ ...wrap(s.releaseTx()), network_passphrase: S.Networks.PUBLIC }),
  'the refund instead': () => ({ xdr: s.view.refund_xdr, network_passphrase: NET }),
  'deposit instead': () => wrap(s.fundTx()),
};
for (const [name, make] of Object.entries(badRelease)) {
  test(`approve and release, refuses: ${name}`, () => {
    refuses(() => signEscrowTx('approve', make(), s.full, s.view, s.brand, NOW));
    refuses(() => signEscrowTx('release', make(), s.full, s.view, s.creator, NOW));
  });
}

test('role and next step', () => {
  const { view } = s;
  const funded = { ...view, status: 'funded' as const };
  const approved = { ...funded, approved: true };
  assert.deepEqual([s.B, s.C, O, null].map((a) => roleOf(view, a)), ['brand', 'creator', null, null]);
  const next = (v: typeof view, now = NOW) => (['brand', 'creator', null] as const).map((r) => nextAction(v, r, now));
  assert.deepEqual(next(view), ['fund', null, null]);
  assert.deepEqual(next(funded), ['approve', null, null]);
  assert.deepEqual(next(approved), [null, 'release', null]);
  assert.deepEqual(next(view, s.deadline - 599), [null, null, null]);
  assert.deepEqual(next(funded, s.deadline), [null, null, null]);
  assert.deepEqual(next(approved, s.deadline), [null, null, null]);
  for (const status of ['released', 'refunded', 'expired', 'closed'] as const) {
    assert.deepEqual(next({ ...approved, status }), [null, null, null]);
  }
  assert.deepEqual(next({ ...view, deadline: 'x' }), [null, null, null]);
});

test('status texts', () => {
  const label = (change: object, role: 'brand' | 'creator' | null, now = NOW) =>
    statusLabel({ ...s.view, deadline: noon.toISOString().replace('.000Z', '+00:00'), ...change }, role, now);
  const noon = new Date(2027, 0, 15, 12); // local, so the day does not depend on where the test runs
  const late = noon.getTime() / 1000;
  assert.equal(label({}, 'brand', late - 86_400), 'Waiting for deposit');
  assert.equal(label({}, 'brand', late), 'Expired');
  assert.equal(label({ status: 'funded' }, 'creator', late - 86_400), 'Reserved until Jan 15');
  assert.equal(label({ status: 'funded', approved: true }, 'creator', late - 1), 'Approved, ready to receive');
  assert.equal(label({ status: 'funded', approved: true }, 'brand', late - 1), 'Approved, waiting for the creator');
  assert.equal(label({ status: 'funded', approved: true }, 'brand', late), 'Deadline passed, returning to you');
  assert.equal(label({ status: 'funded' }, 'creator', late), 'Deadline passed, returning to the brand');
  assert.deepEqual([label({ status: 'released' }, 'creator'), label({ status: 'released' }, 'brand')], ['Paid to you', 'Paid to creator']);
  assert.deepEqual([label({ status: 'refunded' }, 'brand'), label({ status: 'refunded' }, null)], ['Returned to you', 'Returned to the brand']);
  assert.deepEqual([label({ status: 'expired' }, null), label({ status: 'closed' }, null)], ['Expired', 'Closed']);
});

test('amount and address for the screen', () => {
  assert.deepEqual(
    ['1234567.5', '0.0000001', '100', '12.5000000', '900719925474.0993001', 'abc'].map(formatUsdc),
    ['1,234,567.50', '0.0000001', '100.00', '12.50', '900,719,925,474.0993001', 'abc'],
  );
  assert.equal(shortAddress(ISSUER), 'GBBD47…FLA5');
});
