import { Redirect } from 'expo-router';

/** `require`, not `import`: with the flag off, the Stellar SDK is never evaluated. */
const Screen =
  process.env.EXPO_PUBLIC_STELLAR_ENABLED === 'true'
    ? (require('@/components/reserved-list') as typeof import('@/components/reserved-list')).ReservedListScreen
    : null;

export default function ReservedRoute() {
  return Screen ? <Screen /> : <Redirect href="/wallet" />;
}
