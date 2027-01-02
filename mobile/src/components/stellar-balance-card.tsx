import { ActivityIndicator, Pressable, StyleSheet, Text, View } from 'react-native';

import { ErrorState, Skeleton } from '@/components/feedback';
import { IconCheck, IconChevronRight, IconCopy } from '@/components/icons';
import { SectionCard } from '@/components/section-card';
import { useCopyAddress } from '@/components/wallet-address-card';
import { Fonts, Radius, Spacing } from '@/constants/theme';
import { makeStyles, useTheme } from '@/hooks/use-theme';

/**
 * The USDC balance on Stellar testnet, below the Arc card.
 *
 * These are different networks (Arc mainnet is real money, this one is not): the two
 * balances are never added together, and the number here is much smaller than Arc's.
 */

export type StellarWalletStatus =
  | 'loading' | 'none' | 'creating' | 'ready' | 'needs_recovery' | 'recovering' | 'unsupported' | 'error';
export interface StellarBalanceCardProps {
  status: StellarWalletStatus;
  account: string | null;
  usdc: string | null;          // decimal string, up to 7 decimals
  error: string | null;         // full sentence, ready to show
  onCreate: () => void;
  onRecover: () => void;
  onRetry: () => void;
  /** Opens reserved payments; shown only with the wallet ready. */
  onOpenReserved?: () => void;
}

export function StellarBalanceCard({
  status,
  account,
  usdc,
  error,
  onCreate,
  onRecover,
  onRetry,
  onOpenReserved,
}: StellarBalanceCardProps) {
  const styles = useStyles();

  function body() {
    switch (status) {
      case 'loading':
        return (
          <View style={styles.stack} accessible accessibilityLabel="Loading Stellar wallet">
            <Skeleton height={34} width="45%" />
            <Skeleton height={12} width="70%" />
            <Skeleton height={32} width={140} radius={Radius.pill} />
          </View>
        );
      case 'none':
        return (
          <Invite
            text="Add a Stellar wallet to try it out with test money, protected by your fingerprint or face."
            error={error}
            label="Create Stellar wallet"
            onPress={onCreate}
          />
        );
      case 'creating':
        return (
          <Invite
            text="We're creating your wallet, so please keep the app open and confirm with your fingerprint or face when asked."
            label="Creating your wallet…"
            busy
            onPress={onCreate}
          />
        );
      case 'needs_recovery':
        return (
          <Invite
            text="This phone doesn't have your Stellar wallet yet. Recover it here, protected by your fingerprint or face."
            error={error}
            label="Recover wallet"
            onPress={onRecover}
          />
        );
      case 'recovering':
        return (
          <Invite
            text="We're recovering your wallet, so please keep the app open and confirm with your fingerprint or face when asked."
            label="Recovering your wallet…"
            busy
            onPress={onRecover}
          />
        );
      case 'unsupported':
        return (
          <Text style={styles.text}>
            {error ??
              "A Stellar wallet needs fingerprint or face protection that this phone doesn't support, so it isn't available here. Your Arc wallet works as usual."}
          </Text>
        );
      case 'error':
        return (
          <ErrorState
            title="Couldn't load your Stellar wallet"
            message={error ?? 'Something went wrong. Please try again.'}
            onRetry={onRetry}
          />
        );
      case 'ready': {
        const amount = usdc === null ? null : formatExact(usdc);
        return (
          <View style={styles.stack}>
            {amount === null ? (
              <ErrorState
                title="Couldn't load your balance"
                message={error ?? "Your wallet is here, but we couldn't load its balance right now."}
                onRetry={onRetry}
              />
            ) : (
              <View accessible accessibilityLabel={`Stellar testnet balance: ${amount} test USDC`}>
                <Text style={styles.amount} numberOfLines={1} adjustsFontSizeToFit minimumFontScale={0.6}>
                  {amount}
                  <Text style={styles.unit}> USDC</Text>
                </Text>
                <Text style={styles.text}>This is test money, not real dollars.</Text>
              </View>
            )}
            {account ? <StellarAddressChip address={account} /> : null}
            {onOpenReserved ? <ReservedLink onPress={onOpenReserved} /> : null}
          </View>
        );
      }
    }
  }

  return (
    <SectionCard title="Stellar wallet" action={<TestnetBadge />}>
      {body()}
    </SectionCard>
  );
}

/**
 * Formats the decimal string without going through `number`: nothing is rounded, and a
 * small balance does not become "0.00". `null` if the text is not a decimal.
 */
function formatExact(value: string): string | null {
  const match = /^(\d+)(?:\.(\d+))?$/.exec(value);
  if (!match) return null;
  const whole = match[1].replace(/\B(?=(\d{3})+$)/g, ',');
  const decimals = (match[2] ?? '').replace(/0+$/, '').padEnd(2, '0');
  return `${whole}.${decimals}`;
}

