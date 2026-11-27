"""Automatic Instagram Reel failover and app share-link regression tests."""
import io
import json
import shutil
import subprocess
import time
import urllib.error
from email.message import Message
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import instagram_vx as vx
import instagram_reel_fallback as mirror
import social
import server

SAMPLE="https://www.instagram.com/reel/DZdOSuOyu2E/"
SHARE="https://www.instagram.com/share/reel/_o22CKDyw"


class _BytesResponse(io.BytesIO):
    def __init__(self, body, content_type):
        super().__init__(body)
        self.status=200
        self.headers={"content-type":content_type,"content-length":str(len(body))}


def test_share_links_accepted_and_profile_routes_normalized():
    checks = [
        (SHARE, "instagram", "_o22CKDyw"),
        ("https://www.instagram.com/share/_o22CKDyw", "instagram", "_o22CKDyw"),
        ("https://www.instagram.com/some_creator/reel/DZdOSuOyu2E/?igsh=x",
         "instagram", "DZdOSuOyu2E"),
    ]
    for url, site, code in checks:
        actual, normalized, ident=social.normalize_url(url)
        assert actual==site and ident==code and normalized.startswith("https://")


def test_share_url_resolves_strict_instagram_redirect(monkeypatch):
    class _RedirectHeader(dict):
        pass
    def fake_open(request,timeout):
        raise urllib.error.HTTPError(request.full_url,302,"Found",
            {"location":"https://www.instagram.com/reel/DB0YWyzPdcX/?igsh=copy"},None)
    monkeypatch.setattr(vx.OPENER,"open",fake_open)
    canonical,ident=vx._parse_post(SHARE)
    assert canonical=="https://www.instagram.com/reel/DB0YWyzPdcX/"
    assert ident=="DB0YWyzPdcX"


def test_share_link_rejects_redirect_outside_instagram(monkeypatch):
    def fake_open(request,timeout):
        raise urllib.error.HTTPError(request.full_url,302,"Found",
            {"location":"https://127.0.0.1/admin"},None)
    monkeypatch.setattr(vx.OPENER,"open",fake_open)
    with pytest.raises(vx.InstagramVXError):
        vx._parse_post(SHARE)


def test_mirror_extracts_explicit_reel_meta(monkeypatch):
    canonical,code=mirror._post_identity(SAMPLE)
    assert code=="DZdOSuOyu2E"
    body=(f'<html><meta property="og:video" content="/videos/{code}"></html>').encode()
    def fake_open(req,timeout):
        assert req.full_url=="https://instagramfix.com/reel/"+code+"/"
        return _BytesResponse(body,"text/html")
    monkeypatch.setattr(mirror.OPENER,"open",fake_open)
    source=mirror._resolve_source(canonical,code,"instagramfix.com")
    assert source=="https://instagramfix.com/videos/"+code


@pytest.mark.parametrize("bad",[
    "http://instagramfix.com/videos/DZdOSuOyu2E",
    "https://instagramfix.com.attacker.net/videos/DZdOSuOyu2E",
    "https://127.0.0.1/videos/DZdOSuOyu2E",
    "/videos/NOT_THE_REQUESTED_POST",
    "https://evil.org/videos/DZdOSuOyu2E",
    "file:///etc/passwd",
])
def test_mirror_rejects_untrusted_media(bad):
    with pytest.raises(mirror.ReelFallbackError):
        mirror._validate_mirror_media_url(bad,"instagramfix.com","DZdOSuOyu2E")


def test_mirror_video_cdn_302_and_bytes(tmp_path,monkeypatch):
    code="DZdOSuOyu2E"
    def fake_open(req,timeout):
        if req.full_url.startswith("https://instagramfix.com/videos/"):
            raise urllib.error.HTTPError(req.full_url,302,"Found",{
                "location":"https://scontent-1.cdninstagram.com/v.mp4?token=123"},None)
        if req.full_url.startswith("https://scontent-1.cdninstagram.com/"):
            return _BytesResponse(b"\x00\x00\x00\x20ftypisom"+b"x"*5000,"video/mp4")
        raise AssertionError("Unexpected request URL")
    monkeypatch.setattr(mirror.OPENER,"open",fake_open)
    out=tmp_path/"source.mp4"
    mirror._receive_video("https://instagramfix.com/videos/"+code,
             "instagramfix.com",out,100_000,time.monotonic()+30,lambda *a:None)
    assert out.stat().st_size>5000


def test_failed_primary_inspect_uses_fallback(monkeypatch):
    def reject(url):
        raise vx.InstagramVXError("first provider could not fetch this Reel")
    def mirror_inspect(url):
        return {"provider":"instagram_mirror","site":"instagram",
                "content_type":"video","id":"DZdOSuOyu2E",
                "duration":0,"duration_unknown":True,
                "qualities":[0],"title":"공개 릴스"}
    def reject_direct(url, limit):
        raise social.SocialError("direct source unavailable")
    monkeypatch.setattr(server,"inspect_instagram_embed",reject)
    monkeypatch.setattr(server,"inspect_instagram_vx",reject)
    monkeypatch.setattr(server,"inspect_social",reject_direct)
    monkeypatch.setattr(server,"inspect_reel_fallback",mirror_inspect)
    client=TestClient(server.app)
    resp=client.post("/api/inspect-social",json={"url":SAMPLE})
    assert resp.status_code==200,resp.text
    assert resp.json()["provider"]=="instagram_mirror"


