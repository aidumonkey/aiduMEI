"""Exercise the production editor and URL filters inside headless Chrome."""

from __future__ import annotations

import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlparse

import pytest


ROOT = Path(__file__).resolve().parents[1]
CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")


@pytest.mark.skipif(not CHROME, reason="headless Chrome is unavailable")
def test_vault_editor_and_media_filters_in_real_chrome():
    api_js = (ROOT / "frontend/js/api.js").read_bytes()
    panels_js = (ROOT / "frontend/js/panels.js").read_bytes()
    page = br"""<!doctype html>
<meta charset="utf-8">
<div id="card" class="rec" data-id="mem-1">
  <div class="rtext">truncated card preview</div>
  <div class="racts">actions</div>
</div>
<pre id="result">RUNNING</pre>
<script src="/js/api.js"></script>
<script src="/js/panels.js"></script>
<script>
const result = document.querySelector('#result');
const card = document.querySelector('#card');
let domain = 'bank-a';
let remote = { content: '  full text\nwith ending  ', revision: 'r1' };
let postMode = 'ok';
const posts = [];
const deleteOutcomes = [];
API.parseDomain = function () { return { user_id: 'owner', bank_id: domain }; };
API.get = async function (path) {
  if (path !== '/memory') throw new Error('unexpected GET ' + path);
  return { memory_id: 'mem-1', content: remote.content, revision: remote.revision };
};
API.post = async function (path, payload) {
  if (path === '/delete') return deleteOutcomes.shift();
  if (path !== '/update') throw new Error('unexpected POST ' + path);
  posts.push({ path, payload });
  if (postMode === 'conflict') {
    const error = new Error('stale revision');
    error.status = 409;
    throw error;
  }
  remote = { content: payload.content, revision: 'r2' };
  return { status: 'ok' };
};
window.confirm = function () { return true; };

function check(condition, message) {
  if (!condition) throw new Error(message);
}

async function settle() {
  await new Promise(function (resolve) { setTimeout(resolve, 20); });
}

async function run() {
  await editMemory('mem-1', card);
  let editor = card.querySelector('.editor');
  check(editor, 'editor did not open');
  const text = editor.querySelector('.etext');
  check(text.value === '  full text\nwith ending  ', 'full text or whitespace was lost');
  editor.querySelector('.preview').click();
  check(posts.length === 0, 'identical content sent an update');
  check(editor.querySelector('.confirm').hidden, 'identical content offered a save');

  text.value = '  revised text\nwith ending  ';
  editor.querySelector('.preview').click();
  check(editor.querySelector('.ediff').textContent.includes('full text'), 'old text missing from diff');
  check(editor.querySelector('.ediff').textContent.includes('revised text'), 'new text missing from diff');
  text.value = '  revised text changed after review\nwith ending  ';
  text.dispatchEvent(new Event('input', { bubbles: true }));
  check(editor.querySelector('.confirm').hidden, 'editing after review kept stale confirmation');
  editor.querySelector('.preview').click();
  editor.querySelector('.confirm').click();
  await settle();
  check(posts.length === 1, 'confirmed edit was not sent once');
  check(posts[0].payload.content === '  revised text changed after review\nwith ending  ', 'save changed whitespace');
  check(posts[0].payload.expected_revision === 'r1', 'save omitted the revision');
  check(!card.querySelector('.editor'), 'successful save did not close editor');

  remote = { content: 'newer text from another editor', revision: 'r3' };
  postMode = 'conflict';
  await editMemory('mem-1', card);
  editor = card.querySelector('.editor');
  editor.querySelector('.etext').value = 'my stale draft';
  editor.querySelector('.preview').click();
  editor.querySelector('.confirm').click();
  await settle();
  check(editor.querySelector('.etext').disabled, 'conflict left stale editor writable');
  check(!editor.querySelector('.reread').hidden, 'conflict did not require rereading');
  editor.querySelector('.reread').click();
  await settle();
  check(editor.querySelector('.etext').value === remote.content, 'reread did not load latest full text');
  check(!editor.querySelector('.etext').disabled, 'reread did not unlock editing');

  domain = 'bank-b';
  API.setActiveDomain('bank-b');
  domain = 'bank-a';
  API.setActiveDomain('bank-a');
  editor.querySelector('.preview').click();
  check(editor.querySelector('.preview').disabled, 'domain change did not block save after switching back');
  check(posts.length === 2, 'domain change made an update request');

  const deleteCard = document.createElement('div');
  deleteCard.className = 'rec';
  deleteCard.innerHTML = '<div class="racts">actions</div>';
  document.body.appendChild(deleteCard);
  deleteOutcomes.push({ status: 'not_found' });
  await deleteMemory('missing', deleteCard);
  check(deleteCard.querySelector('.racts').textContent.includes('\u6ca1\u6709\u53d1\u751f\u5220\u9664'), 'not-found delete was shown as success');
  check(deleteCard.style.opacity !== '0.3', 'not-found delete dimmed the record');
  deleteOutcomes.push({ status: 'partial', failed_layers: ['vector'], not_cleared: ['facts'] });
  await deleteMemory('partial', deleteCard);
  check(deleteCard.querySelector('.racts').textContent.includes('vector, facts'), 'partial delete omitted failed layers');
  check(!tombRow({ tombstone_id: 3, content_snapshot: 'expired', can_restore: false }).includes('ract restore'),
    'expired tombstone exposed a restore button');
  check(tombRow({ tombstone_id: 4, content_snapshot: 'available', can_restore: true }).includes('ract restore'),
    'restorable tombstone hid its restore button');

  check(mediaUrlAllowed('https://images.example.test/image.png'), 'valid HTTPS image was rejected');
  check(mediaUrlAllowed(location.origin + '/image.png'), 'same-origin image was rejected');
  check(mediaUrlAllowed('data:image/png;base64,AAAA'), 'raster data image was rejected');
  check(!mediaUrlAllowed('javascript:alert(1)'), 'javascript URL was allowed');
  check(!mediaUrlAllowed('data:image/svg+xml;base64,PHN2Zz4='), 'SVG data URL was allowed');
  const hostile = recordRow({ id: 'id', text: 'safe', factId: '<svg onload=alert(1)>',
    score: '<img src=x onerror=alert(1)>', mediaUrl: 'javascript:alert(1)' });
  check(!hostile.includes('<img src=x'), 'numeric field injected markup');
  check(!hostile.includes('<svg onload'), 'fact id injected markup');
  check(!hostile.includes('class="rec-img"'), 'unsafe image URL rendered an image');

  result.textContent = 'PASS';
  result.dataset.status = 'PASS';
}

run().catch(function (error) {
  result.textContent = 'FAIL: ' + (error.stack || error.message || error);
  result.dataset.status = 'FAIL';
});
</script>
"""
    files = {"/test": page, "/js/api.js": api_js, "/js/panels.js": panels_js}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = files.get(urlparse(self.path).path)
            if body is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8" if self.path == "/test" else "text/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/test"
        completed = subprocess.run(
            [CHROME, "--headless=new", "--no-sandbox", "--disable-gpu",
             "--disable-dev-shm-usage", "--dump-dom", "--virtual-time-budget=5000", url],
            check=False,
            capture_output=True,
            text=True,
            timeout=25,
        )
        assert completed.returncode == 0, completed.stderr[-2000:]
        assert 'data-status="PASS"' in completed.stdout, completed.stdout[-3000:]
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()
