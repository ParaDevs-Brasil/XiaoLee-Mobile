/**
 * What the screens need to show a reserved payment: role, next step and texts. Pure and without the Stellar SDK,
 * so any screen can import it, even with the feature off. Checking and signing are in `escrow.ts`.
 */
import type { EscrowAction, EscrowView } from '@/api/stellar';

/** Same elided form as the rest of the wallet. */
export { shortAddress } from '../creator-wallet';

export type EscrowRole = 'brand' | 'creator';

/**
 * No deposits this close to the deadline, the same margin as the backend: a refund sent while the account is still
 * empty fails and can never be used again.
 */
export const FUNDING_MARGIN_S = 600;

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

/**
 * The deadline in unix seconds, or `NaN`, which fails every comparison. Only whole seconds in UTC: without an
 * offset the phone would read it as local time.
 */
export function deadlineSeconds(escrow: EscrowView): number {
  const utc = /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.0+)?(?:Z|\+00:00)$/.exec(escrow.deadline);
  return utc ? Date.parse(`${utc[1]}Z`) / 1000 : NaN;
}

export function roleOf(escrow: EscrowView, account: string | null): EscrowRole | null {
  if (!account) return null;
  if (account === escrow.brand_account) return 'brand';
  return account === escrow.creator_account ? 'creator' : null;
}

/** What this person can do now, or `null` when there is nothing to do or the time is over. */
export function nextAction(escrow: EscrowView, role: EscrowRole | null, nowS: number): EscrowAction | null {
  const deadline = deadlineSeconds(escrow);
  if (escrow.status === 'created') return role === 'brand' && nowS + FUNDING_MARGIN_S <= deadline ? 'fund' : null;
  if (escrow.status !== 'funded' || !(nowS < deadline)) return null;
  if (role === 'brand') return escrow.approved ? null : 'approve';
  return role === 'creator' && escrow.approved ? 'release' : null;
}

export function statusLabel(escrow: EscrowView, role: EscrowRole | null, nowS: number): string {
  const deadline = deadlineSeconds(escrow);
  switch (escrow.status) {
    case 'created':
      return nowS + FUNDING_MARGIN_S <= deadline ? 'Waiting for deposit' : 'Expired';
    case 'funded': {
      if (nowS >= deadline) return `Deadline passed, returning to ${role === 'brand' ? 'you' : 'the brand'}`;
      if (escrow.approved) {
        return role === 'creator' ? 'Approved, ready to receive' : 'Approved, waiting for the creator';
      }
      const date = new Date(deadline * 1000); // local day, as in the rest of the app
      return Number.isNaN(deadline) ? 'Reserved' : `Reserved until ${MONTHS[date.getMonth()]} ${date.getDate()}`;
    }
    case 'released':
      return role === 'creator' ? 'Paid to you' : 'Paid to creator';
    case 'refunded':
      return role === 'brand' ? 'Returned to you' : 'Returned to the brand';
    case 'expired':
      return 'Expired';
    default:
      return 'Closed';
  }
}

/** "1234.5" -> "1,234.50". Never goes through `number`; a text that is not a decimal is returned as it came. */
export function formatUsdc(amount: string): string {
  const match = /^(\d+)(?:\.(\d+))?$/.exec(amount);
  if (!match) return amount;
  const whole = match[1].replace(/\B(?=(\d{3})+$)/g, ',');
  return `${whole}.${(match[2] ?? '').replace(/0+$/, '').padEnd(2, '0')}`;
}
