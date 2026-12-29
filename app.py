import os
import re
import sqlite3
import json
import hashlib
import hmac
import base64
import io
import subprocess
import shutil
import tempfile
import time
import zipfile
from datetime import datetime, timezone, timedelta
from html import escape
from pathlib import Path
from urllib.parse import urljoin

from curl_cffi import CurlMime, requests
from dotenv import load_dotenv
from feedgen.feed import FeedGenerator
from selectolax.lexbor import LexborHTMLParser

load_dotenv()

TARGET_URL = os.getenv(
    "TARGET_URL",
    "https://alternativeto.net/browse/all/?license=free&platform=android&sort=addeddate",
)
BASE_URL = os.getenv("BASE_URL", "https://alternativeto.net")
RSS_TITLE = os.getenv("RSS_TITLE", "AlternativeTo Android Free Apps")
RSS_LINK = os.getenv("RSS_LINK", TARGET_URL)
RSS_DESCRIPTION = os.getenv(
    "RSS_DESCRIPTION", "Newly added free Android apps from AlternativeTo"
)
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
TELEGRAM_SEND_INTERVAL_SECONDS = 3.1

ROOT = Path(__file__).resolve().parent
DIST_DIR = ROOT / "dist"
DB_PATH = ROOT / "watcher.db"
JSON_PATH = ROOT / "watcher.json"
RSS_PATH = DIST_DIR / "feed.xml"
INDEX_PATH = DIST_DIR / "index.html"


def ensure_dirs() -> None:
    DIST_DIR.mkdir(parents=True, exist_ok=True)


def load_data() -> dict:
    """Loads state from JSON, migrating from SQLite if JSON doesn't exist but SQLite does."""
    state = {
        "last_checked": None,
        "seen": {},
        "posted_ids": [],
        "fdroid_state": {},
    }

    # 1. If JSON already exists, load from it
    if JSON_PATH.exists():
        try:
            with open(JSON_PATH, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                state["last_checked"] = loaded.get("last_checked")
                state["seen"] = loaded.get("seen", {})
                state["posted_ids"] = loaded.get("posted_ids", [])
                state["fdroid_state"] = loaded.get("fdroid_state", {})
                return state
        except Exception as e:
            print(f"Error loading JSON, falling back: {e}")

    # 2. If JSON does not exist but SQLite DB does, migrate the data
    if DB_PATH.exists():
        print("Migrating existing data from SQLite watcher.db to JSON...")
        try:
            conn = sqlite3.connect(DB_PATH)
            # Check if seen table exists
            cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='seen'")
            if cur.fetchone():
                cur = conn.execute("SELECT item_id, title, link, first_seen FROM seen")
                for row in cur.fetchall():
                    item_id, title, link, first_seen = row
                    state["seen"][item_id] = {
                        "title": title,
                        "link": link,
                        "first_seen": first_seen or datetime.now(timezone.utc).isoformat()
                    }
                conn.close()
                state["last_checked"] = datetime.now(timezone.utc).isoformat()

                # Save the migrated data immediately
                save_data(state)
                print(f"Successfully migrated {len(state['seen'])} items from SQLite to JSON.")

                # Rename the database for safety
                try:
                    DB_PATH.rename(DB_PATH.with_suffix(".db.bak"))
                    print("Renamed watcher.db to watcher.db.bak to prevent future migrations.")
                except Exception as e:
                    print(f"Could not rename watcher.db: {e}")
            else:
                conn.close()
        except Exception as e:
            print(f"Error during migration from SQLite: {e}")

    return state



def save_data(state: dict) -> None:
    """Atomically persist watcher state; fail the run rather than deploy stale state."""
    temp_path = JSON_PATH.with_suffix(".json.tmp")
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, JSON_PATH)
    except Exception:
        try:
            temp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def prune_old_items(state: dict, days: int = 30) -> int:
    """Prune old records while comparing timezone-aware dates safely."""
    now = datetime.now(timezone.utc)
    limit_date = now - timedelta(days=days)
    initial_count = len(state["seen"])
    kept = {}
    for item_id, info in state["seen"].items():
        raw = info.get("first_seen", "")
        try:
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            if parsed >= limit_date or info.get("notification_sent") is False:
                kept[item_id] = info
        except (TypeError, ValueError):
            kept[item_id] = info
    state["seen"] = kept
    pruned_count = initial_count - len(kept)
    if pruned_count:
        print(f"Pruned {pruned_count} items older than {days} days from state.")
    return pruned_count

def fetch_html(url: str) -> str:
     for profile in ("chrome", "firefox"):
         try:
             session = requests.Session()
             resp = session.get(url, impersonate=profile, timeout=30)
             if resp.status_code == 200 and resp.text:
                 return resp.text
             print(f"Direct fetch ({profile}) returned status {resp.status_code}")
         except Exception as e:
             print(f"Direct fetch ({profile}) failed: {e}")
     jina_url = f"https://r.jina.ai/{url}"
     session = requests.Session()
     resp = session.get(
         jina_url, headers={"X-Return-Format": "html"}, timeout=45)
     resp.raise_for_status()
     return resp.text


def make_id(link: str, title: str) -> str:
    return re.sub(r"\s+", " ", f"{link}|{title}").strip()


