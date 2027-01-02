# Native Stellar Milestone Escrow

Code: `backend/server/integrations/stellar_escrow.py` (Stellar logic, no I/O besides Horizon)
and `backend/server/stellar_escrow_routes.py` (API + refund job).
App: `mobile/src/lib/stellar/escrow*.ts` (checks and signing on the phone), `mobile/src/app/reserved/` (screens).
Assistant: `backend/server/stellar_chat_tools.py` (reads and prepares; it never signs or sends).
Tests: `test_stellar_escrow_unit.py` and `test_stellar_escrow_routes.py` (offline, run in CI),
`test_stellar_escrow_testnet.py` (real Stellar Testnet, opt-in); `test_stellar_chat_tools.py`;
`mobile/src/lib/stellar/escrow*.test.ts` (run with `npm test` in `mobile/`).
Threat model draft: [THREAT_MODEL.md](THREAT_MODEL.md).
Test build of the app: [TEST_BUILD.md](TEST_BUILD.md).

One escrow account per campaign milestone, built only with native Stellar
features: multisig, a pre-authorized time-bound refund, sponsored reserves and
fee-bump transactions. There is no smart contract. Xiaolee pays fees and
reserves and is never a signer on the escrow.

## API

Off unless `STELLAR_ESCROW_ENABLED=true` and `STELLAR_ESCROW_SPONSOR_SECRET` is set; Testnet only.

| Route | Who | What |
|---|---|---|
| `POST /v1/stellar/escrows` | brand (logged in, Stellar wallet registered) | creates the escrow (steps 1-2); body `creator_account`, `amount`, `deadline`, optional `campaign_id` |
| `GET /v1/stellar/escrows` | logged in | escrows where I am the brand or the creator |
| `GET /v1/stellar/escrows/{account}` | anyone | rules, refund XDR, status, tx hashes, Stellar Expert link |
| `POST /v1/stellar/escrows/{account}/tx` | brand (`fund`, `approve`), creator (`release`) | unsigned tx to sign on the device, only after the on-chain checks pass |
| `POST /v1/stellar/escrows/{account}/submit` | same | the same tx, signed. `approve` stores the brand's signature and sends nothing; `fund` and `release` are fee-bumped and submitted |

**Two people, two phones.** The release needs both signatures, so it is always the same transaction: it can be
rebuilt offline from the published refund (same sequence, valid only until the deadline). The brand signs it when it
approves; the creator signs it to receive, and only then does it go to the network. The approval alone moves nothing,
and the brand cannot undo it: the release pays the creator and closes the escrow into the creator's account, so it
does not need the brand's account to exist.

`/tx` and `/submit` first check on Horizon that the transaction can succeed (the brand holds the
USDC; the creator can receive it) and answer `409` otherwise: a transaction that fails inside a
ledger would cost a fee and burn the escrow sequence used by the refund (threat model T17).
Xiaolee submits its own copy of the expected transaction, carrying only the signatures it verified.

**Lost answers.** The hash is stored before sending. If the network does not answer, the API says `503 pending`, and
the next request or the job finds the result by the hash. No answer is never read as a result.

**Errors:** `{"error": code, "message": text}`. Codes: `wallet_required`, `creator_not_ready`, `insufficient_usdc`,
`verification_failed`, `wrong_status`, `not_approved`, `deadline_passed`, `rejected` (409); `too_many_open`,
`daily_limit` (429); `pending`, `unavailable` (503); `invalid_transaction` (400); `not_found` (404, also for
non-parties); `invalid_input` (422).

**Status:** `created → funded → released | refunded`. `expired`: never funded before the deadline. `closed`: closed
by a transaction we could not identify. The chain is the source of truth, and a final status needs proof from it:
"not found" alone is never read as closed.

A lifespan job (`STELLAR_ESCROW_REFUND_CHECK_S`, default 60 s) settles lost answers and submits the pre-authorized
refund of funded escrows after the deadline. A refund that cannot happen yet (the brand cannot receive it, or the
issuer froze the money) waits and is retried less and less often, up to once an hour.

