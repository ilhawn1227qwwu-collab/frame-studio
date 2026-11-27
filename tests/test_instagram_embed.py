import io
import json
import time
import zipfile
from email.message import Message

from fastapi.testclient import TestClient
import pytest

import instagram_embed as embed
import instagram_vx as vx
import server

POST = "PublicTest01"
ORIGIN = "https://www.instagram.com/p/" + POST + "/"
CDN = "https://scontent-test.cdninstagram.com/"
NODES = [
    {"__typename": "GraphImage", "display_url": CDN + "1.jpg"},
    {"__typename": "GraphVideo", "display_url": CDN + "cover.jpg", "video_url": CDN + "2.mp4"},
]


def document(nodes, code=POST):
    media = {"shortcode": code, "__typename": "GraphSidecar", "edge_sidecar_to_children": {
        "count": 2, "edges": [{"node": item} for item in nodes]}}
    data = {"contextJSON": json.dumps({"gql_data": {"shortcode_media": media}})}
    return "<html><script>" + json.dumps(data) + "</script></html>"


def test_manifest_requires_entire_matching_post():
    assert [item["type"] for item in embed.parse_embed(document(NODES), POST)] == ["image", "video"]
    for page in (document(NODES[:1]), document(NODES, "otherPost"), document([
        NODES[0], {"__typename": "GraphVideo", "display_url": CDN + "cover.jpg"}]),
        document([NODES[0], {"is_video": False, "display_url": "https://example.org/untrusted.jpg"}])):
        with pytest.raises(vx.InstagramVXError):
            embed.parse_embed(page, POST)


def test_official_album_to_download_button(monkeypatch, tmp_path):
    html = document(NODES).encode()
    payloads = {CDN + "1.jpg": b"\xff\xd8\xff" + bytes(1000),
                CDN + "2.mp4": b"\x00\x00\x00\x18ftypisom" + bytes(1300)}
    class Response(io.BytesIO):
        status = 200
        def __init__(self, data, mime):
            super().__init__(data)
            self.headers = Message()
            self.headers["Content-Type"] = mime
            self.headers["Content-Length"] = str(len(data))

    def open_public(req, timeout):
        if req.full_url == ORIGIN + "embed/captioned/":
            return Response(html, "text/html")
        data = payloads[req.full_url]
        return Response(data, "video/mp4" if req.full_url.endswith(".mp4") else "image/jpeg")

    monkeypatch.setattr(embed.OPENER, "open", open_public)
    monkeypatch.setattr(server, "WORKDIR", tmp_path)
    monkeypatch.setattr(server, "_cache", {})
    client = TestClient(server.app)
    info = client.post("/api/inspect-social", json={"url": ORIGIN + "?fqnt=x"}).json()
    assert info["provider"] == "instagram_embed" and info["photo_count"] == 2
    assert info["gallery_has_video"] and "cdninstagram" not in json.dumps(info)
    job = client.post("/api/jobs", json={"url": ORIGIN, "provider": info["provider"],
                                        "mode": "photos", "quality": 0})
    assert job.status_code == 202
    path = "/api/jobs/" + job.json()["id"]
    for _ in range(50):
        if client.get(path).json()["state"] == "ready":
            break
        time.sleep(.03)
    result = client.get(path + "/file")
    assert result.status_code == 200
    with zipfile.ZipFile(io.BytesIO(result.content)) as archive:
        assert [archive.read(name) for name in archive.namelist()] == list(payloads.values())
