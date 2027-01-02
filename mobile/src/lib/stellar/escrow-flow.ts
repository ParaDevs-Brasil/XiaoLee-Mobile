/**
 * Reserved payments from the phone: create, deposit (fund), approve and receive (release).
 *
 * Each action takes the `EscrowView` the screen is showing, and that same object is what gets verified against the
 * network, so the person confirms the numbers they saw. Order: our key is the expected party -> read the accounts from
 * Horizon -> ask for the transaction -> check both (`escrow.ts`) -> biometrics -> check again and sign -> submit.
 *
 * After something is sent, only a clear answer from the backend counts as a failure. Anything else is `pending`: the
 * transaction may have landed. Dependencies are injected, no React Native imports.
 */
import type { EscrowAction, EscrowApi, EscrowView, StellarWalletView } from '@/api/stellar';

import {
  type Blocked,
  type Chain,
  checkChain,
  checkEscrowTx,
  checkView,
  EscrowBlocked,
  isAccount,
  signEscrowTx,
  toStroops,
  verifyEscrow,
} from './escrow';
import { deadlineSeconds, type EscrowRole, nextAction, roleOf } from './escrow-view';
import { apiError } from './flow';
import type { KeyStore } from './key-store';
import { TxRefused } from './tx';

export interface EscrowFlowDeps {
  api: Pick<EscrowApi, 'create' | 'tx' | 'submit'>;
  getWallet(): Promise<StellarWalletView>;
  keys: Pick<KeyStore, 'publicKey' | 'load'>;
  /** Account record straight from Horizon (`HorizonAccount`), never from our backend. `null` = does not exist. */
  readAccount(address: string): Promise<unknown>;
  /** User of the current session; reread before the prompt and before each write to the backend. */
  currentUserId(): Promise<string | null>;
  nowSeconds(): number;
}

/** `message` goes to the screen; `reason` is technical, for logs, and never contains a secret. */
export type EscrowResult =
  | { status: 'done'; escrow: EscrowView }
  /** The person closed the prompt. Nothing was sent. */
  | { status: 'cancelled' }
  /** Sent, not confirmed yet: reload the screen later. */
  | { status: 'pending'; message: string }
  /** No wallet or key on this phone: go to the Wallet tab. */
  | { status: 'needs_wallet'; message: string }
  | { status: 'error'; message: string; reason: string };

/**
 * Whether the money really is reserved for the two parties on the screen. `mismatch`: the network says something else.
 * `unreachable`: we could not ask. `other_wallet`: this phone does not hold the key of the role being shown.
 */
export type FundsCheck = 'confirmed' | 'mismatch' | 'unreachable' | 'other_wallet';

export interface EscrowFlow {
  /** Validates the input and creates the reserved payment. No prompt: no money moves yet. */
  create(input: { creator: string; amount: string; deadline: number }): Promise<EscrowResult>;
  fund(escrow: EscrowView): Promise<EscrowResult>;
  approve(escrow: EscrowView): Promise<EscrowResult>;
  release(escrow: EscrowView): Promise<EscrowResult>;
  /** For a `funded` payment before the deadline, shown as `role`. Never opens a prompt and never throws. */
  confirmFunds(escrow: EscrowView, role: EscrowRole): Promise<FundsCheck>;
}

/** Limits of the backend's create route. */
const MIN_DEADLINE_S = 3600;
const MAX_DEADLINE_S = 180 * 86_400;
const MAX_AMOUNT = toStroops('1000000');

