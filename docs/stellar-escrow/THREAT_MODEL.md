# Threat Model — Native Stellar Milestone Escrow (DRAFT)

Status: draft for Instawards deliverable 3. Covers the escrow (deliverable 1) as
implemented in `backend/server/integrations/stellar_escrow.py` and
`backend/server/stellar_escrow_routes.py`, and the wallet in the mobile app
(deliverable 2): `mobile/src/lib/stellar/` and `backend/server/stellar_wallet_routes.py`.

## Assets and trust boundaries

| Asset | Where |
|---|---|
| Milestone USDC | escrow account on Stellar |
| Brand and creator keys | user devices: Android Keystore / iOS Keychain, behind biometrics |
| Encrypted key backup | Xiaolee database (ciphertext only; the passkey that opens it stays with the user) |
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
| T7 | Backend shows a malicious escrow (wrong signers, refund to someone else, no deadline) | Spoofing / Tampering | `check_escrow_account` + `check_refund_tx` before funding: exact signer set, thresholds, trustline, refund contents, refund hash = signer, sequence still valid. The same checks run on the phone, against Horizon and not our API, before every signature | Unit: 14 account + 7 refund mutations + hash mismatch rejected, in the backend and in the app |
| T8 | Refund killed by a failed submission: a tx that fails inside a ledger still consumes the sequence, so a refund submitted on an empty escrow after the deadline dies forever | Denial of service | job submits refunds only for escrows it saw funded and only if the brand can receive; funding refused within `MIN_FUNDING_WINDOW` (10 min) of the deadline; API builds the fund tx with the exact amount | Unit: deadline-margin cases; route tests: job ignores unfunded escrows and waits for the brand trustline |
| T9 | Dust griefing: someone sends a small amount to the escrow before the brand funds, so the brand's payment hits the limit and the escrow can never be funded | Denial of service | verifier refuses funding if the escrow already holds funds; escrow is abandoned | Unit: "already funded" rejected. **Residual: reserves stay locked (T10)** |
| T10 | Sponsor reserves locked: an escrow that is never funded cannot be closed (refund would fail), so its ~3 XLM of sponsored reserves stay locked | Denial of service (cost) | per-brand cap of unfunded escrows (`STELLAR_ESCROW_MAX_UNFUNDED`, default 3, counted over a day, so a stranger's dust (T9) cannot block a brand for longer), 10 attempts per user per day, failed ones included, and a daily cap for all brands (`STELLAR_ESCROW_MAX_PER_DAY`, default 50); Testnet only. **Mainnet recommendation: atomic funding (the brand's deposit in the same transaction that locks the rules), already validated on Testnet in `docs/instawards-spike/spike_atomic_funding.js`; it removes T8, T9 and T10 together** | Route tests: both caps return 429 |
| T11 | Fee drain: attacker makes Xiaolee pay fees for arbitrary or doomed transactions | Denial of service (cost) | the API fee-bumps only the exact fund/release tx of an escrow it created (same hash, rebuilt by the backend), carrying only the verified signatures of its parties, and only after `_preflight` confirms it can succeed (brand holds the USDC, escrow still safe to fund); bad-auth txs are rejected before entering a ledger and pay no fee | Route tests: 7 forged tx variants + garbage XDR → 400; brand without USDC → 409; nothing submitted |
| T12 | Release and refund both execute | Tampering | both use the same sequence number | Testnet: refund after release and release after refund both fail |
| T13 | Brand never approves delivered work | Repudiation | out of scope by design (SOW: no forced payment, no arbiter); the brand only gets the money back after the deadline | — |
| T14 | API lies about status | Spoofing | chain is the source of truth; the payment screen confirms on Horizon that the money is there before it says "set aside"; every escrow exposes its account, refund XDR and tx hashes for Stellar Expert | App tests; public `GET /v1/stellar/escrows/{account}`. Residual: the payment list and the chat card show the API's status |
| T15 | Issuer-level controls on USDC (freeze, clawback) | Elevation (third party) | outside the escrow's control; while the money is frozen nothing is submitted, so the refund is not burned and still works if it is unfrozen; document the Testnet USDC issuer flags in the final report | Testnet: a refund sent while frozen dies for good (why the check exists). Route tests |
| T16 | Escrow details are public (amount, parties) | Information disclosure | accepted: public verifiability is the goal | — |
| T17 | Release that fails on-chain (creator has no account or USDC trustline) consumes the escrow sequence: the pre-authorized refund is dead and the USDC stays locked unless brand and creator sign again | Denial of service | `_preflight` checks the creator and the escrow on Horizon when the tx is built and again before submitting; nothing is submitted if it would fail. The phone makes the same checks before it signs | Testnet: failed release → `op_no_trust`, then refund → `tx_bad_seq`. Route tests: 409 on `/tx` and `/submit`, nothing submitted. Residual: see below |
| T18 | Orphan account: step 1 succeeds and step 2 fails (or its answer is lost), leaving an escrow that is never offered for funding | Denial of service (cost) | no user funds involved (funding needs a stored, verified escrow); about 2.5 XLM of Testnet sponsor reserves stay locked. Nobody can cause it on purpose: until the lock lands the thresholds are 3, so brand + creator (weight 2, maybe one person) cannot touch the account; attempts are capped per user | Attack replayed on Testnet: rejected, no orphan. Unit test |
| T29 | The stored approval is stolen or misused | Tampering | it is the brand's signature over one exact transaction (pay this creator, this amount, until the deadline): it needs the creator's signature too, cannot be replayed on another escrow, and is never returned by the API | Unit and route tests |
| T30 | Horizon does not answer after a transaction was sent, and the API reports the wrong result or sends twice | Tampering / Denial of service | the hash is stored before sending; the result is always read from the chain; a second, different deposit is refused while the first may still land; status changes apply only if the status is still the one that was read | Testnet: answers dropped on purpose, both recovered. Route tests; parallel requests on Postgres |
| T31 | The brand approves and then undoes it by closing its own account | Repudiation | the release pays the creator and closes the escrow into the creator: the brand's account has no part in it | Attack replayed on Testnet: brand account closed, creator paid. Unit and app tests |
| T32 | Horizon hangs, or a proxy answers "not found" for everything | Denial of service / Tampering | short timeouts and a separate pool of threads for Horizon, so the rest of the API keeps answering; `closed` needs the closing operation as proof and `expired` waits 10 minutes, because both are final | Real server against a Horizon that never answers; route tests |

