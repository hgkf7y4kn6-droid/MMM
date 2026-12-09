# Store setup: Clerk native apps and in-app subscriptions

Steps that happen in dashboards you own. Nothing here has been changed by an agent.

Placeholders: `<BUNDLE_ID>` is the app id you pick (proposed `com.richesdigitalventures.kaventafi`;
also Android's package name), `<TEAM_ID>` is your Apple Developer Team ID (developer.apple.com →
Membership).

## 1. Register the native apps in Clerk

The app signs in against the **shared Riches Digital Ventures production instance**
(`clerk.richesdigitalventures.com`, the `pk_live_…` key in `constants/config.ts`). Register the apps
there, not in the separate "KaventaFi" Clerk application. (The Clerk connector here sees only the
KaventaFi and AegisTriage applications, so the shared instance's current settings couldn't be read.)

1. Clerk Dashboard → pick the application that owns `clerk.richesdigitalventures.com` (the Riches
   Analytics one) → switch the instance dropdown at the top to **Production**.
2. **Configure → Native applications**:
   - Confirm **Native API** is enabled (without it native requests fail with `native_api_disabled`).
   - **iOS → Add**: App ID prefix / Team ID `<TEAM_ID>`, Bundle ID `<BUNDLE_ID>`.
   - **Android → Add**: package name `<BUNDLE_ID>`, and the SHA-256 certificate fingerprints. Get them
     after the first EAS Android build: `npx eas-cli@latest credentials -p android` → the keystore's
     SHA-256; add the Play App Signing key's SHA-256 too (Play Console → Setup → App signing).
   - Riches Analytics' own iOS/Android entries stay as they are: one instance can hold several apps.
3. **Allowlist for mobile SSO redirect** (same page): add `kaventafi://callback` (and
   `<BUNDLE_ID>://callback`) if you later turn on Google or Apple sign-in. Today the app uses email and
   password only, so this is optional.
4. **Optional:** Compliance → Legal consent → set the privacy and terms URLs once they're published.
5. Test: an EAS `preview` build on a phone → sign in with an existing Riches Analytics account → it
   should land in KaventaFi with an empty, new KaventaFi account.

If you add **Sign in with Google** to the iOS app later, App Store 4.8 also requires **Sign in with
Apple**; both are set up under Configure → SSO connections on the same instance.

## 2. In-app subscriptions (both KaventaFi and Riches Analytics)

Use **one RevenueCat account with one project per app** (KaventaFi, Riches Analytics). Each app's Pro is
sold and tracked separately, matching the app-scoped accounts; the shared identity id is the
RevenueCat `appUserID` in both, so support can find a person across apps.

### Stores (per app)
1. **App Store Connect:** create the app with `<BUNDLE_ID>`; Agreements, Tax and Banking → Paid Apps
   agreement active; Subscriptions → a group "Pro" with monthly (and yearly) products, e.g.
   `kaventafi_pro_monthly`, `kaventafi_pro_yearly`; an App Store Connect API key (In-App Purchase) for
   RevenueCat; enroll in the Small Business Program (15% commission).
2. **Play Console:** create the app with the same package; Monetize → Subscriptions → `kaventafi_pro`
   with monthly/yearly base plans; a service account with financial access for RevenueCat; payments
   profile and merchant account.

### RevenueCat (per app project)
1. Add the App Store and Play apps with the keys above; import the products.
2. Entitlement **`pro`** attached to all Pro products; an Offering "default" with the packages.
3. Integrations → Webhooks → URL `https://mmm-api-nboc.onrender.com/api/billing/webhook/revenuecat`
   (KaventaFi), Authorization header = a long random secret, also set as `REVENUECAT_WEBHOOK_AUTH` on
   the API. The server side already handles these events.
4. Copy the public iOS and Android SDK keys (they're public by design; they go in `eas.json` env as
   `EXPO_PUBLIC_REVENUECAT_IOS_KEY` / `_ANDROID_KEY`).

### App code (after the above exists; I can do this part)
- `npx expo install react-native-purchases react-native-purchases-ui` and `expo-dev-client`
  (purchases need a development build; Expo Go only mocks them).
- `Purchases.configure({ apiKey, appUserID: <Clerk user id> })` after sign-in; `Purchases.logOut()` on
  sign-out.
- Pro screen on iOS/Android: show the Offering's packages and buy through RevenueCat, "Restore
  purchases" calls `restorePurchases()` then `/api/billing/sync`; the server stays the source of truth
  for entitlement via the webhook.
- Keep Stripe on the web. A person who bought on the web keeps Pro in the app (App Store 3.1.3(b)
  multiplatform rule) as long as Pro is also purchasable in the app.

### Pricing parity
Price Pro the same everywhere or slightly higher in-app to absorb the store's 15%; the store price
and the Stripe price are configured separately.
