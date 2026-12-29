import base64
import hashlib
import io
import json
import subprocess
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import xml.etree.ElementTree as ET

import app


class WatcherTests(unittest.TestCase):
    def test_save_data_writes_valid_json_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "watcher.json"
            with patch.object(app, "JSON_PATH", path):
                app.save_data({"last_checked": "now", "seen": {"x": {"title": "X"}}})
            self.assertEqual(json.loads(path.read_text())["seen"]["x"]["title"], "X")
            self.assertFalse(path.with_suffix(".json.tmp").exists())

    def test_free_license_filter(self):
        self.assertTrue(app.is_free_license("Free"))
        self.assertFalse(app.is_free_license("Freemium"))
        self.assertFalse(app.is_free_license("Commercial"))
        self.assertFalse(app.is_free_license("Paid"))

    def test_parse_items_extracts_a_free_app_from_html_fixture(self):
        html = """
        <article>
          <a href="/software/test-app/"><h2>Test App</h2></a>
          <p>A fixture description</p>
          <span>Free</span>
        </article>
        """
        items = app.parse_items(html)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "Test App")
        self.assertEqual(items[0]["link"], "https://alternativeto.net/software/test-app/")
        self.assertEqual(items[0]["license"], "Free")

    def test_fdroid_selects_closest_available_diff_at_or_before_saved_cursor(self):
        entry = {
            "diffs": {
                "1000": {"name": "/diff/1000.json", "size": 100, "sha256": "a" * 64},
                "2000": {"name": "/diff/2000.json", "size": 200, "sha256": "b" * 64},
                "3000": {"name": "/diff/3000.json", "size": 300, "sha256": "c" * 64},
                "4000": {"name": "/diff/4000.json", "size": 400, "sha256": "d" * 64},
            },
            "index": {"name": "/index-v2.json", "size": 1000, "sha256": "e" * 64},
        }
        selected = app._select_fdroid_index_source(entry, 2500)
        self.assertEqual(selected["base_timestamp"], 2000)
        self.assertEqual(selected["name"], "/diff/2000.json")
        self.assertFalse(selected["is_full_index"])

    def test_fdroid_falls_back_to_full_index_when_no_usable_diff_exists(self):
        entry = {
            "diffs": {
                "3000": {"name": "/diff/3000.json", "size": app.MAX_FDROID_DIFF_BYTES + 1}
            },
            "index": {"name": "/index-v2.json", "size": 1000, "sha256": "a" * 64},
        }
        selected = app._select_fdroid_index_source(entry, 2000)
        self.assertTrue(selected["is_full_index"])
        self.assertEqual(selected["name"], "/index-v2.json")

    def test_fdroid_falls_back_to_full_index_when_saved_cursor_predates_diffs(self):
        entry = {
            "diffs": {"3000": {"name": "/diff/3000.json", "size": 100, "sha256": "a" * 64}},
            "index": {"name": "/index-v2.json", "size": 1000, "sha256": "e" * 64},
        }
        selected = app._select_fdroid_index_source(entry, 1500)
        self.assertTrue(selected["is_full_index"])

    def test_prune_old_items_handles_timezone_and_keeps_bad_legacy_dates(self):
        now = datetime.now(timezone.utc)
        state = {"seen": {
            "old": {"first_seen": (now - timedelta(days=45)).isoformat()},
            "new": {"first_seen": now.isoformat()},
            "legacy": {"first_seen": "not-a-date"},
            "pending": {
                "first_seen": (now - timedelta(days=90)).isoformat(),
                "notification_sent": False,
            },
        }}
        removed = app.prune_old_items(state, days=30)
        self.assertEqual(removed, 1)
        self.assertEqual(set(state["seen"]), {"new", "legacy", "pending"})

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

    def test_main_queues_alt_item_for_rss_before_telegram_failure(self):
        state = {
            "last_checked": "2026-12-28T00:00:00+00:00",
            "seen": {},
            "posted_ids": [],
            "fdroid_state": {},
        }
        item = {
            "id": "https://alternativeto.net/software/new-app/|New App",
            "title": "New App",
            "link": "https://alternativeto.net/software/new-app/",
            "desc": "A new app",
            "license": "Free",
            "country": "",
        }
        with patch.dict("os.environ", {"TEST_SEND": "0"}), \
             patch.object(app, "TELEGRAM_BOT_TOKEN", "test-token"), \
             patch.object(app, "TELEGRAM_CHAT_ID", "test-chat"), \
             patch.object(app, "TARGET_URL", "https://example.com/list"), \
             patch.object(app, "ensure_dirs"), \
             patch.object(app, "load_data", return_value=state), \
             patch.object(app, "fetch_html", return_value="<html></html>"), \
             patch.object(app, "parse_items", return_value=[item]), \
             patch.object(app, "fetch_page_preview_and_description", return_value=("", "")), \
             patch.object(app, "telegram_send", side_effect=RuntimeError("Telegram unavailable")), \
             patch.object(app, "FDROID_REPOS", []), \
             patch.object(app, "build_rss") as build_rss, \
             patch.object(app, "build_index"), \
             patch.object(app, "save_data"):
            app.main()

        record = state["seen"][item["id"]]
        self.assertFalse(record["notification_sent"])
        build_rss.assert_called_once_with([item], state)
        self.assertIn(item["id"], state["seen"])

    def test_pending_telegram_notification_retries_until_acknowledged(self):
        state = {
            "seen": {
                "alt-id": {
                    "title": "Queued App",
                    "link": "https://example.com/app",
                    "desc": "A description",
                    "source": "AlternativeTo",
                    "notification_sent": False,
                }
            },
            "fdroid_state": {},
        }
        posted = set()
        with patch.object(app, "TELEGRAM_BOT_TOKEN", "test-token"), \
             patch.object(app, "TELEGRAM_CHAT_ID", "test-chat"), \
             patch.object(app, "fetch_page_preview_and_description", return_value=("", "")), \
             patch.object(app, "telegram_send", side_effect=RuntimeError("temporary error")):
            self.assertEqual(app.send_pending_notifications(state, posted), 0)
        self.assertFalse(state["seen"]["alt-id"]["notification_sent"])

        with patch.object(app, "TELEGRAM_BOT_TOKEN", "test-token"), \
             patch.object(app, "TELEGRAM_CHAT_ID", "test-chat"), \
             patch.object(app, "fetch_page_preview_and_description", return_value=("", "")), \
             patch.object(app, "telegram_send") as send_message:
            self.assertEqual(app.send_pending_notifications(state, posted), 1)
        self.assertTrue(state["seen"]["alt-id"]["notification_sent"])
        self.assertIn("alt-id", posted)
        send_message.assert_called_once()

    def test_pending_telegram_notifications_have_no_per_run_item_cap(self):
        state = {
            "seen": {
                f"alt-{index}": {
                    "title": f"Queued App {index}",
                    "link": f"https://example.com/app/{index}",
                    "desc": "A description",
                    "source": "AlternativeTo",
                    "notification_sent": False,
                }
                for index in range(25)
            },
            "fdroid_state": {},
        }
        posted = set()
        with patch.object(app, "TELEGRAM_BOT_TOKEN", "test-token"), \
             patch.object(app, "TELEGRAM_CHAT_ID", "test-chat"), \
             patch.object(app, "fetch_page_preview_and_description", return_value=("", "")), \
             patch.object(app, "telegram_send") as send_message, \
             patch.object(app.time, "sleep") as sleep_mock:
            sent = app.send_pending_notifications(state, posted)

        self.assertEqual(sent, 25)
        self.assertEqual(app.TELEGRAM_SEND_INTERVAL_SECONDS, 3.1)
        self.assertEqual(sleep_mock.call_count, 24)
        sleep_mock.assert_called_with(app.TELEGRAM_SEND_INTERVAL_SECONDS)
        self.assertEqual(send_message.call_count, 25)
        self.assertTrue(all(info["notification_sent"] for info in state["seen"].values()))
        self.assertEqual(posted, set(state["seen"]))

    def test_missing_telegram_credentials_leave_notifications_pending(self):
        state = {"seen": {"queued": {"notification_sent": False, "source": "AlternativeTo"}}}
        with patch.object(app, "TELEGRAM_BOT_TOKEN", None), \
             patch.object(app, "TELEGRAM_CHAT_ID", None):
            self.assertEqual(app.send_pending_notifications(state, set()), 0)
        self.assertFalse(state["seen"]["queued"]["notification_sent"])

    def test_fdroid_process_uses_full_index_when_saved_cursor_has_no_usable_diff(self):
        repo_cfg = app.FDROID_REPOS[0]
        added_ms = 1798200000000
        entry = {
            "timestamp": added_ms + 200,
            "diffs": {
                str(added_ms + 100): {
                    "name": "/diff/newer.json",
                    "size": 100,
                    "sha256": "a" * 64,
                }
            },
            "index": {
                "name": "/index-v2.json",
                "size": 1000,
                "sha256": "b" * 64,
            },
        }
        full_index = {"packages": {
            "org.example.recovered": {
                "metadata": {
                    "added": added_ms,
                    "name": {"en-US": "Recovered App"},
                }
            }
        }}
        state = {
            "seen": {},
            "fdroid_state": {
                "fdroid": {
                    "last_added_ms": added_ms - 1,
                    "last_index_timestamp": added_ms,
                    "seen_pkgs": [],
                }
            },
        }
        with patch.object(app, "_fetch_fdroid_entry", return_value=entry), \
             patch.object(app, "_fetch_json", return_value=full_index) as fetch_json:
            new_count, sent_count = app.process_fdroid_repo(repo_cfg, state, set())
        self.assertEqual((new_count, sent_count), (1, 0))
        self.assertTrue(fetch_json.call_args.args[0].endswith("/index-v2.json"))
        self.assertEqual(fetch_json.call_args.kwargs["expected_sha256"], "b" * 64)
        self.assertIn("rss:fdroid:org.example.recovered", state["seen"])
        self.assertFalse(state["seen"]["rss:fdroid:org.example.recovered"]["notification_sent"])
        self.assertEqual(
            state["fdroid_state"]["fdroid"]["last_index_timestamp"],
            added_ms + 200,
        )

    def test_fdroid_selector_rejects_metadata_without_a_valid_sha256(self):
        entry = {
            "diffs": {"1000": {"name": "/diff.json", "size": 100}},
            "index": {"name": "/index-v2.json", "size": 1000},
        }
        with self.assertRaisesRegex(ValueError, "SHA-256-verified full index"):
            app._select_fdroid_index_source(entry, 500)

    def test_telegram_api_requires_explicit_ok_acknowledgement(self):
        good = SimpleNamespace(status_code=200, json=lambda: {"ok": True})
        rejected = SimpleNamespace(status_code=200, json=lambda: {"ok": False})
        bad_status = SimpleNamespace(status_code=503, json=lambda: {"ok": True})
        invalid_json = SimpleNamespace(status_code=200, json=lambda: (_ for _ in ()).throw(ValueError()))
        self.assertTrue(app._telegram_response_ok(good))
        self.assertFalse(app._telegram_response_ok(rejected))
        self.assertFalse(app._telegram_response_ok(bad_status))
        self.assertFalse(app._telegram_response_ok(invalid_json))

    def test_fdroid_recently_tracked_packages_are_backfilled_to_rss(self):
        repo_cfg = app.FDROID_REPOS[0]
        added_ms = 1798200000000
        entry = {
            "timestamp": added_ms + 100,
            "diffs": {str(added_ms - 10): {"name": "/diff.json", "size": 100, "sha256": "a" * 64}},
            "index": {"name": "/index-v2.json", "size": 1000, "sha256": "e" * 64},
        }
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
                    "last_index_timestamp": added_ms - 1,
                    "seen_pkgs": ["org.example.tracked"],
                }
            },
        }
        with patch.object(app, "_fetch_fdroid_entry", return_value=entry), \
             patch.object(app, "_fetch_json", return_value=diff):
            new_count, sent_count = app.process_fdroid_repo(repo_cfg, state, set())
        self.assertEqual((new_count, sent_count), (0, 0))
        record = state["seen"]["rss:fdroid:org.example.tracked"]
        self.assertEqual(record["title"], "Tracked App")
        self.assertEqual(record["source"], "F-Droid")
        self.assertTrue(record["notification_sent"])
        self.assertEqual(state["fdroid_state"]["fdroid"]["last_index_timestamp"], added_ms + 100)

    def test_fdroid_new_item_is_queued_and_telegram_delivery_is_separate(self):
        repo_cfg = app.FDROID_REPOS[0]
        added_ms = 1798200000000
        entry = {
            "timestamp": added_ms + 100,
            "diffs": {str(added_ms - 10): {"name": "/diff.json", "size": 100, "sha256": "a" * 64}},
            "index": {"name": "/index-v2.json", "size": 1000, "sha256": "e" * 64},
        }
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
                "fdroid": {
                    "last_added_ms": added_ms - 1,
                    "last_index_timestamp": added_ms - 1,
                    "seen_pkgs": [],
                }
            },
        }
        posted = set()
        with patch.object(app, "_fetch_fdroid_entry", return_value=entry), \
             patch.object(app, "_fetch_json", return_value=diff):
            new_count, sent_count = app.process_fdroid_repo(repo_cfg, state, posted)

        self.assertEqual((new_count, sent_count), (1, 0))
        record = state["seen"]["rss:fdroid:org.example.preview"]
        self.assertFalse(record["notification_sent"])
        self.assertEqual(state["fdroid_state"]["fdroid"]["last_index_timestamp"], added_ms + 100)

        with patch.object(app, "TELEGRAM_BOT_TOKEN", "test-token"), \
             patch.object(app, "TELEGRAM_CHAT_ID", "test-chat"), \
             patch.object(app, "telegram_send") as send_message:
            sent = app.send_pending_notifications(state, posted)
        self.assertEqual(sent, 1)
        self.assertTrue(record["notification_sent"])
        self.assertFalse(send_message.call_args.kwargs["disable_web_page_preview"])
        self.assertEqual(
            send_message.call_args.kwargs["reply_markup"]["inline_keyboard"][0][0]["url"],
            "https://f-droid.org/en/packages/org.example.preview/",
        )

    def test_unified_rss_includes_alternative_to_and_fdroid_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            rss_path = Path(tmp) / "feed.xml"
            alt_id = "https://alternativeto.net/software/example/|Example"
            now = datetime.now(timezone.utc).isoformat()
            state = {"seen": {
                "rss:fdroid:org.example": {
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

    def test_signed_entry_jar_checks_cms_and_pinned_certificate(self):
        payload = json.dumps({
            "timestamp": 5000,
            "index": {"name": "/index-v2.json", "sha256": "a" * 64, "size": 1000, "sha256": "e" * 64},
            "diffs": {},
        }).encode()
        manifest = (
            b"Manifest-Version: 1.0\r\n\r\n"
            + b"Name: entry.json\r\nSHA-256-Digest: "
            + base64.b64encode(hashlib.sha256(payload).digest())
            + b"\r\n\r\n"
        )
        sf = (
            b"Signature-Version: 1.0\r\nSHA-256-Digest-Manifest: "
            + base64.b64encode(hashlib.sha256(manifest).digest())
            + b"\r\n\r\n"
        )
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as jar:
            jar.writestr("entry.json", payload)
            jar.writestr("META-INF/TEST.SF", sf)
            jar.writestr("META-INF/TEST.RSA", b"signature block")
            jar.writestr("META-INF/MANIFEST.MF", manifest)
        cert_der = b"test certificate bytes"
        expected = hashlib.sha256(cert_der).hexdigest()

        def fake_openssl(args, **kwargs):
            if "pkcs7" in args:
                Path(args[args.index("-out") + 1]).write_bytes(
                    b"-----BEGIN CERTIFICATE-----\nZmFrZQ==\n-----END CERTIFICATE-----\n"
                )
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if "x509" in args:
                return SimpleNamespace(returncode=0, stdout=cert_der, stderr=b"")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch.object(app.subprocess, "run", side_effect=fake_openssl):
            parsed = app._verify_signed_entry_jar(buffer.getvalue(), expected)
        self.assertEqual(parsed["timestamp"], 5000)

        with patch.object(app.subprocess, "run", side_effect=fake_openssl):
            with self.assertRaisesRegex(ValueError, "fingerprint mismatch"):
                app._verify_signed_entry_jar(buffer.getvalue(), "0" * 64)

    def test_signed_entry_jar_rejects_tampered_manifest_digest(self):
        payload = b'{"timestamp":1,"index":{}}'
        manifest = (
            b"Manifest-Version: 1.0\r\n\r\n"
            + b"Name: entry.json\r\nSHA-256-Digest: "
            + base64.b64encode(hashlib.sha256(payload).digest())
            + b"\r\n\r\n"
        )
        sf = b"Signature-Version: 1.0\r\nSHA-256-Digest-Manifest: invalid\r\n\r\n"
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as jar:
            jar.writestr("entry.json", payload)
            jar.writestr("META-INF/TEST.SF", sf)
            jar.writestr("META-INF/TEST.RSA", b"signature block")
            jar.writestr("META-INF/MANIFEST.MF", manifest)
        with self.assertRaisesRegex(ValueError, "manifest digest"):
            app._verify_signed_entry_jar(buffer.getvalue(), "0" * 64)

    def test_telegram_send_raises_when_api_returns_ok_false(self):
        rejected = SimpleNamespace(
            status_code=200,
            text='{"ok":false,"description":"bot was blocked"}',
            json=lambda: {"ok": False},
            raise_for_status=lambda: None,
        )
        session = SimpleNamespace(post=lambda *args, **kwargs: rejected)
        with patch.object(app, "TELEGRAM_BOT_TOKEN", "test-token"), \
             patch.object(app, "TELEGRAM_CHAT_ID", "test-chat"), \
             patch.object(app.requests, "Session", return_value=session):
            with self.assertRaisesRegex(RuntimeError, "was not accepted"):
                app.telegram_send("hello")

    def test_telegram_message_escapes_untrusted_html(self):
        msg = app.format_telegram_message(
            "A < B", "https://example.com/?a=1&b=2", "<script>x</script>"
        )
        self.assertNotIn("<script>", msg)
        self.assertIn("&lt;script&gt;", msg)
        self.assertIn("&amp;", msg)


if __name__ == "__main__":
    unittest.main()
