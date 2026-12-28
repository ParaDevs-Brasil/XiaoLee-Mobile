/**
 * Encrypted backup, key storage and passkey responses. Run with:
 *   node --experimental-strip-types src/lib/stellar/key-store.test.ts
 */
import assert from 'node:assert/strict';
import { randomBytes as nodeRandom } from 'node:crypto';

import { Keypair } from '@stellar/stellar-sdk/base';
import nacl from 'tweetnacl';

import './test-resolve.ts';

const { encryptBackup, decryptBackup, backupMessage } = await import('./backup.ts');
const { createKeyStore } = await import('./key-store.ts');
const { createPasskeys } = await import('./passkey.ts');

async function test(name: string, fn: () => void | Promise<void>) {
  await fn();
  console.log(`ok - ${name}`);
}

const rand = async (n: number) => new Uint8Array(nodeRandom(n));
const key = Keypair.random();
const G = key.publicKey();
const prf = await rand(32);
const opts = { credentialId: 'credential_id-0001', salt: await rand(32), nonce: await rand(24) };
const backup = encryptBackup(key, prf, opts);

const flip = (text: string) => (text[0] === 'A' ? 'B' : 'A') + text.slice(1);

await test('backup: round trip returns the same key, with the contract sizes', () => {
  assert.equal(decryptBackup(backup, prf, G).secret(), key.secret());
  assert.equal(Buffer.from(backup.ciphertext, 'base64').length, 72);
  assert.ok(!JSON.stringify(backup).includes(key.secret()));
});

await test('backup: fixed format (labeled SHA-512 + secretbox, implemented separately)', () => {
  const k = nacl.hash(Buffer.concat([Buffer.from('xiaolee-stellar-backup-v1'), prf])).slice(0, 32);
  const plain = nacl.secretbox.open(Buffer.from(backup.ciphertext, 'base64'), opts.nonce, k);
  assert.equal(Buffer.from(plain!).toString(), key.secret());
  const text = ['xiaolee-stellar-backup-v1', G, backup.credential_id, backup.salt, backup.nonce, backup.ciphertext].join('\n');
  assert.equal(Buffer.from(backupMessage(backup)).toString(), text);
  assert.ok(key.verify(Buffer.from(text), Buffer.from(backup.signature, 'base64')));
});

await test('backup: wrong or wrong-sized PRF does not open', async () => {
  const wrong = await rand(32);
  assert.throws(() => decryptBackup(backup, wrong, G));
  assert.throws(() => decryptBackup(backup, prf.slice(0, 31), G));
  assert.throws(() => encryptBackup(key, new Uint8Array(0), opts));
});

await test('backup: tampered, swapped or from another account is rejected', () => {
  const other = Keypair.random();
  const theirs = encryptBackup(other, prf, opts);
  assert.throws(() => decryptBackup({ ...backup, ciphertext: flip(backup.ciphertext) }, prf, G));
  assert.throws(() => decryptBackup({ ...backup, nonce: flip(backup.nonce) }, prf, G));
  assert.throws(() => decryptBackup({ ...backup, ciphertext: backup.ciphertext + '!' }, prf, G));
  assert.throws(() => decryptBackup({ ...backup, public_key: other.publicKey() }, prf, G), /another account/);
  assert.throws(() => decryptBackup({ ...theirs, public_key: G }, prf, G), /another key/);
  assert.throws(() => decryptBackup({ ...backup, credential_id: 'a\nb'.repeat(9) }, prf, G));
});

// ---- key storage: mimics Android (null for an invalidated key, exception for cancel) ----
function fakeStore() {
  const items = new Map<string, { value: string; auth: boolean }>();
  const state = { prompts: 0, invalidated: false, error: null as string | null, failPlain: false, log: [] as any[] };
  const id = (k: string, o: any) => `${o.keychainService}|${k}`;
  const gate = (auth: boolean) => {
    if (!auth) {
      if (state.failPlain) throw new Error('disk error');
      return;
    }
    if (state.error) throw new Error(state.error);
    state.prompts++;
  };
  return {
    items,
    state,
    WHEN_UNLOCKED_THIS_DEVICE_ONLY: 6,
    async getItemAsync(k: string, o: any = {}) {
      const item = items.get(id(k, o));
      if (!item || (item.auth && state.invalidated)) return null;
      gate(item.auth);
      return item.value;
    },
    async setItemAsync(k: string, value: string, o: any = {}) {
      state.log.push(o);
      gate(!!o.requireAuthentication);
      items.set(id(k, o), { value, auth: !!o.requireAuthentication });
    },
    async deleteItemAsync(k: string, o: any = {}) {
      items.delete(id(k, o));
    },
  };
}
const CANCEL_ANDROID = 'Could not Authenticate the user: User canceled the authentication. Cancelar';
const CANCEL_IOS = 'Calling the function has failed → Caused by: User canceled the operation.';

await test('key: stores with biometrics, reads the public key without a prompt and separates users', async () => {
  const s = fakeStore();
  const keys = createKeyStore(s, rand);
  assert.equal((await keys.save('u/1', key)).status, 'ok');
  assert.equal(s.state.prompts, 1);
  assert.equal(await keys.publicKey('u/1'), G);
  assert.equal(s.state.prompts, 1);
  const loaded = await keys.load('u/1');
  assert.ok(loaded.status === 'ok' && loaded.key.secret() === key.secret());
  for (const id of ['u_1', 'u/2']) {
    assert.equal(await keys.publicKey(id), null);
    assert.equal((await keys.load(id)).status, 'missing');
  }
  await assert.rejects(keys.publicKey(' '));
  for (const [k, item] of s.items) assert.equal(item.auth, k.includes('stellar_key_'));
  assert.ok(s.state.log.every((o) => o.keychainAccessible === 6));
  assert.ok([...s.items.values()].every((i) => i.auth || !i.value.includes(key.secret())));
});

