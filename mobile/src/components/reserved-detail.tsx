import { useLocalSearchParams, useRouter } from 'expo-router';
import * as WebBrowser from 'expo-web-browser';
import { useEffect, useRef, useState } from 'react';
import { Modal, Pressable, RefreshControl, ScrollView, StyleSheet, Text, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import type { EscrowAction, EscrowView } from '@/api/stellar';
import { EmptyState, ErrorState, Skeleton } from '@/components/feedback';
import { IconAlert, IconCheck, IconCopy, IconExternal } from '@/components/icons';
import {
  formatDateTime,
  GuestNotice,
  NeedsWalletNotice,
  PrimaryButton,
  ScreenHeader,
  STELLAR_ADDRESS,
  TestnetNote,
} from '@/components/reserved-common';
import { FAB_CLEARANCE, ScreenShell } from '@/components/screen-shell';
import { SectionCard } from '@/components/section-card';
import { useCopyAddress } from '@/components/wallet-address-card';
import { Fonts, Radius, Spacing } from '@/constants/theme';
import { useFundsCheck, useNowSeconds, useReservedPayment } from '@/hooks/use-reserved-payments';
import { useSession } from '@/hooks/use-session';
import { makeStyles, useTheme } from '@/hooks/use-theme';
import { escrowFlow } from '@/lib/stellar/device';
import type { FundsCheck } from '@/lib/stellar/escrow-flow';
import {
  deadlineSeconds,
  formatUsdc,
  FUNDING_MARGIN_S,
  nextAction,
  roleOf,
  shortAddress,
  statusLabel,
  type EscrowRole,
} from '@/lib/stellar/escrow-view';

/** Explorer links are built from this constant, never from a URL sent by the backend. */
const EXPLORER = 'https://stellar.expert/explorer/testnet';
const TX_HASH = /^[0-9a-f]{64}$/;
const POLL_MS = 4000;
const POLL_LIMIT_MS = 60_000;

function openExplorer(path: string) {
  WebBrowser.openBrowserAsync(`${EXPLORER}/${path}`).catch(() => {});
}

function actionCopy(action: EscrowAction, escrow: EscrowView) {
  const amount = `${formatUsdc(escrow.amount)} USDC`;
  const creator = shortAddress(escrow.creator_account);
  const deadline = formatDateTime(escrow.deadline);
  switch (action) {
    case 'fund':
      return {
        button: `Deposit ${amount}`,
        title: 'Deposit this payment?',
        summary: `${amount} leaves your Stellar wallet and is set aside for ${creator} until ${deadline}. It only goes to them when you approve, or comes back to you after the deadline.`,
      };
    case 'approve':
      return {
        button: 'Approve payment',
        title: 'Approve this payment?',
        summary: `You approve ${amount} for ${creator}. They can then receive it until ${deadline}. Approval cannot be undone.`,
      };
    case 'release':
      return {
        button: 'Confirm to receive',
        title: 'Receive this payment?',
        summary: `${amount} moves to your Stellar wallet.`,
      };
  }
}

function whatNext(escrow: EscrowView, role: EscrowRole | null, nowS: number): string {
  const brand = role === 'brand';
  const deadline = deadlineSeconds(escrow);
  const late = nowS >= deadline;
  if (!role) return "This Stellar wallet isn't part of this payment.";
  switch (escrow.status) {
    case 'created':
      // Deposits close a little before the deadline, as in `nextAction`.
      if (nowS + FUNDING_MARGIN_S > deadline) return "It's too late to deposit, so this payment can't be used anymore.";
      return brand
        ? 'Deposit the money to reserve it. Nothing has been taken from your wallet yet.'
        : 'Waiting for the brand to deposit. Nothing is reserved yet.';
    case 'funded':
      if (late) {
        return brand
          ? 'The deadline passed. The money comes back to you automatically, which may take a few minutes.'
          : 'The deadline passed, so the money goes back to the brand.';
      }
      if (escrow.approved) {
        return brand
          ? "You approved this payment. Now the creator confirms to receive it. If they don't by the deadline, it comes back to you."
          : 'The brand approved. Confirm to receive the money before the deadline, or it goes back to them.';
      }
      return brand
        ? "The money is set aside. Approve when you're happy with the work. If the creator isn't paid by the deadline, it comes back to you."
        : "The money is set aside for you. Once the brand approves, you can receive it. If that doesn't happen by the deadline, it goes back to them.";
    case 'released':
      return brand ? 'The creator was paid.' : 'You received this payment.';
    case 'refunded':
      return brand ? 'The money came back to you.' : 'The money went back to the brand.';
    case 'expired':
      return "The deadline passed before a deposit, so this payment can't be used anymore.";
    case 'closed':
      return 'This payment is closed. Check Stellar Expert to see what happened.';
  }
}

/** "Set aside" is only the backend's word until the phone confirms it, and a creator may start working because of it. */
function unconfirmedCopy(funds: Exclude<FundsCheck, 'confirmed'>, role: EscrowRole | null): string {
  const wait = role === 'creator' ? "Don't start the work until this clears." : "Don't approve it until this clears.";
  switch (funds) {
    case 'mismatch':
      return `We couldn't confirm this on the Stellar network. ${wait}`;
    case 'unreachable':
      return `The Stellar network isn't answering, so we can't confirm this payment yet. ${wait}`;
    case 'other_wallet':
      return `The Stellar wallet for this payment isn't on this phone, so we can't confirm it here. ${wait}`;
  }
}

export function ReservedDetailScreen() {
  const { session } = useSession();
  const { account } = useLocalSearchParams<{ account: string }>();
  const address = typeof account === 'string' && STELLAR_ADDRESS.test(account) ? account : null;
  const router = useRouter();
  const back = () => (router.canGoBack() ? router.back() : router.replace('/reserved'));

  if (!address || !session) {
    return (
      <ScreenShell>
        <View style={{ padding: Spacing.three - 4, gap: Spacing.three - 4 }}>
          <ScreenHeader title="Reserved payment" backLabel="Back to reserved payments" onBack={back} />
          <TestnetNote />
          {!session ? (
            <GuestNotice />
          ) : (
            <EmptyState Icon={IconAlert} title="This link doesn't look right" text="Open the payment from your list." />
          )}
        </View>
      </ScreenShell>
    );
  }
  // Remounts per session and per payment: pending and confirmation state belong to one of each.
  return <Detail key={`${session.sessionId}:${address}`} address={address} onBack={back} />;
}

/** What was on screen when an action was sent; the wait ends when the backend shows something else. */
interface Sent {
  status: EscrowView['status'];
  approved: boolean;
  message: string;
}

function Detail({ address, onBack }: { address: string; onBack: () => void }) {
  const colors = useTheme();
  const styles = useStyles();
  const insets = useSafeAreaInsets();
  const now = useNowSeconds();
  const [sent, setSent] = useState<Sent | null>(null);
  const [gaveUp, setGaveUp] = useState(false);
  const stillAsSent = (item: EscrowView | undefined) =>
    Boolean(sent && item && item.status === sent.status && item.approved === sent.approved);
  const { data, error, loading, refreshing, reload, replace } = useReservedPayment(address, (latest) =>
    !gaveUp && stillAsSent(latest?.escrow) ? POLL_MS : undefined,
  );

  const [confirming, setConfirming] = useState<EscrowAction | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<{ kind: 'error' | 'needs_wallet'; message: string } | null>(null);
  const running = useRef(false);

  const escrow = data?.escrow;
  const waiting = stillAsSent(escrow);

  // The poll also stops by itself: the hook clears its interval on blur and unmount, and this timer on unmount.
  useEffect(() => {
    if (!sent) return;
    const id = setTimeout(() => setGaveUp(true), POLL_LIMIT_MS);
    return () => clearTimeout(id);
  }, [sent]);

  const role = data && escrow ? roleOf(escrow, data.account) : null;
  const action = escrow ? nextAction(escrow, role, now) : null;
  const reserved = escrow && escrow.status === 'funded' && now < deadlineSeconds(escrow) ? escrow : null;
  const { funds, again } = useFundsCheck(reserved, role);
  const unconfirmed = funds === null || funds === 'confirmed' ? null : funds;

  async function run(chosen: EscrowAction) {
    if (!data || running.current) return;
    running.current = true;
    const shown = data.escrow;
    setConfirming(null);
    setBusy(true);
    setProblem(null);
    setSent(null);
    setGaveUp(false);
    try {
      // Action names are the flow's method names.
      const result = await escrowFlow[chosen](shown);
      switch (result.status) {
        case 'done':
          replace({ account: data.account, escrow: result.escrow });
          break;
        case 'pending':
          setSent({ status: shown.status, approved: shown.approved, message: result.message });
          break;
        case 'needs_wallet':
          setProblem({ kind: 'needs_wallet', message: result.message });
          break;
        case 'error':
          console.warn('[stellar] reserved payment action stopped', result.reason);
          setProblem({ kind: 'error', message: result.message });
          reload();
          break;
        case 'cancelled':
          break;
      }
    } catch {
      setProblem({ kind: 'error', message: 'Something went wrong. Please try again.' });
    }
    running.current = false;
    setBusy(false);
  }

  const copy = action && escrow ? actionCopy(action, escrow) : null;
  const amount = escrow ? `${formatUsdc(escrow.amount)} USDC` : '';

  return (
    <ScreenShell>
      <ScrollView
        contentContainerStyle={[styles.content, { paddingBottom: FAB_CLEARANCE + insets.bottom }]}
        showsVerticalScrollIndicator={false}
        refreshControl={
          <RefreshControl
            refreshing={refreshing}
            onRefresh={() => {
              reload();
              again();
            }}
            tintColor={colors.accent}
            colors={[colors.accent]}
          />
        }
      >
        <ScreenHeader title="Reserved payment" backLabel="Back to reserved payments" onBack={onBack} />
        <TestnetNote />

        {error ? <ErrorState title="Couldn't load this payment" message={error} onRetry={reload} /> : null}

        {loading && !data ? (
          <View style={styles.stack} accessible accessibilityLabel="Loading reserved payment">
            <Skeleton height={140} radius={Radius.lg} />
            <Skeleton height={180} radius={Radius.lg} />
          </View>
        ) : null}

        {escrow ? (
          <>
            <View style={styles.card}>
              <View accessible accessibilityLabel={`${amount}, test money on Stellar testnet`}>
                <Text style={styles.amount}>{amount}</Text>
              </View>
              <Text style={styles.status}>{unconfirmed ? 'Not confirmed yet' : statusLabel(escrow, role, now)}</Text>
              {data?.account && (!unconfirmed || unconfirmed === 'checking') ? (
                <Text style={styles.body}>
                  {unconfirmed ? 'Checking this payment on the Stellar network…' : whatNext(escrow, role, now)}
                </Text>
              ) : null}
              <Text style={styles.deadline}>Deadline: {formatDateTime(escrow.deadline)}</Text>
            </View>

            {unconfirmed && unconfirmed !== 'checking' ? (
              <ErrorState title="Not confirmed" message={unconfirmedCopy(unconfirmed, role)} onRetry={again} />
            ) : null}

            {data && !data.account ? (
              <NeedsWalletNotice message="Set up your Stellar wallet on this account first." />
            ) : null}

            {waiting ? (
              <View style={styles.card}>
                <Text style={styles.body} accessibilityRole="alert">
                  {sent?.message}
                </Text>
                {gaveUp ? <Text style={styles.deadline}>Still not confirmed. Pull down to check again.</Text> : null}
              </View>
            ) : null}

            {problem?.kind === 'error' ? <ErrorState title="That didn't work" message={problem.message} /> : null}
            {problem?.kind === 'needs_wallet' ? <NeedsWalletNotice message={problem.message} /> : null}

            {copy && action && !(waiting && !gaveUp) ? (
              <>
                <PrimaryButton label={copy.button} busy={busy} onPress={() => setConfirming(action)} />
                {action === 'approve' ? <Text style={styles.deadline}>Approval cannot be undone.</Text> : null}
              </>
            ) : null}

            <SectionCard title="Who's involved">
              <Party
                label={role === 'brand' ? 'You (brand)' : role === 'creator' ? 'Brand (the other party)' : 'Brand'}
                address={escrow.brand_account}
              />
              <Party
                label={role === 'creator' ? 'You (creator)' : role === 'brand' ? 'Creator (the other party)' : 'Creator'}
                address={escrow.creator_account}
              />
            </SectionCard>

            <SectionCard title="On Stellar testnet">
              <ExplorerLink label="View on Stellar Expert" onPress={() => openExplorer(`account/${address}`)} />
              {escrow.fund_tx_hash && TX_HASH.test(escrow.fund_tx_hash) ? (
                <ExplorerLink label="Deposit transaction" onPress={() => openExplorer(`tx/${escrow.fund_tx_hash}`)} />
              ) : null}
              {escrow.close_tx_hash && TX_HASH.test(escrow.close_tx_hash) ? (
                <ExplorerLink label="Closing transaction" onPress={() => openExplorer(`tx/${escrow.close_tx_hash}`)} />
              ) : null}
            </SectionCard>
          </>
        ) : null}
      </ScrollView>

      {/* Closes by itself if a reload made the action no longer valid. */}
      {copy && confirming && confirming === action ? (
        <Modal visible transparent animationType="slide" onRequestClose={() => setConfirming(null)}>
          <Pressable style={styles.backdrop} onPress={() => setConfirming(null)} accessibilityLabel="Close">
            <Pressable
              style={[styles.sheet, { paddingBottom: Spacing.three + insets.bottom }]}
              onPress={(event) => event.stopPropagation()}
              accessible={false}
            >
              <Text style={styles.sheetTitle} accessibilityRole="header">
                {copy.title}
              </Text>
              <Text style={styles.body}>{copy.summary}</Text>
              {/* A short address can be imitated, and only the person knows who the creator should be. */}
              {escrow && confirming !== 'release' ? (
                <View style={styles.recipient}>
                  <Text style={styles.deadline}>{"Creator's full address. Compare it before you continue."}</Text>
                  <Text style={styles.address} selectable>
                    {escrow.creator_account}
                  </Text>
                </View>
              ) : null}
              <TestnetNote />
              <PrimaryButton label={copy.button} onPress={() => void run(confirming)} />
              <PrimaryButton label="Cancel" secondary onPress={() => setConfirming(null)} />
            </Pressable>
          </Pressable>
        </Modal>
      ) : null}
    </ScreenShell>
  );
}

function Party({ label, address }: { label: string; address: string }) {
  const colors = useTheme();
  const styles = useStyles();
  const { copied, copy } = useCopyAddress(address);
  return (
    <Pressable
      onPress={copy}
      style={({ pressed }) => [styles.row, pressed && styles.pressed]}
      accessibilityRole="button"
      accessibilityLabel={copied ? 'Address copied' : `${label}. Copy Stellar address ${address}`}
    >
      <View style={styles.rowText}>
        <Text style={styles.deadline}>{copied ? 'Copied' : label}</Text>
        <Text style={styles.address}>{shortAddress(address)}</Text>
      </View>
      {copied ? <IconCheck size={14} sw={2.2} color={colors.success} /> : <IconCopy size={14} color={colors.ink3} />}
    </Pressable>
  );
}

function ExplorerLink({ label, onPress }: { label: string; onPress: () => void }) {
  const colors = useTheme();
  const styles = useStyles();
  return (
    <Pressable
      onPress={onPress}
      style={({ pressed }) => [styles.row, pressed && styles.pressed]}
      accessibilityRole="link"
      accessibilityLabel={`${label}, opens Stellar Expert on testnet`}
    >
      <Text style={[styles.link, styles.rowText]}>{label}</Text>
      <IconExternal size={14} color={colors.accent} />
    </Pressable>
  );
}

const useStyles = makeStyles((colors) => ({
  content: { paddingHorizontal: Spacing.three - 4, paddingTop: Spacing.three, gap: Spacing.three - 4 },
  stack: { gap: Spacing.three - 4 },
  card: {
    gap: Spacing.two,
    padding: Spacing.three,
    borderRadius: Radius.lg,
    backgroundColor: colors.card,
    borderWidth: StyleSheet.hairlineWidth,
    borderColor: colors.border,
  },
  amount: {
    fontFamily: Fonts.bold,
    fontSize: 28,
    lineHeight: 36,
    color: colors.ink,
    fontVariant: ['tabular-nums'],
  },
  status: { fontFamily: Fonts.bold, fontSize: 14, color: colors.accent },
  body: { fontFamily: Fonts.sans, fontSize: 13, lineHeight: 20, color: colors.ink2 },
  deadline: { fontFamily: Fonts.semibold, fontSize: 12, color: colors.ink3 },
  row: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: Spacing.two,
    minHeight: 44,
    paddingHorizontal: Spacing.two + 2,
    paddingVertical: Spacing.two - 2,
    borderRadius: Radius.md,
    backgroundColor: colors.bg,
  },
  rowText: { flex: 1 },
  address: { fontFamily: Fonts.mono, fontSize: 13, color: colors.ink },
  recipient: { gap: Spacing.one },
  link: { fontFamily: Fonts.bold, fontSize: 13, color: colors.accent },
  backdrop: { flex: 1, backgroundColor: colors.scrim, justifyContent: 'flex-end' },
  sheet: {
    gap: Spacing.three - 4,
    paddingHorizontal: Spacing.four,
    paddingTop: Spacing.four,
    borderTopLeftRadius: Radius.xl,
    borderTopRightRadius: Radius.xl,
    backgroundColor: colors.card,
  },
  sheetTitle: { fontFamily: Fonts.bold, fontSize: 18, color: colors.ink },
  pressed: { opacity: 0.7 },
}));
