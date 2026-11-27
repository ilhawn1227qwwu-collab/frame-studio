"""Opt-in alternate extraction via a documented public Invidious instance.

This is for occasional personal, authorized media exports only. The user's
YouTube video ID is forwarded to an independent third party after opting in.
Never forward cookies, site passwords, or user-supplied unvalidated URLs.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

INVIDIOUS_HOST = "yt.chocolatemoo53.com"
COMPANION_HOST = "yt-comp2.chocolatemoo53.com"
INVIDIOUS_ORIGIN = "https://" + INVIDIOUS_HOST
# Published official Invidious instances only. Third-party access is opt-in.
# https://docs.invidious.io/instances/
INVIDIOUS_ORIGINS = (
    INVIDIOUS_ORIGIN,
    "https://invidious.f5.si",
    "https://inv.nadeko.net",
)
INVIDIOUS_HOSTS = frozenset(urllib.parse.urlsplit(url).hostname for url in INVIDIOUS_ORIGINS)
# The hard-coded three-minute pilot limit is no longer necessary.
# Long videos may still exceed the file-size, network, or hosting constraints.
ALT_MAX_SECONDS = min(7200, max(60, int(os.getenv("FRAME_MAX_DURATION", "7200"))))
ALT_MAX_HEIGHT = 1080
ALT_MAX_MEDIA_BYTES = min(220 * 1024 * 1024,
                          max(20 * 1024 * 1024, int(os.getenv("FRAME_MAX_FILE_BYTES", "367001600")) * 2 // 3))
ALT_AUDIO_BYTES = min(110 * 1024 * 1024, ALT_MAX_MEDIA_BYTES)
MAX_TRANSFER_SECONDS = 20 * 60
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
MAX_REDIRECTS = 3
ALLOWED_HOSTS = frozenset((*INVIDIOUS_HOSTS, COMPANION_HOST))


class AlternativeError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(NoRedirect())


def _validate_media_url(url: str) -> str:
    """Allowlist redirects even when the upstream metadata is malicious."""
    parts = urllib.parse.urlsplit(url)
    hostname = (parts.hostname or "").lower()
    trusted_host = (hostname in INVIDIOUS_HOSTS or
                    re.fullmatch(r"yt-comp[0-9]+\.chocolatemoo53\.com", hostname) is not None)
    if (parts.scheme != "https" or not trusted_host
            or parts.port not in (None, 443) or parts.username or parts.password):
        if os.getenv("FRAME_VERIFY_ALT") == "1":
            # Diagnostic logs contain hostname only; signed media URLs are never logged.
            print("FRAME_VERIFY_REDIRECT: " + json.dumps({
                "hostname": hostname[:110], "scheme": parts.scheme, "port": parts.port
            }), flush=True)
        raise AlternativeError("외부 미디어 서버가 신뢰할 수 없는 주소를 반환했어요.")
    return url


def _read_info(video_id: str) -> dict:
    """Try fixed documented public instances, only after the user's opt-in.

    A failure from one instance does not establish that the video is private.
    Only the canonical 11-character video ID is forwarded.
    """
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise AlternativeError("영상 주소를 확인해 주세요.")
    for origin in INVIDIOUS_ORIGINS:
        url = f"{origin}/api/v1/videos/{video_id}?local=true"
        request = urllib.request.Request(url, headers={
            "Accept": "application/json", "User-Agent": "FrameStudio/1.8"
        })
        try:
            with OPENER.open(request, timeout=9) as resp:
                if resp.status != 200 or "json" not in resp.headers.get("content-type", "").lower():
                    continue
                data_bytes = resp.read(700_001)
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError):
            continue
        if len(data_bytes) > 700_000:
            continue
        try:
            info = json.loads(data_bytes)
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(info, dict) or info.get("videoId") != video_id:
            continue
        if info.get("liveNow") or info.get("isUpcoming") or info.get("paid") or info.get("premium"):
            raise AlternativeError("라이브·유료·제한된 영상은 이 경로에서 지원하지 않아요.")
        try:
            duration = int(info.get("lengthSeconds") or 0)
        except (TypeError, ValueError, OverflowError):
            duration = 0
        if not 0 < duration <= ALT_MAX_SECONDS:
            raise AlternativeError(
                f"현재 서버에서는 최대 {ALT_MAX_SECONDS // 60}분 길이의 영상을 지원해요. "
                "영상 길이가 더 길면 별도 서버가 필요해요.")
        # Needed for safely resolving host-relative '/latest_version' media URLs.
        info["_frame_origin"] = origin
        # An instance can reply 200 with an empty or unusable format list.
        # Do not let that hide potentially working streams on another host.
        videos = _candidates(info, "combined")
        if _candidates(info, "audio"):
            videos.extend(_candidates(info, "video"))
        if not any(0 < _video_height(f) <= ALT_MAX_HEIGHT for f in videos):
            continue
        return info
    raise AlternativeError(
        "연결한 외부 공개 영상 서버들이 현재 응답하지 않거나 이 영상을 제공하지 않아요. "
        "유튜브 링크나 영상 길이만의 문제는 아닐 수 있어요. "
        "잠시 후 다시 시도하거나 아래 Cobalt 웹사이트를 이용해 보세요.")

def _video_height(fmt: dict) -> int:
    match = re.search(r"(\d{3,4})p", str(fmt.get("qualityLabel") or fmt.get("resolution") or ""))
    return int(match.group(1)) if match else 0


def _candidates(info: dict, kind: str) -> list[dict]:
    prefix = "audio/" if kind == "audio" else "video/"
    key = "formatStreams" if kind == "combined" else "adaptiveFormats"
    result = []
    for fmt in info.get(key) or []:
        if not isinstance(fmt, dict) or not str(fmt.get("type", "")).startswith(prefix):
            continue
        raw = fmt.get("url")
        if not isinstance(raw, str) or not raw:
            continue
        try:
            _validate_media_url(urllib.parse.urljoin(info.get("_frame_origin", INVIDIOUS_ORIGIN), raw))
        except AlternativeError:
            continue
        result.append(fmt)
    return result


def inspect(video_id: str) -> dict:
    info = _read_info(video_id)
    audios = _candidates(info, "audio")
    videos = _candidates(info, "video") if audios else []
    videos.extend(_candidates(info, "combined"))
    heights = sorted({
        _video_height(fmt) for fmt in videos
        if 0 < _video_height(fmt) <= ALT_MAX_HEIGHT
    })
    if not heights:
        raise AlternativeError("외부 서버에서 추출 가능한 영상·음성 형식을 찾지 못했어요.")
    audio_modes = ["mp3"]
    if any("audio/mp4" in str(x.get("type", "")).lower() for x in audios):
        audio_modes.append("m4a")
    if any("opus" in str(x.get("type", "")).lower() for x in audios):
        audio_modes.append("opus")
    return {
        "audio_modes": audio_modes,
        "id": video_id,
        "title": str(info.get("title") or "제목 없는 영상")[:250],
        "channel": str(info.get("author") or "채널 정보 없음")[:180],
        "duration": int(info["lengthSeconds"]),
        "thumbnail": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
        "qualities": heights,
        "max_height": max(heights),
        "provider": "invidious",
        "notice": f"외부 공개 서버에서 영상 정보를 가져왔어요. 최대 {ALT_MAX_SECONDS // 60}분·{ALT_MAX_HEIGHT}p를 시도할 수 있어요(원본 형식과 서버 용량에 따라 제한). 원본 음성 저장은 추가 압축 없이 처리합니다.",
    }


def _bitrate(fmt: dict) -> int:
    try:
        return max(0, int(float(fmt.get("bitrate") or 0)))
    except (TypeError, ValueError):
        return 0


def _choose_sources(info: dict, mode: str, quality: int) -> tuple[dict | None, dict]:
    audio = _candidates(info, "audio")
    combined = [f for f in _candidates(info, "combined")
                if 0 < _video_height(f) <= ALT_MAX_HEIGHT]
    if mode == "mp4":
        combined = [f for f in combined if _video_height(f) <= quality]
        best = max(combined, key=_video_height, default=None)
        separate_height = max((_video_height(f) for f in _candidates(info, "video")
                               if _video_height(f) <= quality), default=0) if audio else 0
        if best and _video_height(best) >= separate_height:
            return None, best
    elif mode == "mp3" and not audio and combined:
        return None, min(combined, key=_video_height)
    if not audio:
        raise AlternativeError("외부 서버에서 오디오 형식을 찾지 못했어요.")
    aac = [f for f in audio if str(f.get("type", "")).lower().startswith("audio/mp4")]
    opus = [f for f in audio if "opus" in str(f.get("type", "")).lower()]
    if mode == "m4a":
        audio_options = aac
    elif mode == "opus":
        audio_options = opus
    elif mode == "mp4":
        # Prefer AAC to avoid audio re-encoding when remuxing to MP4.
        audio_options = aac or audio
    else:
        # MP3 conversion is lossy. Start from the best *available source*.
        audio_options = audio
    if not audio_options:
        raise AlternativeError("이 영상에서는 선택한 원본 음성 형식을 제공하지 않아요.")
    audio_options.sort(key=lambda f: (_bitrate(f), "opus" in str(f.get("type","")).lower()),
                       reverse=True)
    chosen_audio = audio_options[0]
    if mode != "mp4":
        return None, chosen_audio
    video = [f for f in _candidates(info, "video")
             if 0 < _video_height(f) <= min(quality, ALT_MAX_HEIGHT)]
    if not video:
        raise AlternativeError("선택한 화질에 맞는 영상이 없어요.")
    # Always prefer selected resolution, then mobile-friendly MP4/H.264.
    video.sort(key=lambda f: (
        _video_height(f),
        str(f.get("type", "")).lower().startswith("video/mp4"),
        _bitrate(f)), reverse=True)
    return video[0], chosen_audio


def _download(url: str, output: Path, maximum: int, update: Callable[[int], None],
              origin: str = INVIDIOUS_ORIGIN):
    url = _validate_media_url(urllib.parse.urljoin(origin, url))
    deadline = time.monotonic() + MAX_TRANSFER_SECONDS
    for hop in range(MAX_REDIRECTS + 1):
        request = urllib.request.Request(url, headers={
            "User-Agent": "FrameStudio/1.0", "Accept": "*/*"
        })
        try:
            response = OPENER.open(request, timeout=22)
        except urllib.error.HTTPError as error:
            if error.code in REDIRECT_STATUSES and error.headers.get("location"):
                if hop == MAX_REDIRECTS:
                    raise AlternativeError("외부 서버의 리다이렉트 횟수가 너무 많아요.") from None
                url = _validate_media_url(urllib.parse.urljoin(url, error.headers["location"]))
                continue
            raise AlternativeError(f"외부 미디어 서버가 파일 요청을 거부했어요 (HTTP {error.code}).") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise AlternativeError("외부 미디어 서버 연결에 실패했어요.") from None
        with response:
            if response.status not in (200, 206):
                raise AlternativeError("외부 서버에서 영상 데이터를 받을 수 없어요.")
            content_type = response.headers.get("content-type", "").lower()
            if content_type.startswith(("text/", "application/json")):
                raise AlternativeError("외부 서버가 영상 대신 오류 문서를 반환했어요.")
            size_text = response.headers.get("content-length", "")
            if size_text.isdigit() and int(size_text) > maximum:
                raise AlternativeError("영상 크기가 이 무료 서버의 제한을 초과했어요. 화질을 낮추거나 구간을 줄여주세요.")
            received = 0
            with output.open("wb") as file:
                while True:
                    if time.monotonic() > deadline:
                        raise AlternativeError("외부 서버의 전송 시간 제한을 초과했어요. 더 낮은 화질로 시도해 주세요.")
                    try:
                        chunk = response.read(64 * 1024)
                    except (OSError, TimeoutError):
                        raise AlternativeError("외부 서버의 데이터 전송이 중단됐어요.") from None
                    if not chunk:
                        break
                    received += len(chunk)
                    if received > maximum:
                        raise AlternativeError("영상 파일이 무료 서버의 크기 제한을 초과했어요. 화질을 낮추거나 구간을 줄여주세요.")
                    file.write(chunk)
                    if size_text.isdigit() and int(size_text) > 0:
                        update(min(99, int(100 * received / int(size_text))))
            if not received:
                raise AlternativeError("외부 서버에서 빈 파일을 받았어요.")
        return
    raise AlternativeError("외부 미디어 서버에 연결하지 못했어요.")


def obtain_source(
    video_id: str, mode: str, quality: int, folder: Path,
    update: Callable[[int, str], None],
) -> Path:
    """Download one authorized video, bounded by storage, traffic, and time."""
    info = _read_info(video_id)
    video_format, audio_format = _choose_sources(info, mode, quality)
    origin = info.get("_frame_origin", INVIDIOUS_ORIGIN)
    if video_format is None and audio_format["type"].startswith("video/"):
        source = folder / "alt_combined.media"
        _download(audio_format["url"], source, ALT_MAX_MEDIA_BYTES,
                  lambda percent: update(5 + int(percent * .7), "원본 파일을 받아오는 중..."),
                  origin=origin)
        return source
    audio = folder / ("alt_audio.m4a" if "audio/mp4" in audio_format["type"] else "alt_audio.webm")
    update(5, "외부 서버에서 오디오를 가져오는 중...")
    _download(audio_format["url"], audio, ALT_AUDIO_BYTES,
              lambda percent: update(5 + int(percent * .25), "오디오를 받아오는 중..."),
              origin=origin)
    if mode in ("mp3", "m4a", "opus"):
        return audio
    if audio.stat().st_size >= ALT_MAX_MEDIA_BYTES:
        raise AlternativeError("영상과 오디오 파일이 서버 용량 제한을 초과했어요. 음질을 낮춰 주세요.")

    assert video_format is not None
    video = folder / ("alt_video.mp4" if "video/mp4" in video_format["type"] else "alt_video.webm")
    update(32, "외부 서버에서 영상을 가져오는 중...")
    _download(video_format["url"], video, max(1, ALT_MAX_MEDIA_BYTES - audio.stat().st_size),
              lambda percent: update(32 + int(percent * .43), "영상을 받아오는 중..."),
              origin=origin)
    output = folder / "source.mkv"
    update(76, "영상과 오디오를 합치는 중...")
    try:
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-i", str(video), "-i", str(audio),
            "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
            "-shortest", str(output),
        ], capture_output=True, text=True, check=True, timeout=600)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise AlternativeError("영상과 오디오를 결합하지 못했어요.") from None
    if not output.is_file() or not output.stat().st_size:
        raise AlternativeError("결합된 영상 파일이 생성되지 않았어요.")
    # Keep only the merged source during export so longer videos use less disk space.
    audio.unlink(missing_ok=True)
    video.unlink(missing_ok=True)
    return output