def _pick_text(val) -> str:
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, dict):
        for key in ("name", "title", "label", "text", "value"):
            v = val.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
    if isinstance(val, list):
        parts = [_pick_text(item) for item in val]
        parts = [p for p in parts if p]
        if parts:
            return ", ".join(dict.fromkeys(parts))
    return ""


def _extract_next_data_meta(
    parser: LexborHTMLParser,
) -> tuple[dict[str, tuple[str, str]], dict[str, tuple[str, str]]]:
    by_url_name: dict[str, tuple[str, str]] = {}
    by_name: dict[str, tuple[str, str]] = {}

    script = parser.css_first("script#__NEXT_DATA__")
    if not script:
        return by_url_name, by_name

    raw = script.text(strip=True)
    if not raw:
        return by_url_name, by_name

    try:
        data = json.loads(raw)
    except Exception:
        return by_url_name, by_name

    def walk(node) -> None:
        if isinstance(node, dict):
            url_name = _pick_text(node.get("urlName"))
            name = _pick_text(node.get("name"))
            if url_name or name:
                cost = _pick_text(node.get("licenseCost"))
                model = _pick_text(node.get("licenseModel"))
                lic_fallback = _pick_text(node.get("license"))
                lic_parts = []
                for part in (cost, model):
                    if part and part.lower() not in [p.lower() for p in lic_parts]:
                        lic_parts.append(part)
                license_val = " / ".join(lic_parts) if lic_parts else lic_fallback

                country_val = (
                    _pick_text(node.get("origin"))
                    or _pick_text(node.get("countries"))
                    or _pick_text(node.get("country"))
                )

                if license_val or country_val:
                    meta = (license_val, country_val)
                    if url_name:
                        by_url_name.setdefault(url_name.lower(), meta)
                    if name:
                        by_name.setdefault(name.lower(), meta)

            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    return by_url_name, by_name


def _extract_url_name(href: str, link: str) -> str:
    path = (href or link).split("?", 1)[0].strip("/")
    if not path:
        return ""
    parts = path.split("/")
    if "software" in parts:
        idx = parts.index("software")
        if idx + 1 < len(parts):
            return parts[idx + 1]
    return parts[-1]


def _extract_license_from_card(card) -> str:
    keywords = ("Open Source", "Freemium", "Commercial", "Free", "Paid", "Pro")
    for sel in (
        "[class*='license']",
        "[class*='cost']",
        "[data-testid*='license']",
        "[data-testid*='cost']",
    ):
        for node in card.css(sel):
            txt = re.sub(r"\s+", " ", node.text(strip=True)).strip()
            if txt:
                cleaned = re.sub(r"(?i)^cost\s*/?\s*license\s*:?\s*", "", txt).strip()
                if cleaned:
                    return cleaned

    for node in card.css("span, div, li, a, strong, b"):
        txt = re.sub(r"\s+", " ", node.text(strip=True)).strip()
        if not txt or len(txt) > 60:
            continue
        m = re.search(r"(?i)(?:cost\s*/?\s*license|license|cost)\s*:?\s*(.+)", txt)
        if m:
            val = m.group(1).strip()
            if val:
                return val
        for kw in keywords:
            if re.fullmatch(rf"(?i){re.escape(kw)}", txt):
                return kw

    full_text = re.sub(r"\s+", " ", card.text(separator=" ", strip=True))
    found = []
    for kw in keywords:
        if re.search(rf"(?i)\b{re.escape(kw)}\b", full_text):
            found.append(kw)
    return " / ".join(found)


def _extract_country_from_card(card) -> str:
    for img in card.css('img[alt$="flag"], img[alt$="Flag"], img[src*="flag"]'):
        parent_txt = ""
        if img.parent:
            parent_txt = re.sub(r"\s+", " ", img.parent.text(strip=True)).strip()
            parent_txt = re.sub(r"(?i)^origin\s*:?\s*", "", parent_txt).strip()
        if parent_txt and parent_txt.lower() not in ("flag", "origin"):
            return parent_txt
        alt = (img.attributes.get("alt") or "").strip()
        if alt:
            cleaned_alt = re.sub(r"(?i)\s*flag$", "", alt).strip()
            if cleaned_alt:
                return cleaned_alt

    for node in card.css("span, div, li, p"):
        txt = re.sub(r"\s+", " ", node.text(strip=True)).strip()
        if not txt or len(txt) > 80:
            continue
        m = re.search(r"(?i)^origin\s*:?\s*(.+)$", txt)
        if m:
            val = m.group(1).strip()
            if val:
                return val
    return ""


def is_free_license(license_val: str) -> bool:
    text = re.sub(r"\s+", " ", (license_val or "")).strip().lower()
    if not text:
        return False
    # Handle concatenated AlternativeTo card text like "FreeProprietaryOrigin..."
    if re.search(r"(freemium|paid|commercial|trial|subscription|pay\s*once|usage-based)", text):
        return False
    return text.startswith("free")


