#!/usr/bin/env python3
"""A small, moderated Telegram channel for campus announcements."""

from html.parser import HTMLParser
import json
import logging
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone


CATEGORIES = {
    "academic": ("academic", "deadline", "advising", "registration", "course", "exam", "академ", "дедлайн", "экзамен"),
    "study_abroad": ("study abroad", "exchange", "mobility", "стади эброад", "обмен", "обучение за рубежом"),
    "party": ("party", "party!", "social night", "вечерин", "пати"),
    "events": ("event", "workshop", "seminar", "club", "meeting", "мероприят", "клуб", "ивент"),
}
LABELS = {
    "academic": "Академические новости",
    "study_abroad": "Study abroad",
    "events": "События и клубы",
    "party": "Вечеринки",
    "other": "Другие объявления",
}
MAX_RESPONSE = 5 * 1024 * 1024


class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def clean(value, limit=1200):
    parser = TextExtractor()
    parser.feed(value or "")
    return normalize(" ".join(parser.parts), limit)


def normalize(value, limit=1200):
    return re.sub(r"\s+", " ", value).strip()[:limit]


def category(text):
    text = text.casefold()
    for name in ("study_abroad", "party", "academic", "events"):
        if any(word in text for word in CATEGORIES[name]):
            return name
    return "other"


def valid_link(url):
    try:
        parsed = urllib.parse.urlsplit(url)
        return parsed.scheme in ("https", "http") and bool(parsed.netloc) and not parsed.username and not parsed.password
    except ValueError:
        return False


def request_json(url, data=None):
    body = None if data is None else urllib.parse.urlencode(data).encode()
    request = urllib.request.Request(url, data=body, headers={"User-Agent": "CampusNewsPilot/1.0"})
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = response.read(MAX_RESPONSE + 1)
    if len(payload) > MAX_RESPONSE:
        raise ValueError("response too large")
    return json.loads(payload)


def telegram(token, method, data):
    result = request_json(f"https://api.telegram.org/bot{token}/{method}", data)
    if not result.get("ok"):
        raise ValueError("Telegram API rejected request")
    return result["result"]


def xml_text(element, name):
    child = element.find(name)
    return "" if child is None else "".join(child.itertext())


def join_link(base, link):
    try:
        return urllib.parse.urljoin(base, link)
    except ValueError:
        return ""


def parse_feed(payload, base_url=""):
    root = ET.fromstring(payload)
    atom = "{http://www.w3.org/2005/Atom}"
    xml_base = "{http://www.w3.org/XML/1998/namespace}base"
    if root.tag == atom + "feed":
        for item in root.findall(atom + "entry"):
            links = item.findall(atom + "link")
            alternate = next((x for x in links if x.get("rel", "alternate") == "alternate"), None)
            link = ""
            if alternate is not None and alternate.get("href"):
                base = join_link(base_url, root.get(xml_base, ""))
                base = join_link(base, item.get(xml_base, ""))
                base = join_link(base, alternate.get(xml_base, ""))
                link = join_link(base, alternate.get("href", ""))
            yield {
                "id": xml_text(item, atom + "id") or link,
                "url": link,
                "title": clean(xml_text(item, atom + "title"), 300),
                "text": clean(xml_text(item, atom + "summary") or xml_text(item, atom + "content")),
                "date": xml_text(item, atom + "published") or xml_text(item, atom + "updated"),
            }
    else:
        for item in root.findall("./channel/item"):
            link = xml_text(item, "link").strip()
            if link:
                link = join_link(base_url, link)
            yield {
                "id": xml_text(item, "guid") or link,
                "url": link,
                "title": clean(xml_text(item, "title"), 300),
                "text": clean(xml_text(item, "description")),
                "date": xml_text(item, "pubDate"),
            }


class TelegramPreviewParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.items = []
        self.item = None
        self.depth = 0
        self.text_depth = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "div":
            if self.item is None and attrs.get("data-post"):
                self.item = {"id": attrs["data-post"], "parts": [], "date": ""}
                self.depth = 0
            if self.item is not None:
                self.depth += 1
                if "tgme_widget_message_text" in attrs.get("class", "").split():
                    self.text_depth = self.depth
        if self.item is not None and tag == "time":
            self.item["date"] = attrs.get("datetime", "")
        if self.item is not None and self.text_depth is not None and tag == "br":
            self.item["parts"].append(" ")

    def handle_data(self, data):
        if self.item is not None and self.text_depth is not None:
            self.item["parts"].append(data)

    def handle_endtag(self, tag):
        if tag != "div" or self.item is None:
            return
        if self.text_depth == self.depth:
            self.text_depth = None
        self.depth -= 1
        if self.depth == 0:
            post = self.item["id"]
            if re.fullmatch(r"[A-Za-z0-9_]+/[0-9]+", post):
                text = normalize(" ".join(self.item["parts"]))
                self.items.append({
                    "id": post, "url": "https://t.me/" + post,
                    "title": text[:150] or "Публикация с медиа — откройте источник",
                    "text": text, "date": self.item["date"],
                })
            self.item = None