/** Same look as `NetworkBadge` on testnet; that one is tied to Arc. */
function TestnetBadge() {
  const styles = useStyles();
  return (
    <View style={styles.badge} accessible accessibilityLabel="Network: Stellar testnet">
      <View style={styles.dot} />
      <Text style={styles.badgeText}>Stellar testnet</Text>
    </View>
  );
}

function Invite({
  text,
  error,
  label,
  busy = false,
  onPress,
}: {
  text: string;
  error?: string | null;
  label: string;
  busy?: boolean;
  onPress: () => void;
}) {
  const colors = useTheme();
  const styles = useStyles();
  return (
    <View style={styles.invite}>
      <Text style={styles.text}>{text}</Text>
      {error ? (
        <Text style={styles.error} accessibilityRole="alert">
          {error}
        </Text>
      ) : null}
      <Pressable
        onPress={onPress}
        disabled={busy}
        style={({ pressed }) => [styles.primary, (pressed || busy) && styles.pressed]}
        accessibilityRole="button"
        accessibilityLabel={label}
        accessibilityState={{ disabled: busy, busy }}
      >
        {busy ? <ActivityIndicator size="small" color={colors.onAccent} /> : null}
        <Text style={styles.primaryText}>{label}</Text>
      </Pressable>
    </View>
  );
}

/** Same as `AddressChip`, with a 44 touch target and a label that says which address it is. */
function StellarAddressChip({ address }: { address: string }) {
  const colors = useTheme();
  const styles = useStyles();
  const { copied, copy } = useCopyAddress(address);
  return (
    <Pressable
      onPress={copy}
      hitSlop={6}
      style={({ pressed }) => [styles.chip, copied && styles.chipDone, pressed && styles.pressed]}
      accessibilityRole="button"
      accessibilityLabel={copied ? 'Address copied' : `Copy Stellar address ${address}`}
    >
      <Text style={[styles.chipText, copied && styles.chipTextDone]}>
        {copied ? 'Copied' : `${address.slice(0, 6)}…${address.slice(-4)}`}
      </Text>
      {copied ? <IconCheck size={14} sw={2.2} color={colors.success} /> : <IconCopy size={14} color={colors.ink3} />}
    </Pressable>
  );
}

function ReservedLink({ onPress }: { onPress: () => void }) {
  const colors = useTheme();
  const styles = useStyles();
  return (
    <Pressable
      onPress={onPress}
      style={({ pressed }) => [styles.link, pressed && styles.pressed]}
      accessibilityRole="button"
      accessibilityLabel="Reserved payments, Stellar testnet"
    >
      <Text style={styles.linkText}>Reserved payments</Text>
      <IconChevronRight size={16} color={colors.ink3} />
    </Pressable>
  );
}

const useStyles = makeStyles((colors) => ({
  stack: { gap: Spacing.two + 2 },
  invite: { gap: Spacing.three },
  text: { fontFamily: Fonts.sans, fontSize: 13, lineHeight: 20, color: colors.ink2 },
  error: { fontFamily: Fonts.semibold, fontSize: 13, lineHeight: 20, color: colors.danger },

  amount: {
    fontFamily: Fonts.bold,
    fontSize: 28,
    lineHeight: 36,
    letterSpacing: -0.5,
    color: colors.ink,
    fontVariant: ['tabular-nums'],
  },
  unit: { fontSize: 15, letterSpacing: 0, color: colors.ink3 },

  badge: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: Spacing.two - 2,
    alignSelf: 'flex-start',
    paddingHorizontal: Spacing.two + 2,
    height: 26,
    borderRadius: Radius.pill,
    backgroundColor: colors.bg,
    borderWidth: StyleSheet.hairlineWidth,
    borderColor: colors.border,
  },
  dot: { width: 7, height: 7, borderRadius: Radius.pill, backgroundColor: colors.warn },
  badgeText: { fontFamily: Fonts.bold, fontSize: 11, letterSpacing: 0.2, color: colors.ink2 },

  primary: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    gap: Spacing.two,
    height: 48,
    borderRadius: Radius.pill,
    backgroundColor: colors.accentFill,
  },
  primaryText: { fontFamily: Fonts.bold, fontSize: 15, color: colors.onAccent },

  chip: {
    alignSelf: 'flex-start',
    flexDirection: 'row',
    alignItems: 'center',
    gap: Spacing.two - 2,
    height: 32,
    paddingHorizontal: Spacing.three - 2,
    borderRadius: Radius.pill,
    backgroundColor: colors.bg,
    borderWidth: StyleSheet.hairlineWidth,
    borderColor: colors.border,
  },
  chipDone: { backgroundColor: colors.successSoft, borderColor: colors.successBorder },
  chipText: { fontFamily: Fonts.mono, fontSize: 13, color: colors.ink2 },
  chipTextDone: { color: colors.success },
  link: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    minHeight: 44,
    paddingHorizontal: Spacing.three - 2,
    borderRadius: Radius.md,
    backgroundColor: colors.bg,
  },
  linkText: { fontFamily: Fonts.bold, fontSize: 13, color: colors.ink },
  pressed: { opacity: 0.7 },
}));
