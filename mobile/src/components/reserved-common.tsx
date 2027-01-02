import { useRouter } from 'expo-router';
import type { ReactNode } from 'react';
import { ActivityIndicator, Pressable, StyleSheet, Text, View } from 'react-native';

import { ConnectWalletButton, EmptyState } from '@/components/feedback';
import { IconChevronLeft, IconWallet } from '@/components/icons';
import { Fonts, Radius, Spacing } from '@/constants/theme';
import { makeStyles, useTheme } from '@/hooks/use-theme';

/** Pieces shared by the reserved payment screens. No Stellar SDK import here. */

export const STELLAR_ADDRESS = /^G[A-Z2-7]{55}$/;

export function formatDateTime(when: string | number): string {
  return new Date(when).toLocaleString('en-US', {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  });
}

export function ScreenHeader({ title, backLabel, onBack }: { title: string; backLabel: string; onBack: () => void }) {
  const colors = useTheme();
  const styles = useStyles();
  return (
    <View style={styles.header}>
      <Pressable
        onPress={onBack}
        style={({ pressed }) => [styles.back, pressed && styles.pressed]}
        accessibilityRole="button"
        accessibilityLabel={backLabel}
      >
        <IconChevronLeft size={20} sw={2.2} color={colors.ink} />
      </Pressable>
      <Text style={styles.title} accessibilityRole="header">
        {title}
      </Text>
    </View>
  );
}

export function TestnetNote() {
  const styles = useStyles();
  return (
    <View style={styles.note} accessible accessibilityLabel="Stellar testnet. This is test money, not real dollars.">
      <View style={styles.dot} />
      <Text style={styles.noteText}>Stellar testnet. This is test money, not real dollars.</Text>
    </View>
  );
}

export function GuestNotice() {
  return (
    <EmptyState
      Icon={IconWallet}
      title="No wallet connected"
      text="Connect your wallet to see your reserved payments."
      action={<ConnectWalletButton />}
    />
  );
}

export function NeedsWalletNotice({ message }: { message: string }) {
  const router = useRouter();
  const styles = useStyles();
  return (
    <View style={styles.box}>
      <Text style={styles.boxText} accessibilityRole="alert">
        {message}
      </Text>
      <PrimaryButton label="Go to Wallet" onPress={() => router.navigate('/wallet')} />
    </View>
  );
}

export function PrimaryButton({
  label,
  onPress,
  disabled = false,
  busy = false,
  secondary = false,
  children,
}: {
  label: string;
  onPress: () => void;
  disabled?: boolean;
  busy?: boolean;
  secondary?: boolean;
  children?: ReactNode;
}) {
  const colors = useTheme();
  const styles = useStyles();
  const off = disabled || busy;
  return (
    <Pressable
      onPress={onPress}
      disabled={off}
      style={({ pressed }) => [styles.button, secondary && styles.secondary, (pressed || off) && styles.pressed]}
      accessibilityRole="button"
      accessibilityLabel={label}
      accessibilityState={{ disabled: off, busy }}
    >
      {busy ? <ActivityIndicator size="small" color={secondary ? colors.ink : colors.onAccent} /> : children}
      <Text style={[styles.buttonText, secondary && styles.secondaryText]}>{label}</Text>
    </Pressable>
  );
}

const useStyles = makeStyles((colors) => ({
  header: { flexDirection: 'row', alignItems: 'center', gap: Spacing.one },
  back: { width: 44, height: 44, marginLeft: -Spacing.two, alignItems: 'center', justifyContent: 'center' },
  title: { flex: 1, fontFamily: Fonts.bold, fontSize: 22, lineHeight: 28, color: colors.ink },
  note: { flexDirection: 'row', alignItems: 'center', gap: Spacing.two - 2 },
  dot: { width: 7, height: 7, borderRadius: Radius.pill, backgroundColor: colors.warn },
  noteText: { flex: 1, fontFamily: Fonts.semibold, fontSize: 12, color: colors.ink2 },
  box: {
    gap: Spacing.two + 2,
    padding: Spacing.three - 2,
    borderRadius: Radius.lg,
    backgroundColor: colors.warnSoft,
    borderWidth: StyleSheet.hairlineWidth,
    borderColor: colors.warnBorder,
  },
  boxText: { fontFamily: Fonts.semibold, fontSize: 13, lineHeight: 20, color: colors.ink },
  button: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    gap: Spacing.two,
    minHeight: 48,
    paddingHorizontal: Spacing.three,
    paddingVertical: Spacing.two,
    borderRadius: Radius.pill,
    backgroundColor: colors.accentFill,
  },
  buttonText: { flexShrink: 1, textAlign: 'center', fontFamily: Fonts.bold, fontSize: 15, color: colors.onAccent },
  secondary: { backgroundColor: colors.bg, borderWidth: StyleSheet.hairlineWidth, borderColor: colors.border },
  secondaryText: { color: colors.ink },
  pressed: { opacity: 0.6 },
}));