| Env | Default | |
|---|---|---|
| `STELLAR_ESCROW_ENABLED` | `false` | feature flag |
| `STELLAR_ESCROW_SPONSOR_SECRET` | — | dedicated key; pays reserves and fees, never a signer |
| `STELLAR_ESCROW_USDC_ISSUER` | Circle Testnet USDC | |
| `STELLAR_ESCROW_MAX_UNFUNDED` | `3` | unfunded escrows per brand in a day (each holds ~3 XLM of reserves) |
| `STELLAR_ESCROW_MAX_PER_DAY` | `50` | new escrows per day, all brands (and 10 attempts per user, failed ones included) |

## How to run the tests

```bash
cd backend
# offline (CI): verifier mutations, tx matching, API rules, refund job (<5 s)
../.venv/bin/pytest tests/test_stellar_escrow_unit.py tests/test_stellar_escrow_routes.py --no-cov -q
# Testnet: every unauthorized attempt, release, refund, and the whole flow through the API (~6 min)
RUN_STELLAR_TESTNET=1 ../.venv/bin/pytest tests/test_stellar_escrow_testnet.py --no-cov -q -s
```

The offline guards were mutation-tested: disabling the tx matcher, the party check, the
funded-only refund filter, the deadline margin or any of the account pre-checks each makes tests fail.

The Testnet run prints every escrow id and transaction hash; they can be
checked on https://stellar.expert/explorer/testnet.

## Flow (Annex A)

| Step | Function | Signs | Fee |
|---|---|---|---|
| 1. Create: sponsored account with 0 XLM, USDC trustline limited to the amount, brand w1 + creator w1, thresholds 3/3/3 until step 2 | `create_escrow` | Xiaolee (sponsor) + escrow key | fee-bump, Xiaolee |
| 2. Lock: pre-authorized refund as signer (w2), master weight 0, thresholds 2/2/2 | `create_escrow` | escrow key (last use) + Xiaolee for the reserve only, see deviation D-2 | fee-bump, Xiaolee |
| 3. Fund: the app verifies the escrow on-chain, then the brand pays exactly the amount | app `verifyEscrow`, `verify_escrow`, `build_fund_tx` | brand | fee-bump, Xiaolee |
| 4a. Release: pay creator, remove trustline, close account; valid only until the deadline | `build_release_tx` | brand (approve), then creator | fee-bump, Xiaolee |
| 4b. Refund: pre-authorized, valid only after the deadline; pays brand, closes account | `submit_refund` | nobody | fee-bump, Xiaolee |

## SOW conformance matrix

Each statement from the approved SOW, where it is implemented and which test proves it.
U = `test_stellar_escrow_unit.py`, T = `test_stellar_escrow_testnet.py`.

