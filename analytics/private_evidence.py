"""Private replay bundles. Upload only to a verified private repository."""
import base64
import gzip
import hashlib
import json
import os
from pathlib import Path
import queue
import threading
import urllib.request
import urllib.error
import logging
import time
import uuid
from datetime import datetime, timezone

REPOSITORY='Shashwat-911/Autonomous-Stock-Trading-Evidence'
ROOT=Path('outputs/reporting_private/replay')
_tasks=queue.Queue()
_deferred=[]
_started=False
_lock=threading.Lock()


def health():
    """Public-safe delivery status; no filenames, payloads or credential values."""
    pending=[p for p in ROOT.glob('*.json.gz') if not p.with_suffix(p.suffix+'.uploaded').exists()]
    oldest=min((p.stat().st_mtime for p in pending),default=time.time())
    return {'configured':bool(os.getenv('GIT_TOKEN','').strip()),
            'pending_count':len(pending),'oldest_pending_seconds':max(0,int(time.time()-oldest))}


class EvidenceError(RuntimeError):
    """Safe diagnostic: never include response bodies, URLs, or credentials."""
    def __init__(self, code, retry_after=300):
        super().__init__(code)
        self.retry_after = retry_after


def _request(request):
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        delay = 300 if exc.code in (401, 403, 404, 422) else 60
        try:
            delay = max(delay, int(exc.headers.get('Retry-After', 0)))
        except (TypeError, ValueError, AttributeError):
            pass
        raise EvidenceError('github_http_' + str(exc.code), delay) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise EvidenceError('network_unavailable', 60) from None


def check_configuration():
    if not os.environ.get('GIT_TOKEN', '').strip():
        raise EvidenceError('missing_GIT_TOKEN')


def _verify_private_repo(headers, endpoint):
    repository=_request(urllib.request.Request(endpoint,headers=headers))
    if repository.get('private') is not True:
        raise EvidenceError('destination_not_private')
    return repository


def _upload_bytes(content_loader, remote_relpath, message, allow_update=False):
    check_configuration()
    token=os.environ['GIT_TOKEN'].strip()
    headers={'Authorization':'Bearer '+token,'User-Agent':'private-replay','Accept':'application/vnd.github+json'}
    endpoint='https://api.github.com/repos/'+REPOSITORY
    _verify_private_repo(headers, endpoint)
    content=content_loader() if callable(content_loader) else content_loader
    payload={'message':message,'content':base64.b64encode(content).decode()}
    url=endpoint+'/contents/'+remote_relpath.lstrip('/')
    try:
        _request(urllib.request.Request(url,data=json.dumps(payload).encode(),headers=headers,method='PUT'))
    except EvidenceError as exc:
        if str(exc) not in ('github_http_409', 'github_http_422'):
            raise
        existing = _request(urllib.request.Request(url, headers=headers))
        digest = hashlib.sha1(b'blob '+str(len(content)).encode()+b'\0'+content).hexdigest()
        if existing.get('sha') == digest:
            return
        if allow_update and existing.get('sha'):
            payload['sha'] = existing['sha']
            _request(urllib.request.Request(url,data=json.dumps(payload).encode(),headers=headers,method='PUT'))
            return
        raise EvidenceError('remote_content_conflict') from None


def upload(path):
    _upload_bytes(path.read_bytes, 'bundles/'+path.name[:8]+'/'+path.name, 'archive replay '+path.stem, allow_update=False)
    path.with_suffix(path.suffix+'.uploaded').touch()


def upload_session_log(path):
    """Upload a session log to the verified private evidence repository."""
    log_path=Path(path)
    if not log_path.is_file() or log_path.stat().st_size == 0:
        return False
    _upload_bytes(log_path.read_bytes, 'logs/'+log_path.name, 'archive session log '+log_path.stem, allow_update=True)
    return True


def fetch_private_text(remote_relpath):
    """Read a text artifact from the verified private evidence repository, if present."""
    check_configuration()
    token=os.environ['GIT_TOKEN'].strip()
    headers={'Authorization':'Bearer '+token,'User-Agent':'private-replay','Accept':'application/vnd.github+json'}
    endpoint='https://api.github.com/repos/'+REPOSITORY
    _verify_private_repo(headers, endpoint)
    data=_request(urllib.request.Request(endpoint+'/contents/'+remote_relpath.lstrip('/'),headers=headers))
    encoded=data.get('content','')
    if not encoded:
        raise EvidenceError('empty_remote_content')
    return base64.b64decode(encoded).decode('utf-8', errors='replace')


