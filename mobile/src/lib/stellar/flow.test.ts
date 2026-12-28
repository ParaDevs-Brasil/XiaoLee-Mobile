/**
 * Creating and recovering the wallet, with a crash at each step. Run with:
 *   node --experimental-strip-types src/lib/stellar/flow.test.ts
 */
import assert from 'node:assert/strict';
import { createHmac, randomBytes as nodeRandom } from 'node:crypto';

import * as S from '@stellar/stellar-sdk/base';

import './test-resolve.ts';

const { createStellarFlow } = await import('./flow.ts');
const { backupMessage } = await import('./backup.ts');
const { USDC_ISSUER } = await import('./tx.ts');

async function test(name: string, fn: () => Promise<void>) {
  await fn();
  console.log(`ok - ${name}`);
}

const NOW = 1_800_000_000;
const NET = S.Networks.TESTNET;
const rand = async (n: number) => new Uint8Array(nodeRandom(n));
class Crash extends Error {}
/** Same shape as `ApiError`: the message comes from `detail.message` and the code from `detail.error`. */
const http = (status: number, message = 'x', code: string | null = null) =>
  Object.assign(new Error(message), { status, isNetworkError: false, code });

/** In-memory backend, device and passkey provider; `at` allows failing before or after each step. */
function world() {
  const sponsor = S.Keypair.random();
  const w = {
    user: 'u1' as string | null,
    account: null as string | null,
    ready: false,
    backup: null as any,
    device: new Map<string, S.Keypair>(),
    creds: new Map<string, Buffer>(),
    invalidated: false,
    prfOnCreate: true,
    biometrics: true,
    calls: [] as string[],
    keysMade: 0,
    fail: new Map<string, () => void>(),
    issuer: USDC_ISSUER,
  };
  const step = async <T>(name: string, run: () => T): Promise<T> => {
    w.calls.push(name);
    w.fail.get(name)?.();
    const out = run();
    w.fail.get(`${name}:after`)?.();
    return out;
  };
  const view = () => ({ account: w.account, ready: w.ready, usdc: w.ready ? '0' : null, network: 'testnet' as const });
  const build = (seq: string, min: number, ops: any[]) => {
    const b = new S.TransactionBuilder(new S.Account(sponsor.publicKey(), seq), {
      fee: '100', networkPassphrase: NET, timebounds: { minTime: min, maxTime: NOW + 300 },
    });
    ops.forEach((o) => b.addOperation(o));
    const tx = b.build();
    tx.sign(sponsor);
    return tx.toXDR();
  };
  const O = S.Operation;
  const prf = (id: string, salt: Uint8Array) =>
    new Uint8Array(createHmac('sha256', w.creds.get(id)!).update(salt).digest());
  const signer = (xdr: string, account: string) => {
    const tx = S.TransactionBuilder.fromXDR(xdr, NET);
    return S.Keypair.fromPublicKey(account).verify(tx.hash(), tx.signatures.at(-1)!.signature.toBytes());
  };
  let challenged = '';
  const deps: any = {
    api: {
      getWallet: () => step('getWallet', view),
      challenge: (a: string) => step('challenge', () => {
        challenged = a;
        return { network_passphrase: NET, xdr: build('-1', NOW, [
          O.manageData({ name: 'xiaolee.app auth', value: Buffer.alloc(48, 1).toString('base64'), source: a }),
          O.manageData({ name: 'web_auth_domain', value: 'xiaolee.app', source: sponsor.publicKey() }),
        ]) };
      }),
      link: (x: string) => step('link', () => {
        assert.ok(signer(x, challenged));
        if (w.account && w.account !== challenged && w.ready) throw http(409);
        w.account = challenged;
        return view();
      }),
      setup: () => step('setup', () => ({ network_passphrase: NET, unsigned_xdr: build('7', 0, [
        O.beginSponsoringFutureReserves({ sponsoredId: w.account! }),
        O.createAccount({ destination: w.account!, startingBalance: '0' }),
        O.changeTrust({ asset: new S.Asset('USDC', w.issuer), source: w.account! }),
        O.endSponsoringFutureReserves({ source: w.account! }),
      ]) })),
      submitSetup: (x: string) => step('submitSetup', () => {
        assert.ok(w.backup, 'account opened without a backup');
        assert.ok(signer(x, w.account!));
        w.ready = true;
        return view();
      }),
      putBackup: (b: any) => step('putBackup', () => {
        assert.equal(b.public_key, w.account);
        assert.ok(S.Keypair.fromPublicKey(w.account!).verify(backupMessage(b), Buffer.from(b.signature, 'base64')));
        w.backup = b;
      }),
      getBackup: () => step('getBackup', () => w.backup),
    },
    keys: {
      publicKey: async (u: string) => w.device.get(u)?.publicKey() ?? null,
      load: (u: string) => step('load', () => {
        const key = w.device.get(u);
        return !key ? { status: 'missing' } : w.invalidated ? { status: 'invalidated' } : { status: 'ok', key };
      }),
      save: (u: string, k: S.Keypair) => step('save', () => {
        if (!w.device.get(u) || w.device.get(u)!.publicKey() !== k.publicKey()) w.keysMade++;
        w.device.set(u, k);
        w.invalidated = false;
        return { status: 'ok' };
      }),
    },
    passkeys: {
      isSupported: () => true,
      create: ({ salt }: any) => step('passkeyCreate', () => {
        const id = nodeRandom(16).toString('base64url');
        w.creds.set(id, nodeRandom(32));
        return { status: 'ok', credentialId: id, prf: w.prfOnCreate ? prf(id, salt) : null };
      }),
      get: ({ credentialId, salt }: any) => step('passkeyGet', () =>
        w.creds.has(credentialId) ? { status: 'ok', prf: prf(credentialId, salt) } : { status: 'not_found' }),
    },
    currentUserId: async () => w.user,
    canUseBiometrics: () => w.biometrics,
    randomBytes: rand,
    nowSeconds: () => NOW,
  };
  return { w, deps, flow: createStellarFlow(deps) };
}
const count = (calls: string[], name: string) => calls.filter((c) => c === name).length;

