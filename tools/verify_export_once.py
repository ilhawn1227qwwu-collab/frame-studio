"""Operator-only export check. No submitted URL, title, or credential is logged."""
import socket
import threading
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path


def run():
    config = json.loads(os.environ['FRAME_EXPORT_CHECK'])
    if not config.get('commit') or config['commit'] != os.getenv('RENDER_GIT_COMMIT'):
        return
    report = os.fdopen(os.dup(sys.stdout.fileno()), 'w', buffering=1)
    # Third-party libraries can print URLs in exceptions and progress output.
    with open(os.devnull, 'w') as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)

    def log(site, stage, **fields):
        print('FRAME_EXPORT_CHECK ' + json.dumps(dict(site=site, stage=stage, **fields)), file=report)

    def inspect_public_response(label, endpoint):
        req = urllib.request.Request(endpoint, headers={'User-Agent': 'FRAME-STUDIO/1.8.5'})
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                body = response.read(1_200_000)
                markers = (b'media_attachments', b'EmbeddedMediaImage', b'edge_sidecar_to_children',
                           b'video_url', b'og:video', b'og:image', b'"title"', b'"media_type"',
                           b'GraphSidecar', b'XDTGraphSidecar', b'contextJSON', b'shortcode_media', b'carousel_media',
                           b'display_url', b'video_versions', b'image_versions2', b'LoginAndSignupPage', b'Page Not Found', b'Instagram Login')
                dest = urllib.parse.urlsplit(response.geturl())
                log(label, 'public_response', status=response.status, mime=response.headers.get_content_type(),
                    login='/accounts/login' in dest.path, matches=[v.decode() for v in markers if v in body])
        except urllib.error.HTTPError as exc:
            log(label, 'public_response', status=exc.code)
        except (OSError, ValueError):
            log(label, 'public_response', status='network_error')

    with tempfile.TemporaryDirectory(prefix='frame-export-check-') as temp:
        # Importing server initializes its workdir. Isolate this process from live jobs.
        tempfile.tempdir = temp
        import server
        from fastapi import HTTPException
        from yt_dlp.version import __version__

        import youtube_export
        from urllib.parse import urlsplit
        saved_open = youtube_export._open
        saved_read = youtube_export._read_json
        seen = set()
        def observe(event, **data):
            key = (event, json.dumps(data, sort_keys=True))
            if key not in seen:
                seen.add(key)
                log('youtube_export', event, **data)
        def trace_open(url, body=None, *, timeout):
            res = saved_open(url, body, timeout=timeout)
            observe('upstream_http', status=res.status, kind=res.headers.get_content_type(), post=body is not None)
            return res
        def trace_json(response):
            data = saved_read(response)
            item = data.get('data') if isinstance(data.get('data'), dict) else data
            if 'status' in item or response.status != 200:
                state = item.get('status')
                err = str(item.get('error') or item.get('message') or data.get('error') or '').lower()
                details = {}
                for k in ('statusUrl', 'downloadUrl'):
                    raw = item.get(k)
                    if not isinstance(raw,str): continue
                    u = urlsplit(raw)
                    static = {'api','v1','v2','file','files','download','downloads','progress','status','media','download-file','public','stream','signed','storage'}
                    details[k] = {'origin': 'same' if not u.netloc or u.netloc == 'save.brianrianrehan.com' else 'other',
                                  'path': '/'.join(p if p in static else '*' for p in u.path.split('/') if p),'query':bool(u.query)}
                observe('upstream_job', state=state if state in ('completed','pending','queued','downloading','processing','converting','failed') else 'unknown',
                        reason=next((x for x in ('quota','rate','limit','failed','bot','not available','queued','timeout','network','format','expired','token','permission','private') if x in err),'none'), **details)
            return data
        youtube_export._open = trace_open
        youtube_export._read_json = trace_json
        from uvicorn import Config, Server
        local_socket = socket.socket()
        local_socket.bind(('127.0.0.1', 0))
        local_socket.listen()
        local_port = local_socket.getsockname()[1]
        local = Server(Config(server.app, access_log=False, log_level='error'))
        threading.Thread(target=local.run, kwargs={'sockets': [local_socket]}, daemon=True).start()
        def fetch_file(job_id):
            req = urllib.request.Request(f'http://127.0.0.1:{local_port}/api/jobs/{job_id}/file')
            if server.SITE_PASSWORD:
                auth = base64.b64encode(('frame:' + server.SITE_PASSWORD).encode()).decode()
                req.add_header('Authorization', 'Basic ' + auth)
            return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=30)
        for site in ('youtube_export',):
            url = config.get(site, config['youtube'])
            stage = 'inspect'
            log(site, 'start', version=__version__)
            try:
                payload = server.InspectRequest(url=url)
                if site == 'youtube_export':
                    info = server.inspect_youtube_file(payload)
                elif site == 'youtube':
                    info = server.inspect(payload)
                elif site == 'youtube_alternate':
                    info = server.inspect_alt(payload)
                else:
                    info = server.inspect_social_post(payload)
                mode = 'photos' if info.get('content_type') == 'photo' else 'mp4'
                qualities = info.get('qualities') or [0]
                quality = max((n for n in qualities if n <= 360), default=min(qualities))
                count = info.get('photo_count') or 1
                log(site, 'inspected', provider=info['provider'], mode=mode, count=count, quality=quality)
                stage = 'job'
                job_id = server.create_job(server.ExtractRequest(
                    url=url, provider=info['provider'], mode=mode, quality=quality))['id']
                deadline = time.monotonic() + 760
                while time.monotonic() < deadline:
                    state = server.job_status(job_id)
                    if state['state'] == 'error':
                        raise ValueError(state.get('error') or 'job error')
                    if state['state'] == 'ready':
                        break
                    time.sleep(1)
                else:
                    raise TimeoutError('job timeout')
                stage = 'file'
                response = server.job_file(job_id)
                destination = Path(temp) / (site + Path(response.path).suffix)
                with fetch_file(job_id) as received, destination.open('wb') as out:
                    if received.status != 200 or not received.headers.get('content-disposition'):
                        raise ValueError('file response')
                    shutil.copyfileobj(received, out)
                size = destination.stat().st_size
                if size == 0:
                    raise ValueError('empty file')
                if destination.suffix == '.zip':
                    with zipfile.ZipFile(destination) as archive:
                        entries = archive.infolist()
                        if len(entries) != count or archive.testzip() or any(e.file_size < 1 for e in entries):
                            raise ValueError('incomplete archive')
                    log(site, 'verified', kind='zip', items=len(entries), bytes=size)
                else:
                    media = json.loads(subprocess.check_output([
                        'ffprobe','-v','error','-show_entries','format=duration:stream=codec_type,codec_name',
                        '-of','json',str(destination)],timeout=24))
                    video = next(s for s in media['streams'] if s['codec_type'] == 'video')
                    duration = float(media['format'].get('duration', 0))
                    if mode == 'mp4' and duration <= 0:
                        raise ValueError('empty duration')
                    log(site, 'verified', kind=destination.suffix, bytes=size,
                        seconds=round(duration,2), codec=video['codec_name'], audio=next((s['codec_name'] for s in media['streams'] if s['codec_type']=='audio'),None))
                shutil.rmtree(server.WORKDIR / job_id, ignore_errors=True)
            except Exception as exc:
                message = exc.detail if isinstance(exc, HTTPException) else str(exc)
                # Only application-authored fixed categories can leave the test process.
                causes = [('외부 공개 영상 서버들이', 'no_external_source'), ('현재 서버에서는 최대', 'duration_limit'), ('봇', 'access_check'), ('재생 정보', 'player_response'),
                          ('접근 권한', 'permission'), ('요청 제한', 'rate_limit'),
                          ('서버 접근', 'origin_access'), ('원본 파일', 'source'),
                          ('유효한', 'url'), ('영상 길이', 'duration'), ('화질', 'format'),
                          ('용량', 'size_limit'), ('공개', 'unavailable'),
                          ('재생 길이', 'duration'), ('요청을 거부', 'origin_access'),
                          ('처리에 실패', 'processing'), ('처리 중', 'busy')]
                causes = [('작업 번호','job_handle'),('파일 주소','file_location'),('완성된 파일','completed_location'),('신뢰','location'),('응답을 받지','timeout'),('작업을 찾','expired'),('연결','network'),('응답을 읽을','bad_json'),('초과됐','timeout'),('원본 파일을 준비하지','upstream_job_failed'),('응답','response'),('트랙','tracks')] + causes
                reason = next((code for token, code in causes if token in str(message)), type(exc).__name__)
                log(site, 'failed', at=stage, reason=reason)
        log('both', 'finished')


if __name__ == '__main__':
    run()
