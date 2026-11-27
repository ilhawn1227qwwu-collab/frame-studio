"""Exercise mobile downloads in Chrome against local API fixtures."""
from io import BytesIO
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from zipfile import ZipFile

from playwright.sync_api import expect, sync_playwright


def check_downloads(page, temp):
    video = temp / 'clip.mp4'
    subprocess.run([
        'ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', 'color=s=64x64:r=4',
        '-f', 'lavfi', '-i', 'sine', '-t', '1', '-c:v', 'libx264', '-c:a', 'aac', str(video),
    ], check=True)
    gallery = BytesIO()
    with ZipFile(gallery, 'w') as archive:
        for name in ['one.jpg', 'two.jpg', 'three.jpg']:
            archive.writestr(name, b'example')
    fixtures = {'mp4': ('clip.mp4', video.read_bytes()), 'photos': ('post.zip', gallery.getvalue())}
    static = Path(__file__).resolve().parents[1] / 'static'
    calls, jobs, errors = [], [], []
    page.on('pageerror', lambda exc: errors.append(str(exc)))

    def handle(route):
        url = urlsplit(route.request.url)
        if url.hostname != 'verify.test':
            return route.abort()
        path = url.path
        calls.append(path)
        if path == '/':
            return route.fulfill(path=static / 'index.html', content_type='text/html; charset=utf-8')
        if path.startswith('/static/'):
            return route.fulfill(path=static / Path(path).name)
        if path == '/api/health':
            return route.fulfill(json={'ok': True, 'js_runtime': 'node', 'max_duration': 7200})
        if path.startswith('/api/inspect'):
            photo = path == '/api/inspect-social'
            return route.fulfill(json={
                'provider': 'instagram_embed' if photo else 'youtube_export',
                'site': 'instagram' if photo else 'youtube', 'content_type': 'photo' if photo else 'video',
                'id': 'Test1234567', 'title': 'Example', 'duration': 0 if photo else 1,
                'photo_count': 3 if photo else 0, 'qualities': [] if photo else [360, 720, 1080],
            })
        if path == '/api/jobs':
            jobs.append(route.request.post_data_json)
            return route.fulfill(status=202, json={'id': str(len(jobs))})
        if path.endswith('/file'):
            job = jobs[int(path.split('/')[3]) - 1]
            name, data = fixtures[job['mode']]
            return route.fulfill(body=data, headers={
                'Content-Disposition': 'attachment; filename=' + name, 'Content-Type': 'application/octet-stream',
            })
        if path.startswith('/api/jobs/'):
            running = calls.count(path) == 1
            return route.fulfill(json={'state': 'running' if running else 'ready', 'progress': 10 if running else 100})
        return route.fulfill(status=404)

    page.route('**/*', handle)
    page.goto('http://verify.test/')
    for url, endpoint, provider, mode, quality in [
        ('https://youtu.be/Test1234567?si=sample', '/api/inspect-youtube-export', 'youtube_export', 'mp4', 360),
        ('https://www.instagram.com/p/Example01/?fqnt=sample', '/api/inspect-social', 'instagram_embed', 'photos', 0),
    ]:
        page.locator('#urlInput').fill(url)
        assert page.locator('#youtubePrivacy').is_visible() == (mode == 'mp4')
        page.locator('#inspectBtn').click()
        expect(page.locator('#optionsSection')).to_be_visible()
        assert calls.count(endpoint) == 1
        page.locator('#rightsCheck').check()
        page.locator('#exportBtn').click()
        expect(page.locator('#downloadLink')).to_be_visible()
        with page.expect_download() as event:
            page.locator('#downloadLink').click()
        download = event.value
        assert (download.suggested_filename, Path(download.path()).read_bytes()) == fixtures[mode]
        job = jobs[-1]
        assert (job['url'], job['provider'], job['mode'], job['quality']) == (url, provider, mode, quality)
    page.locator('#urlInput').fill('https://youtu.be/Test1234567')
    page.locator('#youtubeOptions summary').click()
    for button, path in [('#directBtn', '/api/inspect'), ('#directAltBtn', '/api/inspect-alt')]:
        page.locator(button).click()
        expect(page.locator('#optionsSection')).to_be_visible()
        assert calls.count(path) == 1
    assert not errors, errors


if __name__ == '__main__':
    with TemporaryDirectory() as temp, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=shutil.which('google-chrome') or None)
        page = browser.new_page(viewport={'width': 390, 'height': 844}, is_mobile=True,
                                has_touch=True, accept_downloads=True)
        check_downloads(page, Path(temp))
        browser.close()
