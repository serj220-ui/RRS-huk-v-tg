#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
RSS -> Telegram (headless-версия для GitHub Actions).

Опрашивает ленты из feeds.txt, новые посты кладёт в очередь и публикует
по одному. Режимы расписания публикации:
  1) интервал POST_MINUTES (по умолчанию);
  2) метки времени POST_HOURS: публикация в заданные часы МЕСТНОГО времени,
     не более одного поста в час (окно), напр. "10,14:30,20".
Состояние хранится в state/ и коммитится обратно в репозиторий.

Переменные окружения:
  TELEGRAM_TOKEN   - токен бота от @BotFather (обязательно)
  TG_CHAT_ID       - id канала/группы (обязательно, для групп отрицательный)
  TG_PROXY         - необязательно; socks5://user:pass@host:port или http://host:port
  POST_MINUTES     - минимальная пауза между публикациями (по умолчанию 15);
                     используется, только если POST_HOURS пуст
  POST_HOURS       - часы публикаций по МЕСТНОМУ времени, напр. "10,14:30,20";
                     максимум один пост в часовое окно в день
  POST_TZ_OFFSET   - смещение местного времени от UTC в часах (по умолчанию 5 = UTC+5)
  POST_FOOTER      - подпись под постом (по умолчанию пусто)
  FETCH_FULL_TEXT  - 1 (по умолчанию): тянуть полный текст статьи со страницы
  FORCE_PUBLISH    - 1: опубликовать 1 пост из очереди немедленно, игнорируя расписание
