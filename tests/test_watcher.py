import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
import xml.etree.ElementTree as ET

import app


class WatcherTests(unittest.TestCase):
    def test_save_data_writes_valid_json_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "watcher.json"
            with patch.object(app, "JSON_PATH", path):
                app.save_data({"last_checked": "now", "seen": {"x": {"title": "X"}}})
            self.assertEqual(__import__("json").loads(path.read_text())["seen"]["x"]["title"], "X")
            self.assertFalse(path.with_suffix(".json.tmp").exists())

    def test_free_license_filter(self):
        self.assertTrue(app.is_free_license("Free"))
        self.assertFalse(app.is_free_license("Freemium"))
        self.assertFalse(app.is_free_license("Commercial"))
        self.assertFalse(app.is_free_license("Paid"))

    def test_fdroid_watermark_retries_earliest_failed_package(self):
        self.assertEqual(app._next_fdroid_watermark(1000, 2000, [1500, 1700]), 1499)
        self.assertEqual(app._next_fdroid_watermark(1000, 2000, []), 2000)

    def test_prune_old_items_handles_timezone_and_keeps_bad_legacy_dates(self):
        now = datetime.now(timezone.utc)
        state = {"seen": {
            "old": {"first_seen": (now - timedelta(days=45)).isoformat()},
            "new": {"first_seen": now.isoformat()},
            "legacy": {"first_seen": "not-a-date"},
        }}
        removed = app.prune_old_items(state, days=30)
        self.assertEqual(removed, 1)
        self.assertEqual(set(state["seen"]), {"new", "legacy"})

    def test_index_contains_working_feed_link_and_valid_css_braces(self):
        with tempfile.TemporaryDirectory() as tmp:
            index_path = Path(tmp) / "index.html"
            with patch.object(app, "INDEX_PATH", index_path), \
                 patch.object(app, "RSS_TITLE", "Apps & Tools"), \
                 patch.object(app, "RSS_DESCRIPTION", "Latest <free> apps"):
                app.build_index(2, 20)
            html = index_path.read_text(encoding="utf-8")
        self.assertIn('href="./feed.xml"', html)
        self.assertIn("<title>Apps &amp; Tools</title>", html)
        self.assertNotIn("{{", html)
        self.assertIn("Latest &lt;free&gt; apps", html)

    def test_main_preserves_and_republishes_feed_when_alternativeto_is_unavailable(self):
        previous_check = "2026-12-25T00:00:00+00:00"
        state = {
            "last_checked": previous_check,
            "seen": {
                "legacy-id": {
                    "title": "Previously Seen App",
                    "link": "https://example.com/app",
                    "first_seen": previous_check,
                    "source": "AlternativeTo",
                }
            },
            "posted_ids": [],
            "fdroid_state": {},
        }
        with patch.dict("os.environ", {"TEST_SEND": "0"}), \
             patch.object(app, "TARGET_URL", "https://example.com/list"), \
             patch.object(app, "ensure_dirs"), \
             patch.object(app, "load_data", return_value=state), \
             patch.object(app, "fetch_html", side_effect=RuntimeError("upstream 401")), \
             patch.object(app, "FDROID_REPOS", []), \
             patch.object(app, "build_rss") as build_rss, \
             patch.object(app, "build_index") as build_index, \
             patch.object(app, "save_data") as save_data:
            app.main()
        build_rss.assert_called_once_with([], state)
        build_index.assert_called_once()
        save_data.assert_called_once_with(state)
        self.assertEqual(state["last_checked"], previous_check)
        self.assertEqual(state["seen"]["legacy-id"]["title"], "Previously Seen App")

    def test_fdroid_recently_tracked_packages_are_backfilled_to_rss(self):
        repo_cfg = app.FDROID_REPOS[0]
        added_ms = 1798200000000
        entry = {"diffs": {str(added_ms): {"name": "diff.json", "size": 100}}}
        diff = {"packages": {
            "org.example.tracked": {
                "metadata": {
                    "added": added_ms,
                    "name": {"en-US": "Tracked App"},
                    "summary": {"en-US": "A useful open-source app"},
                }
            }
        }}
        state = {
            "seen": {},
            "fdroid_state": {
                "fdroid": {
                    "last_added_ms": added_ms - 1,
                    "seen_pkgs": ["org.example.tracked"],
                }
            },
        }
        with patch.object(app, "_fetch_json", side_effect=[entry, diff]):
            new_count, sent_count = app.process_fdroid_repo(repo_cfg, state, set())
        self.assertEqual((new_count, sent_count), (0, 0))
        record = state["seen"]["rss:fdroid:org.example.tracked"]
        self.assertEqual(record["title"], "Tracked App")
        self.assertEqual(record["source"], "F-Droid")

    def test_unified_rss_includes_alternative_to_and_fdroid_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            rss_path = Path(tmp) / "feed.xml"
            alt_id = "https://alternativeto.net/software/example/|Example"
            now = datetime.now(timezone.utc).isoformat()
            state = {"seen": {
                "rss:fdroid:fdroid:org.example": {
                    "title": "F-Droid App",
                    "link": "https://f-droid.org/packages/org.example/",
                    "desc": "Open source app",
                    "source": "F-Droid",
                    "first_seen": now,
                    "published": now,
                },
                alt_id: {
                    "title": "Example",
                    "link": "https://alternativeto.net/software/example/",
                    "desc": "Alternative app",
                    "first_seen": now,
                    "published": now,
                },
            }}
            alt = [{
                "id": alt_id,
                "title": "Example",
                "link": "https://alternativeto.net/software/example/",
                "desc": "Alternative app",
            }]
            with patch.object(app, "RSS_PATH", rss_path):
                app.build_rss(alt, state)
            xml = ET.parse(rss_path)
            titles = [node.text for node in xml.findall(".//item/title")]
        self.assertIn("Example", titles)
        self.assertIn("F-Droid App", titles)
        self.assertEqual(state["seen"][alt_id]["source"], "AlternativeTo")

    def test_fdroid_alert_enables_link_preview_when_no_photo_is_sent(self):
        repo_cfg = app.FDROID_REPOS[0]
        added_ms = 1798200000000
        entry = {"diffs": {str(added_ms): {"name": "diff.json", "size": 100}}}
        diff = {"packages": {
            "org.example.preview": {
                "metadata": {
                    "added": added_ms,
                    "name": {"en-US": "Preview App"},
                    "summary": {"en-US": "An app without an image"},
                }
            }
        }}
        state = {
            "seen": {},
            "fdroid_state": {
                "fdroid": {"last_added_ms": added_ms - 1, "seen_pkgs": []}
            },
        }
        with patch.object(app, "_fetch_json", side_effect=[entry, diff]), \
             patch.object(app, "telegram_send") as send_message:
            new_count, sent_count = app.process_fdroid_repo(repo_cfg, state, set())

        self.assertEqual((new_count, sent_count), (1, 1))
        send_message.assert_called_once()
        self.assertFalse(send_message.call_args.kwargs["disable_web_page_preview"])
        self.assertEqual(
            send_message.call_args.kwargs["reply_markup"]["inline_keyboard"][0][0]["url"],
            "https://f-droid.org/en/packages/org.example.preview/",
        )

    def test_telegram_message_escapes_untrusted_html(self):
        msg = app.format_telegram_message("A < B", "https://example.com/?a=1&b=2", "<script>x</script>")
        self.assertNotIn("<script>", msg)
        self.assertIn("&lt;script&gt;", msg)
        self.assertIn("&amp;", msg)


if __name__ == "__main__":
    unittest.main()
