"""Opt-in client for WebDownloader's documented public single-file API."""
from __future__ import annotations

import http.client
import json
import math
import re
import time
from pathlib import Path
from urllib import error, parse, request

ORIGIN = "https://save.brianrianrehan.com"
API = ORIGIN + "/api/v1"
MAX_JSON = 1_000_000
MAX_TRANSFER_SECONDS = 12 * 60
DOWNLOAD_TIMEOUT = 145


class ExportError(Exception):
    pass


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = request.build_opener(_NoRedirect())


def _source_url(video_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise ExportError("유튜브 영상 주소를 확인해 주세요.")
    return "https://www.youtube.com/watch?v=" + video_id


def _service_url(link) -> str:
    if not isinstance(link, str) or not link or len(link) > 8000:
        raise ExportError("다운로드 서버가 파일 주소를 제공하지 않았어요.")
    url = parse.urljoin(ORIGIN, link)
    parts = parse.urlsplit(url)
    if (parts.scheme != "https" or parts.netloc != "save.brianrianrehan.com"
            or not parts.path.startswith(("/api/", "/download/", "/downloads/", "/files/"))
            or parts.fragment):
        raise ExportError("다운로드 서버에서 파일 주소를 확인하지 못했어요.")
    return url


def _open(url, body=None, *, timeout):
    headers = {"User-Agent": "FrameStudio/1.8", "Accept": "*/*"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = request.Request(url, data=None if body is None else json.dumps(body).encode(), headers=headers)
    try:
        return OPENER.open(req, timeout=timeout)
    except error.HTTPError as exc:
        return exc
    except (OSError, TimeoutError, http.client.HTTPException):
        raise ExportError("다운로드 서버의 응답을 받지 못했어요. 잠시 후 다시 시도해 주세요.") from None


def _read_json(response) -> dict:
    raw = response.read(MAX_JSON + 1)
    if len(raw) > MAX_JSON:
        raise ExportError("다운로드 서버의 응답이 너무 커요.")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        raise ExportError("다운로드 서버의 응답을 읽을 수 없어요.")
    return data


def _http_error(code: int):
    messages = {
        401: "다운로드 서버에서 이 요청을 허용하지 않았어요.",
        403: "다운로드 서버에서 이 영상에 대한 요청을 거부했어요.",
        404: "다운로드 서버에 영상 또는 요청한 파일이 없어요.",
        413: "영상이 다운로드 서버의 파일 크기 제한을 초과했어요.",
        425: "다운로드 서버의 대기 시간이 지났어요. 잠시 후 다시 시도해 주세요.",
        429: "다운로드 서버의 요청 한도에 도달했어요. 잠시 후 다시 시도해 주세요.",
    }
    return ExportError(messages.get(code, "다운로드 서버에서 영상을 가져오지 못했어요.") + f" (HTTP {code})")


def _video_heights(formats):
    heights = set()
    for fmt in formats if isinstance(formats, list) else ():
        if not isinstance(fmt, dict) or not fmt.get("hasVideo"):
            continue
        if str(fmt.get("ext", "")).lower() in ("mhtml", "jpg", "webp") or str(fmt.get("formatId", "")).startswith("sb"):
            continue
        value = str(fmt.get("resolution") or "").lower().strip()
        pair = re.fullmatch(r"(\d{2,5})\s*[x×]\s*(\d{2,5})", value)
        label = re.fullmatch(r"(\d{2,4})p(?:\d{2})?", value)
        height = min(map(int, pair.groups())) if pair else int(label[1]) if label else 0
        if height > 0:
            # The API accepts preset ceilings, including for widescreen/cropped material.
            preset = next((q for q in (360, 480, 720, 1080) if height <= q), None)
            if preset:
                heights.add(preset)
    return sorted(heights)


def inspect(video_id: str, max_duration: int) -> dict:
    with _open(API + "/info", {"url": _source_url(video_id)}, timeout=40) as res:
        if res.status != 200:
            raise _http_error(res.status)
        envelope = _read_json(res)
    item = envelope.get("data")
    if (envelope.get("success") is False or not isinstance(item, dict)
            or item.get("id") != video_id):
        raise ExportError("다운로드 서버에서 이 유튜브 영상의 정보를 확인하지 못했어요.")
    try:
        seconds = float(item.get("durationSeconds") or 0)
    except (TypeError, ValueError, OverflowError):
        seconds = 0
    if item.get("isLive") or not math.isfinite(seconds) or seconds < 1:
        raise ExportError("다운로드 서버에서 재생 시간이 확인되는 공개 영상만 지원해요.")
    if seconds > max_duration:
        raise ExportError(f"이 서버에서는 최대 {max_duration // 60}분 영상까지 저장할 수 있어요.")
    qualities = _video_heights(item.get("formats")) or [0]
    return {
        "id": video_id, "provider": "youtube_export", "site": "youtube",
        "title": str(item.get("title") or "YouTube")[:250],
        "channel": str(item.get("uploader") or "")[:180],
        "duration": int(seconds), "thumbnail": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
        "qualities": qualities, "max_height": max(qualities),
        "note": "WebDownloader에서 공개 영상을 확인했어요. 파일이 준비되면 여기에서 저장할 수 있어요.",
    }


def _save(response, target, maximum, deadline, progress):
    mime = response.headers.get_content_type()
    if (mime.startswith("text/") or mime in ("application/json", "application/xml", "text/xml")
            or response.status != 200):
        raise ExportError("다운로드 서버가 미디어 파일을 반환하지 않았어요.")
    raw_length = response.headers.get("Content-Length", "")
    length = int(raw_length) if raw_length.isascii() and raw_length.isdigit() else 0
    if length > maximum:
        raise ExportError("영상이 서버의 파일 크기 제한을 초과했어요. 더 낮은 화질을 선택해 주세요.")
    total = 0
    with target.open("wb") as dest:
        while True:
            if time.monotonic() >= deadline:
                raise ExportError("파일 전송 시간이 초과됐어요.")
            chunk = response.read(128 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > maximum:
                raise ExportError("영상이 서버의 파일 크기 제한을 초과했어요. 더 낮은 화질을 선택해 주세요.")
            dest.write(chunk)
            if length:
                progress(25 + min(50, 50 * total // length), "원본 파일을 받는 중...")
    if not total or (length and total != length):
        raise ExportError("원본 파일을 끝까지 받지 못했어요.")


def obtain_source(video_id: str, mode: str, quality: int, folder: Path, maximum: int, progress) -> Path:
    audio = mode == "mp3"
    body = {"url": _source_url(video_id), "format": "audio" if audio else "video",
            "outputFormat": "m4a" if audio else "mp4", "quality": "best" if audio or not quality else f"{quality}p"}
    target = folder / ("source.m4a" if audio else "source.mp4")
    deadline = time.monotonic() + MAX_TRANSFER_SECONDS
    endpoint = API + "/download?wait=true&download=true"
    status_url = ""
    file_url = ""
    redirects = 0
    progress(5, "다운로드 서버에서 원본 파일을 준비하고 있어요. 몇 분 걸릴 수 있어요.")
    try:
        while time.monotonic() < deadline:
            timeout = min(DOWNLOAD_TIMEOUT, max(1, deadline - time.monotonic()))
            with _open(endpoint, body, timeout=timeout) as res:
                body = None  # A queued download is started exactly once.
                if res.status in (301, 302, 303, 307, 308):
                    redirects += 1
                    if redirects > 3 or res.status in (307, 308) and endpoint.endswith("download=true"):
                        raise ExportError("다운로드 서버가 파일 대신 다른 요청을 요구했어요.")
                    endpoint = _service_url(res.headers.get("Location"))
                    continue
                if res.status not in (200, 201, 202, 425):
                    raise _http_error(res.status)
                if res.status == 200 and res.headers.get_content_type() != "application/json":
                    _save(res, target, maximum, deadline, progress)
                    return target
                data = _read_json(res)
                job = data.get("data") if isinstance(data.get("data"), dict) else data
                if job.get("status") == "failed" or (res.status != 425 and data.get("success") is False):
                    raise ExportError("다운로드 서버에서 원본 파일을 준비하지 못했어요.")
                if job.get("downloadUrl"):
                    file_url = _service_url(job["downloadUrl"])
                if job.get("status") == "completed":
                    if not file_url or file_url in (endpoint, status_url):
                        raise ExportError("다운로드 서버에서 완성된 파일을 찾지 못했어요.")
                    endpoint = file_url
                    continue
                if job.get("status") == "converting":
                    progress(20, "다운로드 서버에서 파일을 변환하고 있어요.")
                if job.get("statusUrl"):
                    status_url = _service_url(job["statusUrl"])
                elif not status_url:
                    job_id = job.get("downloadId") or job.get("id")
                    if isinstance(job_id, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", job_id):
                        status_url = API + "/download/" + job_id
                if not status_url:
                    if res.status == 425:
                        raise _http_error(425)
                    raise ExportError("다운로드 서버가 작업 번호를 반환하지 않았어요.")
            endpoint = status_url
            time.sleep(4)
        raise ExportError("다운로드 서버에서 시간 내에 파일을 준비하지 못했어요.")
    except (OSError, TimeoutError, http.client.HTTPException):
        raise ExportError("원본 전송이 중단됐어요. 잠시 후 다시 시도해 주세요.") from None
