import { useRouter } from 'expo-router';

import { StellarBalanceCard } from '@/components/stellar-balance-card';
import { useStellarWallet } from '@/hooks/use-stellar-wallet';

/** Stellar card wired to real data. Only loaded with `EXPO_PUBLIC_STELLAR_ENABLED=true`. */
export function StellarWalletSection() {
  const router = useRouter();
  return <StellarBalanceCard {...useStellarWallet()} onOpenReserved={() => router.push('/reserved')} />;
}
