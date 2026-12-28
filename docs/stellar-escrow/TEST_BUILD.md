# Stellar Test Build (Android)

A build of the Xiaolee app with the Stellar wallet turned on. The regular app and the production
server keep Stellar off.

| Part | Value |
|---|---|
| App | [APK](https://expo.dev/artifacts/eas/-G3XR-g0NNeIf_vKJj0oNmtR6mySXeWNcxpAdTk-Ecg.apk), EAS profile `stellar-testnet-apk` in `mobile/eas.json` |
| Server | separate from production: its own database, users and keys |
| Stellar | Testnet |
| Arc | **Mainnet, real money.** Do not send funds to test |
| Chat | 25 messages per user per day |

## How to test

1. Install the APK. It is not from the Play Store, so Android may show a Play Protect warning.
   It replaces the regular Xiaolee app if you have it.
2. Sign in with Google or email.
3. Open the Wallet tab and tap "Create Stellar wallet". The phone needs a fingerprint or face set up
   and a password manager turned on (Google Password Manager works).
4. Ask in the chat: "How much do I have on Stellar?"
5. Optional, recovery: uninstall, install again and sign in with the same account. Restore the wallet
   with the passkey. The phone asks for the fingerprint twice and the address is the same.

AI Creators, Clips, posting to X, Add money and Withdraw are not set up on the test server.

## What was checked

On an Android 15 phone, 2026-12-28:

- sign in, chat, Home, Studio, Grow and Wallet
- wallet created: [account](https://stellar.expert/explorer/testnet/account/GDDFGGYRP76H2DIL5CICVODVSOI3DSEKYZQGTQMVXUT2K7XP6GMPT4ZL),
  [transaction](https://stellar.expert/explorer/testnet/tx/f6483176c812348c8826cc53e78e201cb5d5ddd3b5a6853847f854077637aef3).
  The user holds 0 XLM; Xiaolee pays the fee and the reserves
- both balances answered in the chat, each with its network
- app data erased and the same address recovered
- no secret in the app log

Not checked: iOS, other Android phones, Arc payments and swaps in this build.

## How to build it again

- App: `eas build --platform android --profile stellar-testnet-apk`, from `mobile/`
- Passkeys need `https://www.xiaolee.app/.well-known/assetlinks.json` to list the signing certificate
  with `handle_all_urls` and `get_login_creds` (source: `landing/public/.well-known/assetlinks.json`)
- Server variables for Stellar: `STELLAR_ESCROW_ENABLED`, `STELLAR_NETWORK`, `STELLAR_HOME_DOMAIN`,
  `STELLAR_SERVER_SECRET` and `STELLAR_ESCROW_SPONSOR_SECRET` (a Testnet account with XLM)
- Limits: `STELLAR_WALLET_MAX_SETUPS_PER_DAY`, `STELLAR_ESCROW_MAX_PER_DAY`,
  `STELLAR_ESCROW_MAX_UNFUNDED`, `FREE_DAILY_MESSAGES`, `LLM_GLOBAL_DAILY_MESSAGES`
