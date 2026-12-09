# KaventaFi release readiness (December 2026)

Baseline taken on `main` at `b0cb745`. Expo SDK 54 (React Native 0.81, Expo Router 6, NativeWind 5 RC) app for
iOS, Android and web; FastAPI + SQLAlchemy API on Render (free plan) with Supabase Postgres; Clerk sign-in shared
with Riches Analytics; Stripe (web) and RevenueCat (server only) billing; Plaid on the web; Anthropic for document
reading when a key is set.

## Baseline

| Check | Result |
|---|---|
| API tests (`pytest tests`) | 210 passed |
| App tests (`npm test`) | 9 passed (only `lib/format.ts`) |
| `tsc --noEmit`, `expo lint` | clean |
| Web export | builds; entry bundle 2.5 MB, lazy 3D hero chunk 0.9 MB |
| iOS export | builds; Hermes bundle 7.8 MB |
| `pip-audit -r requirements.txt` | no known vulnerabilities |
| `npm audit --omit=dev` | 1 critical, 4 high, 24 moderate, 1 low (CI's `--audit-level=critical` gate would fail) |
| Direct npm dependencies | 41 runtime, 9 dev (39 runtime after this branch) |
| `expo-doctor` | 16 of 18 pass; the other 2 need the Expo API, unreachable from here |

## Fixed in this branch

| Change | Evidence |
|---|---|
| Overrides for `cross-spawn` 7.1.2, `ws` 6.2.7 / 7.5.14 / 8.23.1 (also clears `viem`), `node-forge` 1.4.4 | audit now 0 critical, 2 high, 24 moderate, 0 low; lockfile diff touches only those packages |
| Removed unused `expo-image`, `expo-symbols` (no imports, no config plugin) | two fewer autolinked native modules; checks and exports pass |
| `eas.json` with `preview` and `production` profiles that set `EXPO_PUBLIC_API_URL` | without it a store build opens in the "not connected" state |
| Pro screen on iOS/Android no longer opens Stripe checkout or the Stripe portal | App Store 3.1.1 / Play payments policy; web unchanged |

## Remaining work

| # | Pri | Item | Who |
|---|---|---|---|
| 1 | P0 | **Bundle id and package name.** `app.json` has no `ios.bundleIdentifier` / `android.package`. They can't change after the first store upload. | Your decision |
| 2 | P0 | **Account deletion.** Apple 5.1.1(v) and Play require deleting the account in the app. Settings deletes data only; the Clerk account is shared with Riches Analytics, so deleting it removes that sign-in too. | Your decision, then code |
| 3 | P0 | **In-app purchase.** Pro can't be bought in the native apps. Add `react-native-purchases`, products in App Store Connect / Play Console, RevenueCat project and `REVENUECAT_WEBHOOK_AUTH`. Server side is done. Alternative: ship native as Free-only first. | Your accounts, then code |
| 4 | P0 | **Privacy policy and terms.** None exist in the app or on the site; both stores require a URL, and a finance app gets extra scrutiny. Also App Privacy labels and Play Data safety form. | You (legal text), I can draft from the code |
| 5 | P0 | **Clerk native app.** The production instance must list the iOS/Android apps (Clerk dashboard → Native applications) or native sign-in fails. | Production config, needs your go-ahead |
| 6 | P1 | API on Render **free plan** sleeps after idle (≈1 min cold start) and has no worker for OCR (needs ~1 GB RAM). Starter plan or similar before launch. | Cost decision |
| 7 | P1 | No device runs yet: a `preview` EAS build on a real iPhone and Android phone, covering sign-in, camera/photo pick, file import, export share sheet. | Needs EAS login |
| 8 | P1 | Store assets: screenshots (6.9" iPhone, 13" iPad since `supportsTablet` is on, Android phone), feature graphic, descriptions, support URL, age rating, financial-features declaration on Play. | You, I can prepare copy |
| 9 | P1 | No crash/error reporting (app or API). | Code + an account |
| 10 | P2 | `tar` and `image-size` high advisories remain (Expo CLI / Metro build tooling; fixed only in new majors that Expo 54 doesn't support). Not shipped in the app. Clears on Expo SDK upgrade. | Later |
| 11 | P2 | `@clerk/expo` 4.14 wants React `~19.1.4`; Expo 54 pins 19.1.0 (peer warning only). | Later |
| 12 | P2 | NativeWind 5 and react-native-css are release candidates. Works today; watch for a stable release. | Later |
| 13 | P2 | App tests cover only formatting; no component or screen tests. | Code |
| 14 | P2 | In-memory rate limiter (one instance only), no Alembic migrations, no backup automation beyond Supabase daily. | Code |
| 15 | P3 | 3D hero (three.js, @react-three/fiber, expo-gl) is the largest chunk of the bundle. Kept: it's a deliberate design choice. | Product call |

Open PR #10 (Dependabot, CodeQL, read-only CI token) is separate and still open.
