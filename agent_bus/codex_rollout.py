"""Read-only local Codex rollout observations, never a liveness guarantee.

Only turn state and our random queue markers survive parsing; no transcript body
or session credential is stored in the bus/sidecar. Missing logs are unknown.
"""
import json
import os
from pathlib import Path
import re
import time
import uuid

RECENT_WRITE_SECONDS = 120
SCAN_BYTES = 4 * 1024 * 1024
MARKER_RE = re.compile(r'\[bus:q:([0-9a-f]{16})\]')


def marked(message, marker):
    return message + f' [bus:q:{marker}]'


class RolloutReader:
    def __init__(self, root=None):
        self.root = Path(root or os.environ.get('CODEX_HOME') or Path.home() / '.codex') / 'sessions'
        self.cache = {}

    def observe(self, credential, now=None):
        now = time.time() if now is None else now
        try:
            if str(uuid.UUID(credential)) != credential.lower():
                return {'known': False, 'busy': False, 'markers': set()}
        except (ValueError, TypeError, AttributeError):
            return {'known': False, 'busy': False, 'markers': set()}
        saved = self.cache.setdefault(credential, {'path': None, 'searched': None, 'markers': set(),
                                                   'offset': 0, 'active_turn': None, 'signature': None})
        try:
            if saved['path'] is None or not saved['path'].is_file():
                if saved['searched'] is not None and now - saved['searched'] < 30:
                    return {'known': False, 'busy': False, 'markers': set(saved['markers'])}
                saved['searched'] = now
                paths = list(self.root.glob(f'**/rollout-*-{credential.lower()}.jsonl'))
                if not paths:
                    return {'known': False, 'busy': False, 'markers': set(saved['markers'])}
                saved['path'] = max(paths, key=lambda path: path.stat().st_mtime)
            with saved['path'].open('rb') as stream:
                stat = os.fstat(stream.fileno())
                signature = (stat.st_dev, stat.st_ino)
                if saved['signature'] != signature or stat.st_size < saved['offset']:
                    saved.update(offset=0, active_turn=None, signature=signature)
                stream.seek(saved['offset'])
                scanned = 0
                while scanned < SCAN_BYTES:
                    start = stream.tell()
                    line = stream.readline()
                    if not line or not line.endswith(b'\n'):
                        stream.seek(start)  # A partially written JSON event is not consumed.
                        break
                    scanned += len(line)
                    saved['offset'] = stream.tell()
                    if not any(key in line for key in (b'task_started', b'task_complete', b'turn_aborted', b'[bus:q:')):
                        continue
                    try:
                        event = json.loads(line)
                    except (ValueError, UnicodeDecodeError):
                        continue
                    if not isinstance(event, dict) or not isinstance(event.get('payload'), dict):
                        continue
                    payload = event['payload']
                    if event.get('type') == 'event_msg':
                        kind = payload.get('type')
                        turn = payload.get('turn_id') or '__legacy__'
                        if kind == 'task_started':
                            saved['active_turn'] = turn
                        elif kind in ('task_complete', 'turn_aborted') and saved['active_turn'] == turn:
                            saved['active_turn'] = None
                        elif kind == 'user_message' and isinstance(payload.get('message'), str):
                            saved['markers'].update(MARKER_RE.findall(payload['message']))
                    elif event.get('type') == 'response_item' and payload.get('type') == 'message' and payload.get('role') == 'user':
                        parts = payload.get('content')
                        for content in parts if isinstance(parts, list) else []:
                            if isinstance(content, dict) and isinstance(content.get('text'), str):
                                saved['markers'].update(MARKER_RE.findall(content['text']))
                latest = os.fstat(stream.fileno())
                backlog = saved['offset'] < latest.st_size
            return {'known': True, 'busy': bool(saved['active_turn'] is not None or backlog
                                              or now - latest.st_mtime < RECENT_WRITE_SECONDS),
                    'markers': set(saved['markers'])}
        except OSError:
            return {'known': False, 'busy': False, 'markers': set(saved['markers'])}


def pending_queue(state, actor, observation):
    row = state.execute('SELECT * FROM queue_pending WHERE contact_id=? AND binding_id=?',
                        (actor['contact_id'], actor['binding_id'])).fetchone()
    return bool(row and row['marker'] not in observation['markers'])


def reserve_queue(state, actor, now):
    """Called inside the shared sidecar transaction, before spending any step."""
    observation = actor['_queue_observation']
    if observation['busy'] or pending_queue(state, actor, observation):
        return None
    marker = uuid.uuid4().hex[:16]
    state.execute('INSERT OR REPLACE INTO queue_pending VALUES(?,?,?,?,?)',
                  (actor['contact_id'], actor['binding_id'], marker, now, 'reserved'))
    return marker


def finish_queue(state, ticket, outcome):
    marker = ticket.get('queue_marker')
    if not marker:
        return
    if outcome in ('queued', 'timeout'):
        state.execute('UPDATE queue_pending SET result=? WHERE contact_id=? AND marker=?',
                      (outcome, ticket['contact'], marker))
    else:
        state.execute('DELETE FROM queue_pending WHERE contact_id=? AND marker=?',
                      (ticket['contact'], marker))
    # Caller commits alongside its submission/reminder result.
