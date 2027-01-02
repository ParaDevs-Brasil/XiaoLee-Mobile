import { useRouter } from 'expo-router';
import { Pressable, Text, View } from 'react-native';

import { IconClock } from '@/components/icons';
import { formatDateTime, STELLAR_ADDRESS } from '@/components/reserved-common';
import { SectionCard } from '@/components/section-card';
import { Fonts, Radius, Spacing } from '@/constants/theme';
import { makeStyles, useTheme } from '@/hooks/use-theme';
import { formatUsdc, shortAddress } from '@/lib/stellar/escrow-view';

const TITLES = { fund: 'Deposit a reserved payment', approve: 'Approve a reserved payment', release: 'Receive a reserved payment' };

export interface CardEscrow {
  account: string;
  action: keyof typeof TITLES;
  amount: string;
  deadline: string;
  counterparty: string;
}

const isAccount = (value: unknown): value is string => typeof value === 'string' && STELLAR_ADDRESS.test(value);

/**
 * `execution.escrow` -> card, or `undefined` if anything is off. The account goes into a route, so its shape is
 * checked. The unsigned transaction is ignored on purpose: the payment screen asks for its own and verifies it.
 */
export function escrowFrom(execution: Record<string, unknown> | undefined): CardEscrow | undefined {
  if (!execution || execution.status !== 'escrow_ready') return undefined;
  const e = (execution.escrow ?? {}) as Record<string, unknown>;
  const { account, action, amount, deadline, counterparty } = e;
  if (!isAccount(account) || !isAccount(counterparty)) return undefined;
  if (action !== 'fund' && action !== 'approve' && action !== 'release') return undefined;
  if (typeof amount !== 'string' || !/^\d+(\.\d{1,7})?$/.test(amount)) return undefined;
  if (typeof deadline !== 'string' || Number.isNaN(Date.parse(deadline))) return undefined;
  return { account, action, amount, deadline, counterparty };
}

/** Summary only: it never confirms or sends. The button opens the payment screen, where that happens. */
export function EscrowCard({ escrow }: { escrow: CardEscrow }) {
  const colors = useTheme();
  const styles = useStyles();
  const router = useRouter();
  const rows = [
    ['Amount', `${formatUsdc(escrow.amount)} USDC`],
    [escrow.action === 'release' ? 'From' : 'To', shortAddress(escrow.counterparty)],
    ['Deadline', formatDateTime(escrow.deadline)],
  ];

  return (
    <SectionCard icon={<IconClock size={18} color={colors.accentFill} />} title={TITLES[escrow.action]} subtitle="Stellar testnet">
      {rows.map(([label, value]) => (
        <View key={label} style={styles.row}>
          <Text style={styles.label}>{label}</Text>
          <Text style={styles.value}>{value}</Text>
        </View>
      ))}
      <Pressable
        onPress={() => router.push({ pathname: '/reserved/[account]', params: { account: escrow.account } })}
        style={({ pressed }) => [styles.button, pressed && styles.pressed]}
        accessibilityRole="button"
      >
        <Text style={styles.buttonText}>Review and confirm</Text>
      </Pressable>
    </SectionCard>
  );
}

const useStyles = makeStyles((colors) => ({
  row: { flexDirection: 'row', justifyContent: 'space-between', gap: Spacing.two },
  label: { fontFamily: Fonts.sans, fontSize: 13, color: colors.ink3 },
  value: { fontFamily: Fonts.medium, fontSize: 13, color: colors.ink, flexShrink: 1, textAlign: 'right' },
  button: {
    alignItems: 'center',
    justifyContent: 'center',
    height: 38,
    borderRadius: Radius.md,
    backgroundColor: colors.accentFill,
  },
  pressed: { opacity: 0.7 },
  buttonText: { fontFamily: Fonts.bold, fontSize: 13, color: colors.onAccent },
}));
