# -*- coding: utf-8 -*-
"""
RSS -> Telegram для GitHub Actions (headless, без интерфейса).
Каждый запуск: опрашивает ленты из feeds.txt, пополняет очередь,
публикует ОДИН пост (с картинкой и полным текстом), если прошло
POST_MINUTES минут с предыдущей публикации. Состояние хранится
в папке state/ и коммитится обратно в репозиторий.

Секреты берутся из переменных окружения (Repository secrets):
    TELEGRAM_TOKEN  - токен бота от @BotFather
    TG_CHAT_ID      - id группы (отрицательное число)
    TG_PROXY        - не нужен (серверы GitHub видят Telegram напрямую)
    POST_FOOTER     - подпись в конце поста (опционально)
    POST_MINUTES    - пауза между постами (по умолчанию 15)
"""

import html
import json
import os
import re
import sys
import time

import requests
import feedparser

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.join(BASE_DIR, "state")
FEEDS_FILE = os.path.join(BASE_DIR, "feeds.txt")

TG_TEXT_LIMIT = 4096
TG_CAPTION_LIMIT = 1024
QUEUE_MAX = 200

_ws_re = re.compile(r"[^\S\n]+", re.U)
_img_re = re.compile(r"<img[^>]+src=[\"\']([^\"\']+)[\"\']", re.I)
_tags_re = re.compile(r"<[^>]+>", re.U)


def strip_html(raw: str) -> str:
    if not raw:
        return ""
    text = re.sub(r"<(br|/p|/div|/li|/h[1-6])[^>]*>", "\n", raw, flags=re.I)
    text = _tags_re.sub(" ", text)
    text = html.unescape(text)
    text = "\n".join(l.strip() for l in text.splitlines())
    text = _ws_re.sub(" ", text)
    text = text.replace(" \n", "\n")
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_image(entry):
    for media in entry.get("media_content") or []:
        url = media.get("url")
        if url and (media.get("medium") == "image" or "image" in (media.get("type") or "")):
            return url
    for media in entry.get("media_thumbnail") or []:
        url = media.get("url")
        if url:
            return url
    for enc in entry.get("enclosures") or []:
        url = enc.get("href") or enc.get("url")
        if url and "image" in (enc.get("type") or ""):
            return url
    content_html = entry.get("content", [{}])[0].get("value", "") or entry.get("summary", "") or ""
    m = _img_re.search(content_html)
    if m:
        return html.unescape(m.group(1))
    return None


def post_text(entry) -> str:
    parts = []
    try:
        parts = [c.get("value", "") for c in entry.get("content") or [] if c.get("value")]
    except Exception:
        parts = []
    raw = max(parts, key=len) if parts else (entry.get("summary") or "")
    return strip_html(raw)


def split_text(text: str, limit: int = TG_TEXT_LIMIT - 100) -> list:
    if len(text) <= limit:
        return [text]
    chunks, current = [], ""
    for para in text.split("\n"):
        piece = (current + "\n" + para).strip("\n") if current else para
        if len(piece) <= limit:
            current = piece
        else:
            if current:
                chunks.append(current)
            while len(para) > limit:
                chunks.append(para[:limit])
                para = para[limit:]
            current = para
    if current:
        chunks.append(current)
    return chunks


def make_entry(feed_title: str, e) -> dict:
    return {
        "id": e.get("id") or e.get("link") or (e.get("title", "") + e.get("published", "")),
        "title": strip_html(e.get("title") or "").strip(),
        "link": (e.get("link") or "").strip(),
        "text": post_text(e),
        "image": extract_image(e),
        "feed": strip_html(feed_title),
    }


