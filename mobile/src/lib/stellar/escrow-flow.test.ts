/**
 * Reserved payment actions, with the backend lying or failing at each step. Run with:
 *   node --experimental-strip-types src/lib/stellar/escrow-flow.test.ts
 */
import assert from 'node:assert/strict';

import * as S from '@stellar/stellar-sdk/base';

import './test-resolve.ts';

const { createEscrowFlow } = await import('./escrow-flow.ts');
const { NET, NOW, Op, scenario, USDC } = await import('./test-escrow.ts');

async function test(name: string, fn: () => Promise<void>) {
  await fn();
  console.log(`ok - ${name}`);
}

type Action = 'fund' | 'approve' | 'release';
const ACTIONS: Action[] = ['fund', 'approve', 'release'];
/** Same shape as `ApiError`. */
const http = (status: number | null, code: string | null = null) =>
  Object.assign(new Error('x'), { status, isNetworkError: status === null, code });

/** In-memory backend, Horizon and phone. `on` runs when a step is reached: it can fail it or change the world. */
function world(action: Action) {
  const s = scenario();
  const w = {
    ...s,
    user: 'u1' as string | null,
    device: new Map([['u1', action === 'release' ? s.creator : s.brand]]),
    view: {
      ...s.view,
      status: (action === 'fund' ? 'created' : 'funded') as typeof s.view.status,
      approved: action === 'release',
    },
    chain: structuredClone(action === 'fund' ? s.empty : s.full) as any,
    unsigned: action === 'fund' ? s.fundTx() : s.releaseTx(),
    key: null as any,
    linked: null as string | null,
    now: NOW,
    calls: [] as string[],
    sent: [] as any[],
    on: {} as Record<string, () => void>,
    answer: (view: any) => view,
  };
  w.linked = w.device.get('u1')!.publicKey();
  const step = async <T>(name: string, run: () => T): Promise<T> => {
    w.calls.push(name);
    w.on[name]?.();
    return run();
  };
  const flow = createEscrowFlow({
    api: {
      create: (input) => step('create', () => {
        w.sent.push(input);
        return w.answer({ ...s.view, amount: '12.5' });
      }),
      tx: (account, a) => step('tx', () => {
        assert.deepEqual([account, a], [s.E, action]);
        return { unsigned_xdr: w.unsigned.toXDR(), network_passphrase: NET as string };
      }),
      submit: (account, a, xdr) => step('submit', () => {
        assert.deepEqual([account, a], [s.E, action]);
        w.sent.push(xdr);
        const after = { fund: { status: 'funded' }, approve: { approved: true }, release: { status: 'released' } }[a];
        return w.answer({ ...w.view, ...after });
      }),
    },
    getWallet: () => step('getWallet', () => ({ account: w.linked, ready: true, usdc: '50', network: 'testnet' as const })),
    keys: {
      publicKey: async (u) => w.device.get(u)?.publicKey() ?? null,
      load: (u) => step('load', () => w.key ?? { status: 'ok', key: w.device.get(u)! }),
    },
    readAccount: (address) => {
      const who = { [s.B]: 'brand', [s.E]: 'escrow', [s.C]: 'creator' }[address];
      return step(`read ${who ?? 'stranger'}`, () => (who ? w.chain[who] : null));
    },
    currentUserId: async () => w.user,
    nowSeconds: () => w.now,
  });
  const run = () => flow[action](w.view) as Promise<any>;
  return { w, flow, run };
}

/** The brand before the escrow, always. */
const READS = ['read brand', 'read escrow', 'read creator'];
const input = (w: { C: string; deadline: number }) => ({ creator: w.C, amount: '12.50', deadline: w.deadline });