await test('key: cancelled, missing, invalidated, no biometrics and failure are different', async () => {
  const s = fakeStore();
  const keys = createKeyStore(s, rand);
  assert.equal((await keys.load('u')).status, 'missing');
  await keys.save('u', key);
  for (const [error, status] of [
    [CANCEL_ANDROID, 'cancelled'],
    [CANCEL_IOS, 'cancelled'],
    ['Could not Authenticate the user: Unknown error (code: 5). x', 'cancelled'],
    ['Could not Authenticate the user: No biometrics are currently enrolled', 'unavailable'],
    ['Could not Authenticate the user: Lockout. x', 'failed'],
    ['anything else', 'failed'],
  ]) {
    s.state.error = error;
    assert.equal((await keys.load('u')).status, status, error);
  }
  s.state.error = null;
  s.state.invalidated = true;
  assert.equal((await keys.load('u')).status, 'invalidated');
  s.state.failPlain = true;
  assert.equal((await keys.load('u')).status, 'failed');
  await assert.rejects(keys.publicKey('u'));
});

await test('key: saving another never deletes the previous one; cancelling the save changes nothing', async () => {
  const s = fakeStore();
  const keys = createKeyStore(s, rand);
  await keys.save('u', key);
  s.state.error = CANCEL_ANDROID;
  assert.equal((await keys.save('u', Keypair.random())).status, 'cancelled');
  s.state.error = null;
  assert.equal(await keys.publicKey('u'), G);
  await keys.save('u', Keypair.random());
  assert.ok([...s.items.values()].some((i) => i.value === key.secret()));
});

await test('key: corrupted pointer or swapped key is a failure, not absence', async () => {
  const s = fakeStore();
  const keys = createKeyStore(s, rand);
  await keys.save('u', key);
  for (const item of s.items.values()) if (item.auth) item.value = Keypair.random().secret();
  assert.equal((await keys.load('u')).status, 'failed');
  for (const item of s.items.values()) if (!item.auth) item.value = 'garbage';
  assert.equal((await keys.load('u')).status, 'failed');
});

// ---- passkey ----
const b64u = (b: Uint8Array) => Buffer.from(b).toString('base64url');
const salt = await rand(32);
const withNative = (native: any) => createPasskeys({ isSupported: () => true, ...native }, 'rp.test', rand);
const err = (code: string, message: string) => Object.assign(new Error(message), { code });

await test('passkey: requests PRF with user verification on the build rpId', async () => {
  const seen: any[] = [];
  const p = withNative({
    create: async (r: any) => (seen.push(r), { id: 'cred', clientExtensionResults: { prf: { enabled: true, results: { first: b64u(prf) } } } }),
    get: async (r: any) => (seen.push(r), { id: 'cred', clientExtensionResults: { prf: { results: { first: b64u(prf) } } } }),
  });
  const created = await p.create({ userHandle: salt, name: 'n', salt });
  assert.ok(created.status === 'ok' && Buffer.from(created.prf!).equals(Buffer.from(prf)));
  const got = await p.get({ credentialId: 'cred', salt });
  assert.ok(got.status === 'ok' && Buffer.from(got.prf).equals(Buffer.from(prf)));
  assert.equal(seen[0].rp.id, 'rp.test');
  assert.equal(seen[1].rpId, 'rp.test');
  assert.equal(seen[0].authenticatorSelection.userVerification, 'required');
  assert.equal(seen[1].userVerification, 'required');
  assert.deepEqual(seen[1].allowCredentials, [{ type: 'public-key', id: 'cred' }]);
  for (const r of seen) assert.equal(r.extensions.prf.eval.first, b64u(salt));
});

await test('passkey: no secret on creation returns null; no secret on get is unsupported', async () => {
  const create = (prfOut: unknown) =>
    withNative({ create: async () => ({ id: 'cred', clientExtensionResults: { prf: prfOut } }) }).create({ userHandle: salt, name: 'n', salt });
  const get = (id: string, prfOut: unknown) =>
    withNative({ get: async () => ({ id, clientExtensionResults: { prf: prfOut } }) }).get({ credentialId: 'cred', salt });
  for (const out of [undefined, null, { enabled: true }, { enabled: true, results: null }]) {
    assert.deepEqual(await create(out), { status: 'ok', credentialId: 'cred', prf: null });
  }
  assert.deepEqual(await create({ enabled: false }), { status: 'unsupported' });
  assert.deepEqual(await get('cred', undefined), { status: 'unsupported' });
  assert.deepEqual(await get('other', { results: { first: b64u(prf) } }), { status: 'failed' });
  assert.deepEqual(await get('cred', { results: { first: 'AAAA' } }), { status: 'failed' });
});

await test('passkey: native errors become distinct results', async () => {
  for (const [error, status] of [
    [err('Passkey Get', 'UserCancelled'), 'cancelled'],
    [err('ERR_USER_CANCELLED', 'User cancelled the passkey interaction'), 'cancelled'],
    [err('Passkey Get', 'NoCredentials'), 'not_found'],
    [err('Passkey Get', 'NotSupported'), 'unsupported'],
    [err('Passkey Get', 'NotConfigured'), 'unsupported'],
    [err('Passkey Get', 'DomError: SecurityError - rp'), 'failed'],
    [err('Passkey Create', 'androidx.credentials.exceptions.CreateCredentialNoCreateOptionException: No create options available.'), 'no_provider'],
    [undefined, 'failed'],
  ] as const) {
    const p = withNative({ get: async () => { throw error; } });
    assert.equal((await p.get({ credentialId: 'cred', salt })).status, status);
  }
});
