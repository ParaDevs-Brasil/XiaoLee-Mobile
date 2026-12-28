import { StellarBalanceCard } from '@/components/stellar-balance-card';
import { useStellarWallet } from '@/hooks/use-stellar-wallet';

/** Stellar card wired to real data. Only loaded with `EXPO_PUBLIC_STELLAR_ENABLED=true`. */
export function StellarWalletSection() {
  return <StellarBalanceCard {...useStellarWallet()} />;
}
