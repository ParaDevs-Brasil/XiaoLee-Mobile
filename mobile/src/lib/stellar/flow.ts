/**
 * Creates and recovers the Stellar wallet: generate -> store -> link -> back up -> open the account.
 *
 * It holds no state of its own: each run asks the backend and the device what already exists and does only what
 * is missing. So running `create` again after the app dies at any point continues with the same key.
 * A new key is only born when no other one counts: none on this device, none in a backup, no open account.
 * `recover` never generates a key.
 *
 * The secret stays in memory from the start to the end of a run (including during the passkey prompt); rereading
 * it at each step would ask for biometrics again. Dependencies are injected, no React Native imports.
 */
import { Keypair } from '@stellar/stellar-sdk/base';

import type { StellarApi, StellarWalletView } from '@/api/stellar';

import { decryptBackup, encryptBackup, NONCE_BYTES, parseBackup, SALT_BYTES, type StellarBackup } from './backup';
import type { KeyFailure, KeyStore } from './key-store';
import type { PasskeyFailure, Passkeys } from './passkey';
import { signChallenge, signSetup, TxRefused } from './tx';

export interface FlowDeps {
  api: StellarApi;
  keys: KeyStore;
  passkeys: Passkeys;
  /** User of the current session; reread before each write to the backend. */
  currentUserId(): Promise<string | null>;
  canUseBiometrics(): boolean;
  randomBytes(length: number): Promise<Uint8Array>;
  nowSeconds(): number;
}

/** `message` goes to the screen; `reason` is technical, for logs, and never contains a secret. */
export type FlowResult =
  | { status: 'ready'; wallet: StellarWalletView }
  /** The person closed a prompt. Nothing was lost; `create`/`recover` continue from where it stopped. */
  | { status: 'cancelled' }
  /** The request expired. Show the confirmation again and, if accepted, call `create` once more. */
  | { status: 'confirm_again'; message: string }
  | { status: 'needs_recovery' }
  /** The backup's passkey is not on this device/account, or the build's domain (rpId) changed. */
  | { status: 'passkey_not_found'; message: string }
  | { status: 'unsupported'; message: string }
  | { status: 'error'; message: string; reason: string };

export type CheckResult =
  | { status: 'none'; wallet: StellarWalletView }
  | Extract<FlowResult, { status: 'ready' | 'needs_recovery' | 'unsupported' | 'error' }>;

export interface StellarFlow {
  /** State for building the screen. Never opens a prompt. */
  check(): Promise<CheckResult>;
  create(): Promise<FlowResult>;
  recover(): Promise<FlowResult>;
}

const COPY = {
  generic: 'Something went wrong. Please try again.',
  offline: 'We couldn’t reach XiaoLee. Check your connection and try again.',
  attempts: 'Too many attempts. Please wait a minute.',
  setupLimit: 'We can’t set up more wallets right now. Please try again later, or tomorrow.',
  network: 'The Stellar network isn’t answering right now. Please try again in a few minutes.',
  refused: 'We stopped because the request didn’t look right. Nothing was changed. Please try again later.',
  conflict: 'We couldn’t finish setting up your wallet. Please try again in a few minutes.',
  account: 'Your account changed while we were working. Please try again.',
  busy: 'We’re still working on your wallet. Please wait a moment.',
  stale: 'That took a little too long. Please confirm again.',
  biometrics: 'Turn on fingerprint or face unlock in your phone settings to use this wallet.',
  passkey: 'This phone can’t back up your wallet yet, so we can’t create it here.',
  noProvider: 'Turn on Google Password Manager (or another passkey app) in your phone settings, then try again.',
  noPasskey: 'We couldn’t find the passkey for your wallet. Use the same Apple or Google account you created it with.',
  noBackup: 'We couldn’t find a backup for this wallet.',
  badBackup: 'We couldn’t open your wallet backup with this passkey.',
  notReady: 'Your wallet is still being set up. Please try again in a moment.',
};

/** Ends the run with a result, from any depth. */
class Stop extends Error {
  readonly result: Exclude<FlowResult, { status: 'ready' }>;
  constructor(result: Exclude<FlowResult, { status: 'ready' }>) {
    super(result.status);
    this.result = result;
  }
}

const fail = (message: string, reason: string) => new Stop({ status: 'error', message, reason });