for (const action of ACTIONS) {
  await test(`${action}: network check, transaction, biometrics, submit, in this order`, async () => {
    const { w, run } = world(action);
    const r = await run();
    assert.equal(r.status, 'done');
    assert.deepEqual(w.calls, [...READS, 'tx', 'load', 'submit']);
    const signed = S.TransactionBuilder.fromXDR(w.sent[0], NET);
    assert.ok(w.device.get('u1')!.verify(w.unsigned.hash(), signed.signatures[0].signature.toBytes()));
  });

  await test(`${action}: account on the network is not the one on the screen`, async () => {
    const { w, run } = world(action);
    w.chain.escrow.signers.push({ key: S.Keypair.random().publicKey(), weight: 2 });
    const r = await run();
    assert.ok(r.status === 'error' && r.reason === 'refused: signers', JSON.stringify(r));
    assert.deepEqual(w.calls, READS);
  });

  await test(`${action}: screen showing another amount, deadline or creator`, async () => {
    for (const change of [
      { amount: '1' },
      { deadline: new Date((NOW + 90_000) * 1000).toISOString() },
      action === 'release' ? { brand_account: S.Keypair.random().publicKey() } : { creator_account: S.Keypair.random().publicKey() },
    ]) {
      const { w, run } = world(action);
      Object.assign(w.view, change);
      const r = await run();
      assert.ok(r.status === 'error' && r.reason.startsWith('refused'), JSON.stringify(r));
      assert.ok(w.calls.every((c) => c.startsWith('read')), String(w.calls));
    }
  });

  await test(`${action}: another transaction from the backend never reaches biometrics`, async () => {
    const { w, run } = world(action);
    const evil = S.Keypair.random().publicKey();
    w.unsigned = w.fundTx({ ops: [Op.payment({ destination: evil, asset: USDC, amount: w.amount })] });
    const r = await run();
    assert.ok(r.status === 'error' && r.reason.startsWith('refused'));
    assert.deepEqual(w.calls, [...READS, 'tx']);
  });

  await test(`${action}: closed prompt and key problems send nothing`, async () => {
    for (const [status, expected] of [
      ['cancelled', 'cancelled'], ['missing', 'needs_wallet'], ['invalidated', 'needs_wallet'],
      ['unavailable', 'error'], ['failed', 'error'],
    ]) {
      const { w, run } = world(action);
      w.key = { status };
      assert.equal((await run()).status, expected);
      assert.equal(w.sent.length, 0);
    }
  });

  await test(`${action}: key that is not the one announced signs nothing`, async () => {
    const { w, run } = world(action);
    w.key = { status: 'ok', key: S.Keypair.random() };
    assert.equal((await run()).reason, 'refused: another key');
    assert.equal(w.sent.length, 0);
  });

  await test(`${action}: login changed at any step sends nothing`, async () => {
    for (const at of ['read escrow', 'tx', 'load']) {
      const { w, run } = world(action);
      w.on[at] = () => { w.user = 'u2'; };
      assert.equal((await run()).reason, 'session changed');
      assert.equal(w.sent.length, 0);
      assert.equal(w.calls.includes('load'), at === 'load');
    }
  });

  await test(`${action}: no session, no key here, or the key of another wallet`, async () => {
    const a = world(action);
    a.w.user = null;
    assert.equal((await a.run()).reason, 'no session');
    const b = world(action);
    b.w.device.clear();
    assert.equal((await b.run()).status, 'needs_wallet');
    const c = world(action);
    c.w.device.set('u1', S.Keypair.random());
    assert.equal((await c.run()).status, 'needs_wallet');
    assert.deepEqual([...a.w.calls, ...b.w.calls, ...c.w.calls], []);
  });

  await test(`${action}: the other party cannot do it`, async () => {
    const { w, run } = world(action);
    w.device.set('u1', action === 'release' ? w.brand : w.creator);
    const r = await run();
    assert.ok(r.status === 'error' && r.reason === `wrong role for ${action}`);
    assert.deepEqual(w.calls, []);
  });

  await test(`${action}: wrong status or too late stops before the network`, async () => {
    const closed = world(action);
    closed.w.view.status = 'refunded';
    const r = await closed.run();
    assert.ok(r.status === 'error' && /changed/.test(r.message));
    const late = world(action);
    late.w.now = late.w.deadline;
    const l = await late.run();
    assert.ok(l.status === 'error' && /too late/.test(l.message));
    assert.deepEqual([...closed.w.calls, ...late.w.calls], []);
  });

  await test(`${action}: deadline passed while the prompt was open signs nothing`, async () => {
    const { w, run } = world(action);
    w.on.load = () => { w.now = w.deadline; };
    assert.equal((await run()).reason, 'refused: deadline too close');
    assert.equal(w.sent.length, 0);
  });

  await test(`${action}: Horizon down is an error and the backend is not asked`, async () => {
    const { w, run } = world(action);
    for (const read of READS) {
      w.on = { [read]: () => { throw new Error('HTTP 503'); } };
      const r = await run();
      assert.ok(r.status === 'error' && /isn’t answering/.test(r.message));
    }
    assert.ok(!w.calls.includes('tx'));
  });

  await test(`${action}: lost answer after sending is pending, a clear refusal is an error`, async () => {
    for (const [error, expected] of [
      [http(null), 'pending'], [http(503, 'pending'), 'pending'], [http(504), 'pending'], [http(500), 'pending'],
      [new TypeError('body cut short'), 'pending'],
      [http(503, 'unavailable'), 'error'], [http(409, 'rejected'), 'error'], [http(400), 'error'], [http(429), 'error'],
    ] as const) {
      const { w, run } = world(action);
      w.on.submit = () => { throw error; };
      assert.equal((await run()).status, expected, `${(error as any).status} ${(error as any).code}`);
    }
  });

  await test(`${action}: the same failures before sending are errors`, async () => {
    for (const error of [http(null), http(503, 'unavailable'), http(504), new TypeError('x')]) {
      const { w, run } = world(action);
      w.on.tx = () => { throw error; };
      assert.equal((await run()).status, 'error');
      assert.equal(w.sent.length, 0);
    }
    const { w, run } = world(action);
    w.on.tx = () => { throw http(503, 'pending'); }; // an earlier try may still land
    assert.equal((await run()).status, 'pending');
    assert.equal(w.sent.length, 0);
  });

  await test(`${action}: answer about another reserved payment, or not finished yet`, async () => {
    for (const change of [
      { escrow_account: 'x' }, { brand_account: 'x' }, { creator_account: 'x' }, { amount: '1' },
      { deadline: 'x' }, { refund_hash: 'x' }, { asset: 'x' },
    ]) {
      const { w, run } = world(action);
      w.answer = (v) => ({ ...v, ...change });
      const r = await run();
      assert.ok(r.status === 'error' && /another reserved payment/.test(r.reason), JSON.stringify(change));
    }
    const empty = world(action);
    empty.w.answer = () => null;
    assert.equal((await empty.run()).status, 'error');
    const same = world(action);
    same.w.answer = () => same.w.view;
    assert.equal((await same.run()).status, 'pending');
  });

  await test(`${action}: two taps send once`, async () => {
    const { w, run } = world(action);
    const [a, b] = await Promise.all([run(), run()]);
    assert.deepEqual([a.status, b.reason], ['done', 'already running']);
    assert.equal(w.sent.length, 1);
    assert.equal((await run()).status, 'done'); // free again
  });
}