| SOW statement | Code | Proof |
|---|---|---|
| Testnet only, testnet USDC (2.2) | `TESTNET` default passphrase | T runs on Testnet; module is asset-agnostic, the demo will use Circle Testnet USDC |
| No custom smart contract (2.2, out-of-scope) | only classic operations | code review: no Soroban calls |
| Anyone can verify the rules on the signer list and the published refund transaction (2.2) | `EscrowSetup.refund_xdr`, `check_refund_tx`, `check_escrow_account` | U: 14 account mutations + 7 refund mutations + hash mismatch all rejected |
| Xiaolee is never a signer; the account's own key is weight 0 before funding (2.2) | `create_escrow`, `verify_escrow` | T: `verify_escrow == []` before funding; "Xiaolee (sponsor) alone", "old master key" rejected `tx_bad_auth` |
| Paying fees and reserves gives Xiaolee no power over funds (2.2) | `fee_bump` | T: "Xiaolee + brand", "Xiaolee + creator", sponsor bump-sequence all rejected `tx_bad_auth` |
| Money leaves only to the creator with both signatures, or back to the brand after the deadline (D1) | `build_release_tx`, `build_refund_tx` | T: release with brand+creator succeeds; refund after deadline succeeds; refund before deadline `tx_too_early` |
| Refund anyone can submit; backend submits automatically; brand can too (D1) | `submit_refund` (no signature), `refund_due` job, refund XDR public in the API | T: refund submitted with no signature; API e2e: job refunds a funded escrow after the deadline |
| Users need no XLM (D1, D2) | sponsorship + `fee_bump` on every tx | T: brand and creator XLM balances identical before and after the whole flow; escrow holds 0 XLM |
| Trustline limited to the milestone amount, any extra deposit rejected (D1) | step 1 `change_trust(limit=amount)` | T: extra deposit of 1 rejected `op_line_full` |
| Tests cover the release, the refund and every unauthorized attempt (D1) | — | T: 16 network-rejected attempts listed below |
| No single party can move funds (Annex A) | thresholds 2, weights 1/1/2 | T: brand, creator, Xiaolee, old key, outsider alone all `tx_bad_auth` |
| No one can cancel the refund (Annex A) | low threshold 2 | T: bump sequence by brand, creator, sponsor all `tx_bad_auth`; signer/threshold changes by one party `tx_bad_auth` |
| Back to the brand after the deadline: a failed transaction must not destroy that path (D1) | `_preflight`, `refund_due`, `can_receive`, `can_spend` | T: failed release kills the refund (why the guard exists); route tests: nothing doomed is submitted |
| Release and refund exclude each other (Annex A) | refund seq = lock seq + 1 | T: refund after release fails; release (already signed by both) after refund fails |
| Closing returns the sponsored reserves to Xiaolee (Annex A) | `account_merge` in release and refund | T: sponsor `num_sponsoring == 0` after both escrows close |
| Known boundary between steps 1 and 2 (Annex A) | escrow key exists only in memory inside `create_escrow` | U: verifier rejects an escrow whose master key is still active; threat model to cover it |

### Unauthorized attempts proven on Testnet (all rejected by the network)

extra deposit · Xiaolee alone · old master key · brand alone · creator alone ·
Xiaolee + brand · Xiaolee + creator · outsider · bump sequence (brand, creator,
Xiaolee) · brand removes creator · brand raises own weight · creator lowers
thresholds · creator merges account to itself · tampered refund · real refund
before deadline · refund after release · release after refund.

## Deviations from the SOW text (and why)

- **D-1 (fixed):** the first version paid the step 1 fee directly instead of
  through a fee-bump. Now every transaction, step 1 included, is fee-bumped by
  Xiaolee, as Annex A states.
- **D-2 (kept, by necessity):** Annex A lists only "the account's key" as the
  signer of step 2. Xiaolee also signs that transaction, because the new
  pre-auth signer needs a reserve and the escrow holds 0 XLM; Xiaolee's
  signature authorizes only the `begin_sponsoring_future_reserves` operation.
  It adds no weight on the escrow (Xiaolee is not a signer), which the Testnet
  battery proves. Removing it would require the escrow to hold XLM, which
  contradicts "users never need XLM". To be stated in the threat model.
- **D-4 (stricter than the text):** Annex A sets the thresholds to 2 in step 1. They are 3 until step 2, which sets
  them to 2 in the same transaction that locks the account. Brand + creator weigh 2 and may be one person, who could
  otherwise act between the two steps and leave Xiaolee's reserves locked. The locked account is the one in Annex A.
- **D-3 (fixed):** Annex A step 3 says "the app checks on-chain". The phone now reads the accounts from Horizon
  itself, rebuilds every transaction and compares the hash before each signature, so a compromised backend cannot
  make it sign anything else. The backend keeps the same checks.

## Open items

- Mainnet decision on atomic funding (threat model T8-T10).

## Testnet evidence (2027-01-02, two-step release)

Brand and creator sign as separate users, in separate steps.

