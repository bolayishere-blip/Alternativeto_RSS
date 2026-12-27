import os
import re
import sqlite3
import json
import hashlib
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
            if parsed >= limit_date:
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
    if resp.status_code == 200:
        return
    print(f"sendPhoto by URL returned {resp.status_code}: {resp.text}")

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



FDROID_REPOS = [
    {
        "key": "fdroid",
        "label": "F-Droid",
        "entry_url": "https://f-droid.org/repo/entry.json",
        "repo_base": "https://f-droid.org/repo",
        "page_url_template": "https://f-droid.org/en/packages/{pkg}/",
    },
    {
        "key": "izzyondroid",
        "label": "IzzyOnDroid",
        "entry_url": "https://apt.izzysoft.de/fdroid/repo/entry.json",
        "repo_base": "https://apt.izzysoft.de/fdroid/repo",
        "page_url_template": "https://apt.izzysoft.de/fdroid/index/apk/{pkg}",
    },
]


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
) -> dict:
    session = requests.Session()
    resp = session.get(url, timeout=timeout)
    resp.raise_for_status()
    if expected_sha256:
        expected = str(expected_sha256).lower().removeprefix("sha256:")
        actual = hashlib.sha256(resp.content).hexdigest()
        if actual != expected:
            raise ValueError(f"SHA-256 mismatch for {url}")
    return resp.json()



def _next_fdroid_watermark(
    last_added_ms: int,
    max_added_seen: int,
    failed_added_ms: list[int],
) -> int:
    if failed_added_ms:
        return max(last_added_ms, min(failed_added_ms) - 1)
    return max(last_added_ms, max_added_seen)