await test('creates from scratch in the contract order, with one save and one passkey', async () => {
  const { w, flow } = world();
  assert.equal((await flow.check()).status, 'none');
  w.calls.length = 0;
  assert.equal((await flow.create()).status, 'ready');
  assert.deepEqual(w.calls, ['getWallet', 'save', 'challenge', 'link', 'passkeyCreate', 'putBackup', 'setup', 'submitSetup']);
  assert.equal(w.device.get('u1')!.publicKey(), w.account);
  assert.equal((await flow.check()).status, 'ready');
  w.calls.length = 0;
  assert.equal((await flow.create()).status, 'ready');
  assert.equal(count(w.calls, 'load'), 0);
});

await test('provider without secret on creation: asks for one more get and finishes', async () => {
  const { w, flow } = world();
  w.prfOnCreate = false;
  assert.equal((await flow.create()).status, 'ready');
  assert.equal(count(w.calls, 'passkeyGet'), 1);
});

for (const at of ['challenge', 'link', 'passkeyCreate', 'passkeyGet', 'putBackup', 'setup', 'submitSetup']) {
  for (const when of [at, `${at}:after`]) {
    await test(`crash at ${when}: running again finishes with the same key`, async () => {
      const { w, deps, flow } = world();
      w.prfOnCreate = false;
      w.fail.set(when, () => { throw new Crash(); });
      assert.equal((await flow.create()).status, 'error');
      const first = w.device.get('u1')!.publicKey();
      w.fail.clear();
      assert.equal((await createStellarFlow(deps).create()).status, 'ready');
      assert.equal(w.device.get('u1')!.publicKey(), first);
      assert.equal(w.account, first);
      assert.equal(w.keysMade, 1);
      assert.equal(w.backup.public_key, first);
    });
  }
}

await test('crash before storing the key: nothing was linked, starts clean', async () => {
  const { w, deps, flow } = world();
  w.fail.set('save', () => { throw new Crash(); });
  assert.equal((await flow.create()).status, 'error');
  assert.equal(w.account, null);
  w.fail.clear();
  assert.equal((await createStellarFlow(deps).create()).status, 'ready');
});

