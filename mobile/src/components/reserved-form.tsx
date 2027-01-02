import * as Clipboard from 'expo-clipboard';
import { useRouter } from 'expo-router';
import { useRef, useState } from 'react';
import { Pressable, ScrollView, StyleSheet, Text, TextInput, View, type TextInputProps } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { ErrorState } from '@/components/feedback';
import {
  formatDateTime,
  GuestNotice,
  NeedsWalletNotice,
  PrimaryButton,
  STELLAR_ADDRESS,
  TestnetNote,
} from '@/components/reserved-common';
import { Fonts, Radius, Spacing } from '@/constants/theme';
import { useBackendData } from '@/hooks/use-backend-data';
import { useKeyboard } from '@/hooks/use-keyboard';
import { useSession } from '@/hooks/use-session';
import { makeStyles, useTheme } from '@/hooks/use-theme';
import { stellarApi } from '@/api/stellar';
import { escrowFlow } from '@/lib/stellar/device';
import { formatUsdc, shortAddress } from '@/lib/stellar/escrow-view';

const DEADLINES = [
  { label: '2 hours', seconds: 2 * 3600 },
  { label: '7 days', seconds: 7 * 86400 },
  { label: '14 days', seconds: 14 * 86400 },
  { label: '30 days', seconds: 30 * 86400 },
];

/**
 * A comma is accepted as the decimal mark only with one or two digits after it: "1,000" could mean a thousand
 * or one, and guessing wrong would reserve the wrong amount.
 */
function parseAmount(text: string): string | null {
  const value = text.trim().replace(/,(\d{1,2})$/, '.$1');
  // Same bounds as `escrowFlow.create`; the text itself is what gets sent.
  if (!/^\d{1,7}(\.\d{1,7})?$/.test(value) || !(Number(value) > 0 && Number(value) <= 1_000_000)) return null;
  return value.replace(/^0+(?=\d)/, '');
}

export function ReservedFormScreen() {
  const { session } = useSession();
  return <ReservedForm key={session?.sessionId ?? 'guest'} signedIn={Boolean(session)} />;
}

function ReservedForm({ signedIn }: { signedIn: boolean }) {
  const styles = useStyles();
  const router = useRouter();
  const insets = useSafeAreaInsets();
  const keyboard = useKeyboard();
  const wallet = useBackendData(stellarApi.getWallet);

  const [creator, setCreator] = useState('');
  const [amountText, setAmountText] = useState('');
  const [seconds, setSeconds] = useState(DEADLINES[1].seconds);
  // Set = the review is on screen. Holds exactly what will be sent.
  const [review, setReview] = useState<{ creator: string; amount: string; deadline: number } | null>(null);
  const [tried, setTried] = useState(false);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<{ kind: 'error' | 'needs_wallet' | 'pending'; message: string } | null>(null);
  // The state update is not immediate: the ref is what stops a second tap.
  const sending = useRef(false);

  const address = creator.trim().toUpperCase();
  const amount = parseAmount(amountText);
  const addressError = !STELLAR_ADDRESS.test(address)
    ? 'Enter the full Stellar address: 56 characters starting with G.'
    : address === wallet.data?.account
      ? "This is your own address. Paste the creator's."
      : null;
  const amountError = amount ? null : 'Enter an amount above 0 and up to 1,000,000, like 50 or 12.50, without thousands separators.';

  async function paste() {
    try {
      setCreator((await Clipboard.getStringAsync()).trim());
    } catch {
      setProblem({ kind: 'error', message: "We couldn't read your clipboard. Type or paste the address in the field." });
    }
  }

  function goToReview() {
    setTried(true);
    setProblem(null);
    if (addressError || !amount) return;
    setReview({ creator: address, amount, deadline: Math.floor(Date.now() / 1000) + seconds });
  }

  async function create() {
    if (!review || sending.current) return;
    sending.current = true;
    setBusy(true);
    setProblem(null);
    try {
      const result = await escrowFlow.create(review);
      switch (result.status) {
        case 'done':
          router.replace(`/reserved/${result.escrow.escrow_account}`);
          return; // stays locked: this screen is leaving
        case 'pending':
          setProblem({ kind: 'pending', message: result.message });
          return; // stays locked: creating again could make a second one
        case 'needs_wallet':
          setProblem({ kind: 'needs_wallet', message: result.message });
          break;
        case 'error':
          console.warn('[stellar] create reserved payment stopped', result.reason);
          setProblem({ kind: 'error', message: result.message });
          break;
        case 'cancelled':
          break;
      }
    } catch {
      setProblem({ kind: 'error', message: 'Something went wrong. Please try again.' });
    }
    sending.current = false;
    setBusy(false);
  }

  return (
    // Keyboard handling as in `campaigns/new.tsx`: this is a modal with a native header.
    <View style={[styles.screen, { paddingBottom: keyboard.height }]}>
      <ScrollView
        contentContainerStyle={[styles.content, { paddingBottom: Spacing.five + (keyboard.visible ? 0 : insets.bottom) }]}
        keyboardShouldPersistTaps="handled"
        showsVerticalScrollIndicator={false}
      >
        <TestnetNote />

        {!signedIn ? (
          <GuestNotice />
        ) : wallet.data && !wallet.data.account ? (
          <NeedsWalletNotice message="Set up your Stellar wallet on this account first." />
        ) : review ? (
          <>
            <View style={styles.card}>
              <Text style={styles.summary}>
                Reserve {formatUsdc(review.amount)} USDC for {shortAddress(review.creator)} until{' '}
                {formatDateTime(review.deadline * 1000)}. It only goes to them when you approve, or comes back to you
                after the deadline.
              </Text>
              <Text style={styles.label}>{"Creator's full address. Compare it before you continue."}</Text>
              <Text style={styles.fullAddress} selectable>
                {review.creator}
              </Text>
              <Text style={styles.hint}>No money moves yet. Next you will be asked to deposit.</Text>
            </View>

            {problem?.kind === 'error' ? (
              <ErrorState title="Couldn't reserve the payment" message={problem.message} />
            ) : null}
            {problem?.kind === 'needs_wallet' ? <NeedsWalletNotice message={problem.message} /> : null}

            {problem?.kind === 'pending' ? (
              <>
                <Text style={styles.summary} accessibilityRole="alert">
                  {problem.message}
                </Text>
                <PrimaryButton label="See reserved payments" onPress={() => router.dismissTo('/reserved')} />
              </>
            ) : (
              <>
                <PrimaryButton label="Create reservation" busy={busy} onPress={create} />
                <PrimaryButton
                  label="Edit"
                  secondary
                  disabled={busy}
                  onPress={() => {
                    setProblem(null);
                    setReview(null);
                  }}
                />
              </>
            )}
          </>
        ) : (
          <>
            {wallet.error ? (
              <ErrorState title="Couldn't load your wallet" message={wallet.error} onRetry={wallet.reload} />
            ) : null}
            {problem?.kind === 'error' ? <ErrorState title="Couldn't paste" message={problem.message} /> : null}

            <Field
              label="Creator's Stellar address"
              value={creator}
              onChangeText={setCreator}
              placeholder="G…"
              autoCapitalize="characters"
              autoCorrect={false}
              multiline
              error={tried ? addressError : null}
              hint="The creator finds it in their Wallet tab, on the Stellar wallet card."
            />
            <PrimaryButton label="Paste address" secondary onPress={paste} />

            <Field
              label="Amount (USDC)"
              value={amountText}
              onChangeText={setAmountText}
              placeholder="50"
              keyboardType="decimal-pad"
              maxLength={20}
              error={tried ? amountError : null}
            />

            <View style={styles.field}>
              <Text style={styles.label}>Deadline</Text>
              <View style={styles.chips} accessibilityRole="radiogroup">
                {DEADLINES.map((option) => {
                  const active = seconds === option.seconds;
                  return (
                    <Pressable
                      key={option.label}
                      onPress={() => setSeconds(option.seconds)}
                      style={[styles.chip, active && styles.chipActive]}
                      accessibilityRole="radio"
                      accessibilityLabel={`Deadline in ${option.label}`}
                      accessibilityState={{ checked: active }}
                    >
                      <Text style={[styles.chipText, active && styles.chipTextActive]}>{option.label}</Text>
                    </Pressable>
                  );
                })}
              </View>
            </View>

            <PrimaryButton label="Review" disabled={!wallet.data} onPress={goToReview} />
          </>
        )}
      </ScrollView>
    </View>
  );
}

