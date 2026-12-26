# AlternativeTo RSS Watcher

A scheduled Python watcher that collects newly listed Android apps from AlternativeTo, F-Droid, and IzzyOnDroid, then publishes a unified RSS feed and optional Telegram alerts through GitHub Pages.

## What it does

- Fetches AlternativeTo's Android/free listing with curl_cffi, using browser impersonation and a Jina Reader fallback.
- Parses app cards and enriches metadata from AlternativeTo's __NEXT_DATA__ payload.
- Filters the AlternativeTo listing to explicitly free apps.
- Reads incremental F-Droid and IzzyOnDroid repository diffs and checks advertised SHA-256 checksums.
- Deduplicates notifications and persists source state in watcher.json.
- Retries F-Droid alerts after failures by holding the source watermark before the earliest failed package.
- Publishes up to 100 recent entries from all three sources in dist/feed.xml.
- Publishes a landing page at dist/index.html.
- Sends Telegram notifications when both bot secrets are configured.

## Deploy with GitHub Actions

1. Push this repository to GitHub and enable GitHub Actions.
2. Add repository secrets TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID to enable alerts. They are optional for RSS publishing.
3. In Settings → Pages, select GitHub Actions as the build and deployment source.
4. Run the Watch and Publish workflow manually once, or wait for its 30-minute schedule.
5. Subscribe to the published feed.xml URL.

The workflow runs unit tests before collecting data or deploying. It commits updated watcher.json state after a successful watcher run and then deploys the dist/ directory.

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

watcher.json is the persisted state file. Writes are atomic; the workflow serializes runs to avoid concurrent state commits. The first run seeds the baseline without sending a burst of old-item alerts. F-Droid/IzzyOnDroid watermark advancement is held back if a Telegram alert fails, allowing the failed package to be retried.

The RSS feed retains recent state records for 30 days and publishes the newest 100 entries. Telegram secrets are optional: the feed and GitHub Pages deployment continue to work without them.