function keyStop(status: KeyFailure): Stop {
  if (status === 'cancelled') return new Stop({ status });
  if (status === 'unavailable') return new Stop({ status: 'unsupported', message: COPY.biometrics });
  return fail(COPY.generic, 'secure storage failed');
}

function passkeyStop(status: PasskeyFailure): Stop {
  if (status === 'cancelled') return new Stop({ status });
  if (status === 'unsupported') return new Stop({ status, message: COPY.passkey });
  if (status === 'no_provider') return fail(COPY.noProvider, 'no passkey provider');
  if (status === 'not_found') return new Stop({ status: 'passkey_not_found', message: COPY.noPasskey });
  return fail(COPY.generic, 'passkey failed');
}

/** `ApiError` fields, without importing the HTTP client (which pulls in React Native). */
export const apiError = (error: unknown) =>
  (error ?? {}) as { status?: number | null; isNetworkError?: boolean; code?: string | null };

function toStop(error: unknown): Stop {
  if (error instanceof Stop) return error;
  const reason = error instanceof Error ? error.message : 'unknown';
  if (error instanceof TxRefused) return fail(COPY.refused, `refused: ${reason}`);
  const { status, isNetworkError } = apiError(error);
  if (isNetworkError) return fail(COPY.offline, reason);
  if (status === 429) return fail(COPY.attempts, reason);
  if (status === 503) return fail(COPY.network, reason);
  if (status === 409) return fail(COPY.conflict, reason);
  return fail(COPY.generic, reason);
}