function Field({ label, error, hint, ...input }: TextInputProps & { label: string; error: string | null; hint?: string }) {
  const colors = useTheme();
  const styles = useStyles();
  return (
    <View style={styles.field}>
      <Text style={styles.label}>{label}</Text>
      <TextInput
        {...input}
        placeholderTextColor={colors.ink3}
        style={[styles.input, error ? styles.inputError : null]}
        accessibilityLabel={label}
      />
      {error ? (
        <Text style={styles.error} accessibilityRole="alert">
          {error}
        </Text>
      ) : null}
      {hint ? <Text style={styles.hint}>{hint}</Text> : null}
    </View>
  );
}

const useStyles = makeStyles((colors) => ({
  screen: { flex: 1, backgroundColor: colors.bg },
  content: { padding: Spacing.three - 4, paddingTop: Spacing.three, gap: Spacing.three - 4 },
  card: {
    gap: Spacing.two + 2,
    padding: Spacing.three,
    borderRadius: Radius.lg,
    backgroundColor: colors.card,
    borderWidth: StyleSheet.hairlineWidth,
    borderColor: colors.border,
  },
  summary: { fontFamily: Fonts.semibold, fontSize: 15, lineHeight: 23, color: colors.ink },
  fullAddress: { fontFamily: Fonts.mono, fontSize: 14, lineHeight: 22, color: colors.ink },
  field: { gap: Spacing.two - 2 },
  label: { fontFamily: Fonts.semibold, fontSize: 12, color: colors.ink2 },
  hint: { fontFamily: Fonts.medium, fontSize: 12, lineHeight: 18, color: colors.ink3 },
  error: { fontFamily: Fonts.semibold, fontSize: 12, lineHeight: 18, color: colors.danger },
  input: {
    minHeight: 44,
    paddingHorizontal: Spacing.three - 2,
    paddingVertical: Spacing.two + 2,
    borderRadius: Radius.md,
    backgroundColor: colors.card,
    borderWidth: StyleSheet.hairlineWidth,
    borderColor: colors.border,
    fontFamily: Fonts.medium,
    fontSize: 14,
    color: colors.ink,
  },
  inputError: { borderWidth: 1, borderColor: colors.danger },
  chips: { flexDirection: 'row', flexWrap: 'wrap', gap: Spacing.two },
  chip: {
    flexGrow: 1,
    minHeight: 44,
    paddingHorizontal: Spacing.three - 2,
    alignItems: 'center',
    justifyContent: 'center',
    borderRadius: Radius.pill,
    backgroundColor: colors.card,
    borderWidth: StyleSheet.hairlineWidth,
    borderColor: colors.border,
  },
  chipActive: { backgroundColor: colors.accentFill, borderColor: colors.accentFill },
  chipText: { fontFamily: Fonts.semibold, fontSize: 13, color: colors.ink2 },
  chipTextActive: { color: colors.onAccent },
}));