def upload_batch(paths):
    """Commit multiple replay bundles in one Git tree/commit via Git Data API."""
    seen = set()
    pending = []
    for raw_path in paths:
        path = Path(raw_path)
        key = str(path)
        if key in seen or path.with_suffix(path.suffix + '.uploaded').exists():
            continue
        seen.add(key)
        pending.append(path)
    if not pending:
        return 0
    check_configuration()
    token = os.environ['GIT_TOKEN'].strip()
    headers = {
        'Authorization': 'Bearer ' + token,
        'User-Agent': 'private-replay',
        'Accept': 'application/vnd.github+json',
    }
    endpoint = 'https://api.github.com/repos/' + REPOSITORY
    repo = _verify_private_repo(headers, endpoint)
    if len(pending) == 1:
        upload(pending[0])
        return 1
    items = [(p, p.read_bytes()) for p in pending if p.is_file()]
    if not items:
        return 0
    if len(items) == 1:
        upload(items[0][0])
        return 1
    branch = repo.get('default_branch') or 'main'
    blob_entries = []
    for path, content in items:
        blob = _request(urllib.request.Request(
            f'{endpoint}/git/blobs',
            data=json.dumps({'content': base64.b64encode(content).decode(), 'encoding': 'base64'}).encode(),
            headers=headers,
            method='POST',
        ))
        blob_entries.append({
            'path': f'bundles/{path.name[:8]}/{path.name}',
            'mode': '100644',
            'type': 'blob',
            'sha': blob['sha'],
        })
    for attempt in range(2):
        ref = _request(urllib.request.Request(f'{endpoint}/git/ref/heads/{branch}', headers=headers))
        head_sha = ref['object']['sha']
        commit = _request(urllib.request.Request(f'{endpoint}/git/commits/{head_sha}', headers=headers))
        base_tree = commit['tree']['sha']
        tree = _request(urllib.request.Request(
            f'{endpoint}/git/trees',
            data=json.dumps({'base_tree': base_tree, 'tree': blob_entries}).encode(),
            headers=headers,
            method='POST',
        ))
        new_commit = _request(urllib.request.Request(
            f'{endpoint}/git/commits',
            data=json.dumps({
                'message': f'archive replay batch ({len(items)} files)',
                'tree': tree['sha'],
                'parents': [head_sha],
            }).encode(),
            headers=headers,
            method='POST',
        ))
        try:
            _request(urllib.request.Request(
                f'{endpoint}/git/refs/heads/{branch}',
                data=json.dumps({'sha': new_commit['sha'], 'force': False}).encode(),
                headers=headers,
                method='PATCH',
            ))
            break
        except EvidenceError as exc:
            if attempt == 0 and str(exc) in ('github_http_409', 'github_http_422'):
                continue
            raise
    for path, _ in items:
        path.with_suffix(path.suffix + '.uploaded').touch()
    return len(items)


def enqueue_pending():
    """Flush any scan-deferred bundles into the background upload queue."""
    global _started
    with _lock:
        had_items = False
        while _deferred:
            item = _deferred.pop(0)
            if not item.with_suffix(item.suffix + '.uploaded').exists():
                _tasks.put(item)
                had_items = True
        if had_items and not _started:
            threading.Thread(target=worker, daemon=True).start()
            _started = True


def flush(timeout=20.0):
    """Wait briefly for queued private evidence uploads before process exit."""
    if not os.environ.get('GIT_TOKEN', '').strip():
        return 0
    enqueue_pending()
    if not _started:
        return 0
    deadline = time.monotonic() + max(0.0, float(timeout))
    while time.monotonic() < deadline:
        pending = health()['pending_count']
        if pending == 0:
            return 0
        time.sleep(0.25)
    return health()['pending_count']


def worker():
    while True:
        first=_tasks.get()
        # Let a single scan's remaining enqueued bundles settle before committing.
        time.sleep(0.25)
        batch=[first]
        while len(batch) < 50:
            try:
                batch.append(_tasks.get_nowait())
            except queue.Empty:
                break
        while True:
            try:
                upload_batch(batch); break
            except Exception as exc:
                code = str(exc) if isinstance(exc, EvidenceError) else type(exc).__name__
                delay = exc.retry_after if isinstance(exc, EvidenceError) else 300
                logging.getLogger(__name__).error(
                    'Private replay upload failed [%s]; local evidence retained; retry in %ss', code, delay)
                time.sleep(delay)
        for _ in batch:
            _tasks.task_done()
        time.sleep(1)  # Pace serialized writes; do not burst the GitHub Contents API.


def archive_payload(payload, enqueue=True):
    global _started
    ROOT.mkdir(parents=True,exist_ok=True)
    raw=json.dumps(payload,default=str,sort_keys=True).encode()
    path=ROOT/(datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')+'-'+uuid.uuid4().hex+'.json.gz')
    path.write_bytes(gzip.compress(raw))
    with _lock:
        if not _started:
            threading.Thread(target=worker,daemon=True).start(); _started=True
            for pending in sorted(ROOT.glob('*.json.gz')):
                if pending != path and not pending.with_suffix(pending.suffix+'.uploaded').exists():
                    _tasks.put(pending)
        if enqueue:
            _tasks.put(path)
        else:
            _deferred.append(path)
    return hashlib.sha256(raw).hexdigest()
