"""Read media explicitly published in the requested post's public Instagram embed."""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from html.parser import HTMLParser

from instagram_vx import InstagramVXError, MAX_ITEMS, OPENER, _cdn_allowed, _parse_post, describe, save_items

MAX_PAGE = 2_800_000
EMBED_FIELDS = re.compile(r'"(?:contextJSON|shortcode_media|xdt_shortcode_media|gql_data)"\s*:\s*')


class _Scripts(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self.in_script = False

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.in_script = True

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_script = False

    def handle_data(self, data):
        if self.in_script and any(key in data for key in ("shortcode", "carousel_media", "contextJSON")):
            self.scripts.append(data)


def _post_nodes(value, shortcode, depth=0):
    if depth >= 45:
        return
    if isinstance(value, dict):
        if value.get("shortcode") == shortcode or value.get("code") == shortcode:
            yield value
        for child in value.values():
            yield from _post_nodes(child, shortcode, depth + 1)
    elif isinstance(value, list):
        for child in value:
            yield from _post_nodes(child, shortcode, depth + 1)
    elif isinstance(value, str) and value.lstrip().startswith(("{", "[")) and shortcode in value:
        try:
            embedded = json.loads(value)
        except (ValueError, RecursionError):
            return
        yield from _post_nodes(embedded, shortcode, depth + 1)


def _asset(node):
    if not isinstance(node, dict):
        return None
    video = (node.get("is_video") is True or node.get("media_type") == 2 or
             str(node.get("__typename", "")).endswith("Video"))
    image = (node.get("is_video") is False or node.get("media_type") == 1 or
             str(node.get("__typename", "")).endswith("Image"))
    if video:
        url, kind = node.get("video_url"), "video"
        candidates = node.get("video_versions") or []
    elif image:
        url, kind = node.get("display_url"), "image"
        versions = node.get("image_versions2") or {}
        candidates = versions.get("candidates", []) if isinstance(versions, dict) else []
    else:
        return None
    if not isinstance(url, str) or not _cdn_allowed(url):
        url = next((c["url"] for c in candidates if isinstance(c, dict)
                    and isinstance(c.get("url"), str) and _cdn_allowed(c["url"])), None)
    return {"type": kind, "cdn_url": url} if url else None


def _manifest(node):
    sidecar = node.get("edge_sidecar_to_children")
    if isinstance(sidecar, dict):
        edges = sidecar.get("edges")
        if not isinstance(edges, list):
            return None
        children = [e.get("node") if isinstance(e, dict) else None for e in edges]
        total = sidecar.get("count")
        page_info = sidecar.get("page_info") or {}
        if isinstance(page_info, dict) and page_info.get("has_next_page"):
            return None
    elif isinstance(node.get("carousel_media"), list):
        children = node["carousel_media"]
        total = node.get("carousel_media_count")
    elif node.get("media_type") == 8 or str(node.get("__typename", "")).endswith("Sidecar"):
        return None
    else:
        children, total = [node], 1
    if len(children) > MAX_ITEMS:
        raise InstagramVXError(f"게시물당 최대 {MAX_ITEMS}개 파일을 지원해요.")
    if not children or (total is not None and str(total) != str(len(children))):
        return None
    result = [_asset(child) for child in children]
    return result if all(result) else None


def parse_embed(document: str, shortcode: str) -> list[dict]:
    scripts = _Scripts()
    scripts.feed(document)
    decoder = json.JSONDecoder()
    for script in scripts.scripts:
        try:
            values = [json.loads(script)]
        except (ValueError, RecursionError):
            values = []
            for match in EMBED_FIELDS.finditer(script):
                try:
                    value, _ = decoder.raw_decode(script, match.end())
                    values.append(value)
                except (ValueError, RecursionError):
                    continue
        for value in values:
            for node in _post_nodes(value, shortcode):
                items = _manifest(node)
                if items:
                    return items
    raise InstagramVXError("공개 임베드에서 게시물의 전체 원본 목록을 확인하지 못했어요.")


def _items(raw_url):
    url, shortcode = _parse_post(raw_url)
    req = urllib.request.Request(url + "embed/captioned/", headers={
        "User-Agent": "FRAME-STUDIO/1.8.5", "Accept": "text/html",
    })
    try:
        with OPENER.open(req, timeout=12) as response:
            if response.status != 200 or response.headers.get_content_type() != "text/html":
                raise InstagramVXError("인스타그램에서 공개 게시물을 확인하지 못했어요.")
            page = response.read(MAX_PAGE + 1)
    except (urllib.error.URLError, OSError):
        raise InstagramVXError("인스타그램 공개 임베드에 연결하지 못했어요.") from None
    if len(page) > MAX_PAGE:
        raise InstagramVXError("인스타그램 게시물 정보가 너무 커요.")
    return shortcode, parse_embed(page.decode("utf-8", "replace"), shortcode)


def inspect(raw_url):
    shortcode, items = _items(raw_url)
    return describe(shortcode, items, "instagram_embed")


def download(raw_url, folder, limit, progress, expected_count):
    shortcode, items = _items(raw_url)
    if expected_count is not None and len(items) != expected_count:
        raise InstagramVXError("게시물의 파일 수가 바뀌었어요. 링크를 다시 불러와 주세요.")
    return save_items(shortcode, items, folder, limit, progress)
