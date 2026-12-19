"""Read Codex desktop acknowledgements without changing Codex or board state."""

import json
import re
import sqlite3

from codex_meta import _READ_ERRORS, _rows, _valid_id


def _completed(history_db, keys):
    # A desktop receipt may point at a delegated result. It can bound earlier
    # replies, but is never an eligible board event itself.
    query = """
        SELECT t.thread_id, t.turn_id, t.rollout_ordinal, {end}, t.completed_at,
               length(trim(t.first_user_item_id))>0
                   AND (t.root_turn_id IS NULL OR t.root_turn_id=t.turn_id) AS eligible
        FROM json_each(?) threads
        CROSS JOIN json_each(threads.value) turns
        CROSS JOIN thread_turns t
        WHERE t.thread_id=threads.key AND t.turn_id=turns.value
          AND t.status='completed' AND t.started_at<=t.completed_at
          AND length(trim(t.final_agent_item_id))>0
    """
    params = (json.dumps(keys),)
    try:
        return _rows(history_db, query.format(end='t.rollout_end_ordinal'), params)
    except sqlite3.OperationalError as exc:
        if 'no such column: t.rollout_end_ordinal' not in str(exc):
            raise
        # Without end positions only ordinary serial user turns can be ordered.
        return _rows(history_db, query.format(end='t.rollout_ordinal') + ' AND eligible', params)


def covered_turns(home, history_db, turns):
    """Return only confirmed (thread, turn) pairs covered by a durable receipt."""
    candidates = {}
    for tid, turn, ended in turns:
        if _valid_id(tid) and _valid_id(turn) and type(ended) is int and ended > 0:
            candidates.setdefault(tid, {})[turn] = ended
    if not candidates:
        return set()

    try:
        state = max((p for p in home.glob('state_*.sqlite')
                     if re.fullmatch(r'state_[0-9]+\.sqlite', p.name)),
                    key=lambda p: int(p.stem[6:]), default=None)
        if state is None:
            return set()
        # SQL NULL means read through last_published_turn. An empty string is
        # the desktop's explicit "unread from thread start" marker.
        receipts = {}
        for tid, first, last in _rows(state, """
            SELECT thread_id, first_unread_turn, last_published_turn
            FROM thread_read_receipts WHERE thread_id IN (SELECT value FROM json_each(?))
            GROUP BY thread_id HAVING count(*)=1 AND typeof(revision)='text' AND length(trim(revision))>0
        """, (json.dumps(list(candidates)),)):
            if _valid_id(last) and (first is None or _valid_id(first)):
                receipts[tid] = first, last
        if not receipts:
            return set()

        # Include both edges even if the board already acknowledged them.
        # Host completion times have second precision and cannot order replies.
        keys = {tid: list(set(candidates[tid]).union([last], [first] if first else []))
                for tid, (first, last) in receipts.items()}
        rows = _completed(history_db, keys)
    except _READ_ERRORS:
        return set()

    positions = {}
    starts, ends, conflicts = set(), set(), set()
    for tid, turn, start, end, ended, eligible in rows:
        if (type(start) is not int or type(end) is not int or not 0 <= start <= end
                or type(ended) is not int or ended <= 0 or (tid, turn) in positions
                or (tid, start) in starts or (tid, end) in ends):
            conflicts.add(tid)
            continue
        starts.add((tid, start))
        ends.add((tid, end))
        positions[tid, turn] = start, end, ended, eligible

    read = set()
    for tid, (first, last) in receipts.items():
        published = positions.get((tid, last))
        if not published or tid in conflicts:
            continue
        start_limit, end_limit = published[:2]
        if first is not None:
            unread = positions.get((tid, first))
            if not unread or unread[0] > start_limit or unread[1] > end_limit:
                continue
            start_limit, end_limit = unread[0] - 1, unread[1] - 1
        for turn, ended in candidates[tid].items():
            pos = positions.get((tid, turn))
            if pos and pos[3] and pos[2] == ended and pos[0] <= start_limit and pos[1] <= end_limit:
                read.add((tid, turn))
    return read
