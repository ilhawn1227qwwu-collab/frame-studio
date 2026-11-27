"""Operator-initiated connectivity check. Emit only status and media shape."""
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from urllib import error, parse, request


ORIGIN = 'https://save.brianrianrehan.com'


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def log(stage, **fields):
    print('FRAME_API_CHECK ' + json.dumps(dict(stage=stage, **fields)), flush=True)


def describe(data):
    def keys(value):
        return sorted(k for k in value if re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,32}', k)) if isinstance(value, dict) else []
    content = data.get('data') or data.get('info') or data.get('media') or {}
    nested = {}
    for key in ['formats', 'qualities', 'videoFormats', 'availableQualities', 'download', 'data']:
        value = (content.get(key) if isinstance(content, dict) else None) or data.get(key)
        if isinstance(value, list) and value:
            nested[key] = keys(value[0]) or type(value[0]).__name__
        elif isinstance(value, dict):
            nested[key] = keys(value)
    err = str(data.get('error') or data.get('message') or '').lower()
    return dict(keys=keys(data), inner=keys(content), nested=nested,
                duration=(content.get('duration') if isinstance(content, dict) else None) if isinstance(content, dict) and isinstance(content.get('duration'),(float,int)) else None,
                kind=next((key for key in ('bot', 'unavailable', 'rate', 'limit', 'unsupported', 'private', 'extract', 'blocked','login','forbidden','timed out') if key in err), 'other') if err else 'none')


def run():
    config = json.loads(os.environ['FRAME_EXPORT_CHECK'])
    if config.get('commit') != os.environ.get('RENDER_GIT_COMMIT'):
        return
    p = parse.urlsplit(config['youtube'])
    video_id = parse.parse_qs(p.query).get('v', [''])[0]
    if not re.fullmatch(r'[-_a-zA-Z0-9]{11}', video_id):
        return
    src = 'https://www.youtube.com/watch?v=' + video_id
    client = request.build_opener(NoRedirect())
    def get_json(path, body=None):
        req = request.Request(ORIGIN + path, data=json.dumps(body).encode() if body else None,
                              headers={'Accept':'application/json','Content-Type':'application/json','User-Agent':'FrameStudio/1.8'})
        try:
            res = client.open(req, timeout=45)
        except error.HTTPError as exc:
            res = exc
        with res:
            raw = res.read(700001)
            try:
                obj = json.loads(raw) if len(raw) <= 700000 else {}
            except ValueError:
                obj = {}
            return res.status, obj if isinstance(obj,dict) else {}, res.headers.get_content_type()
    def same(path):
        parts = parse.urlsplit(parse.urljoin(ORIGIN, str(path or '')))
        if parts.scheme != 'https' or parts.netloc != parse.urlsplit(ORIGIN).netloc or not parts.path.startswith('/api/'):
            return ''
        return parts.path + ('?' + parts.query if parts.query else '')
    code, info, mime = get_json('/api/v1/info', {'url':src})
    log('info', http=code, mime=mime, **describe(info))
    if code != 200 or not info:
        return
    code, job, mime = get_json('/api/v1/download', {'url':src,'format':'video','quality':'360p','outputFormat':'mp4'})
    log('start', http=code, mime=mime, **describe(job))
    if not 200 <= code < 300 or not job:
        return
    payload = job.get('data') if isinstance(job.get('data'),dict) else job
    state = same(payload.get('statusUrl'))
    if not state and re.fullmatch(r'[A-Za-z0-9_-]{1,100}', str(payload.get('downloadId') or '')):
        state = '/api/v1/download/' + payload['downloadId']
    for _ in range(40):
        if payload.get('status') == 'completed':
            break
        if not state or payload.get('status') == 'failed':
            return
        time.sleep(4)
        code, job, mime = get_json(state)
        payload = job.get('data') if isinstance(job.get('data'),dict) else job
        status = payload.get('status')
        log('status', http=code, state=status if status in ('completed','failed','pending','processing','downloading','converting') else 'other', **describe(job))
        if code != 200:
            return
    else:
        return
    path = same(payload.get('downloadUrl'))
    if not path:
        log('file_path', approved=False)
        return
    req = request.Request(ORIGIN+path, headers={'User-Agent':'FrameStudio/1.8'})
    with tempfile.TemporaryDirectory() as temp, client.open(req,timeout=30) as res:
        target=Path(temp)/'test.mp4'
        n=0
        with target.open('wb') as out:
            while piece:=res.read(65536):
                n+=len(piece)
                if n>220*1024*1024:
                    log('size_limit')
                    return
                out.write(piece)
        ff=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_entries','format=duration:stream=codec_type,codec_name','-of','json',str(target)],timeout=20,stderr=subprocess.DEVNULL))
        log('verified', size=n, duration=float(ff['format']['duration']), codecs=[s.get('codec_name') for s in ff['streams']])


if __name__ == '__main__':
    try:
        run()
    except Exception as exc:
        log('stopped', kind=type(exc).__name__, http=getattr(exc,'code',None))