def parse_items(html: str):
    parser = LexborHTMLParser(html)
    next_by_url, next_by_name = _extract_next_data_meta(parser)
    items = []

    selectors = ["article", ".item", ".app", ".browse__item", ".gridItem"]
    for selector in selectors:
        for card in parser.css(selector):
            a = card.css_first("a[href]")
            title_node = card.css_first("h2, h3, .title, .browse__item-title")
            if not a or not title_node:
                continue

            title = title_node.text(strip=True)
            href = a.attributes.get("href", "")
            link = urljoin(BASE_URL, href)
            if not title or not link:
                continue

            desc_node = card.css_first("p, .description, .browse__item-description")
            desc = desc_node.text(strip=True) if desc_node else ""

            url_name = _extract_url_name(href, link)
            meta = (
                next_by_url.get(url_name.lower())
                or next_by_name.get(title.lower())
                or ("", "")
            )
            license_val = meta[0] or _extract_license_from_card(card)
            country_val = meta[1] or _extract_country_from_card(card)

            # အညွှန်းစာတိုတွေကို သန့်ရှင်းအောင်လုပ်မယ်
            items.append(
                {
                    "id": make_id(link, title),
                    "title": title,
                    "link": link,
                    "desc": desc,
                    "license": license_val,
                    "country": country_val,
                }
            )

    uniq = {}
    for item in items:
        uniq[item["id"]] = item
    return list(uniq.values())



def build_rss(items: list[dict], state: dict) -> None:
    """Publish one unified feed using recent AlternativeTo and F-Droid state."""
    for item in items:
        info = state["seen"].get(item["id"])
        if info is None:
            continue
        info.update({
            "title": item["title"],
            "link": item["link"],
            "desc": item.get("desc", ""),
            "source": "AlternativeTo",
        })

    for info in state.get("seen", {}).values():
        # Legacy seen records were all AlternativeTo items before multi-source RSS existed.
        info.setdefault("source", "AlternativeTo")

    entries = [
        (item_id, info)
        for item_id, info in state.get("seen", {}).items()
        if info.get("title") and info.get("link")
    ]
    entries.sort(
        key=lambda pair: pair[1].get("published") or pair[1].get("first_seen") or "",
        reverse=True,
    )

    fg = FeedGenerator()
    fg.title(RSS_TITLE)
    fg.link(href=RSS_LINK, rel="self")
    fg.link(href=BASE_URL, rel="alternate")
    fg.description(RSS_DESCRIPTION)
    fg.language("en")
    fg.id(RSS_LINK)
    fg.lastBuildDate(datetime.now(timezone.utc))

    for item_id, item in entries[:100]:
        fe = fg.add_entry()
        fe.id(item_id)
        fe.title(item["title"])
        fe.link(href=item["link"])
        desc = (item.get("desc") or "").strip()
        source = item.get("source")
        if source:
            desc = "\n\n".join(part for part in (desc, f"Source: {source}") if part)
        if desc:
            fe.description(desc)
        raw_date = item.get("published") or item.get("first_seen")
        try:
            pub_date = datetime.fromisoformat(str(raw_date).replace("Z", "+00:00"))
            if pub_date.tzinfo is None:
                pub_date = pub_date.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            pub_date = datetime.now(timezone.utc)
        fe.pubDate(pub_date)

    fg.rss_file(str(RSS_PATH), pretty=True)


