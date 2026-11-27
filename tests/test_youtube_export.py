"""Exercise the documented API contract and the actual job/file entry points."""
import io
import json
import subprocess
import time
from email.message import Message

import pytest
from fastapi.testclient import TestClient

import server
import youtube_export as api


VIDEO_ID = 'AbC123_xY-z'
URL = 'https://youtu.be/' + VIDEO_ID + '?si=tracking'
ORIGINAL = 'https://www.youtube.com/watch?v=' + VIDEO_ID


class Response(io.BytesIO):
    def __init__(self, data, mime='application/json', status=200, length=None):
        super().__init__(json.dumps(data).encode() if isinstance(data, dict) else data)
        self.status = status
        self.headers = Message()
        self.headers['Content-Type'] = mime
        if length is not None:
            self.headers['Content-Length'] = str(length)


def metadata(**changes):
    info = {
        'id': VIDEO_ID, 'title': 'Example clip', 'uploader': 'Example', 'durationSeconds': 2,
        'formats': [
            {'ext':'mhtml', 'formatId':'sb0', 'hasVideo':True, 'resolution':'160x90'},
            {'ext':'m4a', 'hasVideo':False, 'resolution':'audio only'},
            {'ext':'mp4', 'hasVideo':True, 'resolution':'640x272'},
            {'ext':'mp4', 'hasVideo':True, 'resolution':'1920x816'},
        ],
    }
    return {'success': True, 'data': {**info, **changes}}


@pytest.mark.parametrize('queued_status', [202, 425])
def test_queued_file_is_polled_without_starting_another_job(monkeypatch, tmp_path, queued_status):
    calls = []
    def exchange(url, body=None, *, timeout):
        calls.append((url, body))
        if len(calls) == 1:
            return Response({'data': {'status':'pending', 'statusUrl':'/api/v1/download/test'}}, status=queued_status)
        if len(calls) == 2:
            return Response({'data': {'status':'completed', 'downloadUrl':'/api/files/test?token=opaque'}})
        return Response(b'bytes', 'video/mp4', length=5)
    monkeypatch.setattr(api, '_open', exchange)
    monkeypatch.setattr(api.time, 'sleep', lambda _: None)
    path = api.obtain_source(VIDEO_ID, 'mp4', 360, tmp_path, 100, lambda *_: None)
    assert path.read_bytes() == b'bytes'
    assert calls[0][1] == {'url': ORIGINAL, 'format':'video', 'outputFormat':'mp4', 'quality':'360p'}
    assert [body for _, body in calls[1:]] == [None, None]


@pytest.mark.parametrize('bad', [
    'https://save.brianrianrehan.com.other.test/api/file',
    'https://save.brianrianrehan.com@other.test/api/file', '//other.test/api/file',
    'http://save.brianrianrehan.com/api/file', '/profile', 'data:text/plain,fake',
])
def test_rejects_untrusted_file_or_job_links(bad):
    with pytest.raises(api.ExportError):
        api._service_url(bad)


@pytest.mark.parametrize('response', [
    lambda: Response({'error':'rate limit'}, status=429),
    lambda: Response(b'<html>error</html>', 'text/html'),
    lambda: Response(b'1234', 'video/mp4', length=9),
    lambda: Response(b'0'*11, 'video/mp4'),
])
def test_rejects_invalid_or_oversized_files(monkeypatch, tmp_path, response):
    monkeypatch.setattr(api, '_open', lambda *_, **__: response())
    with pytest.raises(api.ExportError):
        api.obtain_source(VIDEO_ID, 'mp4', 360, tmp_path, 10, lambda *_: None)


@pytest.mark.parametrize('changes', [{'id':'Other_id123'}, {'durationSeconds':7201}, {'isLive':True}, {'durationSeconds':0}])
def test_wrong_source_and_restrictions(monkeypatch, changes):
    monkeypatch.setattr(api, '_open', lambda *_, **__: Response(metadata(**changes)))
    with pytest.raises(api.ExportError):
        api.inspect(VIDEO_ID,7200)


def test_inspect_export_and_file_include_both_tracks(monkeypatch, tmp_path):
    fixture = tmp_path / 'fixture.mp4'
    subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=s=64x64:r=5',
                    '-f','lavfi','-i','sine=frequency=400','-t','2','-c:v','libx264',
                    '-c:a','aac',str(fixture)], check=True)
    media = fixture.read_bytes()
    calls = []
    def exchange(url, body=None, *, timeout):
        calls.append((url, body))
        if url.endswith('/info'):
            return Response(metadata())
        return Response(media,'video/mp4',length=len(media))
    monkeypatch.setattr(api, '_open', exchange)
    monkeypatch.setattr(server, '_cache', {})
    monkeypatch.setattr(server, 'WORKDIR', tmp_path)
    client = TestClient(server.app)
    resp = client.post('/api/inspect-youtube-export', json={'url': URL})
    assert resp.status_code == 200
    assert resp.json()['qualities'] == [360,1080]
    assert resp.json()['provider'] == 'youtube_export'
    assert calls == [(api.API+'/info', {'url':ORIGINAL})]
    for mode, quality in [('mp4',360), ('mp3',192)]:
        start = client.post('/api/jobs', json={'url':URL,'provider':'youtube_export','mode':mode,'quality':quality})
        assert start.status_code == 202, start.text
        path = '/api/jobs/' + start.json()['id']
        for _ in range(150):
            state = client.get(path).json()
            if state['state'] in ('ready','error'):
                break
            time.sleep(.04)
        assert state['state'] == 'ready', state
        response = client.get(path+'/file')
        assert response.status_code == 200 and response.content
        assert 'attachment' in response.headers['content-disposition']
        output = tmp_path / ('received.'+mode)
        output.write_bytes(response.content)
        assert server._media_codecs(output) == (('h264','aac') if mode=='mp4' else ('','mp3'))
    assert [body['url'] for _,body in calls] == [ORIGINAL]*3
