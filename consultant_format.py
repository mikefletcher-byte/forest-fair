"""Render untrusted consultant replies for Telegram and plain-text chats."""

import re
from html import escape
from html.parser import HTMLParser
from urllib.parse import urlsplit


STOREFRONT_URL = "https://forest-fair.ru/"
OLD_STOREFRONT = re.compile(
    r"(?<![\w/.:@-])(?:https?://)?mikefletcher-byte\.github\.io\b(?:/forest-fair)?/?(?![\w.-])",
    re.IGNORECASE,
)
MARKDOWN_LINK = re.compile(r"\[([^\[\]\n]+)\]\(([^\s()]+)\)")
ESCAPED_TAG = re.compile(r"&lt;(/?[a-zA-Z][^<>\n]*?)&gt;")
MARKED_SECTION = re.compile(r"<!\[[^>]*>")


def safe_url(url):
    if not url or re.search(r"[\s\x00-\x1f\x7f\\<>]", url):
        return None
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
            return None
        if parsed.hostname == "mikefletcher-byte.github.io":
            return STOREFRONT_URL
    except ValueError:
        return None
    return url


class ReplyParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.anchor = None
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "iframe"}:
            self.hidden.append(tag)
        elif not self.hidden:
            if tag == "a":
                self.handle_endtag("a")
                self.anchor = (safe_url(dict(attrs).get("href")), [])
            elif tag in {"br", "p", "div", "li"}:
                self.handle_data("\n")

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
        elif tag == "a" and self.anchor is not None:
            url, label = self.anchor
            self.parts.append(("".join(label) or url or "", url))
            self.anchor = None
        elif tag in {"p", "div", "li"}:
            self.handle_data("\n")

    def handle_data(self, data):
        if self.hidden:
            return
        if self.anchor is not None:
            self.anchor[1].append(data)
        else:
            start = 0
            for match in MARKDOWN_LINK.finditer(data):
                self.parts.append((data[start:match.start()], None))
                self.parts.append((match[1], safe_url(match[2])))
                start = match.end()
            self.parts.append((data[start:], None))


def format_reply(text):
    """Return safe Telegram HTML and a plain-text version with visible URLs."""
    parser = ReplyParser()
    parser.feed(MARKED_SECTION.sub("", ESCAPED_TAG.sub(r"<\1>", text)))
    parser.close()
    parser.handle_endtag("a")
    telegram, plain = [], []
    for label, url in parser.parts:
        label = OLD_STOREFRONT.sub(STOREFRONT_URL, label)
        # HTMLParser returns unfinished tags at EOF as text.
        label = re.sub(r"</?[a-zA-Z][^<>\n]*(?:>|$)", "", label)
        if url:
            telegram.append(f'<a href="{escape(url, quote=True)}">{escape(label or url)}</a>')
            plain.append(f"{label}: {url}" if label and label != url else url)
        else:
            telegram.append(escape(label))
            plain.append(label)
    return "".join(telegram).strip(), "".join(plain).strip()