def _store_fdroid_rss_item(
    state: dict,
    key: str,
    label: str,
    pkg: str,
    meta: dict,
    added_ms: int,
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
    state["seen"][f"rss:{key}:{pkg}"] = {
        "title": title,
        "link": link,
        "desc": desc,
        "source": label,
        "first_seen": published,
        "published": published,
    }

def process_fdroid_repo(repo_cfg: dict, state: dict, posted_set: set[str]) -> tuple[int, int]:
    """Fetches strictly newly added Android free apps from an F-Droid v2 repo via incremental diff JSON.
    Returns (new_count, sent_count). Never re-sends already-posted apps.
    """
    key = repo_cfg["key"]
    label = repo_cfg["label"]
    fd_state = state.setdefault("fdroid_state", {})
    repo_state = fd_state.setdefault(key, {"last_added_ms": None, "seen_pkgs": []})
    last_added_ms = repo_state.get("last_added_ms")
    seen_pkgs = set(repo_state.get("seen_pkgs", []))

    try:
        entry = _fetch_json(repo_cfg["entry_url"], timeout=20)
    except Exception as e:
        print(f"[{label}] Failed to fetch entry.json: {e}")
        return 0, 0

    diffs = entry.get("diffs") or {}
    if not diffs:
        print(f"[{label}] No incremental diffs available in entry.json.")
        return 0, 0

    # Pick the newest (smallest) diff file relative to current index timestamp
    diff_items = sorted(diffs.items(), key=lambda kv: int(kv[0]))
    base_ts_str, diff_info = diff_items[-1]
    base_ts = int(base_ts_str)
    diff_name = diff_info.get("name", "")
    diff_size = int(diff_info.get("size") or 0)
    if not diff_name or diff_size > 15_000_000:
        print(f"[{label}] Skipping diff {diff_name} (size={diff_size}).")
        return 0, 0

    diff_url = f"{repo_cfg['repo_base'].rstrip('/')}/{diff_name.lstrip('/')}"
    try:
        diff = _fetch_json(diff_url, timeout=30, expected_sha256=diff_info.get("sha256"))
    except Exception as e:
        print(f"[{label}] Failed to fetch diff {diff_url}: {e}")
        return 0, 0

    packages = diff.get("packages") or {}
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
        if added_ms > max_added_seen:
            max_added_seen = added_ms
        # Only truly newly added apps (not updates to older apps)
        if added_ms < base_ts:
            continue
        candidates.append((added_ms, pkg, meta))

    candidates.sort(key=lambda x: x[0])

    # Backfill RSS metadata for recent additions already tracked by the previous watcher.
    # This does not send alerts or change the notification deduplication state.
    for added_ms, pkg, meta in candidates:
        if pkg in seen_pkgs or f"{key}:{pkg}" in posted_set:
            _store_fdroid_rss_item(state, key, label, pkg, meta, added_ms)

    # Cold start: record watermark and mark existing recent apps seen without spamming Telegram
    if last_added_ms is None:
        for added_ms, pkg, meta in candidates:
            seen_pkgs.add(pkg)
            posted_set.add(f"{key}:{pkg}")
            _store_fdroid_rss_item(state, key, label, pkg, meta, added_ms)
        repo_state["last_added_ms"] = max_added_seen if max_added_seen > 0 else base_ts
        repo_state["seen_pkgs"] = sorted(seen_pkgs)[-5000:]
        print(f"[{label}] Cold start: initialized watermark at {repo_state['last_added_ms']} ({len(candidates)} baseline apps skipped).")
        return 0, 0

    new_apps = [
        (added_ms, pkg, meta)
        for added_ms, pkg, meta in candidates
        if added_ms > last_added_ms and pkg not in seen_pkgs and f"{key}:{pkg}" not in posted_set
    ]

    sent_count = 0
    failed_added_ms = []
    for added_ms, pkg, meta in new_apps:
        _store_fdroid_rss_item(state, key, label, pkg, meta, added_ms)
        title = _pick_localized(meta.get("name")) or pkg
        summary = _pick_localized(meta.get("summary"))
        description = _pick_localized(meta.get("description"))
        desc = summary or re.sub(r"<[^>]+>", " ", description)
        desc = re.sub(r"\s+", " ", desc).strip()
        link = repo_cfg["page_url_template"].format(pkg=pkg)

        message = f"{format_telegram_message(title, link, desc)}\n\n<i>{escape(label)}</i>"
        reply_markup = build_direct_link_markup(link)
        try:
            # Clean and minimal for F-Droid / IzzyOnDroid (no zoomed square icons)
            telegram_send(message, reply_markup=reply_markup, disable_web_page_preview=False)
            seen_pkgs.add(pkg)
            posted_set.add(f"{key}:{pkg}")
            sent_count += 1
        except Exception as e:
            failed_added_ms.append(added_ms)
            print(f"[{label}] Failed to send Telegram alert for {title} ({pkg}): {e}")

    repo_state["last_added_ms"] = _next_fdroid_watermark(
        int(last_added_ms), int(max_added_seen), failed_added_ms
    )
    repo_state["seen_pkgs"] = sorted(seen_pkgs)[-5000:]
    print(f"[{label}] checked {len(candidates)} recent adds, {len(new_apps)} new, {sent_count} sent.")
    return len(new_apps), sent_count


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

    # Send alerts if there are new items and it's not a cold start
    sent_count = 0
    if new_items:
        if is_cold_start:
            now_iso = datetime.now(timezone.utc).isoformat()
            for item in new_items:
                state["seen"][item["id"]] = {
                    "title": item["title"],
                    "link": item["link"],
                    "first_seen": now_iso,
                    "published": now_iso,
                    "desc": item.get("desc", ""),
                    "source": "AlternativeTo",
                }
                posted_set.add(item["id"])
            print("Cold start detected. Saved items to JSON without sending Telegram alerts.")
        else:
            for item in new_items:
                link = item["link"]
                photo_url, page_desc = fetch_page_preview_and_description(link)
                card_desc = (item.get("desc") or "").strip()
                if page_desc and (
                    not card_desc
                    or card_desc.endswith(("...", "…"))
                    or len(page_desc) > len(card_desc)
                ):
                    desc = page_desc
                else:
                    desc = card_desc
                message = format_telegram_message(item["title"], link, desc)
                try:
                    reply_markup = build_direct_link_markup(link)
                    if photo_url:
                        try:
                            telegram_send_photo(photo_url, message, reply_markup=reply_markup)
                        except Exception as e:
                            print(f"sendPhoto failed for {item['title']} ({e}), falling back to sendMessage")
                            telegram_send(message, reply_markup=reply_markup)
                    else:
                        telegram_send(message, reply_markup=reply_markup)
                    state["seen"][item["id"]] = {
                        "title": item["title"],
                        "link": item["link"],
                        "first_seen": datetime.now(timezone.utc).isoformat(),
                        "published": datetime.now(timezone.utc).isoformat(),
                        "desc": item.get("desc", ""),
                        "source": "AlternativeTo",
                    }
                    posted_set.add(item["id"])
                    sent_count += 1
                except Exception as e:
                    print(f"Failed to send Telegram alert for {item['title']}: {e}")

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

    print(f"done: AlternativeTo={len(items)} free ({len(new_items)} new, {sent_count} sent) | F-Droid/IzzyOnDroid=({extra_new} new, {extra_sent} sent)")


if __name__ == "__main__":
    main()
