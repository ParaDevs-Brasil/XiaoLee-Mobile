# Threat Model — Native Stellar Milestone Escrow (DRAFT)

Status: draft for Instawards deliverable 3. Covers the escrow (deliverable 1) as
implemented in `backend/server/integrations/stellar_escrow.py` and
`backend/server/stellar_escrow_routes.py`. Device key storage and recovery
(deliverable 2) will be added when the mobile wallet exists.

## Assets and trust boundaries

| Asset | Where |
|---|---|
| Milestone USDC | escrow account on Stellar |
| Brand and creator keys | user devices (deliverable 2) |
| Sponsor key (pays reserves and fees) | Xiaolee backend, env `STELLAR_ESCROW_SPONSOR_SECRET` |
| Refund transaction (pre-authorized) | public: DB + API + escrow signer list |

Boundaries: device ↔ Xiaolee API ↔ Horizon ↔ Stellar network. Only the network
enforces who can move funds; the API is a convenience and is not trusted for
custody. The design goal: a fully compromised Xiaolee backend still cannot move
escrowed funds.

## STRIDE

| # | Threat | Category | Mitigation | Evidence |
|---|---|---|---|---|
| T1 | Xiaolee (or an attacker with the sponsor key) moves escrowed funds | Elevation | Xiaolee is never a signer; thresholds 2 need brand + creator or the pre-auth refund | Testnet: sponsor alone, sponsor + brand, sponsor + creator → `tx_bad_auth` |
| T2 | Brand takes the money back before the deadline | Tampering | brand weight 1 < threshold 2; refund has `min_time = deadline` | Testnet: brand alone `tx_bad_auth`; refund early `tx_too_early` |
| T3 | One party cancels the refund by bumping the sequence | Denial of service | low threshold 2 | Testnet: bump by brand, creator, sponsor → `tx_bad_auth` |
| T4 | One party rewrites signers or thresholds | Elevation | high threshold 2 | Testnet: remove signer, raise weight, lower thresholds → `tx_bad_auth` |
| T5 | Escrow's own key used after setup | Elevation | master weight 0 before funding; key never stored | Testnet: old master key → `tx_bad_auth` |
| T6 | Setup window: between steps 1 and 2 the escrow key controls the account | Elevation | account is empty then; key lives only in memory inside `create_escrow`; funding only after `verify_escrow` sees master 0 | Unit: verifier rejects active master key |
| T7 | Backend shows a malicious escrow (wrong signers, refund to someone else, no deadline) | Spoofing / Tampering | `check_escrow_account` + `check_refund_tx` before funding: exact signer set, thresholds, trustline, refund contents, refund hash = signer, sequence still valid | Unit: 14 account + 7 refund mutations + hash mismatch rejected. **Open: must run on the device, not only in the backend (D-3)** |
| T8 | Refund killed by a failed submission: a tx that fails inside a ledger still consumes the sequence, so a refund submitted on an empty escrow after the deadline dies forever | Denial of service | job submits refunds only for escrows it saw funded and only if the brand can receive; funding refused within `MIN_FUNDING_WINDOW` (10 min) of the deadline; API builds the fund tx with the exact amount | Unit: deadline-margin cases; route tests: job ignores unfunded escrows and waits for the brand trustline |
| T9 | Dust griefing: someone sends a small amount to the escrow before the brand funds, so the brand's payment hits the limit and the escrow can never be funded | Denial of service | verifier refuses funding if the escrow already holds funds; escrow is abandoned | Unit: "already funded" rejected. **Residual: reserves stay locked (T10)** |
| T10 | Sponsor reserves locked: an escrow that is never funded cannot be closed (refund would fail), so its ~3 XLM of sponsored reserves stay locked | Denial of service (cost) | per-brand cap of unfunded escrows (`STELLAR_ESCROW_MAX_UNFUNDED`, default 3) and a daily cap for all brands (`STELLAR_ESCROW_MAX_PER_DAY`, default 50); Testnet only. **Mainnet recommendation: atomic funding (the brand's deposit in the same transaction that locks the rules), already validated on Testnet in `docs/instawards-spike/spike_atomic_funding.js`; it removes T8, T9 and T10 together** | Route tests: both caps return 429 |
| T11 | Fee drain: attacker makes Xiaolee pay fees for arbitrary or doomed transactions | Denial of service (cost) | the API fee-bumps only the exact fund/release tx of an escrow it created (`matches`), only for its parties, and only after `_preflight` confirms it can succeed (brand holds the USDC, escrow still safe to fund); bad-auth txs are rejected before entering a ledger and pay no fee | Route tests: 7 forged tx variants + garbage XDR → 400; brand without USDC → 409; nothing submitted |
| T12 | Release and refund both execute | Tampering | both use the same sequence number | Testnet: refund after release and release after refund both fail |
| T13 | Brand never approves delivered work | Repudiation | out of scope by design (SOW: no forced payment, no arbiter); the brand only gets the money back after the deadline | — |
| T14 | API lies about status | Spoofing | chain is the source of truth; every escrow exposes its account, refund XDR and tx hashes for Stellar Expert | public `GET /v1/stellar/escrows/{account}` |
| T15 | Issuer-level controls on USDC (freeze, clawback) | Elevation (third party) | outside the escrow's control; document the Testnet USDC issuer flags in the final report | — |
| T16 | Escrow details are public (amount, parties) | Information disclosure | accepted: public verifiability is the goal | — |
| T17 | Release that fails on-chain (creator has no account or USDC trustline, brand account gone) consumes the escrow sequence: the pre-authorized refund is dead and the USDC stays locked unless brand and creator sign again | Denial of service | `_preflight` checks both accounts on Horizon when the tx is built and again before submitting; nothing is submitted if it would fail | Testnet: failed release → `op_no_trust`, then refund → `tx_bad_seq`. Route tests: 409 on `/tx` and `/submit`, nothing submitted. Residual: see below |
| T18 | Orphan account: step 1 succeeds and step 2 fails, leaving an escrow that is never offered for funding | Denial of service (cost) | no user funds involved (funding needs a stored, verified escrow); about 2 XLM of Testnet sponsor reserves stay locked | accepted for Testnet |

## Residual risk: failed transactions and the refund (T8, T17)

The pre-checks run in the Xiaolee backend, so they do not cover:

- a state change in the seconds between the check and the ledger;
- a party submitting a signed transaction straight to Horizon (the release needs both signatures;
  the refund needs none after the deadline). If the brand has removed its own USDC trustline,
  anyone can submit the refund, let it fail and burn it.

In these cases the funds are not lost or taken: they stay in the escrow and can leave only with
the brand's and the creator's signatures together. But the unilateral refund is gone. The app must
never offer to remove the USDC trustline while an escrow is open. Stellar consumes the sequence of
any failed transaction, so this cannot be fully closed with a pre-authorized transaction; the
Mainnet design review must revisit it.

## Notes on the sponsor co-signature (deviation D-2)

The lock transaction (step 2) is signed by the escrow key and by the sponsor.
The sponsor signature authorizes only the `begin_sponsoring_future_reserves`
operation (it pays the reserve of the pre-auth signer, because the escrow holds
0 XLM). The sponsor has no weight on the escrow, so this signature grants no
authority over the account; T1 proves it on Testnet.

## Open items

- Device-side verification before funding (T7, D-3) — deliverable 2/3.
- Device key storage, backup and recovery — deliverable 2.
- Data-flow diagram with trust boundaries — deliverable 3.
- Decide atomic funding for Mainnet (T8-T10).
