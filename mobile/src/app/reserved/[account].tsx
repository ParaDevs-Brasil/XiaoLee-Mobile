import { Redirect } from 'expo-router';

/** `require`, not `import`: with the flag off, the Stellar SDK is never evaluated. */
const Screen =
  process.env.EXPO_PUBLIC_STELLAR_ENABLED === 'true'
    ? (require('@/components/reserved-detail') as typeof import('@/components/reserved-detail')).ReservedDetailScreen
    : null;

export default function ReservedPaymentRoute() {
  return Screen ? <Screen /> : <Redirect href="/wallet" />;
}