export function createStellarFlow(deps: FlowDeps): StellarFlow {
  const { api, keys, passkeys } = deps;
  let running = false;

  async function requireUser(): Promise<string> {
    const userId = (await deps.currentUserId())?.trim();
    if (!userId) throw fail(COPY.generic, 'no session');
    return userId;
  }

  /** The login can change during a prompt; one user's key must not be linked to another. */
  async function sameUser(userId: string): Promise<void> {
    if ((await deps.currentUserId())?.trim() !== userId) throw fail(COPY.account, 'session changed');
  }

  function requireDevice(): void {
    if (!deps.canUseBiometrics()) throw new Stop({ status: 'unsupported', message: COPY.biometrics });
    if (!passkeys.isSupported()) throw new Stop({ status: 'unsupported', message: COPY.passkey });
  }

  /** Only the linked account's backup counts: after switching keys an old one may be left over. */
  async function linkedBackup(view: StellarWalletView): Promise<StellarBackup | null> {
    if (!view.account) return null;
    const backup = await api.getBackup();
    return backup?.public_key === view.account ? backup : null;
  }

  async function generate(userId: string): Promise<Keypair> {
    const seed = await deps.randomBytes(32);
    const key = Keypair.fromRawEd25519Seed(seed); // rejects any length other than 32
    seed.fill(0);
    const saved = await keys.save(userId, key);
    if (saved.status !== 'ok') throw keyStop(saved.status);
    return key;
  }

  async function makeBackup(userId: string, key: Keypair): Promise<void> {
    const salt = await deps.randomBytes(SALT_BYTES);
    // Same key = same passkey owner: retrying after a failure replaces the previous one instead of
    // piling up. A different key never deletes another key's passkey.
    const created = await passkeys.create({ userHandle: key.rawPublicKey(), name: 'XiaoLee wallet', salt });
    if (created.status !== 'ok') throw passkeyStop(created.status);
    let prf = created.prf;
    if (!prf) {
      const got = await passkeys.get({ credentialId: created.credentialId, salt });
      if (got.status !== 'ok') throw passkeyStop(got.status);
      prf = got.prf;
    }
    const nonce = await deps.randomBytes(NONCE_BYTES);
    const backup = encryptBackup(key, prf, { credentialId: created.credentialId, salt, nonce });
    prf.fill(0);
    await sameUser(userId);
    await api.putBackup(backup);
  }

  async function openAccount(userId: string, key: Keypair): Promise<StellarWalletView> {
    await sameUser(userId);
    const setup = await api.setup();
    const unsigned = { xdr: setup.unsigned_xdr, network_passphrase: setup.network_passphrase };
    const signed = signSetup(unsigned, key, deps.nowSeconds());
    await sameUser(userId);
    return api.submitSetup(signed);
  }

  /** From the point where the key is in hand until the account is open. Skips what was already done. */
  async function finish(
    userId: string,
    key: Keypair,
    initial: StellarWalletView,
    hasBackup: boolean,
  ): Promise<FlowResult> {
    const us = key.publicKey();
    let view = initial;

    if (view.account !== us) {
      await sameUser(userId);
      const signed = signChallenge(await api.challenge(us), key, deps.nowSeconds());
      await sameUser(userId);
      view = await api.link(signed);
      if (view.account !== us) throw fail(COPY.generic, 'link returned another account');
    }

    if (!hasBackup) await makeBackup(userId, key);

    if (!view.ready) {
      try {
        view = await openAccount(userId, key);
      } catch (error) {
        const { status, code } = apiError(error);
        if (status === 409 && code === 'stale_setup') throw new Stop({ status: 'confirm_again', message: COPY.stale });
        // Only on these two routes can a 429 be the daily wallet limit.
        if (status === 429) throw fail(COPY.setupLimit, 'setup limit');
        if (status !== 409 || code !== 'already_set_up') throw error;
        view = await api.getWallet(); // someone already finished it, e.g. the previous response was lost
      }
      if (view.account !== us) throw fail(COPY.generic, 'setup returned another account');
      if (!view.ready) throw fail(COPY.notReady, 'not ready after setup');
    }
    return { status: 'ready', wallet: view };
  }

  async function create(): Promise<FlowResult> {
    const userId = await requireUser();
    const view = await api.getWallet();
    const hasBackup = (await linkedBackup(view)) !== null;
    const local = await keys.publicKey(userId);
    if (view.ready && hasBackup && local === view.account) return { status: 'ready', wallet: view };
    requireDevice();

    // Account open or backed up: only the original key will do.
    const mustKeepKey = view.ready || hasBackup;
    if (mustKeepKey && local !== view.account) return { status: 'needs_recovery' };

    let key: Keypair | null = null;
    if (local) {
      const loaded = await keys.load(userId);
      if (loaded.status === 'ok') key = loaded.key;
      else if (loaded.status !== 'missing' && loaded.status !== 'invalidated') throw keyStop(loaded.status);
      else if (mustKeepKey) return { status: 'needs_recovery' };
    }
    return finish(userId, key ?? (await generate(userId)), view, hasBackup);
  }

  async function recover(): Promise<FlowResult> {
    const userId = await requireUser();
    const view = await api.getWallet();
    const backup = await linkedBackup(view);
    if (!view.account || !backup) throw fail(COPY.noBackup, 'no backup');
    requireDevice();

    let salt: Uint8Array;
    try {
      salt = parseBackup(backup).salt;
    } catch {
      throw fail(COPY.badBackup, 'malformed backup');
    }
    const got = await passkeys.get({ credentialId: backup.credential_id, salt });
    if (got.status !== 'ok') throw passkeyStop(got.status);
    let key: Keypair;
    try {
      key = decryptBackup(backup, got.prf, view.account);
    } catch {
      throw fail(COPY.badBackup, 'backup rejected');
    } finally {
      got.prf.fill(0);
    }
    await sameUser(userId);
    const saved = await keys.save(userId, key);
    if (saved.status !== 'ok') throw keyStop(saved.status);
    return finish(userId, key, view, true);
  }

  /** One at a time: two taps on the button would generate two keys. */
  async function exclusive(run: () => Promise<FlowResult>): Promise<FlowResult> {
    if (running) return { status: 'error', message: COPY.busy, reason: 'already running' };
    running = true;
    try {
      return await run();
    } catch (error) {
      return toStop(error).result;
    } finally {
      running = false;
    }
  }

  return {
    async check() {
      try {
        const userId = await requireUser();
        const view = await api.getWallet();
        if (view.account) {
          if ((await keys.publicKey(userId)) === view.account) {
            if (view.ready) return { status: 'ready', wallet: view };
          } else if (view.ready || (await linkedBackup(view))) {
            return { status: 'needs_recovery' };
          }
        }
        requireDevice();
        return { status: 'none', wallet: view };
      } catch (error) {
        return toStop(error).result as CheckResult;
      }
    },
    create: () => exclusive(create),
    recover: () => exclusive(recover),
  };
}
