"""Read-only Unified main-account checks. Only public addresses reach /info."""

from contextlib import closing
from http.client import HTTPSConnection
import json
from queue import Empty, SimpleQueue
import re
from threading import BoundedSemaphore, Thread
import time

from fly.replay import load_json


_LIMIT = 64 * 1024
_TIMEOUT = 12
_SLOTS = BoundedSemaphore(2)
_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")


def _matches(agent, secret):
    if type(secret) is not str or not re.fullmatch(r"(?:0x)?[a-fA-F0-9]{64}", secret):
        return "AGENT_PRIVATE_KEY"
    try:
        from eth_keys import keys
    except ImportError:
        return "AGENT_DEPENDENCY"
    try:
        raw = bytes.fromhex(secret.removeprefix("0x"))
        if not any(raw):
            return "AGENT_PRIVATE_KEY"
        derived = keys.PrivateKey(raw).public_key.to_address()
    except ImportError:
        return "AGENT_DEPENDENCY"
    except Exception:
        # Never serialize the key, a library exception or its traceback.
        return "AGENT_PRIVATE_KEY"
    return None if derived == agent else "AGENT_KEY_MISMATCH"


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _info(conn, deadline, kind, address):
    if conn.sock is None:
        conn.timeout = _remaining(deadline)
        conn.connect()
    conn.sock.settimeout(_remaining(deadline))
    body = json.dumps({"type": kind, "user": address})
    conn.request("POST", "/info", body, {"Content-Type": "application/json"})
    with closing(conn.getresponse()) as response:
        length = response.length
        if response.status != 200 or (length is not None and length > _LIMIT):
            raise ValueError
        raw = response.read(_LIMIT + 1)
        if len(raw) > _LIMIT or (length is not None and length != len(raw)):
            raise ValueError
        return load_json(raw)


def _authorization(conn, deadline, main, agent):
    role = _info(conn, deadline, "userRole", main)
    if role["role"] != "user":
        return "AGENT_NOT_MASTER"
    role = _info(conn, deadline, "userRole", agent)
    if role["role"] != "agent" or role["data"]["user"].lower() != main:
        return "AGENT_OWNER_MISMATCH"
    if _info(conn, deadline, "userAbstraction", main) != "unifiedAccount":
        return "AGENT_NOT_UNIFIED"
    rows = _info(conn, deadline, "extraAgents", main)
    if type(rows) is not list:
        return "AGENT_UNAVAILABLE"
    matches = [row["validUntil"] for row in rows if row["address"].lower() == agent]
    if not matches:
        return "AGENT_NOT_AUTHORIZED"
    (expiry,) = matches
    if type(expiry) is str and re.fullmatch(r"[0-9]{1,15}", expiry):
        expiry = int(expiry)
    if type(expiry) is not int or not 0 < expiry <= 253402300799999:
        return "AGENT_UNAVAILABLE"
    return expiry


def _read_authorization(main, agent):
    # One deadline includes DNS and trickling peers. Bound the worker count
    # even if a resolver outlives the caller. No secret enters the worker.
    deadline = time.monotonic() + _TIMEOUT
    result = SimpleQueue()

    def run():
        try:
            with closing(HTTPSConnection("api.hyperliquid.xyz", timeout=_remaining(deadline))) as conn:
                conn.set_debuglevel(0)
                answer = _authorization(conn, deadline, main, agent)
        except Exception:
            answer = "AGENT_UNAVAILABLE"
        finally:
            _SLOTS.release()
        result.put(answer)

    if not _SLOTS.acquire(blocking=False):
        return "AGENT_UNAVAILABLE"
    try:
        Thread(target=run, daemon=True).start()
    except RuntimeError:
        _SLOTS.release()
        return "AGENT_UNAVAILABLE"
    try:
        return result.get(timeout=_remaining(deadline))
    except (Empty, TimeoutError):
        return "AGENT_UNAVAILABLE"


def verify_agent(main: str, agent: str, secret: str) -> int:
    """Validate the local key and a named mainnet Agent. Return validUntil in UTC ms."""
    for value in (main, agent):
        if type(value) is not str or not _ADDRESS.fullmatch(value) or not int(value, 16):
            raise ValueError("AGENT_ADDRESS")
    main, agent = main.lower(), agent.lower()
    if main == agent:
        raise ValueError("AGENT_ADDRESS")
    error = _matches(agent, secret)
    if error:
        raise ValueError(error)
    result = _read_authorization(main, agent)
    if type(result) is not int:
        raise ValueError(result)
    if result <= time.time_ns() // 1_000_000:
        raise ValueError("AGENT_EXPIRED")
    return result