const COPY = {
  generic: 'Something went wrong. Please try again.',
  offline: 'We couldn’t reach XiaoLee. Check your connection and try again.',
  network: 'The Stellar network isn’t answering right now. Please try again in a few minutes.',
  attempts: 'Too many attempts. Please wait a minute.',
  refused: 'We stopped because this reserved payment didn’t look right. Nothing was confirmed and no money moved.',
  rejected: 'The Stellar network didn’t accept this. No money moved. Please try again.',
  account: 'Your account changed while we were working. Please try again.',
  session: 'Please sign in again to continue.',
  busy: 'We’re still working on your last request. Please wait a moment.',
  biometrics: 'Turn on fingerprint or face unlock in your phone settings to confirm payments.',
  noWallet: 'You need your Stellar wallet on this phone first. Set it up or recover it in the Wallet tab.',
  otherWallet: 'The wallet for this reserved payment isn’t on this phone. Check your wallet in the Wallet tab.',
  brandOnly: 'Only the brand can do this.',
  creatorOnly: 'Only the creator can do this.',
  changed: 'This reserved payment has changed. Reload to see where it stands.',
  late: 'It’s too late for this: the deadline has passed or is too close.',
  notApproved: 'The brand hasn’t approved this payment yet.',
  creatorNotReady: 'The creator can’t receive USDC yet. Ask them to finish setting up their Stellar wallet.',
  cannotReceive: 'Your wallet can’t receive this payment yet. Check your Stellar wallet in the Wallet tab.',
  moved: 'Something changed while we were getting this ready. No money moved. Please try again in a moment.',
  foreignDeposit: 'This money didn’t come from your wallet, so you can’t approve it here. Nothing was confirmed.',
  noFunds: 'You don’t have enough USDC in your Stellar wallet.',
  tooManyOpen: 'You have reserved payments still waiting for a deposit. Finish those before creating another.',
  dailyLimit: 'We can’t create more reserved payments today. Please try again tomorrow.',
  address: 'That doesn’t look like a Stellar wallet address. It starts with G and has 56 characters.',
  ownAddress: 'That’s your own wallet. Use the creator’s address.',
  amount: 'Enter an amount above 0 and up to 1,000,000, like 25 or 25.50.',
  deadline: 'Choose a deadline between 1 hour and 180 days from now.',
  input: 'Something in these details wasn’t accepted. Check them and try again.',
  sent: 'We sent it, but don’t have the confirmation yet. Reload in a moment before trying again.',
  createSent: 'This is taking longer than usual. Check your reserved payments in a moment before creating another.',
  already: 'This may already be done. Reload in a moment to see the latest status.',
  unclear: 'We sent it, but the answer didn’t look right. Reload to check before trying again.',
};

/** Errors the backend names, before or after sending. All of them mean that nothing landed on the network. */
const BY_CODE: Record<string, string> = {
  insufficient_usdc: COPY.noFunds,
  verification_failed: COPY.refused,
  wrong_status: COPY.changed,
  not_approved: COPY.notApproved,
  deadline_passed: COPY.late,
  too_many_open: COPY.tooManyOpen,
  daily_limit: COPY.dailyLimit,
  rejected: COPY.rejected,
  unavailable: COPY.network,
};
const BY_STATUS: Record<number, string> = {
  401: COPY.session,
  409: COPY.changed,
  422: COPY.input,
  429: COPY.attempts,
  503: COPY.network,
};

const BLOCKED: Record<Blocked, Record<EscrowRole, string>> = {
  moved: { brand: COPY.moved, creator: COPY.moved },
  foreign_deposit: { brand: COPY.foreignDeposit, creator: COPY.refused },
  creator_not_ready: { brand: COPY.creatorNotReady, creator: COPY.cannotReceive },
  brand_missing: { brand: COPY.noWallet, creator: COPY.refused },
};

/** Ends the run with a result, from any depth. */
class Stop extends Error {
  readonly result: EscrowResult;
  constructor(result: EscrowResult) {
    super(result.status);
    this.result = result;
  }
}

const fail = (message: string, reason: string) => new Stop({ status: 'error', message, reason });
const pending = (message: string) => new Stop({ status: 'pending', message });
const needsWallet = (message: string) => new Stop({ status: 'needs_wallet', message });

function toStop(error: unknown, role: EscrowRole): Stop {
  if (error instanceof Stop) return error;
  const text = error instanceof Error ? error.message : 'unknown';
  if (error instanceof EscrowBlocked) return fail(BLOCKED[error.why][role], `blocked: ${text}`);
  if (error instanceof TxRefused) return fail(COPY.refused, `refused: ${text}`);
  const { status, isNetworkError, code } = apiError(error);
  if (code === 'wallet_required') return needsWallet(COPY.noWallet);
  if (code === 'pending') return pending(COPY.already); // an earlier try was sent and may still land
  const reason = code ? `${code}: ${text}` : text;
  if (isNetworkError) return fail(COPY.offline, reason);
  if (code === 'creator_not_ready') return fail(BLOCKED[code][role], reason);
  return fail((code && BY_CODE[code]) || (status && BY_STATUS[status]) || COPY.generic, reason);
}

