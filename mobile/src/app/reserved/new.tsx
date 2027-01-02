import { Redirect } from 'expo-router';

/** `require`, not `import`: with the flag off, the Stellar SDK is never evaluated. */
const Screen =
  process.env.EXPO_PUBLIC_STELLAR_ENABLED === 'true'
    ? (require('@/components/reserved-form') as typeof import('@/components/reserved-form')).ReservedFormScreen
    : null;

export default function NewReservedRoute() {
  return Screen ? <Screen /> : <Redirect href="/wallet" />;
}
