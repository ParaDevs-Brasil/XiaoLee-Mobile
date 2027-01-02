import { useRouter } from 'expo-router';
import { useState } from 'react';
import { Pressable, RefreshControl, ScrollView, StyleSheet, Text, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import type { EscrowView } from '@/api/stellar';
import { EmptyState, ErrorState, Skeleton } from '@/components/feedback';
import { IconChevronRight, IconGift, IconPlus, IconShield } from '@/components/icons';
import {
  formatDateTime,
  GuestNotice,
  NeedsWalletNotice,
  PrimaryButton,
  ScreenHeader,
  TestnetNote,
} from '@/components/reserved-common';
import { FAB_CLEARANCE, ScreenShell } from '@/components/screen-shell';
import { Fonts, Radius, Spacing } from '@/constants/theme';
import { useNowSeconds, useReservedList } from '@/hooks/use-reserved-payments';
import { useSession } from '@/hooks/use-session';
import { makeStyles, useTheme } from '@/hooks/use-theme';
import { formatUsdc, roleOf, shortAddress, statusLabel, type EscrowRole } from '@/lib/stellar/escrow-view';

const TABS: { id: EscrowRole; label: string }[] = [
  { id: 'brand', label: 'I reserved' },
  { id: 'creator', label: 'For me' },
];

export function ReservedListScreen() {
  const { session } = useSession();
  // Remounts per session: one user's list must never show for the next one.
  return <ReservedList key={session?.sessionId ?? 'guest'} signedIn={Boolean(session)} />;
}

function ReservedList({ signedIn }: { signedIn: boolean }) {
  const colors = useTheme();
  const styles = useStyles();
  const router = useRouter();
  const insets = useSafeAreaInsets();
  const [tab, setTab] = useState<EscrowRole>('brand');
  const { data, error, loading, refreshing, reload } = useReservedList();
  const now = useNowSeconds();

  const account = data?.account ?? null;
  const visible = data?.escrows.filter((item) => roleOf(item, account) === tab) ?? [];

  return (
    <ScreenShell>
      <ScrollView
        contentContainerStyle={[styles.content, { paddingBottom: FAB_CLEARANCE + insets.bottom }]}
        showsVerticalScrollIndicator={false}
        refreshControl={
          <RefreshControl refreshing={refreshing} onRefresh={reload} tintColor={colors.accent} colors={[colors.accent]} />
        }
      >
        <ScreenHeader
          title="Reserved payments"
          backLabel="Back to wallet"
          onBack={() => (router.canGoBack() ? router.back() : router.replace('/wallet'))}
        />
        <TestnetNote />

        {!signedIn ? (
          <GuestNotice />
        ) : (
          <>
            <View style={styles.tabBar} accessibilityRole="tablist">
              {TABS.map(({ id, label }) => {
                const active = tab === id;
                return (
                  <Pressable
                    key={id}
                    onPress={() => setTab(id)}
                    style={[styles.tab, active && styles.tabActive]}
                    accessibilityRole="tab"
                    accessibilityState={{ selected: active }}
                  >
                    <Text style={[styles.tabText, active && styles.tabTextActive]}>{label}</Text>
                  </Pressable>
                );
              })}
            </View>

            {error ? <ErrorState title="Couldn't load your reserved payments" message={error} onRetry={reload} /> : null}

            {loading && !data ? (
              <View style={styles.list} accessible accessibilityLabel="Loading reserved payments">
                <Skeleton height={96} radius={Radius.lg} />
                <Skeleton height={96} radius={Radius.lg} />
              </View>
            ) : null}

            {data && !account ? (
              <NeedsWalletNotice message="Set up your Stellar wallet on this account first." />
            ) : null}

            {data && account ? (
              <>
                {tab === 'brand' ? (
                  <PrimaryButton label="Reserve a payment" onPress={() => router.push('/reserved/new')}>
                    <IconPlus size={16} sw={2.2} color={colors.onAccent} />
                  </PrimaryButton>
                ) : null}

                {visible.length === 0 ? (
                  tab === 'brand' ? (
                    <EmptyState
                      Icon={IconShield}
                      title="Nothing reserved yet"
                      text="Set money aside for a creator. It only goes to them when you approve, or comes back to you after the deadline."
                    />
                  ) : (
                    <EmptyState
                      Icon={IconGift}
                      title="Nothing reserved for you yet"
                      text="Send the brand your Stellar address from the Wallet tab. Payments they reserve for you appear here."
                    />
                  )
                ) : (
                  <View style={styles.list}>
                    {visible.map((item) => (
                      <Row
                        key={item.escrow_account}
                        item={item}
                        role={tab}
                        now={now}
                        onPress={() => router.push(`/reserved/${item.escrow_account}`)}
                      />
                    ))}
                  </View>
                )}
              </>
            ) : null}
          </>
        )}
      </ScrollView>
    </ScreenShell>
  );
}

function Row({ item, role, now, onPress }: { item: EscrowView; role: EscrowRole; now: number; onPress: () => void }) {
  const colors = useTheme();
  const styles = useStyles();
  const amount = `${formatUsdc(item.amount)} USDC`;
  const other = `${role === 'brand' ? 'To' : 'From'} ${shortAddress(role === 'brand' ? item.creator_account : item.brand_account)}`;
  const label = statusLabel(item, role, now);
  const deadline = `Deadline ${formatDateTime(item.deadline)}`;
  return (
    <Pressable
      onPress={onPress}
      style={({ pressed }) => [styles.row, pressed && styles.pressed]}
      accessibilityRole="button"
      accessibilityLabel={`${amount} on Stellar testnet, ${other}, ${label}, ${deadline}`}
    >
      <View style={styles.rowText}>
        <Text style={styles.amount}>{amount}</Text>
        <Text style={styles.address}>{other}</Text>
        <Text style={styles.status}>{label}</Text>
        <Text style={styles.deadline}>{deadline}</Text>
      </View>
      <IconChevronRight size={16} color={colors.ink3} />
    </Pressable>
  );
}

const useStyles = makeStyles((colors) => ({
  content: { paddingHorizontal: Spacing.three - 4, paddingTop: Spacing.three, gap: Spacing.three - 4 },
  tabBar: {
    flexDirection: 'row',
    gap: Spacing.one,
    padding: Spacing.one,
    borderRadius: Radius.lg,
    backgroundColor: colors.card,
    borderWidth: StyleSheet.hairlineWidth,
    borderColor: colors.border,
  },
  tab: { flex: 1, minHeight: 44, alignItems: 'center', justifyContent: 'center', borderRadius: Radius.md },
  tabActive: { backgroundColor: colors.accentFill },
  tabText: { fontFamily: Fonts.bold, fontSize: 13, color: colors.ink3 },
  tabTextActive: { color: colors.onAccent },
  list: { gap: Spacing.two + 2 },
  row: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: Spacing.two,
    padding: Spacing.three - 2,
    borderRadius: Radius.lg,
    backgroundColor: colors.card,
    borderWidth: StyleSheet.hairlineWidth,
    borderColor: colors.border,
  },
  rowText: { flex: 1, gap: 2 },
  amount: { fontFamily: Fonts.bold, fontSize: 18, color: colors.ink, fontVariant: ['tabular-nums'] },
  address: { fontFamily: Fonts.mono, fontSize: 12, color: colors.ink2 },
  status: { fontFamily: Fonts.bold, fontSize: 13, color: colors.accent },
  deadline: { fontFamily: Fonts.medium, fontSize: 12, color: colors.ink3 },
  pressed: { opacity: 0.7 },
}));
