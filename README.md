# Bark Monitor

- `index.html` — the Listener page, served by GitHub Pages (and by Cloudflare at `/listener`).
- `apps-script/` — the Google Apps Script back end, dashboard and PDF report.
  Changes pushed to `main` deploy automatically through `.github/workflows/deploy-apps-script.yml`
  (updates the existing web app deployment, so the URL never changes).
- `src/worker.js`, `cf/app.html`, `wrangler.jsonc` — the Cloudflare demo (demo2) for testers:
  sign-in, per-user logs in D1, clips in R2, feedback. The two-way Google Sheet/Drive sync is turned off
  (`GOOGLE_SYNC` in the Worker); the Admin tab has "Erase all data" to reset every tester to day one.
  Deployed by Cloudflare Workers Builds on every push to `main`.
  Needs two Worker secrets: `APPS_SCRIPT_URL` and `APPS_SCRIPT_KEY`.
  Testers sign in with Google (approved emails are set on the Admin tab); this needs the Worker secrets
  `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`, with `https://app.barkmeter.com/auth/google/callback`
  as the client's redirect URI. Email and password sign-in stays as the owner's backup.

- Alpha tester requests: the sign-in page has a "Request to be an alpha tester" button. Requests (with the
  visitor's approximate location from Cloudflare) show on the Admin tab; approving adds the email to the Google
  sign-in list. Emails go out through `mail/Mail.gs`, an Apps Script web app owned by barkmeterapp@gmail.com
  (Worker secrets `MAIL_URL` and `MAIL_KEY`). Optional bot check: Worker secrets `TURNSTILE_SITE_KEY` and `TURNSTILE_SECRET`.

- `stick/BarkListener/` — firmware for the Bark Stick (M5StickC Plus / Plus SE). Open it in Arduino IDE
  (board M5StickCPlus, libraries M5Unified + M5GFX). Wi-Fi is set from a phone through the Stick's
  "BarkStick-XXXXXX" hotspot; the 6-character code on its screen links it on the website.

No keys or data live in this repository. The secret key is stored in the Apps Script project's
properties, the Cloudflare secrets in the Worker settings, and the deploy credentials are encrypted
GitHub Actions secrets.

## Evidence rules (Dec 2026)

Every burst is recorded and logged. The Worker's 5-minute cron (`pruneEvidence`) settles each burst about
30 hours after its 4-hour slot of the day, once no 24-hour window touching it can change:
- 30+ minutes continuous: kept as a "30+ min run" (first and last 5 minutes of audio).
- Part of 60+ minutes within 24 hours: the longest burst in each 4-hour slot keeps its audio ("evidence sample",
  about 6 a day); the rest keep only their log line.
- Never part of a rule: audio deleted, log line kept and folded into one summary line per day.
The dashboard opens on Today with a live "last 24 hours" meter (tap for the 14-day rolling history); My log shows
today with earlier days behind "Show history".