/** Failure of a request that may have reached the network. A 5xx can come from a proxy that gave up waiting. */
function afterSending(error: unknown, role: EscrowRole, message: string): Stop {
  const { status, code } = apiError(error);
  const nothingSent = typeof status === 'number' && (status < 500 || code === 'unavailable');
  return nothingSent ? toStop(error, role) : pending(message);
}

/** The answer is about the same reserved payment the person confirmed. */
function sameEscrow(a: EscrowView | null, b: EscrowView): boolean {
  return (
    a !== null &&
    a.escrow_account === b.escrow_account &&
    a.brand_account === b.brand_account &&
    a.creator_account === b.creator_account &&
    a.asset === b.asset &&
    a.amount === b.amount &&
    a.refund_hash === b.refund_hash &&
    deadlineSeconds(a) === deadlineSeconds(b)
  );
}

const finished: Record<EscrowAction, (escrow: EscrowView) => boolean> = {
  fund: (escrow) => escrow.status === 'funded',
  approve: (escrow) => escrow.status === 'funded' && escrow.approved,
  release: (escrow) => escrow.status === 'released',
};

const accepts = (run: () => unknown): boolean => {
  try {
    run();
    return true;
  } catch {
    return false;
  }
};

export function createEscrowFlow(deps: EscrowFlowDeps): EscrowFlow {
  const { api, keys } = deps;
  let running = false;

  /** The session user and the key they have on this phone. */
  async function requireWallet(): Promise<{ userId: string; us: string }> {
    const userId = (await deps.currentUserId())?.trim();
    if (!userId) throw fail(COPY.session, 'no session');
    const us = await keys.publicKey(userId);
    if (!us) throw needsWallet(COPY.noWallet);
    return { userId, us };
  }

  /** The login can change while we wait; one user's key must not act in another's session. */
  async function sameUser(userId: string): Promise<void> {
    if ((await deps.currentUserId())?.trim() !== userId) throw fail(COPY.account, 'session changed');
  }

  async function create(input: { creator: string; amount: string; deadline: number }): Promise<EscrowResult> {
    const creator = input.creator.trim();
    const amount = input.amount.trim();
    const { deadline } = input;
    if (!isAccount(creator)) throw fail(COPY.address, 'invalid creator address');
    if (!accepts(() => toStroops(amount)) || toStroops(amount) <= BigInt(0) || toStroops(amount) > MAX_AMOUNT) {
      throw fail(COPY.amount, 'invalid amount');
    }
    const wait = deadline - deps.nowSeconds();
    if (!Number.isSafeInteger(deadline) || wait < MIN_DEADLINE_S || wait > MAX_DEADLINE_S) {
      throw fail(COPY.deadline, 'invalid deadline');
    }

    const { userId, us } = await requireWallet();
    if (creator === us) throw fail(COPY.ownAddress, 'creator is ourselves');
    // The backend uses the linked wallet as the brand. If it is not the one here, this phone could never fund it.
    const wallet = await deps.getWallet();
    if (wallet.account !== us || !wallet.ready) throw needsWallet(COPY.noWallet);

    await sameUser(userId);
    let escrow: EscrowView;
    try {
      escrow = await api.create({ creator_account: creator, amount, deadline });
    } catch (error) {
      throw afterSending(error, 'brand', COPY.createSent);
    }
    const asRequested =
      accepts(() => checkView(escrow)) &&
      escrow.brand_account === us &&
      escrow.creator_account === creator &&
      toStroops(escrow.amount) === toStroops(amount) &&
      deadlineSeconds(escrow) === deadline &&
      escrow.status === 'created';
    if (!asRequested) throw fail(COPY.refused, 'created something else');
    return { status: 'done', escrow };
  }

  async function act(action: EscrowAction, escrow: EscrowView): Promise<EscrowResult> {
    const { userId, us } = await requireWallet();
    checkView(escrow);
    const role = roleOf(escrow, us);
    if (!role) throw needsWallet(COPY.otherWallet);
    if (role !== (action === 'release' ? 'creator' : 'brand')) {
      throw fail(role === 'brand' ? COPY.creatorOnly : COPY.brandOnly, `wrong role for ${action}`);
    }
    if (nextAction(escrow, role, deps.nowSeconds()) !== action) {
      // With time left, what blocks it is the status or the approval.
      const late = nextAction(escrow, role, 0) === action;
      throw fail(late ? COPY.late : COPY.changed, `${action} not possible: ${escrow.status}`);
    }

    let chain: Chain;
    try {
      // The brand first: in the other order, an earlier deposit could land between the two reads and go unnoticed.
      const brand = await deps.readAccount(escrow.brand_account);
      const [account, creator] = await Promise.all([
        deps.readAccount(escrow.escrow_account),
        deps.readAccount(escrow.creator_account),
      ]);
      chain = { brand, creator, escrow: account };
    } catch (error) {
      throw fail(COPY.network, `horizon: ${error instanceof Error ? error.message : 'unknown'}`);
    }
    // Retrying after a lost answer: the deposit is already there, or the account was already closed.
    const alreadyDone =
      action === 'fund'
        ? accepts(() => verifyEscrow(chain.escrow, escrow, true, deps.nowSeconds()))
        : chain.escrow === null;
    if (alreadyDone) {
      // Asking for the transaction again makes the backend look at the network, so the screen catches up.
      await api.tx(escrow.escrow_account, action).catch(() => {});
      throw pending(COPY.already);
    }
    checkChain(action, chain, escrow, deps.nowSeconds());

    const { unsigned_xdr: xdr, network_passphrase } = await api.tx(escrow.escrow_account, action);
    const unsigned = { xdr, network_passphrase };
    checkEscrowTx(action, unsigned, chain, escrow, deps.nowSeconds()); // before asking for biometrics

    await sameUser(userId);
    const loaded = await keys.load(userId);
    if (loaded.status === 'cancelled') return { status: 'cancelled' };
    if (loaded.status === 'unavailable') throw fail(COPY.biometrics, 'biometrics unavailable');
    if (loaded.status === 'failed') throw fail(COPY.generic, 'secure storage failed');
    if (loaded.status !== 'ok') throw needsWallet(COPY.noWallet);
    await sameUser(userId);
    const signed = signEscrowTx(action, unsigned, chain, escrow, loaded.key, deps.nowSeconds());

    let result: EscrowView;
    try {
      result = await api.submit(escrow.escrow_account, action, signed);
    } catch (error) {
      throw afterSending(error, role, COPY.sent);
    }
    if (!sameEscrow(result, escrow)) throw fail(COPY.unclear, 'the answer is another reserved payment');
    if (!finished[action](result)) throw pending(COPY.sent);
    return { status: 'done', escrow: result };
  }

  async function confirmFunds(escrow: EscrowView, role: EscrowRole): Promise<FundsCheck> {
    try {
      const { us } = await requireWallet();
      // The role on the screen also comes from the backend: "reserved for you" needs our own key in it.
      if (roleOf(escrow, us) !== role) return 'other_wallet';
    } catch (error) {
      return toStop(error, role).result.status === 'needs_wallet' ? 'other_wallet' : 'unreachable';
    }
    let account: unknown;
    try {
      account = await deps.readAccount(escrow.escrow_account);
    } catch {
      return 'unreachable';
    }
    return accepts(() => verifyEscrow(account, escrow, true, deps.nowSeconds())) ? 'confirmed' : 'mismatch';
  }

  /** One at a time: two taps on the button would send it twice. */
  async function exclusive(role: EscrowRole, run: () => Promise<EscrowResult>): Promise<EscrowResult> {
    if (running) return { status: 'error', message: COPY.busy, reason: 'already running' };
    running = true;
    try {
      return await run();
    } catch (error) {
      return toStop(error, role).result;
    } finally {
      running = false;
    }
  }

  return {
    create: (input) => exclusive('brand', () => create(input)),
    fund: (escrow) => exclusive('brand', () => act('fund', escrow)),
    approve: (escrow) => exclusive('brand', () => act('approve', escrow)),
    release: (escrow) => exclusive('creator', () => act('release', escrow)),
    confirmFunds,
  };
}
