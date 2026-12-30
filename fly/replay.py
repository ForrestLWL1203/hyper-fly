"""Strict JSONL ingestion and virtual-clock replay."""

import json
from itertools import groupby
from pathlib import Path

from .model import Event, check


def _pairs(pairs):
    row = {}
    for k, v in pairs:
        check(k not in row, "DUPLICATE_FIELD:" + k)
        row[k] = v
    return row


def _invalid_number(value):
    raise ValueError("DECIMAL_STRING_REQUIRED:" + value)


def load_json(line):
    return json.loads(
        line, object_pairs_hook=_pairs, parse_float=_invalid_number, parse_constant=_invalid_number
    )


def load_events(path):
    inputs = []
    with Path(path).open(encoding="utf-8") as src:
        for number, line in enumerate(src, 1):
            if not line.strip():
                continue
            try:
                inputs.append(Event.parse(load_json(line)))
            except (ValueError, ArithmeticError) as err:
                raise ValueError(f"{path}:{number}: {err}") from err
    check(inputs, "EMPTY_FILE")
    return inputs


def replay(store, events):
    for _, group in groupby(events, lambda e: e.recv_ms):
        store.apply_group(list(group))
    return store.state


def local_event(state, kind, payload, at_ms=None):
    seq = state.seq + 1
    when = state.now + 1 if at_ms is None else at_ms
    check(when > state.now, "CLOCK_NOT_ADVANCING")
    return Event.parse(
        dict(event_id=f"manual-{seq}-{when}", seq=seq, recv_ms=when, kind=kind, payload=payload)
    )
