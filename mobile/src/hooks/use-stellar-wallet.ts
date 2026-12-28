import { useState } from 'react';

import type { StellarBalanceCardProps, StellarWalletStatus } from '@/components/stellar-balance-card';
import { useBackendData } from '@/hooks/use-backend-data';
import { stellarFlow } from '@/lib/stellar/device';
import type { CheckResult, FlowResult } from '@/lib/stellar/flow';

/**
 * State of the Stellar card. All the logic lives in `lib/stellar/flow.ts`; here its
 * result is only translated into what the card knows how to show.
 *
 * `check` never opens a prompt and never throws. Callers must remount per session
 * (`key`): the result of `create`/`recover` belongs to a single user.
 */
type Shown = Pick<StellarBalanceCardProps, 'status' | 'account' | 'usdc' | 'error'>;

const shown = (status: StellarWalletStatus, error: string | null = null): Shown => ({
  status,
  account: null,
  usdc: null,
  error,
});

/** `retry`: where the card goes back to when the action did not finish, with the retry button. */
function show(result: CheckResult | FlowResult, retry: StellarWalletStatus): Shown {
  switch (result.status) {
    case 'ready':
      return { status: 'ready', account: result.wallet.account, usdc: result.wallet.usdc, error: null };
    case 'none':
    case 'needs_recovery':
      return shown(result.status);
    case 'unsupported':
      return shown('unsupported', result.message);
    case 'passkey_not_found':
      return shown('needs_recovery', result.message);
    case 'cancelled':
      return shown(retry);
    case 'confirm_again':
      return shown(retry, result.message);
    case 'error':
      console.warn('[stellar] wallet flow stopped', result.reason);
      return shown(retry, result.message);
  }
}

export function useStellarWallet(): StellarBalanceCardProps {
  const { data, reload } = useBackendData(async () => show(await stellarFlow.check(), 'error'));
  // Result of the last action; holds until the next read requested by the person.
  const [action, setAction] = useState<Shown | null>(null);

  async function run(busy: StellarWalletStatus, retry: StellarWalletStatus, start: () => Promise<FlowResult>) {
    setAction(shown(busy));
    const result = show(await start(), retry);
    if (result.status === 'ready') {
      reload();
    }
    setAction(result);
  }

  // With the wallet ready, the newest backend read overrides what the action returned.
  const current = action && !(action.status === 'ready' && data?.status === 'ready') ? action : data;
  return {
    ...(current ?? shown('loading')),
    onCreate: () => void run('creating', 'none', stellarFlow.create),
    onRecover: () => void run('recovering', 'needs_recovery', stellarFlow.recover),
    onRetry: () => {
      setAction(null);
      reload();
    },
  };
}