def test_public_post_direct_gallery_survives_preview_outage(monkeypatch, tmp_path):
    url = "https://www.instagram.com/p/DirectTest01/"
    calls = []

    def preview_down(_url):
        raise vx.InstagramVXError("unavailable")

    def direct(canonical, limit):
        calls.append(canonical)
        assert canonical == url
        return {"id": "DirectTest01", "title": "photo", "provider": "instagram_photo",
                "site": "instagram", "content_type": "photo", "duration": 0,
                "photo_count": 1, "qualities": []}

    def download(canonical, folder, limit, expected_count):
        assert expected_count == 1
        path = folder / "export.jpg"
        path.write_bytes(b"\xff\xd8\xff" + bytes(2048))
        return path, "photo.jpg"

    monkeypatch.setattr(server, "inspect_instagram_embed", preview_down)
    monkeypatch.setattr(server, "inspect_instagram_vx", preview_down)
    monkeypatch.setattr(server, "inspect_social", direct)
    monkeypatch.setattr(server, "download_social_photos", download)
    monkeypatch.setattr(server, "WORKDIR", tmp_path)
    monkeypatch.setattr(server, "_cache", {})
    client = TestClient(server.app)
    info = client.post("/api/inspect-social", json={"url": url + "?fqnt=abc"})
    assert info.status_code == 200 and info.json()["provider"] == "instagram_photo"
    job = client.post("/api/jobs", json={"url": url, "provider": "instagram_photo",
                                        "mode": "photos", "quality": 0})
    assert job.status_code == 202
    path = "/api/jobs/" + job.json()["id"]
    for _ in range(40):
        if client.get(path).json()["state"] == "ready":
            break
        time.sleep(.05)
    result = client.get(path + "/file")
    assert result.status_code == 200 and result.content.startswith(b"\xff\xd8\xff")
    assert calls == [url]


def test_fallback_downloads_reel_through_app(tmp_path,monkeypatch):
    movie=tmp_path/"fixture.mp4"
    subprocess.run(["ffmpeg","-hide_banner","-loglevel","error","-y",
        "-f","lavfi","-i","color=c=black:s=320x180:r=10",
        "-f","lavfi","-i","sine=frequency=600:duration=2",
        "-t","2","-c:v","libx264","-preset","ultrafast",
        "-c:a","aac",str(movie)],check=True,capture_output=True)
    def fake_inspect(url):
        return {"provider":"instagram_mirror","site":"instagram",
                "content_type":"video","id":"DZdOSuOyu2E",
                "duration":0,"duration_unknown":True,
                "qualities":[0],"title":"공개 릴스"}
    def fake_get(url,folder,max_bytes,progress):
        target=folder/"instagram_mirror_source.mp4"
        shutil.copyfile(movie,target)
        return target
    monkeypatch.setattr(server,"inspect_reel_fallback",fake_inspect)
    monkeypatch.setattr(server,"obtain_reel_fallback",fake_get)
    client=TestClient(server.app)
    created=client.post("/api/jobs",json={
        "url":SAMPLE,"provider":"instagram_mirror","mode":"mp4",
        "quality":0})
    assert created.status_code==202,created.text
    job_id=created.json()["id"]
    state={}
    for _ in range(65):
        state=client.get("/api/jobs/"+job_id).json()
        if state["state"] in ("ready","error"):break
        time.sleep(.05)
    assert state["state"]=="ready",state
    file=client.get("/api/jobs/"+job_id+"/file")
    assert file.status_code==200 and len(file.content)>1000
    shutil.rmtree(server.WORKDIR/job_id,ignore_errors=True)
    with server._lock:server._jobs.pop(job_id,None)


def test_silent_instagram_reel_exports_mp4_without_audio(tmp_path):
    import json
    path=tmp_path/"silent.mp4"
    subprocess.run(["ffmpeg","-hide_banner","-loglevel","error","-y",
        "-f","lavfi","-i","color=c=black:s=320x180:r=10:d=2",
        "-t","2","-c:v","libx264","-preset","ultrafast",str(path)
    ],check=True,capture_output=True)
    job=server.Job(id="silent",video_id="DZdOSuOyu2E")
    output=tmp_path/"silent-export.mp4"
    server._encode(job,path,output,mode="mp4",
                   start=0.0,end=2.0,duration=2.0,bitrate=192)
    assert output.is_file() and output.stat().st_size>1000
    result=subprocess.run(["ffprobe","-v","error",
        "-show_entries","stream=codec_type","-of","json",str(output)],
        capture_output=True,text=True,check=True)
    kinds=[x["codec_type"] for x in json.loads(result.stdout)["streams"]]
    assert kinds==["video"]
    with pytest.raises(RuntimeError,match="음성 트랙"):
        server._encode(job,path,tmp_path/"silent.mp3",mode="mp3",
                       start=0.0,end=2.0,duration=2.0,bitrate=192)
