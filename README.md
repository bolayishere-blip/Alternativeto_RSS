# AlternativeTo RSS Watcher

A scheduled Python watcher that collects newly listed Android apps from AlternativeTo, F-Droid, and IzzyOnDroid, then publishes a unified RSS feed and optional Telegram alerts through GitHub Pages.

## What it does

- Fetches AlternativeTo's Android/free listing with curl_cffi, using browser impersonation and a Jina Reader fallback.
- Parses app cards and enriches metadata from AlternativeTo's __NEXT_DATA__ payload.
- Filters the AlternativeTo listing to explicitly free apps.
- Verifies the signed F-Droid and IzzyOnDroid entry JARs against pinned signer fingerprints, then checks the selected diff/index SHA-256 digest.
- Tracks each repository index timestamp, uses the closest available diff, and falls back to the verified full index when a saved cursor is no longer covered.
- Persists RSS items independently from Telegram delivery, with a durable pending-notification queue in watcher.json.
- Retries failed Telegram notifications from persisted state without removing their RSS entries.
- Publishes up to 100 recent entries from all three sources in dist/feed.xml.
- Publishes a landing page at dist/index.html.
- Sends every pending Telegram notification in each run when both bot secrets are configured, with no fixed per-run item cap and a 3.1-second pause between messages to stay below Telegram per-chat rate limits; RSS publishing does not depend on Telegram availability.

## Deploy with GitHub Actions

1. Push this repository to GitHub and enable GitHub Actions.
2. Add repository secrets TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID to enable alerts. They are optional for RSS publishing.
3. In Settings → Pages, select GitHub Actions as the build and deployment source.
4. Run the Watch and Publish workflow manually once, or wait for its 30-minute schedule.
5. Subscribe to the published feed.xml URL.

The workflow runs unit tests before collecting data or deploying. It commits updated watcher.json state after a successful watcher run, safely rebasing that state commit if main advances, and then deploys the dist/ directory.

## Local development

    python -m pip install -r requirements.txt
    python -m unittest discover -s tests -v
    python app.py

For local Telegram alerts, set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in the environment or a local .env file. Do not commit .env.

## Configuration

- TARGET_URL
- BASE_URL
- RSS_TITLE
- RSS_LINK
- RSS_DESCRIPTION
- TELEGRAM_BOT_TOKEN
- TELEGRAM_CHAT_ID
- TEST_SEND=1 to send one test alert using a previously seen AlternativeTo item

## State and reliability

watcher.json is the persisted state file. Writes are atomic; the workflow serializes runs to avoid concurrent state commits. The first run seeds the baseline without sending a burst of old-item alerts. F-Droid/IzzyOnDroid index cursors advance after verified data is ingested; missing or oversized diffs trigger a verified full-index fallback. Telegram failures remain queued independently and are retried on later runs, while the corresponding RSS records remain published.

The RSS feed retains recent state records for 30 days and publishes the newest 100 entries; pending notifications are retained until delivery succeeds. Telegram secrets are optional: the feed and GitHub Pages deployment continue to work without them. OpenSSL must be available on PATH to verify the signed repository entry JARs. The pinned signer fingerprints are intentionally checked in code; review and update them through a trusted key-rotation process if either repository changes its signing key.