def fetch_source(source, instagram_token):
    if source["type"] == "rss":
        request = urllib.request.Request(source["url"], headers={"User-Agent": "CampusNewsPilot/1.0"})
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = response.read(MAX_RESPONSE + 1)
        if len(payload) > MAX_RESPONSE:
            raise ValueError("feed too large")
        return list(parse_feed(payload, source["url"]))
    if source["type"] == "telegram_public":
        url = "https://t.me/s/" + source["username"]
        request = urllib.request.Request(url, headers={"User-Agent": "CampusNewsPilot/1.0"})
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = response.read(MAX_RESPONSE + 1)
        if len(payload) > MAX_RESPONSE:
            raise ValueError("channel preview too large")
        parser = TelegramPreviewParser()
        parser.feed(payload.decode("utf-8"))
        return parser.items
    if source["type"] == "instagram":
        if not instagram_token:
            raise ValueError("INSTAGRAM_ACCESS_TOKEN is required")
        params = urllib.parse.urlencode({
            "fields": "id,caption,permalink,timestamp",
            "access_token": instagram_token,
            "limit": 50,
        })
        url = "https://graph.facebook.com/v21.0/" + urllib.parse.quote(source["account_id"], safe="") + "/media?" + params
        data = request_json(url)
        return [{
            "id": item.get("id", ""),
            "url": item.get("permalink", ""),
            "title": clean(item.get("caption", ""), 150),
            "text": clean(item.get("caption", "")),
            "date": item.get("timestamp", ""),
        } for item in data.get("data", [])]
    raise ValueError("unknown source type")


def open_database(path):
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS notices (
            id INTEGER PRIMARY KEY, source_id TEXT NOT NULL, external_id TEXT NOT NULL,
            source_name TEXT NOT NULL, source_kind TEXT NOT NULL, url TEXT NOT NULL UNIQUE,
            title TEXT NOT NULL, body TEXT NOT NULL, published_at TEXT NOT NULL,
            category TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            checked_at TEXT NOT NULL, telegram_message_id INTEGER,
            UNIQUE(source_id, external_id)
        );
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """)
    db.row_factory = sqlite3.Row
    return db


def collect(db, source, items):
    count = 0
    for item in items:
        if not item["id"] or not valid_link(item["url"]):
            continue
        title, body = item["title"], item["text"]
        if not title and not body:
            continue
        cursor = db.execute(
            """INSERT OR IGNORE INTO notices
            (source_id, external_id, source_name, source_kind, url, title, body, published_at, category, checked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (source["id"], item["id"], source["name"], source["kind"], item["url"],
             title, body, item["date"], category(title + " " + body),
             datetime.now(timezone.utc).isoformat(timespec="seconds")),
        )
        count += cursor.rowcount
    db.commit()
    return count


def format_notice(row):
    body = row["body"]
    if body == row["title"]:
        body = ""
    return (
        f"#{row['category']} | {LABELS[row['category']]}\n\n"
        f"{row['title'] or 'Объявление'}\n"
        + (f"\n{body}\n" if body else "")
        + f"\nИсточник: {row['source_name']} ({row['source_kind']})"
        + (f"\nДата публикации источника: {row['published_at']}" if row["published_at"] else "")
        + f"\nПроверено: {row['checked_at']}\n{row['url']}"
    )[:4000]


