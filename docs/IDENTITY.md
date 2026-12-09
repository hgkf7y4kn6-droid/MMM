# Identity and app accounts

**Pattern:** centralized identity with app-scoped accounts. One Riches Digital Ventures identity per
person (Clerk, `clerk.richesdigitalventures.com`, shared with Riches Analytics); each app keeps its own
accounts, data, plan and billing on top of it.

| Layer | Where | Holds |
|---|---|---|
| Identity | Clerk (shared instance) | email, password / sign-in methods, the user id (JWT `sub`) |
| App account | each app's own database (`app_accounts` here; Riches Analytics has its own) | app, status, created/closed dates; later display name, role |
| App data and billing | each app's own database | everything else, keyed by the identity id today |

## What's built (this branch)

- `app_accounts` (migration 005, RLS on): `id`, `identity_id`, `app` = `kaventafi`, `status`
  (`active` | `closed`), `created_at`, `closed_at`, unique per identity and app.
- `GET /api/me` opens the account on first use, reopens a closed one (empty), and returns it as `account`.
- `DELETE /api/me/account` (Settings → **Delete KaventaFi account**): cancels a Stripe subscription,
  revokes the Plaid link, deletes all KaventaFi data, anonymizes billing events and closes the account.
  If Stripe or Plaid can't be reached, nothing is deleted. A store subscription is flagged for the user
  to cancel. **The Clerk identity is not touched**, so the sign-in keeps working in Riches Analytics.
- `DELETE /api/me` (Delete my data) is unchanged: data goes, the account stays.

This meets App Store 5.1.1(v) and Google Play's account deletion rule for the KaventaFi account.
Apple also accepts that a shared sign-in outlives one app, provided the app says so, which the confirm
dialog and privacy policy do.

## Next steps (need your approval: they touch the shared identity or production data)

1. **Tell Clerk which apps a person uses.** With `CLERK_SECRET_KEY` on the KaventaFi API, write
   `public_metadata.apps.kaventafi = {account_id, status}` when an account opens or closes, and add it to
   the session token (Clerk → Sessions → Customize session token: `"apps": "{{user.public_metadata.apps}}"`).
   Both apps can then show "also in Riches Analytics" and route without extra calls. Riches Analytics
   should do the same under `apps.riches_analytics`.
2. **Delete the identity when it has no open app accounts.** When the last app account closes, delete
   the Clerk user (an opt-in "also delete my Riches Digital Ventures sign-in" checkbox, or automatically).
   Needs both apps to report their accounts (step 1).
3. **More than one account per app** (personal / business). Drop the unique constraint, re-key data
   tables from `user_id` to `account_id` (a backfill migration: `account_id` = the identity's current
   account), and send `X-Account-Id` on requests; the API checks the account belongs to the caller and
   is active. Only worth doing if you want profiles; it's the one large change here.
4. **Billing per app account.** Already true: Stripe and RevenueCat subscriptions are per app. When
   step 3 lands, tie them to `account_id` instead of the identity.

## Not chosen

- A single accounts database shared by both apps: couples two deploys and two databases (Supabase and
  Neon) for little gain; Clerk metadata covers the cross-app view.
- Separate Clerk instances per app: there is an unused KaventaFi production instance
  (`clerk.kaventafi.richesdigitalventures.com`). The app uses the shared instance, which is what this
  pattern needs. Leave the KaventaFi instance unused or delete it later.