### Device key, backup and recovery

| # | Threat | Category | Mitigation | Evidence |
|---|---|---|---|---|
| T19 | A compromised backend makes the phone sign something else | Tampering / Elevation | the app rebuilds the expected transaction and requires the same hash; network, home domain and USDC issuer are constants in the app | App tests: altered transactions refused, nothing signed |
| T20 | Someone with the unlocked phone, or another app, reads the key | Information disclosure | key in the OS secure storage, this device only, read only after biometrics; never sent, logged or included in the system backup | Android 15 phone: no key in the app or server logs; not restored by the system backup |
| T21 | Database leak exposes user keys | Information disclosure | only the public key and a ciphertext are stored; the encryption key comes from the user's passkey (WebAuthn PRF) and never reaches Xiaolee | App tests: wrong passkey secret, swapped ciphertext or account refused |
| T22 | A stolen session replaces a good backup with garbage | Tampering / Denial of service | writing a backup needs a signature by the wallet key | Route tests: wrong or missing signature → 403 |
| T23 | A user links a key that is not theirs | Spoofing | SEP-10 challenge bound to user and key, single use, 5 minutes; one user per key, enforced by the database | Route tests |
| T24 | A fake app uses the passkey | Spoofing | the passkey domain lists only the official signing certificate | Android 15 phone: refused until the certificate was listed |
| T25 | Many accounts drain the sponsor's reserves | Denial of service (cost) | one setup per user, daily cap for all users, and the sponsor signs only transactions it issued | Route tests: 429 |
| T26 | The user loses the phone and the passkey | Denial of service | none: the wallet is lost, by design nobody else can recover it | accepted for Testnet; the app must warn users before Mainnet |

### Reserved payments on the phone

| # | Threat | Category | Mitigation | Evidence |
|---|---|---|---|---|
| T27 | Double deposit: a compromised backend holds back one signed deposit, gets a second one signed, and lands the spare after the escrow closes, on the same address recreated with a key it kept | Tampering / Elevation | the phone accepts only the brand's next sequence number, read from Horizon, so two signed deposits can never both land; it approves only if the brand's own sequence moved when the money arrived or later; a deposit expires before the deadline | Attack replayed on Testnet against the app code: second signature refused. App tests |
| T28 | Horizon servers at different ledgers hide a deposit that already landed | Tampering | each record must be recent enough to include what the other one shows | App tests |

## Residual risk: failed transactions and the refund (T8, T17)

The pre-checks run in the Xiaolee backend and on the phone. They do not cover:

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

- The phone trusts Horizon (SDF's public server): a hostile Horizon together with a hostile backend would defeat T7, T27 and T28.
- The app cannot submit the refund by itself if the backend stops. The refund transaction is public in the API and anyone can submit it.
- Recovery on a second phone and iOS: not tested yet.
- Data-flow diagram with trust boundaries — deliverable 3.
- Decide atomic funding for Mainnet (T8-T10).