await test('retry after a lost answer: already deposited, or already closed, asks to reload', async () => {
  const fund = world('fund');
  fund.w.chain = fund.w.full;
  assert.equal((await fund.run()).status, 'pending');
  const release = world('release');
  release.w.chain.escrow = null;
  assert.equal((await release.run()).status, 'pending');
  // 'tx' makes the backend look at the network; nothing is signed or sent
  assert.deepEqual([...fund.w.calls, ...release.w.calls], [...READS, 'tx', ...READS, 'tx']);
  assert.equal(fund.w.sent.length + release.w.sent.length, 0);
  const offline = world('fund');
  offline.w.chain = offline.w.full;
  offline.w.on.tx = () => { throw http(null); };
  assert.equal((await offline.run()).status, 'pending');
  const missing = world('fund');
  missing.w.chain.escrow = null;
  assert.equal((await missing.run()).status, 'error');
});

await test('hostile backend: a deposit held back, then another one, are never both usable', async () => {
  const { w, run } = world('fund');
  const kept = () => w.sent.map((xdr) => (S.TransactionBuilder.fromXDR(xdr, NET) as any).sequence);
  w.answer = () => { throw http(409, 'rejected'); }; // a lie: it keeps what it got
  assert.equal((await run()).status, 'error');
  w.unsigned = w.fundTx({ seq: '78' });
  const r = await run();
  assert.ok(r.reason === 'blocked: moved' && /try again/.test(r.message), JSON.stringify(r));
  assert.deepEqual(kept(), ['78']);
  assert.equal(w.calls.filter((c) => c === 'load').length, 1);
  w.unsigned = w.fundTx();
  w.answer = (v) => v;
  assert.equal((await run()).status, 'done');
  assert.deepEqual(kept(), ['78', '78']); // the same sequence: the network takes only one of them
});