"""
import html as html_mod
import json
import os
import re
import sys
import time

import feedparser
import requests

STATE_DIR = os.environ.get("STATE_DIR", "state")
FEEDS_FILE = os.environ.get("FEEDS_FILE", "feeds.txt")
POST_MINUTES = float(os.environ.get("POST_MINUTES", "15") or "15")
POST_FOOTER = os.environ.get("POST_FOOTER", "")
FETCH_FULL_TEXT = os.environ.get("FETCH_FULL_TEXT", "1").strip().lower() not in ("0", "false", "no")
FORCE_PUBLISH = os.environ.get("FORCE_PUBLISH", "0").strip().lower() in ("1", "true", "yes")
POST_HOURS_RAW = os.environ.get("POST_HOURS", "").strip()
POST_TZ_OFFSET = float(os.environ.get("POST_TZ_OFFSET", "5") or "5")
QUEUE_CAP = 200
TELEGRAM_API = "https://api.telegram.org"

UA_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
}

TAG_RE = re.compile(r"<[^>]+>")


def parse_hours(spec):
    """'10,14:30,20' -> {10: 0, 14: 30, 20: 0} — минута, с которой час открыт."""
    out = {}
    for tok in (spec or "").replace(" ", "").split(","):
        if not tok:
            continue
        try:
            if ":" in tok:
                h, m = tok.split(":", 1)
                out[int(h)] = int(m)
            else:
                out[int(tok)] = 0
        except ValueError:
            continue
    return out


POST_HOURS = parse_hours(POST_HOURS_RAW)
if POST_HOURS_RAW and not POST_HOURS:
    print("ОШИБКА: POST_HOURS некорректен (%r) — работаю в режиме POST_MINUTES." % POST_HOURS_RAW)


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def strip_html(raw):
    if not raw:
        return ""
    text = html_mod.unescape(raw)
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.S | re.I)
    text = TAG_RE.sub("", text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def extract_image(entry):
    for media in entry.get("media_content") or []:
        u = media.get("url")
        if u and str(media.get("type", "")).startswith("image"):
            return u
    for enc in entry.get("enclosures") or []:
        u = enc.get("href")
        t = enc.get("type", "") or ""
        if u and (t.startswith("image") or not t):
            return u
    for field in ("content", "summary", "description"):
        raw = entry.get(field)
        if isinstance(raw, list):
            raw = " ".join(x.get("value", "") for x in raw if isinstance(x, dict))
        m = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', raw or "", re.I)
        if m:
            return m.group(1)
    return None


def make_entry(entry, feed_url):
    guid = entry.get("id") or entry.get("link") or ""
    if not guid:
        guid = "%s|%s|%s" % (feed_url, entry.get("updated", ""), str(entry.get("title", ""))[:64])
    raw_html = ""
    content = entry.get("content")
    if content:
        raw_html = "\n".join(c.get("value", "") for c in content if isinstance(c, dict))
    if not raw_html:
        raw_html = entry.get("description") or entry.get("summary") or ""
    return {
        "id": str(guid),
        "title": strip_html(entry.get("title") or "Без заголовка"),
        "link": (entry.get("link") or "").strip(),
        "text": strip_html(raw_html),
        "image": extract_image(entry),
        "feed": feed_url,
    }


def fetch_full_text(url, timeout=20):
    """Скачивает страницу статьи и извлекает основной текст. None, если не вышло."""
    if not url or not url.startswith(("http://", "https://")):
        return None
    try:
        import trafilatura  # лениво: пакет может отсутствовать, тогда работаем по ленте
        resp = requests.get(url, headers=UA_HEADERS, timeout=timeout)
        if resp.status_code != 200:
            print("  полнотекст: HTTP %s, беру текст из ленты" % resp.status_code)
            return None
        txt = trafilatura.extract(resp.text, include_comments=False, include_tables=False)
        txt = (txt or "").strip()
        if len(txt) >= 100:
            return txt
        print("  полнотекст: текст не извлёкся, беру текст из ленты")
        return None
    except Exception as e:
        print("  полнотекст: ошибка (%s), беру текст из ленты" % type(e).__name__)
        return None


class TelegramSender:
    def __init__(self, token, chat_id, proxy=None):
        self.token = token
        self.chat_id = chat_id
        self.session = requests.Session()
        if proxy:
            self.session.proxies.update({"http": proxy, "https": proxy})

    def _call(self, method, **kwargs):
        url = "%s/bot%s/%s" % (TELEGRAM_API, self.token, method)
        r = self.session.post(url, json=kwargs, timeout=60)
        try:
            data = r.json()
        except ValueError:
            data = {"ok": False, "description": "HTTP %s" % r.status_code}
        if not data.get("ok"):
            raise RuntimeError("%s: %s" % (method, data.get("description", "неизвестная ошибка")))
        return data

    @staticmethod
    def _chunks(text, size=4096):
        parts = []
        while text:
            parts.append(text[:size])
            text = text[size:]
        return parts

    def publish(self, post, footer=""):
        title = post.get("title") or ""
        body = post.get("text") or ""
        link = post.get("link") or ""
        full = "\n\n".join(x for x in (title, body, link, footer.strip()) if x)
        image = post.get("image")
        if image:
            try:
                caption = full[:1024]
                rest = full[len(caption):].strip()
                self._call("sendPhoto", chat_id=self.chat_id, photo=image, caption=caption)
                for chunk in self._chunks(rest):
                    self._call("sendMessage", chat_id=self.chat_id, text=chunk)
                return
            except Exception as e:
                print("  фото не удалось (%s), отправляю текстом" % e)
        for chunk in self._chunks(full):
            self._call("sendMessage", chat_id=self.chat_id, text=chunk)


def current_window():
    """(окно 'ГГГГ-ММ-ДД-ЧЧ', минута открытия окна или None, местное время)."""
    now_local = time.gmtime(time.time() + POST_TZ_OFFSET * 3600)
    window = "%04d-%02d-%02d-%02d" % (
        now_local.tm_year, now_local.tm_mon, now_local.tm_mday, now_local.tm_hour)
    return window, POST_HOURS.get(now_local.tm_hour), now_local


def publish_one(queue, token, chat_id):
    """Публикует один пост из очереди. True при успехе, False при ошибке."""
    post = queue.pop(0)
    if FETCH_FULL_TEXT and post.get("link"):
        full = fetch_full_text(post["link"])
        if full and len(full) > len(post.get("text") or ""):
            post = dict(post, text=full)
    try:
        sender = TelegramSender(token, chat_id, os.environ.get("TG_PROXY", "").strip())
        sender.publish(post, footer=POST_FOOTER)
        print("ОПУБЛИКОВАНО: «%s»; осталось в очереди: %s" % (post["title"], len(queue)))
        save_json(os.path.join(STATE_DIR, "last_publish.json"), time.time())
        return True
    except Exception as e:
        queue.insert(0, post)
        print("ОШИБКА ПУБЛИКАЦИИ (%s); пост вернулся в очередь" % e)
        return False


def main():
    token = os.environ.get("TELEGRAM_TOKEN", "").strip()
    chat_id = os.environ.get("TG_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("ОШИБКА: не заданы секреты TELEGRAM_TOKEN и/или TG_CHAT_ID.")
        sys.exit(1)

    feeds = []
    if os.path.exists(FEEDS_FILE):
        with open(FEEDS_FILE, encoding="utf-8") as f:
            feeds = [l.strip() for l in f if l.strip() and not l.strip().startswith("#")]
    if not feeds:
        print("ОШИБКА: %s пуст — добавь RSS-ссылки." % FEEDS_FILE)
        sys.exit(1)

    seen_path = os.path.join(STATE_DIR, "seen.json")
    queue_path = os.path.join(STATE_DIR, "queue.json")
    last_path = os.path.join(STATE_DIR, "last_publish.json")

    seen = load_json(seen_path, None)
    queue = load_json(queue_path, []) or []
    first_run = seen is None
    seen = seen if seen is not None else []

    new_posts = 0
    for feed_url in feeds:
        try:
            parsed = feedparser.parse(feed_url)
        except Exception as e:
            print("лента недоступна: %s (%s)" % (feed_url, e))
            continue
        for entry in parsed.entries:
            post = make_entry(entry, feed_url)
            if post["id"] and post["id"] not in seen:
                seen.append(post["id"])
                if not first_run:
                    queue.append(post)
                    new_posts += 1

    if first_run:
        print("Первый запуск: текущие посты помечены прочитанными, ничего не отправлено.")
    print("новых постов в очередь: %s; очередь: %s" % (new_posts, len(queue)))

    queue = queue[-QUEUE_CAP:]

    if queue:
        if FORCE_PUBLISH:
            print("принудительная публикация: расписание игнорируется")
            window, open_min, now_local = current_window()
            if publish_one(queue, token, chat_id):
                # если попали в действующее часовое окно — закрываем его за собой,
                # чтобы планировщик не продублировал пост в том же окне
                if POST_HOURS and open_min is not None and now_local.tm_min >= open_min:
                    save_json(os.path.join(STATE_DIR, "last_window.json"), {"window": window})
        elif POST_HOURS:
            window, open_min, now_local = current_window()
            if open_min is None:
                print("текущий час (%02d:00 местного) не входит в POST_HOURS — пропускаю"
                      % now_local.tm_hour)
            elif now_local.tm_min < open_min:
                print("до окна публикации: %02d:%02d местного — пропускаю"
                      % (now_local.tm_hour, open_min))
            else:
                lw_path = os.path.join(STATE_DIR, "last_window.json")
                lw = load_json(lw_path, None)
                if isinstance(lw, dict):
                    lw = lw.get("window")
                if lw == window:
                    print("в этом часовом окне уже публиковали — пропускаю")
                elif publish_one(queue, token, chat_id):
                    save_json(lw_path, {"window": window})
        else:
            last_pub_raw = load_json(last_path, 0)
            try:
                last_pub = float(last_pub_raw)
            except (TypeError, ValueError):
                last_pub = 0.0  # повреждённое значение не должно ронять запуск
            elapsed = time.time() - last_pub
            if elapsed < POST_MINUTES * 60:
                print("до следующей публикации: %.0f мин — пропускаю" % ((POST_MINUTES * 60 - elapsed) / 60))
            else:
                publish_one(queue, token, chat_id)

    save_json(seen_path, seen)
    save_json(queue_path, queue)
    print("состояние сохранено в state/")


if __name__ == "__main__":
    main()
