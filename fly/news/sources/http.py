"""Bounded, conditional GETs. Do not follow redirects or links supplied by posts."""

from dataclasses import dataclass, field
from email.parser import BytesHeaderParser
from pathlib import Path
import subprocess
import tempfile
from urllib.parse import urlsplit

from fly.credentials import public_environment

HOSTS = {"www.bls.gov", "www.federalreserve.gov", "fred.stlouisfed.org"}
MAX_BYTES = 3 * 1024**2


@dataclass
class Response:
    status: int
    body: bytes = b""
    validators: dict = field(default_factory=dict)
    retry_after: int = 0


def get(url, validators=None):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc not in HOSTS:
        raise ValueError("UNEXPECTED_ORIGIN")
    with tempfile.TemporaryDirectory() as tmp:
        headers = Path(tmp) / "headers"
        body = Path(tmp) / "body"
        args = [
            "curl",
            "-q",
            "--silent",
            "--proto",
            "=https",
            "--connect-timeout",
            "5",
            "--max-time",
            "12",
            "--max-filesize",
            str(MAX_BYTES),
            "--dump-header",
            str(headers),
            "--output",
            str(body),
            "--write-out",
            "%{http_code}",
        ]
        for name, value in (validators or {}).items():
            if (
                name in ("If-None-Match", "If-Modified-Since")
                and isinstance(value, str)
                and value.isascii()
                and value.isprintable()
                and len(value) < 512
            ):
                args += ["--header", name + ": " + value]
        try:
            p = subprocess.run(
                args + ["--", url],
                capture_output=True,
                timeout=15,
                check=False,
                env=public_environment(),
            )
        except subprocess.TimeoutExpired as exc:
            raise OSError("CURL_TIMEOUT") from exc
        if p.returncode:
            raise OSError(f"CURL_{p.returncode}")
        if headers.stat().st_size > 131072 or (body.exists() and body.stat().st_size > MAX_BYTES):
            raise ValueError("RESPONSE_TOO_LARGE")
        raw = headers.read_bytes().replace(b"\r\n", b"\n").strip().split(b"\n\n")[-1]
        h = BytesHeaderParser().parsebytes(raw.partition(b"\n")[2])
        validators = {
            k: h[v]
            for k, v in (("If-None-Match", "ETag"), ("If-Modified-Since", "Last-Modified"))
            if h.get(v) and h[v].isascii() and h[v].isprintable() and len(h[v]) < 512
        }
        retry = h.get("Retry-After", "")
        return Response(
            int(p.stdout),
            body.read_bytes() if body.exists() else b"",
            validators,
            int(retry) if retry.isdigit() and len(retry) <= 8 else 0,
        )