await test('the earlier deposit lands between the two reads: nothing new is signed', async () => {
  const { w, run } = world('fund');
  w.on['read escrow'] = () => { w.chain = w.full; };
  w.unsigned = w.fundTx({ seq: '78' });
  assert.equal((await run()).status, 'pending');
  assert.ok(!w.calls.includes('load') && w.sent.length === 0);
});

await test('somebody else deposited and the brand still has a deposit out: no approval', async () => {
  const { w, run } = world('approve');
  w.chain.brand = structuredClone(w.empty.brand);
  const r = await run();
  assert.ok(r.reason === 'blocked: foreign_deposit' && /didn’t come from your wallet/.test(r.message));
  assert.deepEqual(w.calls, READS);
});

await test('creator cannot receive: each side reads its own sentence and the backend is not asked', async () => {
  for (const [action, text] of [['fund', /Ask them/], ['approve', /Ask them/], ['release', /Your wallet can’t receive/]] as const) {
    const { w, run } = world(action);
    w.chain.creator = null;
    const r = await run();
    assert.ok(r.reason === 'blocked: creator_not_ready' && text.test(r.message), JSON.stringify(r));
    assert.deepEqual(w.calls, READS);
  }
  const gone = world('release'); // the brand closing its account does not stop the payment it approved
  gone.w.chain.brand = null;
  assert.equal((await gone.run()).status, 'done');
});

await test('confirmFunds: only the network and our own key confirm it, without a prompt', async () => {
  const check = async (change: (w: any) => void = () => {}, role: 'brand' | 'creator' = 'creator') => {
    const { w, flow } = world('release');
    change(w);
    const result = await flow.confirmFunds(w.view, role);
    assert.ok(w.calls.every((c) => c === 'read escrow'), String(w.calls));
    return result;
  };
  assert.equal(await check(), 'confirmed');
  assert.equal(await check((w) => { w.view.approved = false; }), 'confirmed');
  assert.equal(await check((w) => { w.device.set('u1', w.brand); }, 'brand'), 'confirmed');
  for (const change of [
    (w: any) => { w.chain.escrow = null; },
    (w: any) => { w.chain.escrow = w.empty.escrow; },
    (w: any) => { w.chain.escrow.signers[0].weight = 2; },
    (w: any) => { w.view.amount = '13'; },
    (w: any) => { w.view.deadline = new Date((w.deadline + 60) * 1000).toISOString(); },
    (w: any) => { w.view.brand_account = 'x'; },
  ]) assert.equal(await check(change), 'mismatch');
  assert.equal(await check((w) => { w.on['read escrow'] = () => { throw new Error('HTTP 503'); }; }), 'unreachable');
  for (const change of [
    (w: any) => { w.device.clear(); },
    (w: any) => { w.device.set('u1', S.Keypair.random()); }, // the backend says "you", the key says otherwise
    (w: any) => { w.device.set('u1', w.brand); },
  ]) assert.equal(await check(change), 'other_wallet');
});