for (const status of ['cancelled', 'failed', 'unavailable']) {
  await test(`key read ${status}: never generates another`, async () => {
    const { w, deps, flow } = world();
    w.fail.set('challenge', () => { throw new Crash(); });
    await flow.create();
    w.fail.clear();
    const before = w.device.get('u1')!.publicKey();
    deps.keys.load = async () => ({ status });
    const expected = { cancelled: 'cancelled', failed: 'error', unavailable: 'unsupported' }[status];
    assert.equal((await flow.create()).status, expected);
    assert.equal(w.device.get('u1')!.publicKey(), before);
    assert.equal(w.keysMade, 1);
  });
}

await test('failure reading the pointer or the backup does not generate a key', async () => {
  for (const breakIt of [
    (d: any) => { d.keys.publicKey = async () => { throw new Error('disk'); }; },
    (d: any) => { d.api.getBackup = async () => { throw http(500); }; },
  ]) {
    const { w, deps, flow } = world();
    w.account = S.Keypair.random().publicKey();
    breakIt(deps);
    assert.equal((await flow.create()).status, 'error');
    assert.equal(w.keysMade, 0);
  }
});

await test('key lost between linking and backing up: generates another and links again', async () => {
  const { w, flow } = world();
  w.fail.set('passkeyCreate', () => { throw new Crash(); });
  await flow.create();
  const lost = w.account;
  w.device.clear();
  w.fail.clear();
  assert.equal((await flow.create()).status, 'ready');
  assert.notEqual(w.account, lost);
});

await test('reinstall: asks for recovery and returns the same key', async () => {
  const { w, flow } = world();
  await flow.create();
  const original = w.device.get('u1')!.secret();
  w.device.clear();
  assert.equal((await flow.check()).status, 'needs_recovery');
  assert.equal((await flow.create()).status, 'needs_recovery');
  assert.equal(w.device.size, 0);
  assert.equal((await flow.recover()).status, 'ready');
  assert.equal(w.device.get('u1')!.secret(), original);
});

await test('biometrics re-enrolled with a backup: recovers, does not generate', async () => {
  const { w, flow } = world();
  w.fail.set('setup', () => { throw new Crash(); });
  await flow.create();
  w.fail.clear();
  w.invalidated = true;
  const account = w.account;
  assert.equal((await flow.create()).status, 'needs_recovery');
  assert.equal((await flow.recover()).status, 'ready');
  assert.equal(w.account, account);
  assert.equal(w.keysMade, 1);
});

await test('recovery without finding the passkey (e.g. rpId changed): its own result and no new key', async () => {
  const { w, flow } = world();
  await flow.create();
  w.device.clear();
  w.creds.clear();
  const made = w.keysMade;
  assert.equal((await flow.recover()).status, 'passkey_not_found');
  assert.equal((await flow.create()).status, 'needs_recovery');
  assert.equal(w.keysMade, made);
  assert.equal(w.device.size, 0);
});

await test('backup swapped by the server is rejected and nothing is stored', async () => {
  const { w, flow } = world();
  await flow.create();
  w.device.clear();
  const good = w.backup;
  for (const bad of [
    { ...good, ciphertext: Buffer.alloc(72).toString('base64') },
    { ...good, salt: Buffer.alloc(32).toString('base64') },
    { ...good, salt: 'x' },
  ]) {
    w.backup = bad;
    const r = await flow.recover();
    assert.ok(r.status === 'error' && /backup/.test(r.message));
    assert.equal(w.device.size, 0);
  }
});

await test('expired request: new confirmation, fetches another request and finishes with the same key', async () => {
  const { w, flow } = world();
  w.fail.set('submitSetup', () => { throw http(409, 'The setup expired, confirm it again', 'stale_setup'); });
  assert.equal((await flow.create()).status, 'confirm_again');
  assert.equal(count(w.calls, 'submitSetup'), 1);
  w.fail.clear();
  assert.equal((await flow.create()).status, 'ready');
  assert.equal(count(w.calls, 'setup'), 2);
  assert.equal(count(w.calls, 'passkeyCreate'), 1);
  assert.equal(w.keysMade, 1);
});