def notify(token, chat_id, text):
    return telegram(token, "sendMessage", {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"})


def process_command(db, token, channel, chat_id, text):
    parts = text.strip().split()
    command = parts[0].split("@")[0].lower() if parts else ""
    if command in ("/start", "/help"):
        notify(token, chat_id, "Команды редактора: /pending, /show ID, /edit ID текст, /approve ID [academic|study_abroad|events|party|other], /reject ID. Перед публикацией проверьте источник и актуальность.")
        return
    if command == "/pending":
        rows = db.execute("SELECT id, category, title FROM notices WHERE status='pending' ORDER BY id LIMIT 20").fetchall()
        message = "\n".join(f"{r['id']} | {r['category']} | {r['title'][:100]}" for r in rows)
        notify(token, chat_id, message or "Нет объявлений на проверке.")
        return
    if command not in ("/show", "/edit", "/approve", "/reject") or len(parts) < 2 or not parts[1].isdigit():
        notify(token, chat_id, "Неизвестная команда. Используйте /help.")
        return
    if len(parts[1]) > 19 or int(parts[1]) > 9223372036854775807:
        notify(token, chat_id, "Некорректный ID объявления.")
        return
    row = db.execute("SELECT * FROM notices WHERE id=?", (int(parts[1]),)).fetchone()
    if not row:
        notify(token, chat_id, "Объявление не найдено.")
        return
    if command == "/show":
        notify(token, chat_id, f"ID: {row['id']} | Статус: {row['status']}\n\n{format_notice(row)}")
        return
    if row["status"] != "pending":
        notify(token, chat_id, "Объявление уже обработано.")
        return
    if command == "/edit":
        content = text.strip().split(maxsplit=2)
        if len(content) != 3 or not content[2].strip() or len(content[2]) > 1200:
            notify(token, chat_id, "Укажите текст объявления длиной до 1200 символов.")
            return
        db.execute("UPDATE notices SET title='', body=? WHERE id=?", (content[2].strip(), row["id"]))
        db.commit()
        notify(token, chat_id, "Текст обновлён. Используйте /show для проверки.")
        return
    if command == "/reject":
        db.execute("UPDATE notices SET status='rejected' WHERE id=?", (row["id"],))
        db.commit()
        notify(token, chat_id, "Отклонено.")
        return
    selected = parts[2].lower() if len(parts) > 2 else row["category"]
    if selected not in LABELS:
        notify(token, chat_id, "Неизвестная категория. Используйте /help.")
        return
    db.execute("UPDATE notices SET category=?, checked_at=? WHERE id=?", (
        selected, datetime.now(timezone.utc).isoformat(timespec="seconds"), row["id"]))
    db.commit()
    row = db.execute("SELECT * FROM notices WHERE id=?", (row["id"],)).fetchone()
    sent = notify(token, channel, format_notice(row))
    db.execute("UPDATE notices SET status='published', telegram_message_id=? WHERE id=?", (sent["message_id"], row["id"]))
    db.commit()
    notify(token, chat_id, "Опубликовано.")


def is_admin_message(message, admins):
    sender = message.get("from", {}).get("id")
    chat = message.get("chat", {})
    return sender in admins and chat.get("type") == "private" and chat.get("id") == sender and isinstance(message.get("text"), str)


def validate_sources(sources):
    ids = set()
    for source in sources:
        if not all(isinstance(source.get(k), str) and source[k].strip() for k in ("id", "name", "kind", "type")):
            raise ValueError("each source needs id, name, kind and type")
        if source["id"] in ids:
            raise ValueError("source IDs must be unique")
        ids.add(source["id"])
        if source["type"] == "rss":
            if not isinstance(source.get("url"), str) or not valid_link(source["url"]):
                raise ValueError("RSS source needs a valid URL")
        elif source["type"] == "instagram":
            if not isinstance(source.get("account_id"), str) or not source["account_id"].isdigit():
                raise ValueError("Instagram source needs a numeric account_id")
        elif source["type"] == "telegram_public":
            if not isinstance(source.get("username"), str) or not re.fullmatch(r"[A-Za-z0-9_]{5,32}", source["username"]):
                raise ValueError("Telegram source needs a public username")
        else:
            raise ValueError("unsupported source type")
    return sources


def main():
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    channel = os.environ["TELEGRAM_CHANNEL_ID"]
    admins = {int(value.strip()) for value in os.environ["TELEGRAM_ADMIN_IDS"].split(",")}
    if not admins or not token or not channel:
        raise ValueError("Telegram token, channel and admin IDs are required")
    interval = int(os.environ.get("POLL_INTERVAL_SECONDS", "900"))
    if interval < 60:
        raise ValueError("POLL_INTERVAL_SECONDS must be at least 60")
    with open(os.environ.get("SOURCES_FILE", "sources.json"), encoding="utf-8") as file:
        sources = json.load(file)
    if not isinstance(sources, list):
        raise ValueError("sources file must contain a list")
    validate_sources(sources)
    db = open_database(os.environ.get("DATABASE_PATH", "campus_news.sqlite3"))
    offset_row = db.execute("SELECT value FROM settings WHERE key='offset'").fetchone()
    offset = int(offset_row["value"]) if offset_row else 0
    next_poll = 0
    while True:
        if time.monotonic() >= next_poll:
            for source in sources:
                try:
                    count = collect(db, source, fetch_source(source, os.environ.get("INSTAGRAM_ACCESS_TOKEN")))
                    if count:
                        for admin in admins:
                            notify(token, admin, f"Новых объявлений от {source['name']}: {count}. Используйте /pending.")
                except (OSError, ValueError, ET.ParseError, KeyError) as exc:
                    logging.warning("Source %s failed (%s)", source["id"], type(exc).__name__)
            next_poll = time.monotonic() + interval
        try:
            updates = telegram(token, "getUpdates", {"offset": offset, "timeout": 20, "allowed_updates": '["message"]'})
            for update in updates:
                message = update.get("message", {})
                if is_admin_message(message, admins):
                    try:
                        process_command(db, token, channel, message["from"]["id"], message["text"])
                    except (OSError, ValueError, KeyError) as exc:
                        logging.warning("Command failed (%s)", type(exc).__name__)
                        try:
                            notify(token, message["from"]["id"], "Ошибка команды. Перед повторной публикацией проверьте канал.")
                        except (OSError, ValueError, KeyError):
                            logging.warning("Could not notify editor")
                offset = update["update_id"] + 1
                db.execute("INSERT OR REPLACE INTO settings VALUES ('offset', ?)", (str(offset),))
                db.commit()
        except (OSError, ValueError, KeyError) as exc:
            logging.warning("Telegram request failed (%s)", type(exc).__name__)
            time.sleep(5)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        main()
    except (OSError, ValueError, KeyError) as exc:
        logging.error("Configuration error (%s)", type(exc).__name__)
        sys.exit(1)