await test('each backend code has its own sentence, without technical words', async () => {
  const banned = /escrow|\bsign\b(?! in)|signature|trustline|XLM|sequence|private key|XDR/i;
  for (const [code, status, text] of [
    ['creator_not_ready', 409, /Your wallet can’t receive/], ['insufficient_usdc', 409, /enough USDC/],
    ['verification_failed', 409, /didn’t look right/], ['wrong_status', 409, /has changed/],
    ['not_approved', 409, /hasn’t approved/], ['deadline_passed', 409, /too late/],
    ['rejected', 409, /didn’t accept/], ['unavailable', 503, /isn’t answering/], [null, 401, /sign in again/],
  ] as const) {
    const { w, run } = world('release');
    w.on.tx = () => { throw http(status, code); };
    const r = await run();
    assert.ok(r.status === 'error' && text.test(r.message), `${code}: ${JSON.stringify(r)}`);
    assert.doesNotMatch(r.message, banned);
  }
  const { w, run } = world('release');
  w.on.tx = () => { throw http(409, 'wallet_required'); };
  assert.equal((await run()).status, 'needs_wallet');
});

await test('create: sends the exact amount, no prompt', async () => {
  const { w, flow } = world('fund');
  const r = await flow.create({ ...input(w), creator: ` ${w.C} ` });
  assert.equal(r.status, 'done');
  assert.deepEqual(w.calls, ['getWallet', 'create']);
  assert.deepEqual(w.sent, [{ creator_account: w.C, amount: '12.50', deadline: w.deadline }]);
});

await test('create: invalid input never leaves the phone', async () => {
  const { w, flow } = world('fund');
  const muxed = new S.MuxedAccount(new S.Account(w.C, '0'), '1').accountId();
  for (const change of [
    { creator: '' }, { creator: 'GABC' }, { creator: muxed }, { creator: S.Keypair.random().secret() }, { creator: w.B },
    { amount: '0' }, { amount: '0.0000000' }, { amount: '-1' }, { amount: '1,5' }, { amount: '1e3' }, { amount: '' },
    { amount: '1.00000001' }, { amount: '1000000.0000001' },
    { deadline: NOW + 3599 }, { deadline: NOW + 180 * 86_400 + 1 }, { deadline: NOW + 7200.5 }, { deadline: NaN },
  ]) {
    const r = await flow.create({ ...input(w), ...change });
    assert.equal(r.status, 'error', JSON.stringify(change));
  }
  assert.deepEqual(w.calls, []);
});

await test('create: needs the linked wallet to be the one on this phone', async () => {
  for (const change of [(w: any) => w.device.clear(), (w: any) => { w.linked = null; }, (w: any) => { w.linked = w.C; }]) {
    const { w, flow } = world('fund');
    change(w);
    assert.equal((await flow.create(input(w))).status, 'needs_wallet');
    assert.equal(w.sent.length, 0);
  }
  const { w, flow } = world('fund');
  w.on.getWallet = () => { w.user = 'u2'; };
  assert.equal(((await flow.create(input(w))) as any).reason, 'session changed');
  assert.equal(w.sent.length, 0);
});

await test('create: the answer must be exactly what was asked', async () => {
  const x = S.Keypair.random().publicKey();
  for (const change of [
    { creator_account: x }, { brand_account: x }, { amount: '12.51' }, { amount: '125' }, { status: 'funded' },
    { deadline: new Date((NOW + 86_401) * 1000).toISOString() }, { asset: `USDC:${x}` }, { escrow_account: 'x' },
  ]) {
    const { w, flow } = world('fund');
    w.answer = (v) => ({ ...v, ...change });
    const r: any = await flow.create(input(w));
    assert.equal(r.reason, 'created something else', JSON.stringify(change));
  }
  const { w, flow } = world('fund');
  w.answer = () => null;
  assert.equal((await flow.create(input(w))).status, 'error');
});

await test('create: lost answer is pending, limits have their own sentence', async () => {
  for (const [error, status, text] of [
    [http(null), 'pending', /before creating another/], [http(503, 'pending'), 'pending', /longer than usual/],
    [http(429, 'too_many_open'), 'error', /waiting for a deposit/], [http(429, 'daily_limit'), 'error', /tomorrow/],
    [http(409, 'creator_not_ready'), 'error', /finish setting up/], [http(422), 'error', /details/],
  ] as const) {
    const { w, flow } = world('fund');
    w.on.create = () => { throw error; };
    const r: any = await flow.create(input(w));
    assert.ok(r.status === status && text.test(r.message), JSON.stringify(r));
  }
});
