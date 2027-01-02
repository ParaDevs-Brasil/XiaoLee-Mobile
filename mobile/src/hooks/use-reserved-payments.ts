import { useEffect, useState } from 'react';

import { ApiError } from '@/api/client';
import { escrowApi, stellarApi, type EscrowView } from '@/api/stellar';
import { useBackendData } from '@/hooks/use-backend-data';
import { escrowFlow } from '@/lib/stellar/device';
import type { FundsCheck } from '@/lib/stellar/escrow-flow';
import type { EscrowRole } from '@/lib/stellar/escrow-view';

/** Reserved payments on Stellar testnet, plus the user's own Stellar account (it decides their role). */

export interface ReservedList {
  account: string | null;
  escrows: EscrowView[];
}

export interface ReservedOne {
  account: string | null;
  escrow: EscrowView;
}

async function fetchList(): Promise<ReservedList> {
  const [escrows, wallet] = await Promise.all([escrowApi.list(), stellarApi.getWallet()]);
  return { account: wallet.account, escrows };
}

export function useReservedList() {
  return useBackendData(fetchList);
}

export function useReservedPayment(address: string, pollMs: (data: ReservedOne | null) => number | undefined) {
  return useBackendData<ReservedOne>(
    async () => {
      const [escrow, wallet] = await Promise.all([escrowApi.get(address), stellarApi.getWallet()]);
      // The screen, its links and the action must all be about the address that was opened.
      if (escrow.escrow_account !== address) {
        throw new ApiError("This payment didn't load correctly. Please try again.", null, false);
      }
      return { account: wallet.account, escrow };
    },
    { pollMs },
  );
}

/**
 * Asks the network, from the phone, if the money really is reserved; `null` = there is nothing to check.
 * Runs again only when what the backend says changes, not on every poll, or when the person asks (`again`).
 */
export function useFundsCheck(
  escrow: EscrowView | null,
  role: EscrowRole | null,
): { funds: FundsCheck | 'checking' | null; again: () => void } {
  const [attempt, setAttempt] = useState(0);
  const [answer, setAnswer] = useState<{ question: string; funds: FundsCheck } | null>(null);
  // As text, a poll that brings the same data is the same question.
  const question = escrow && role ? JSON.stringify({ escrow, role, attempt }) : null;

  useEffect(() => {
    if (!question) return;
    let current = true;
    const asked = JSON.parse(question) as { escrow: EscrowView; role: EscrowRole };
    void escrowFlow.confirmFunds(asked.escrow, asked.role).then((funds) => {
      if (current) setAnswer({ question, funds });
    });
    return () => {
      current = false;
    };
  }, [question]);

  return {
    funds: question === null ? null : answer?.question === question ? answer.funds : 'checking',
    again: () => setAttempt((n) => n + 1),
  };
}

/** Clock for the render: `Date.now()` there is impure for the React Compiler. Ticks so a deadline passes on screen. */
export function useNowSeconds(): number {
  const [now, setNow] = useState(() => Math.floor(Date.now() / 1000));
  useEffect(() => {
    const id = setInterval(() => setNow(Math.floor(Date.now() / 1000)), 15_000);
    return () => clearInterval(id);
  }, []);
  return now;
}