def build_index(new_count: int, total_count: int) -> None:
    rss_url = "./feed.xml"
    safe_title = escape(RSS_TITLE)
    safe_description = escape(RSS_DESCRIPTION)
    html = f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>{safe_title}</title>
    <style>
      body {{ font-family: system-ui, sans-serif; max-width: 720px; margin: 40px auto; padding: 0 16px; line-height: 1.6; }}
      code, a {{ word-break: break-word; }}
      .card {{ padding: 16px; border: 1px solid #ddd; border-radius: 12px; }}
    </style>
  </head>
  <body>
    <div class="card">
      <h1>{safe_title}</h1>
      <p>{safe_description}</p>
      <p>စုစုပေါင်း item: <strong>{total_count}</strong></p>
      <p>အသစ်တွေ့: <strong>{new_count}</strong></p>
      <p><a href="{rss_url}">RSS feed ကိုဖွင့်မယ်</a></p>
    </div>
  </body>
</html>
"""
    INDEX_PATH.write_text(html, encoding="utf-8")

def extract_og_image(html: str, page_url: str) -> str:
    parser = LexborHTMLParser(html)
    selectors = (
        'meta[property="og:image"]',
        'meta[property="og:image:secure_url"]',
        'meta[name="og:image"]',
        'meta[name="twitter:image"]',
        'meta[property="twitter:image"]',
        'meta[name="twitter:image:src"]',
    )
    for sel in selectors:
        node = parser.css_first(sel)
        if not node:
            continue
        content = (node.attributes.get("content") or "").strip()
        if content and not content.startswith("data:"):
            return urljoin(page_url, content)
    return ""


def extract_meta_description(html: str) -> str:
    parser = LexborHTMLParser(html)
    selectors = (
        'meta[property="og:description"]',
        'meta[name="description"]',
        'meta[name="twitter:description"]',
        'meta[property="twitter:description"]',
    )
    for sel in selectors:
        node = parser.css_first(sel)
        if not node:
            continue
        content = re.sub(r"\s+", " ", (node.attributes.get("content") or "")).strip()
        if content:
            return content
    return ""


def fetch_page_preview_and_description(page_url: str) -> tuple[str, str]:
    try:
        html = fetch_html(page_url)
        return extract_og_image(html, page_url), extract_meta_description(html)
    except Exception as e:
        print(f"Failed to fetch preview details for {page_url}: {e}")
        return "", ""


def fetch_preview_image_url(page_url: str) -> str:
    photo_url, _ = fetch_page_preview_and_description(page_url)
    return photo_url


def format_telegram_message(title: str, link: str, desc: str = "", max_len: int = 1000) -> str:
    clean_title = re.sub(r"\s+", " ", (title or "")).strip()
    clean_desc = re.sub(r"\s+", " ", (desc or "")).strip()
    header = f'<b><a href="{escape(link, quote=True)}">{escape(clean_title)}</a></b>'

    if not clean_desc:
        return header

    available = max_len - len(clean_title) - 2
    if available <= 1:
        return header

    if len(clean_desc) > available:
        trimmed = clean_desc[: available - 1].rstrip()
        if " " in trimmed:
            trimmed = trimmed.rsplit(" ", 1)[0].rstrip(" ,.;:-")
        clean_desc = f"{trimmed}…"

    return f"{header}\n\n<blockquote expandable>{escape(clean_desc, quote=False)}</blockquote>"


def download_image_bytes(image_url: str) -> tuple[bytes | None, str, str]:
    max_bytes = 10 * 1024 * 1024  # Telegram sendPhoto limit
    for profile in ("chrome", "firefox"):
        try:
            session = requests.Session()
            resp = session.get(image_url, impersonate=profile, timeout=30)
            if resp.status_code != 200 or not resp.content:
                print(f"Image download ({profile}) returned status {resp.status_code}")
                continue
            if len(resp.content) > max_bytes:
                print(f"Image exceeds 10 MB Telegram limit ({len(resp.content)} bytes)")
                return None, "", ""
            raw_ct = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            if not raw_ct.startswith("image/"):
                raw_ct = "image/jpeg"
            ext_map = {
                "image/png": ".png",
                "image/webp": ".webp",
                "image/jpeg": ".jpg",
                "image/jpg": ".jpg",
            }
            ext = ext_map.get(raw_ct, ".jpg")
            return resp.content, raw_ct, f"preview{ext}"
        except Exception as e:
            print(f"Image download ({profile}) failed: {e}")
    return None, "", ""


def build_direct_link_markup(link: str) -> dict:
    return {
        "inline_keyboard": [
            [{"text": "Direct Link", "url": link}]
        ]
    }


def _telegram_response_ok(resp) -> bool:
    if resp.status_code != 200:
        return False
    try:
        payload = resp.json()
    except Exception:
        return False
    return isinstance(payload, dict) and payload.get("ok") is True


def telegram_send_photo(photo_url: str, caption: str, reply_markup: dict | None = None) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    session = requests.Session()

    # 1. Try letting Telegram fetch the image URL directly
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "photo": photo_url,
        "caption": caption,
        "parse_mode": "HTML",
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    resp = session.post(url, json=payload, timeout=30)
    if _telegram_response_ok(resp):
        return
    print(f"sendPhoto by URL was not accepted ({resp.status_code}): {resp.text}")

    # 2. Fallback: download via curl_cffi and upload using CurlMime
    img_bytes, content_type, filename = download_image_bytes(photo_url)
    if not img_bytes:
        raise RuntimeError(f"Could not send photo by URL ({resp.status_code}) or download image bytes")

    mp = CurlMime()
    try:
        mp.addpart(
            name="photo",
            content_type=content_type,
            filename=filename,
            data=img_bytes,
        )
        form_data = {
            "chat_id": str(TELEGRAM_CHAT_ID),
            "caption": caption,
            "parse_mode": "HTML",
        }
        if reply_markup:
            form_data["reply_markup"] = json.dumps(reply_markup)
        upload_resp = session.post(url, data=form_data, multipart=mp, timeout=30)
        upload_resp.raise_for_status()
        if not _telegram_response_ok(upload_resp):
            raise RuntimeError(f"Telegram sendPhoto upload was not accepted: {upload_resp.text}")
    finally:
        mp.close()


def telegram_send(
    text: str,
    reply_markup: dict | None = None,
    disable_web_page_preview: bool = False,
) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": disable_web_page_preview,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    session = requests.Session()
    resp = session.post(url, json=payload, timeout=30)
    resp.raise_for_status()
    if not _telegram_response_ok(resp):
        raise RuntimeError(f"Telegram sendMessage was not accepted: {resp.text}")



FDROID_REPOS = [
    {
        "key": "fdroid",
        "label": "F-Droid",
        "entry_jar_url": "https://f-droid.org/repo/entry.jar",
        "entry_fingerprint": "43238d512c1e5eb2d6569f4a3afbf5523418b82e0a3ed1552770abb9a9c9ccab",
        "repo_base": "https://f-droid.org/repo",
        "page_url_template": "https://f-droid.org/en/packages/{pkg}/",
    },
    {
        "key": "izzyondroid",
        "label": "IzzyOnDroid",
        "entry_jar_url": "https://apt.izzysoft.de/fdroid/repo/entry.jar",
        "entry_fingerprint": "3bf0d6abfeae2f401707b6d966be743bf0eee49c2561b9ba39073711f628937a",
        "repo_base": "https://apt.izzysoft.de/fdroid/repo",
        "page_url_template": "https://apt.izzysoft.de/fdroid/index/apk/{pkg}",
    },
]

MAX_FDROID_ENTRY_JAR_BYTES = 1_000_000
MAX_FDROID_DIFF_BYTES = 15_000_000
MAX_FDROID_INDEX_BYTES = 150_000_000


def _pick_localized(val) -> str:
    if isinstance(val, dict):
        if isinstance(val.get("en-US"), str) and val.get("en-US").strip():
            return val["en-US"].strip()
        for k, v in val.items():
            if k.startswith("en") and isinstance(v, str) and v.strip():
                return v.strip()
        for v in val.values():
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""
    return val.strip() if isinstance(val, str) else ""



def _fetch_json(
    url: str,
    timeout: int = 25,
    expected_sha256: str | None = None,
    max_bytes: int | None = None,
) -> dict:
    session = requests.Session()
    resp = session.get(url, timeout=timeout)
    resp.raise_for_status()
    if max_bytes is not None and len(resp.content) > max_bytes:
        raise ValueError(f"Response exceeds {max_bytes} byte limit: {url}")
    if expected_sha256:
        expected = str(expected_sha256).lower().removeprefix("sha256:")
        actual = hashlib.sha256(resp.content).hexdigest()
        if actual != expected:
            raise ValueError(f"SHA-256 mismatch for {url}")
    return resp.json()


def _manifest_sections(raw: bytes) -> list[dict[str, str]]:
    """Parse JAR manifest sections, including RFC-style continuation lines."""
    text = raw.decode("utf-8")
    unfolded = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line.startswith(" ") and unfolded:
            unfolded[-1] += line[1:]
        else:
            unfolded.append(line)

    sections = []
    current = {}
    for line in unfolded:
        if not line:
            if current:
                sections.append(current)
                current = {}
            continue
        if ": " in line:
            key, value = line.split(": ", 1)
            current[key] = value
    if current:
        sections.append(current)
    return sections


def _verify_signed_entry_jar(jar_bytes: bytes, expected_fingerprint: str) -> dict:
    """Verify the JAR CMS signature, pinned certificate, and signed manifest digest chain."""
    with zipfile.ZipFile(io.BytesIO(jar_bytes)) as jar:
        names = jar.namelist()
        signature_blocks = [
            name for name in names
            if re.fullmatch(r"META-INF/[^/]+\.(?:RSA|DSA|EC)", name, re.IGNORECASE)
        ]
        signature_files = [
            name for name in names
            if re.fullmatch(r"META-INF/[^/]+\.SF", name, re.IGNORECASE)
        ]
        payload_files = [
            name for name in names
            if not name.upper().startswith("META-INF/") and not name.endswith("/")
        ]
        if len(signature_blocks) != 1 or len(signature_files) != 1:
            raise ValueError("entry.jar must contain exactly one JAR signer")
        if len(payload_files) != 1:
            raise ValueError("entry.jar must contain exactly one signed payload")
        if Path(signature_blocks[0]).stem.lower() != Path(signature_files[0]).stem.lower():
            raise ValueError("entry.jar signature block and signature file do not match")
        if "META-INF/MANIFEST.MF" not in names:
            raise ValueError("entry.jar is missing its manifest")

        signature_bytes = jar.read(signature_blocks[0])
        signature_file_bytes = jar.read(signature_files[0])
        manifest_bytes = jar.read("META-INF/MANIFEST.MF")
        payload_name = payload_files[0]
        payload_bytes = jar.read(payload_name)

    sf_sections = _manifest_sections(signature_file_bytes)
    manifest_sections = _manifest_sections(manifest_bytes)
    if not sf_sections or not manifest_sections:
        raise ValueError("entry.jar has an invalid manifest structure")

    expected_manifest_digest = sf_sections[0].get("SHA-256-Digest-Manifest")
    actual_manifest_digest = base64.b64encode(
        hashlib.sha256(manifest_bytes).digest()
    ).decode("ascii")
    if not expected_manifest_digest or not hmac.compare_digest(
        expected_manifest_digest, actual_manifest_digest
    ):
        raise ValueError("entry.jar signed manifest digest does not match")

    payload_sections = [
        section for section in manifest_sections
        if section.get("Name") == payload_name
    ]
    if len(payload_sections) != 1:
        raise ValueError("entry.jar manifest does not uniquely describe its payload")
    expected_payload_digest = payload_sections[0].get("SHA-256-Digest")
    actual_payload_digest = base64.b64encode(
        hashlib.sha256(payload_bytes).digest()
    ).decode("ascii")
    if not expected_payload_digest or not hmac.compare_digest(
        expected_payload_digest, actual_payload_digest
    ):
        raise ValueError("entry.jar payload digest does not match its signed manifest")

    openssl = shutil.which("openssl")
    if not openssl:
        raise RuntimeError("OpenSSL is required to verify F-Droid repository signatures")

    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        block_path = root / "entry.RSA"
        sf_path = root / "entry.SF"
        verified_path = root / "verified.sf"
        cert_path = root / "signer.pem"
        block_path.write_bytes(signature_bytes)
        sf_path.write_bytes(signature_file_bytes)

        cms_result = subprocess.run(
            [
                openssl, "cms", "-verify", "-binary", "-inform", "DER",
                "-in", str(block_path), "-content", str(sf_path),
                "-noverify", "-out", str(verified_path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if cms_result.returncode != 0:
            raise ValueError(
                "entry.jar CMS signature is invalid: "
                + (cms_result.stderr or cms_result.stdout).strip()[:500]
            )

        cert_result = subprocess.run(
            [
                openssl, "pkcs7", "-inform", "DER", "-in", str(block_path),
                "-print_certs", "-out", str(cert_path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if cert_result.returncode != 0:
            raise ValueError("Could not extract the entry.jar signer certificate")
        cert_pem = cert_path.read_bytes()
        if cert_pem.count(b"-----BEGIN CERTIFICATE-----") != 1:
            raise ValueError("entry.jar must have exactly one signer certificate")

        der_result = subprocess.run(
            [
                openssl, "x509", "-in", str(cert_path), "-outform", "DER",
            ],
            capture_output=True,
            timeout=30,
        )
        if der_result.returncode != 0 or not der_result.stdout:
            raise ValueError("Could not decode the entry.jar signer certificate")
        actual_fingerprint = hashlib.sha256(der_result.stdout).hexdigest()
        expected = re.sub(r"[^0-9a-f]", "", expected_fingerprint.lower())
        if not expected or not hmac.compare_digest(
            actual_fingerprint, expected
        ):
            raise ValueError("Repository signing fingerprint mismatch")

    data = json.loads(payload_bytes.decode("utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("index"), dict):
        raise ValueError("Signed entry.json has an unexpected structure")
    return data


def _fetch_fdroid_entry(repo_cfg: dict) -> dict:
    response = requests.Session().get(repo_cfg["entry_jar_url"], timeout=20)
    response.raise_for_status()
    if len(response.content) > MAX_FDROID_ENTRY_JAR_BYTES:
        raise ValueError("F-Droid entry.jar exceeds the allowed size")
    return _verify_signed_entry_jar(
        response.content, repo_cfg["entry_fingerprint"]
    )


def _select_fdroid_index_source(entry: dict, saved_timestamp: int | None) -> dict:
    """Select the closest available diff after the saved cursor, or use the full index."""
    diffs = entry.get("diffs") or {}
    parsed_diffs = []
    for raw_timestamp, info in diffs.items():
        try:
            timestamp = int(raw_timestamp)
        except (TypeError, ValueError):
            continue
        if isinstance(info, dict):
            parsed_diffs.append((timestamp, info))

    if saved_timestamp is None:
        eligible = parsed_diffs
    else:
        eligible = [
            (timestamp, info) for timestamp, info in parsed_diffs
            if timestamp <= saved_timestamp
        ]

    if eligible:
        base_timestamp, diff_info = max(eligible, key=lambda pair: pair[0])
        size = int(diff_info.get("size") or 0)
        digest = str(diff_info.get("sha256") or "").lower().removeprefix("sha256:")
        if (
            diff_info.get("name")
            and 0 < size <= MAX_FDROID_DIFF_BYTES
            and re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            return {
                "name": diff_info["name"],
                "sha256": digest,
                "size": size,
                "base_timestamp": base_timestamp,
                "is_full_index": False,
            }

    index_info = entry.get("index") or {}
    index_size = int(index_info.get("size") or 0)
    index_digest = str(index_info.get("sha256") or "").lower().removeprefix("sha256:")
    if (
        not index_info.get("name")
        or not 0 < index_size <= MAX_FDROID_INDEX_BYTES
        or not re.fullmatch(r"[0-9a-f]{64}", index_digest)
    ):
        raise ValueError("No usable signed F-Droid diff or SHA-256-verified full index is available")
    return {
        "name": index_info["name"],
        "sha256": index_digest,
        "size": index_size,
        "base_timestamp": None,
        "is_full_index": True,
    }


def _store_fdroid_rss_item(
    state: dict,
    key: str,
    label: str,
    pkg: str,
    meta: dict,
    added_ms: int,
    notification_sent: bool = True,
) -> None:
    title = _pick_localized(meta.get("name")) or pkg
    summary = _pick_localized(meta.get("summary"))
    description = _pick_localized(meta.get("description"))
    desc = summary or re.sub(r"<[^>]+>", " ", description)
    desc = re.sub(r"\s+", " ", desc).strip()
    published = datetime.fromtimestamp(added_ms / 1000, timezone.utc).isoformat()
    link = next(
        (cfg["page_url_template"].format(pkg=pkg)
         for cfg in FDROID_REPOS if cfg["key"] == key),
        f"https://f-droid.org/packages/{pkg}/",
    )
    item_id = f"rss:{key}:{pkg}"
    record = state["seen"].setdefault(item_id, {})
    record.update({
        "title": title,
        "link": link,
        "desc": desc,
        "source": label,
        "first_seen": published,
        "published": published,
    })
    record.setdefault("notification_sent", notification_sent)


def process_fdroid_repo(
    repo_cfg: dict, state: dict, posted_set: set[str]
) -> tuple[int, int]:
    """Ingest new app additions from a verified diff, falling back to the full index."""
    key = repo_cfg["key"]
    label = repo_cfg["label"]
    fd_state = state.setdefault("fdroid_state", {})
    repo_state = fd_state.setdefault(
        key, {"last_added_ms": None, "last_index_timestamp": None, "seen_pkgs": []}
    )
    raw_last_added = repo_state.get("last_added_ms")
    last_added_ms = int(raw_last_added) if raw_last_added is not None else None
    raw_index_timestamp = repo_state.get("last_index_timestamp")
    saved_index_timestamp = (
        int(raw_index_timestamp)
        if raw_index_timestamp is not None
        else last_added_ms
    )
    seen_pkgs = set(repo_state.get("seen_pkgs", []))

    try:
        entry = _fetch_fdroid_entry(repo_cfg)
        index_timestamp = int(entry["timestamp"])
        source = _select_fdroid_index_source(entry, saved_index_timestamp)
        source_url = (
            f"{repo_cfg['repo_base'].rstrip('/')}/"
            f"{source['name'].lstrip('/')}"
        )
        data = _fetch_json(
            source_url,
            timeout=60 if source["is_full_index"] else 30,
            expected_sha256=source.get("sha256"),
            max_bytes=(
                MAX_FDROID_INDEX_BYTES
                if source["is_full_index"]
                else MAX_FDROID_DIFF_BYTES
            ),
        )
    except Exception as e:
        print(f"[{label}] Failed to fetch or verify repository index: {e}")
        return 0, 0

    packages = data.get("packages") or {}
    if not isinstance(packages, dict):
        print(f"[{label}] Repository index contains an invalid packages section.")
        return 0, 0

    # On a first run, avoid alerting for existing apps. If a full index is needed,
    # use a 30-day baseline rather than enqueueing the entire historical catalogue.
    if last_added_ms is None:
        baseline = (
            source["base_timestamp"]
            if source["base_timestamp"] is not None
            else index_timestamp - 30 * 24 * 60 * 60 * 1000
        )
    else:
        baseline = last_added_ms

    candidates = []
    max_added_seen = last_added_ms or 0
    for pkg, pdata in packages.items():
        if not isinstance(pdata, dict):
            continue
        meta = pdata.get("metadata") or {}
        if not isinstance(meta, dict):
            continue
        added = meta.get("added")
        if not isinstance(added, (int, float)):
            continue
        added_ms = int(added)
        max_added_seen = max(max_added_seen, added_ms)
        if added_ms <= baseline:
            continue
        candidates.append((added_ms, pkg, meta))

    candidates.sort(key=lambda item: (item[0], item[1]))
    new_count = 0
    for added_ms, pkg, meta in candidates:
        item_id = f"rss:{key}:{pkg}"
        already_tracked = (
            pkg in seen_pkgs
            or f"{key}:{pkg}" in posted_set
            or item_id in state["seen"]
        )
        should_notify = last_added_ms is not None and not already_tracked
        _store_fdroid_rss_item(
            state,
            key,
            label,
            pkg,
            meta,
            added_ms,
            notification_sent=not should_notify,
        )
        seen_pkgs.add(pkg)
        posted_set.add(f"{key}:{pkg}")
        if should_notify:
            new_count += 1

    # The repository cursor advances after the signed index/diff is ingested.
    # Failed Telegram sends remain durable pending records in state["seen"].
    repo_state["last_added_ms"] = max_added_seen if max_added_seen > 0 else last_added_ms
    repo_state["last_index_timestamp"] = index_timestamp
    repo_state["seen_pkgs"] = sorted(seen_pkgs)[-5000:]

    print(
        f"[{label}] {'full index' if source['is_full_index'] else 'diff'} "
        f"at {index_timestamp}: {len(candidates)} additions, {new_count} new."
    )
    return new_count, 0


def send_pending_notifications(
    state: dict,
    posted_set: set[str],
) -> int:
    """Deliver queued alerts independently of RSS ingestion and retain failures."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        pending = sum(
            1 for info in state.get("seen", {}).values()
            if info.get("notification_sent") is False
        )
        if pending:
            print(f"Telegram is not configured; {pending} notifications remain pending.")
        return 0

    sent_count = 0
    pending = [
        (item_id, info)
        for item_id, info in state.get("seen", {}).items()
        if info.get("notification_sent") is False
    ]
    for index, (item_id, info) in enumerate(pending):
        if index:
            time.sleep(TELEGRAM_SEND_INTERVAL_SECONDS)

        source = info.get("source", "AlternativeTo")
        title = info.get("title") or "New Android app"
        link = info.get("link") or BASE_URL
        desc = info.get("desc") or ""
        try:
            reply_markup = build_direct_link_markup(link)
            if source == "AlternativeTo":
                photo_url, page_desc = fetch_page_preview_and_description(link)
                if page_desc and (
                    not desc or desc.endswith(("...", "…")) or len(page_desc) > len(desc)
                ):
                    desc = page_desc
                message = format_telegram_message(title, link, desc)
                if photo_url:
                    try:
                        telegram_send_photo(photo_url, message, reply_markup=reply_markup)
                    except Exception as e:
                        print(f"sendPhoto failed for {title} ({e}); falling back to sendMessage")
                        telegram_send(message, reply_markup=reply_markup)
                else:
                    telegram_send(message, reply_markup=reply_markup)
            elif source in ("F-Droid", "IzzyOnDroid"):
                message = (
                    f"{format_telegram_message(title, link, desc)}"
                    f"\n\n<i>{escape(source)}</i>"
                )
                telegram_send(
                    message,
                    reply_markup=reply_markup,
                    disable_web_page_preview=False,
                )
            else:
                continue
        except Exception as e:
            print(f"Failed to send pending Telegram alert for {title}: {e}")
            break

        info["notification_sent"] = True
        if source == "AlternativeTo":
            posted_set.add(item_id)
        elif item_id.startswith("rss:"):
            parts = item_id.split(":", 2)
            if len(parts) == 3:
                repo_key, pkg = parts[1], parts[2]
                posted_set.add(f"{repo_key}:{pkg}")
                repo_state = state.setdefault("fdroid_state", {}).setdefault(
                    repo_key, {"seen_pkgs": []}
                )
                seen = set(repo_state.get("seen_pkgs", []))
                seen.add(pkg)
                repo_state["seen_pkgs"] = sorted(seen)[-5000:]
        sent_count += 1

    if sent_count:
        print(f"Telegram delivered {sent_count} pending notification(s).")
    return sent_count


def send_test_alert() -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is missing")

    state = load_data()
    seen_items = list(state.get("seen", {}).values())
    if not seen_items:
        raise RuntimeError("No items found in watcher.json to send a test alert")

    # Pick the most recently seen item
    latest = max(seen_items, key=lambda x: x.get("first_seen", ""))
    title = latest.get("title", "AlternativeTo App")
    link = latest.get("link", BASE_URL)
    photo_url, page_desc = fetch_page_preview_and_description(link)
    message = format_telegram_message(title, link, page_desc)

    print(f"Sending test alert for: {title} ({link})")
    print(f"Photo URL: {photo_url or 'none'}")
    print(f"Message:\n{message}")

    reply_markup = build_direct_link_markup(link)
    if photo_url:
        try:
            telegram_send_photo(photo_url, message, reply_markup=reply_markup)
        except Exception as e:
            print(f"Test sendPhoto failed ({e}), falling back to sendMessage")
            telegram_send(message, reply_markup=reply_markup)
    else:
        telegram_send(message, reply_markup=reply_markup)
    print("Test alert sent successfully.")


def main() -> None:
    if os.getenv("TEST_SEND") == "1":
        send_test_alert()
        return

    if not TARGET_URL:
        raise RuntimeError("TARGET_URL is missing")

    ensure_dirs()
    state = load_data()

    # If last_checked is None, or state["seen"] is empty, it's a cold start
    is_cold_start = state["last_checked"] is None

    fetch_succeeded = False
    html = None
    try:
        html = fetch_html(TARGET_URL)
        fetch_succeeded = True
    except Exception as e:
        error_msg = f"❌ <b>AlternativeTo RSS Error</b>: Failed to fetch AlternativeTo page.\nError: {e}"
        print(error_msg)
        print("Keeping the last known feed data and continuing with other sources.")

    all_items = []
    if html:
        try:
            all_items = parse_items(html)
        except Exception as e:
            print(f"AlternativeTo parsing failed: {e}")

    # Parsing/fetch failures must not publish an empty Pages artifact.
    if not all_items:
        warning_msg = (
            "⚠️ <b>AlternativeTo RSS Warning</b>: No items were parsed from AlternativeTo page!\n"
            "Keeping previously stored items and continuing with the remaining sources."
        )
        print(warning_msg)

    # Keep only items explicitly tagged Free (exclude Freemium, Paid, Commercial, Trial, etc.)
    items = [item for item in all_items if is_free_license(item.get("license", ""))]
    filtered_out = len(all_items) - len(items)
    if filtered_out > 0:
        excluded_sample = [
            f"{it['title']} ({it.get('license') or 'unknown'})"
            for it in all_items
            if not is_free_license(it.get("license", ""))
        ][:10]
        print(f"Filtered out {filtered_out} non-Free items (kept {len(items)} Free items): {excluded_sample}")

    # Build the bounded dedup set so recent items are not re-sent after pruning
    posted_set = set(state.get("posted_ids", []))
    for existing_id in state["seen"].keys():
        posted_set.add(existing_id)

    # Check for new items since the last run
    new_items = [
        item for item in items
        if item["id"] not in state["seen"] and item["id"] not in posted_set
    ]

    # Persist feed entries first; Telegram delivery is an independent retryable queue.
    if new_items:
        now_iso = datetime.now(timezone.utc).isoformat()
        for item in new_items:
            state["seen"][item["id"]] = {
                "title": item["title"],
                "link": item["link"],
                "first_seen": now_iso,
                "published": now_iso,
                "desc": item.get("desc", ""),
                "source": "AlternativeTo",
                "notification_sent": is_cold_start,
            }
            posted_set.add(item["id"])
        if is_cold_start:
            print("Cold start detected. Saved baseline items without Telegram alerts.")

    # Also check F-Droid & IzzyOnDroid for newly added free Android apps
    extra_new = 0
    extra_sent = 0
    for repo_cfg in FDROID_REPOS:
        try:
            n_new, n_sent = process_fdroid_repo(repo_cfg, state, posted_set)
            extra_new += n_new
            extra_sent += n_sent
        except Exception as e:
            print(f"[{repo_cfg['label']}] Unexpected error: {e}")

    # Telegram delivery must never decide whether an item is published in RSS.
    sent_count = send_pending_notifications(state, posted_set)

    # Persist permanent dedup IDs (cap at last 10,000 entries to keep JSON compact)
    state["posted_ids"] = sorted(posted_set)[-10000:]

    # Prune items older than 30 days to keep file size small
    prune_old_items(state, days=30)

    # Build RSS feed with the correct publication dates and index page
    build_rss(items, state)
    build_index(len(new_items) + extra_new, min(100, len(state["seen"])))

    # Advance AlternativeTo's successful-check marker only when parsing returned data.
    # If the upstream site is unavailable, preserve the prior marker and feed state.
    if fetch_succeeded and all_items:
        state["last_checked"] = datetime.now(timezone.utc).isoformat()
    save_data(state)

    print(f"done: AlternativeTo={len(items)} free ({len(new_items)} new) | F-Droid/IzzyOnDroid=({extra_new} new) | Telegram={sent_count} sent")


if __name__ == "__main__":
    main()
