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


def flush(timeout=20.0):
    """Wait briefly for queued private evidence uploads before process exit."""
    if not os.environ.get('GIT_TOKEN', '').strip() or not _started:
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
        path=_tasks.get()
        while True:
            try:
                upload(path); break
            except Exception as exc:
                code = str(exc) if isinstance(exc, EvidenceError) else type(exc).__name__
                delay = exc.retry_after if isinstance(exc, EvidenceError) else 300
                logging.getLogger(__name__).error(
                    'Private replay upload failed [%s]; local evidence retained; retry in %ss', code, delay)
                time.sleep(delay)
        _tasks.task_done()
        time.sleep(1)  # Pace serialized writes; do not burst the GitHub Contents API.


def archive_payload(payload):
    global _started
    ROOT.mkdir(parents=True,exist_ok=True)
    raw=json.dumps(payload,default=str,sort_keys=True).encode()
    path=ROOT/(datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')+'-'+uuid.uuid4().hex+'.json.gz')
    path.write_bytes(gzip.compress(raw))
    with _lock:
        if not _started:
            threading.Thread(target=worker,daemon=True).start(); _started=True
            for pending in ROOT.glob('*.json.gz'):
                if not pending.with_suffix(pending.suffix+'.uploaded').exists(): _tasks.put(pending)
        else: _tasks.put(path)
    return hashlib.sha256(raw).hexdigest()