class TelegramSender:
    def __init__(self, token: str, proxy: str = ""):
        self.token = token
        proxy = (proxy or "").strip()
        if proxy and "://" not in proxy:
            proxy = "socks5://" + proxy
        self.proxies = {"http": proxy, "https": proxy} if proxy else None
        self.base = f"https://api.telegram.org/bot{token}"

    def _call(self, method: str, **kwargs):
        kwargs.setdefault("timeout", 30)
        resp = requests.post(f"{self.base}/{method}", proxies=self.proxies, **kwargs)
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"{method}: {data.get('description', 'неизвестная ошибка')}")
        return data

    def send_photo(self, chat_id, image_url, caption):
        try:
            return self._call("sendPhoto", data={"chat_id": chat_id, "photo": image_url,
                                                 "caption": caption or None})
        except RuntimeError:
            r = requests.get(image_url, proxies=self.proxies, timeout=30)
            r.raise_for_status()
            return self._call("sendPhoto", data={"chat_id": chat_id, "caption": caption or None},
                              files={"photo": ("image.jpg", r.content)})

    def send_text(self, chat_id, text, parse_mode=None):
        return self._call("sendMessage", data={"chat_id": chat_id, "text": text,
                                               "parse_mode": parse_mode or None})

    def publish(self, chat_id, post: dict, footer: str = ""):
        body = post["text"]
        if post["link"]:
            body = (body + "\n\n" + post["link"]).strip()
        if footer:
            body = (body + "\n\n" + footer).strip()
        header = post["title"]
        text_parts = split_text(body or "(без текста)")

        if post["image"]:
            caption = (header + "\n" + text_parts[0]) if header else text_parts[0]
            if len(caption) <= TG_CAPTION_LIMIT:
                self.send_photo(chat_id, post["image"], html.escape(caption).strip())
                remaining = text_parts[1:]
            elif len(header) + 5 <= TG_CAPTION_LIMIT:
                self.send_photo(chat_id, post["image"], html.escape(header))
                remaining = text_parts
            else:
                self.send_photo(chat_id, post["image"], None)
                remaining = text_parts
        else:
            remaining = text_parts

        for i, part in enumerate(remaining):
            if i == 0 and header and not post["image"]:
                part = f"<b>{html.escape(header)}</b>\n{html.escape(part)}"
            else:
                part = html.escape(part)
            self.send_text(chat_id, part, parse_mode="HTML")


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)


def read_feeds():
    urls = []
    if os.path.exists(FEEDS_FILE):
        for line in open(FEEDS_FILE, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#"):
                urls.append(line)
    return urls


def main():
    token = os.environ.get("TELEGRAM_TOKEN", "")
    chat_id = os.environ.get("TG_CHAT_ID", "")
    proxy = os.environ.get("TG_PROXY", "")
    footer = os.environ.get("POST_FOOTER", "")
    post_minutes = float(os.environ.get("POST_MINUTES", "15"))

    if not token or not chat_id:
        print("ОШИБКА: не заданы секреты TELEGRAM_TOKEN и/или TG_CHAT_ID.")
        sys.exit(1)

    feeds = read_feeds()
    if not feeds:
        print("ОШИБКА: feeds.txt пуст — добавьте хотя бы одну ленту.")
        sys.exit(1)

    seen_path = os.path.join(STATE_DIR, "seen.json")
    queue_path = os.path.join(STATE_DIR, "queue.json")
    last_path = os.path.join(STATE_DIR, "last_publish.json")

    first_run = not os.path.exists(seen_path)
    seen = set(load_json(seen_path, []))
    queue = load_json(queue_path, [])
    last_pub_raw = load_json(last_path, 0)
    try:
        last_pub = float(last_pub_raw)
    except (TypeError, ValueError):
        last_pub = 0.0  # повреждённое значение не должно ронять запуск
    queued_ids = {p["id"] for p in queue}

    new_count = 0
    for url in feeds:
        try:
            d = feedparser.parse(url, request_headers={"User-Agent": "RSS2TG/1.0"})
            if d.bozo and not d.entries:
                print(f"лента не разобралась: {url}")
                continue
            for e in d.entries:
                post = make_entry(d.feed.get("title", url), e)
                if not post["id"] or post["id"] in seen or post["id"] in queued_ids:
                    continue
                queued_ids.add(post["id"])
                queue.append(post)
                new_count += 1
        except Exception as exc:
            print(f"лента недоступна: {url} — {exc}")
    print(f"новых постов в очередь: {new_count}; очередь: {len(queue)}")

    if first_run:
        for p in queue:
            seen.add(p["id"])
        queue = []
        print("Первый запуск: текущие посты помечены прочитанными, ничего не отправлено.")
    elif queue and time.time() - last_pub >= post_minutes * 60:
        post = queue.pop(0)
        try:
            TelegramSender(token, proxy).publish(chat_id, post, footer)
            seen.add(post["id"])
            last_pub = time.time()
            print(f"ОПУБЛИКОВАНО: «{post['title'][:60]}»; осталось в очереди: {len(queue)}")
        except Exception as exc:
            queue.insert(0, post)
            print(f"ОШИБКА публикации (пост вернётся в очередь при следующем запуске): {exc}")

    queue = queue[-QUEUE_MAX:]
    save_json(seen_path, list(seen)[-5000:])
    save_json(queue_path, queue)
    save_json(last_path, last_pub)
    print("состояние сохранено в state/")


if __name__ == "__main__":
    main()