| Run | Escrow account | 1 create | 2 lock | 3 fund | 4 close |
|---|---|---|---|---|---|
| API: approve, then release | [`GCENBO…ZPYR`](https://stellar.expert/explorer/testnet/account/GCENBOE5URP2R7RSXXFGTLZ53DVE5GVLVOPDB6FIW32BQF6ZEBO6ZPYR) | [`c726798f…`](https://stellar.expert/explorer/testnet/tx/c726798fd465df8b43358f0af67d9dd0c47e9c6394019f8d2691fe1e65f7ce2b) | [`bc48c005…`](https://stellar.expert/explorer/testnet/tx/bc48c005cea2f8df05e4a6bc0173a7b1bef155292b4c461afb4fb60aceb6e91c) | [`0e952cc5…`](https://stellar.expert/explorer/testnet/tx/0e952cc5e5c73f48ba0e502a78e79af797fb20b08fe23d97d60db6240d0030e2) | [`64dff25a…`](https://stellar.expert/explorer/testnet/tx/64dff25ab81c170703f0fd3c105cc18a2edeb1e38bbe4525f72dbc60703976a7) |
| API: lost answers, recovered | [`GA7YDY…UOT6`](https://stellar.expert/explorer/testnet/account/GA7YDY2XY225IUKTBZGEZPGINOWGXWZ5FAZPT6OJLQSTYAUTIDDMUOT6) | [`bc92beda…`](https://stellar.expert/explorer/testnet/tx/bc92beda35c678e7c3778b82d08b943a4d71e2cca8cbe97568ed3cdb3203c497) | [`e4498bbe…`](https://stellar.expert/explorer/testnet/tx/e4498bbe6dc9f7c8cb75fc28c806f9f256d1e5c9f68b688432cb6ebd0b3434a3) | [`0857fa11…`](https://stellar.expert/explorer/testnet/tx/0857fa1129fcae9a7bd9e8a87acb05bbb334149427e088876bcead1387e892d0) | [`c03e2c26…`](https://stellar.expert/explorer/testnet/tx/c03e2c2628e9e7b57398d22ccc9fcfa47ebc66eeffcfa4939bf5bdf4972143cf) |
| API: refund (job) | [`GBR665…KS6H`](https://stellar.expert/explorer/testnet/account/GBR665IUXGC4O2GTBXBNFVKWLAHWBU5TTHKVD437MW5TCVTHUASOKS6H) | [`35e64f36…`](https://stellar.expert/explorer/testnet/tx/35e64f3660fb366f9d2451ed5ac443755f58c8d6c014aaf367829c573038c9e7) | [`1730d79e…`](https://stellar.expert/explorer/testnet/tx/1730d79ed655ba1a339cf35f0d194a6c210d67bb4023cf3614b449c5a0ea35a6) | [`66c48db6…`](https://stellar.expert/explorer/testnet/tx/66c48db6a1dc1d661e38512e7fcaa8f14eb8b22dcd0d637dc90272937b0867cc) | [`91c3ea6d…`](https://stellar.expert/explorer/testnet/tx/91c3ea6d4a9db0e6254546f7470955c4364490221bd17dcbf612147354c0b3ed) |
| Battery: release | [`GDCYJK…FBHZ`](https://stellar.expert/explorer/testnet/account/GDCYJKK4TXX2CHCAQ5IG75R2TJKVWZQNP4LGRAGUGZYYPTJSFJMXFBHZ) | [`5e069be9…`](https://stellar.expert/explorer/testnet/tx/5e069be9797d1fa54500ea294bd5bc3ed9ddd9f379c09284049ea6d7404fb261) | [`077f9839…`](https://stellar.expert/explorer/testnet/tx/077f98392fa12cb42f69f130005a4fe07cf1705747ca12130bcd8b5b86e3edc1) | [`e84beb20…`](https://stellar.expert/explorer/testnet/tx/e84beb201f876b3d9ced9a085fc6f0103fb6486a129178ae1562bc998c1840ec) | [`8f2091fe…`](https://stellar.expert/explorer/testnet/tx/8f2091fe1662faf93dd87ca304b13c0f335fd98d00d5f5e67f092577a75e2391) |
| Battery: refund | [`GALPSM…ZXOY`](https://stellar.expert/explorer/testnet/account/GALPSMY44RANLEEDLOUMDBDHRLSGYRCVBDS6BHWGRSZYX6J4ZBFKZXOY) | [`0b0bd90f…`](https://stellar.expert/explorer/testnet/tx/0b0bd90fe7f342821e1e276a5cebbfbe6430f32aa7fcf41704328f5f377331a0) | [`6ef238d0…`](https://stellar.expert/explorer/testnet/tx/6ef238d0063c6ab07b8ca4d822a3f586bc7372dc0848dc994b46a67d7bd31ef6) | [`3315de4c…`](https://stellar.expert/explorer/testnet/tx/3315de4c1f0d6e2d4ab7a90c0b07ad1f5eb434b82962ee78dce86567010deb2f) | [`718b6ec9…`](https://stellar.expert/explorer/testnet/tx/718b6ec9477dd854712b40272dfdbe8af801c0b49f1d88bcfd97dd17a3058a78) |

A release sent after the deadline is refused with `tx_too_late` before any ledger, and the refund still works.

## Testnet evidence (2026-12-22, after the pre-check fixes)

| Run | Escrow account | 1 create | 2 lock | 3 fund | 4 close |
|---|---|---|---|---|---|
| Release | [`GCMMRA…PJVR`](https://stellar.expert/explorer/testnet/account/GCMMRAED5HKBKXUMQ3AYPJD5PZXLEVQ54MPB5IEPWDKD3QX3MA5OPJVR) | [`4eb15786…`](https://stellar.expert/explorer/testnet/tx/4eb15786c40013564ce4221d0aad3669bfaf6f08e3bf2e9f19b537392848bb69) | [`e8a220d7…`](https://stellar.expert/explorer/testnet/tx/e8a220d75d00c1cc57326fba22f75c1167f6a5e9fe01da9bc9fb4181181b8f6f) | [`16a33f5e…`](https://stellar.expert/explorer/testnet/tx/16a33f5e1bea0824e9db04095887bebe726a804d054ea9669a1ee90b103be543) | [`02493b4b…`](https://stellar.expert/explorer/testnet/tx/02493b4be0bf71ec93c84b8ba93ad92d23ea8a5f8f59694379f87dd4dbfaccb8) |
| Refund | [`GCVLRQ…BKCA`](https://stellar.expert/explorer/testnet/account/GCVLRQA6PWZ7JKJNM3I6TCS5JVZHVKEZHCUEPL3N63RQHPW5VHHJBKCA) | [`8b5c924c…`](https://stellar.expert/explorer/testnet/tx/8b5c924cccc5e060d9976445e0378a14a7d129c55adfc5107790f70964877fa2) | [`b562d914…`](https://stellar.expert/explorer/testnet/tx/b562d9147b462dc41717d5a94bb157be89f55662f91e28ea6f02ed48b9d2ad97) | [`4974c3ab…`](https://stellar.expert/explorer/testnet/tx/4974c3ab98c275234d209c29960059c17ede25a2fc6614e89762da07ebc5c373) | [`37df3fd4…`](https://stellar.expert/explorer/testnet/tx/37df3fd4db854d6f97b147fc0f3eb9e0c9af869ab0975a9ca7ca79612149496a) |
| API: release | [`GC5ABU…L6XZ`](https://stellar.expert/explorer/testnet/account/GC5ABU7NAQRIS6LM7JUVNKTWDWRQ7EQFYEZBQW7R6QAX3YWEPE57L6XZ) | [`6239bae6…`](https://stellar.expert/explorer/testnet/tx/6239bae60d07dff7de3db52cf0184700492a8a2a3c677abf4a986beab4a38a8b) | [`49ba3e86…`](https://stellar.expert/explorer/testnet/tx/49ba3e8625f34b159b4912f7f5cd9e2e90c1a288c3f10fcbfb2d6327bfd27417) | [`3457c4f3…`](https://stellar.expert/explorer/testnet/tx/3457c4f3bc7b9fc4a3b6beb4aae150599300f43a14cf79a462e1782cb0c919d6) | [`1eef9732…`](https://stellar.expert/explorer/testnet/tx/1eef973278853c6219719925a4f9afc2f491cf13b12f5fcaeb17e6ccc23b2c4c) |
| API: refund (job) | [`GBIQ4T…GOZU`](https://stellar.expert/explorer/testnet/account/GBIQ4TORGBVCX3B6IYEN3Y3HRW74TTMQJYBGRYS3FXGTAH7KLJYIGOZU) | [`0f68eb49…`](https://stellar.expert/explorer/testnet/tx/0f68eb49e43cbdbe60c8ef056ceeb3b29e846f077d125dcf974921667efef3c3) | [`b34a5065…`](https://stellar.expert/explorer/testnet/tx/b34a5065a5761c18bdd4a2cfeafdae69a5f894400b70d4e9d2fe0cfae450266f) | [`b95b550f…`](https://stellar.expert/explorer/testnet/tx/b95b550f464633abbc56d2cf9200c957b27880c1e74173f322dc4c366c49269b) | [`f3f5389a…`](https://stellar.expert/explorer/testnet/tx/f3f5389a69f54631bbb460db54b60cad5a4281aebd001509864e51c993a997a8) |

**Why the pre-checks exist** (threat T17): on escrow [`GAS5F5…J7IR`](https://stellar.expert/explorer/testnet/account/GAS5F5I5FPCOAYJXQJJNVH4Q3INSLWTFYCRECV5JMKDT3APLGPVOJ7IR) a release to a creator without
a USDC trustline was sent straight to the network and failed: [`cb94d964…`](https://stellar.expert/explorer/testnet/tx/cb94d9644f5973a9ab2ac2996d27b095634e35abb8af57cf5ce44eaec86352cd). The refund submitted
after the deadline was then rejected with `tx_bad_seq`. The API now refuses to submit that release.

## Testnet evidence (2026-12-16)

Each run uses fresh accounts. Every escrow has the same 4 transactions:
1 create (sponsored account, trustline, signers, thresholds), 2 lock (pre-auth refund, master 0),
3 fund (brand pays), 4 close (pay + remove trustline + accountMerge). All fee-bumped by the sponsor.
Attack attempts (wrong signers, early refund, ...) are rejected by the network before reaching a
ledger (`tx_bad_auth`, `tx_too_early`), so they have no explorer link. The extra deposit does reach
one and is recorded as failed (`op_line_full`) on the escrow's page. All attempts
are asserted in `test_stellar_escrow_testnet.py`.

| Run | Escrow account | 1 create | 2 lock | 3 fund | 4 close |
|---|---|---|---|---|---|
| API e2e: release | [`GBIKBW…5QVV`](https://stellar.expert/explorer/testnet/account/GBIKBWQYNG4OP2PFS4F3GVSTSFYV4VS25SGYU7MSWWPUVYQ5PLGC5QVV) | [`219e4808…`](https://stellar.expert/explorer/testnet/tx/219e4808cf91f9030846916d1a03258c79c6890aedaf16b72284ecb52a00664d) | [`d307271c…`](https://stellar.expert/explorer/testnet/tx/d307271c9895961145b0ac1ee92178756da11986d4bc6971ec3f0d1c177b0b89) | [`bd6535ad…`](https://stellar.expert/explorer/testnet/tx/bd6535adb497bdee048dc71fb748b41023a2f9a299980aece1f482d9e5d491c0) | [`cbd5b2c8…`](https://stellar.expert/explorer/testnet/tx/cbd5b2c802f40b56fcf89d8f5f34eae1ce879e05d2f3b08f57af806221c95c72) |
| API e2e: refund (job) | [`GDDXPY…5OEO`](https://stellar.expert/explorer/testnet/account/GDDXPYQ6WOCO5EJETARFJ3WJZNYFJ2AT55J2M4LZRSWIF5444PP45OEO) | [`312e9ae5…`](https://stellar.expert/explorer/testnet/tx/312e9ae515b39a9e96b3b13b28c3602a5f4d9bac42c7ac662ad953bca370a43c) | [`19c80210…`](https://stellar.expert/explorer/testnet/tx/19c8021023f806e3d3ad6dc8d6fe4720c21c844800b803b24a8426d633267487) | [`eeeb29d5…`](https://stellar.expert/explorer/testnet/tx/eeeb29d583ed2b6994f3989248c9e0fd77be648106705208460cb7d20e209653) | [`dfc2ebc7…`](https://stellar.expert/explorer/testnet/tx/dfc2ebc7bb79d856b954d22b501f2c6d50f97f7e238df42d8be1d9a2d23183cf) |
| Battery: release | [`GAGCF2…G6RQ`](https://stellar.expert/explorer/testnet/account/GAGCF2P7AVRMNFYLT7UH6YS6AC7GJSFP5OFZQPNIOLDLYGBCPPLVG6RQ) | [`953e1b7f…`](https://stellar.expert/explorer/testnet/tx/953e1b7fcc42be5b5c4103a3bffaa1e4b549ea4ffa8835c5403c48699a5faecd) | [`1d14844c…`](https://stellar.expert/explorer/testnet/tx/1d14844cb770f92c67464e8d055afb9c5a111cadd1791cff13e5c05021164b1e) | [`d03aaf88…`](https://stellar.expert/explorer/testnet/tx/d03aaf8886ba6157b661d0599318d9e52b9c2ad09f386d5043b05da0e442d965) | [`a5678f12…`](https://stellar.expert/explorer/testnet/tx/a5678f1213f361b524c79a00627df27be051e9ed8a81a92bd5906aee51404c56) |
| Battery: refund | [`GB4IUM…647O`](https://stellar.expert/explorer/testnet/account/GB4IUM7L7RM4WCGLUNG4FMFCONBS2HYNZ5MQVVQOGRMMUCVGLHGF647O) | [`7f1a78d3…`](https://stellar.expert/explorer/testnet/tx/7f1a78d3bb7b0529b8b7b9b31e2b9db2dfc568d16bfe8f0372cea5032478ef5a) | [`b2e12d65…`](https://stellar.expert/explorer/testnet/tx/b2e12d65c19d78c4c4bee1ed8bc73c6514b636cf346e61ff76564191be0dda89) | [`52b91958…`](https://stellar.expert/explorer/testnet/tx/52b9195822581329102a6dee604817420a9b50de61c6f3ccd0203c50b1261a80) | [`45d2477f…`](https://stellar.expert/explorer/testnet/tx/45d2477fe928cd08128978d55379eda648cbe7de8ee598566fe586c07c5af79f) |
| Earlier run: release | [`GCVWLK…AKFL`](https://stellar.expert/explorer/testnet/account/GCVWLKT5QLOOZUBXLO7BDM2DFEAI65P7DQQDSOD3RAK3AZ4AEZG4AKFL) | [`7c3a524a…`](https://stellar.expert/explorer/testnet/tx/7c3a524aabe96062633e138a9e741257d23f2d8eedd0c79870e3ea7aaed1fdde) | [`c7657806…`](https://stellar.expert/explorer/testnet/tx/c76578060be34763d2278f9915d41e873cdf7fa369ed6934a468f9274c535eaa) | [`97451f26…`](https://stellar.expert/explorer/testnet/tx/97451f2640ecc60e0b0b9dfbb07537b4da1b56c45cf6be0d8ceabc8cf6f611bf) | [`b79099a7…`](https://stellar.expert/explorer/testnet/tx/b79099a7d37850a39b54eff5ad0d389e90151e09cf068ff9ef5af9d2d1749682) |
| Earlier run: refund | [`GBAUZ6…X4AG`](https://stellar.expert/explorer/testnet/account/GBAUZ6DHLSHL7JPNI5ECW26APOXCIYUIPZ3HJTJRXORYDXX7DYNMX4AG) | [`d4da1693…`](https://stellar.expert/explorer/testnet/tx/d4da1693b8e57a292a3c38a5eed3f8c4eda218817900012922261d080184721e) | [`902bb94c…`](https://stellar.expert/explorer/testnet/tx/902bb94c397e42b95ccd752ad6e1042100c3fb1e6c645a11b9d6d26efdbcc526) | [`9ba17b07…`](https://stellar.expert/explorer/testnet/tx/9ba17b07495e04c0cb45436eda3481c7fb869505743a75b40c8108c6e6856197) | [`90cc3398…`](https://stellar.expert/explorer/testnet/tx/90cc3398e4cf4267bddb6a0ef1f697f935d4df05b4b1e990d544034b5cb8a9fa) |