await test('already open at /setup: rereads the wallet and only finishes if it is ours and ready', async () => {
  for (const [ready, expected] of [[true, 'ready'], [false, 'error']] as const) {
    const { w, flow } = world();
    w.fail.set('setup', () => { w.ready = ready; throw http(409, 'Your Stellar wallet is ready', 'already_set_up'); });
    assert.equal((await flow.create()).status, expected);
  }
  const { w, flow } = world();
  w.fail.set('setup', () => {
    w.ready = true;
    w.account = S.Keypair.random().publicKey();
    throw http(409, 'Your Stellar wallet is ready', 'already_set_up');
  });
  assert.equal((await flow.create()).status, 'error');
});

await test('each backend error has its own sentence', async () => {
  for (const [step, error, text] of [
    ['submitSetup', http(409, 'x', 'rejected by the Stellar network'), /finish setting up/],
    ['setup', http(429, 'too many new Stellar wallets today'), /tomorrow/],
    ['submitSetup', http(429), /tomorrow/],
    ['challenge', http(429, 'Rate limit exceeded'), /^Too many attempts\. Please wait a minute\.$/],
    ['getWallet', http(429, 'Rate limit exceeded'), /wait a minute/],
    ['getWallet', http(503), /network isn’t answering/],
    ['submitSetup', http(503), /network isn’t answering/],
    ['link', Object.assign(http(500), { status: null, isNetworkError: true }), /connection/],
  ] as const) {
    const { w, flow } = world();
    w.fail.set(step, () => { throw error; });
    const r = await flow.create();
    assert.ok(r.status === 'error' && text.test(r.message), `${step}: ${JSON.stringify(r)}`);
  }
});

await test('setup tampered with by the server is not submitted', async () => {
  const { w, flow } = world();
  w.issuer = S.Keypair.random().publicKey();
  const r = await flow.create();
  assert.ok(r.status === 'error' && r.reason.startsWith('refused'));
  assert.equal(count(w.calls, 'submitSetup'), 0);
});

await test('login changed during the passkey: does not write to the new user', async () => {
  const { w, flow } = world();
  w.fail.set('passkeyCreate', () => { w.user = 'u2'; });
  const r = await flow.create();
  assert.ok(r.status === 'error' && r.reason === 'session changed');
  assert.equal(count(w.calls, 'putBackup'), 0);
});

await test('login changed while storing: does not link the key to the new user', async () => {
  const { w, flow } = world();
  w.fail.set('save', () => { w.user = 'u2'; });
  assert.equal((await flow.create()).status, 'error');
  assert.equal(w.account, null);
});

await test('no passkey app turned on: says what to do, and trying again keeps the same key', async () => {
  const { w, deps, flow } = world();
  const real = deps.passkeys.create;
  deps.passkeys.create = async () => ({ status: 'no_provider' });
  const stopped: any = await flow.create();
  assert.equal(stopped.status, 'error');
  assert.match(stopped.message, /phone settings/);
  deps.passkeys.create = real;
  assert.equal((await flow.create()).status, 'ready');
  assert.equal(count(w.calls, 'save'), 1);
});

await test('cancelling the passkey does not lose the key; two taps do not generate two', async () => {
  const { w, deps, flow } = world();
  const real = deps.passkeys.create;
  deps.passkeys.create = async () => ({ status: 'cancelled' });
  assert.equal((await flow.create()).status, 'cancelled');
  deps.passkeys.create = real;
  const [a, b] = await Promise.all([flow.create(), flow.create()]);
  assert.deepEqual([a.status, b.status], ['ready', 'error']);
  assert.equal(w.keysMade, 1);
});

await test('no biometrics or no session: stops before generating', async () => {
  const { w, flow } = world();
  w.biometrics = false;
  assert.equal((await flow.check()).status, 'unsupported');
  assert.equal((await flow.create()).status, 'unsupported');
  w.user = null;
  assert.equal((await flow.create()).status, 'error');
  assert.equal(w.keysMade, 0);
});
