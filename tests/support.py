import json
from copy import deepcopy
from pathlib import Path

from fly.model import Config, Event

ROOT = Path(__file__).parent / "scenarios"


def rows(case="ioc_partial_stop"):
    return [json.loads(line) for line in (ROOT / (case + ".jsonl")).read_text().splitlines()]


def config(**change):
    return Config.parse(rows()[0]["payload"] | change)


def events(case="ioc_partial_stop"):
    return [Event.parse(row) for row in rows(case)]


def command(action="ADD", **kwargs):
    item = deepcopy(rows()[6]["payload"])
    item.update(action=action)
    item.update(kwargs)
    return item
