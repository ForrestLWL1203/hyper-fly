"""VPS-only GitHub source access. The operator login and deploy keys are separate."""

from contextlib import contextmanager
import re
import secrets

from .ssh import _q


REPO = "ForrestLWL1203/hyper-fly"
BRANCH = "main"
KEY_URL = f"https://github.com/{REPO}/settings/keys"
_REMOTE = f"git@github.com:{REPO}.git"
_KEY_DIR = "/root/.ssh/hyper-fly"
# Fixed SSH wire-format header and 32-byte Ed25519 payload, without a comment.
_PUBLIC = r"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-P][A-Za-z0-9+/]{42}"
# https://docs.github.com/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints
_HOST = (
    "github.com ssh-ed25519 "
    "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
)

# Nothing from the operator's Git or SSH configuration, the root login shell,
# other SSH identities or an agent may substitute for the repository key.
_SSH = (
    f"/usr/bin/ssh -F /dev/null -i {_KEY_DIR}/id_ed25519 "
    "-o IdentitiesOnly=yes -o IdentityAgent=none -o BatchMode=yes "
    "-o PreferredAuthentications=publickey -o HostKeyAlgorithms=ssh-ed25519 "
    "-o StrictHostKeyChecking=yes -o UpdateHostKeys=no -o ConnectTimeout=15 "
    f"-o GlobalKnownHostsFile=/dev/null -o UserKnownHostsFile={_KEY_DIR}/known_hosts"
)
_ENV = (
    "/usr/bin/env -i PATH=/usr/bin:/bin HOME=/root LC_ALL=C "
    "GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null "
    "GIT_ALLOW_PROTOCOL=ssh GIT_TERMINAL_PROMPT=0 "
    f"GIT_SSH_COMMAND={_q(_SSH)}"
)

# Run on the VPS. Only the normalized public key can reach stdout.
_KEY_SCRIPT = r"""
import os, re, stat, subprocess, sys
from pathlib import Path

root, host, mode = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
prepare = mode == 'prepare'
os.umask(0o077)

def safe(path, directory=False):
    st = path.lstat()
    if st.st_uid != os.geteuid() or st.st_mode & 0o022:
        sys.exit(1)
    if directory:
        if not stat.S_ISDIR(st.st_mode):
            sys.exit(1)
    elif not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        sys.exit(1)
    return stat.S_IMODE(st.st_mode)

safe(root.parent.parent, True)
for folder in (root.parent, root):
    if prepare:
        folder.mkdir(mode=0o700, exist_ok=True)
    perms = safe(folder, True)
    if folder == root and perms != 0o700:
        sys.exit(1)

known = root / 'known_hosts'
key = root / 'id_ed25519'
pub = root / 'id_ed25519.pub'
if prepare and not os.path.lexists(known):
    with known.open('x') as f:
        f.write(host + '\n')
safe(known)
if known.read_text() != host + '\n':
    sys.exit(1)
if prepare and not os.path.lexists(key) and not os.path.lexists(pub):
    subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', 'hyper-fly',
                    '-f', str(key)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   check=True)
if safe(key) not in (0o400, 0o600):
    sys.exit(1)
safe(pub)
kind, body, *_ = pub.read_text().split()
if not re.fullmatch(sys.argv[4], kind + ' ' + body):
    sys.exit(1)
print(kind, body)
"""


def _run(ex, script, timeout=45):
    # The login directory might itself be an unrelated Git checkout.
    return ex.run(f"cd / && {_ENV} /bin/sh -ec {_q('umask 077; ' + script)}", timeout=timeout)


def is_public_key(value):
    return isinstance(value, str) and re.fullmatch(_PUBLIC, value) is not None


def _public(ex, cfg, *, create=False):
    if cfg.mode != "vps":
        raise ValueError("仅 VPS 使用 GitHub Deploy Key")
    operation = "prepare" if create else "audit"
    result = _run(ex, f"python3 -IB -c {_q(_KEY_SCRIPT)} {_KEY_DIR} {_q(_HOST)} {operation} {_q(_PUBLIC)}")
    public = result.out.strip()
    if not result.ok or not is_public_key(public):
        raise ValueError("请准备 VPS 部署密钥并检查专属 SSH 目录权限及 GitHub 主机密钥")
    return public


def ensure_key(ex, cfg):
    """Generate a key pair once on the target. Register only the public part as read-only."""
    return _public(ex, cfg, create=True)


def audit(ex, cfg):
    """Probe the configured branch without writing keys, host pins or a checkout."""
    try:
        pub = _public(ex, cfg)
    except (ValueError, TimeoutError):
        return False, "请通过准备环境生成 VPS 专属 Deploy Key", ""
    try:
        ok = _run(ex, f"git ls-remote --exit-code {_REMOTE} refs/heads/{BRANCH} >/dev/null").ok
    except TimeoutError:
        ok = False
    if not ok:
        return False, f"请核对只读 Deploy Key、GitHub SSH 连接及 {BRANCH} 分支", pub
    return True, f"{REPO} · {BRANCH} 可读取", pub


@contextmanager
def checkout(ex, cfg, emit):
    """One branch tip per publication, shared by both independent release builders."""
    _public(ex, cfg)
    folder = "/root/.hyper-fly-src-" + secrets.token_hex(16)
    if not _run(ex, f"mkdir -m 700 {folder}").ok:
        raise ValueError("无法创建 VPS 源码临时目录")
    try:
        # Reject tags called 'main', symlinks and gitlinks before materializing files.
        fetch = f"""
git -c core.hooksPath=/dev/null clone -q --depth=1 --single-branch --no-tags \
    --no-checkout --branch {BRANCH} {_REMOTE} {folder} 2>/dev/null
cd {folder}
test "$(git symbolic-ref -q HEAD)" = refs/heads/{BRANCH}
sha=$(git rev-parse --verify HEAD)
tree=$(git ls-tree -r HEAD)
printf '%s\\n' "$tree" | awk '$1!="100644" && $1!="100755" {{exit 1}}'
git -c core.hooksPath=/dev/null checkout -q HEAD -- .
python3 -IB -c 'import shutil; shutil.rmtree(".git")'
printf '%s\\n' "$sha"
"""
        result = _run(ex, fetch, timeout=300)
        sha = result.out.strip()
        if not result.ok or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError(f"无法取得 {REPO} 的 {BRANCH} 安全快照，请检查只读 Deploy Key 和源码")
        emit(f"GitHub · {REPO} · {BRANCH} · {sha[:12]}")
        yield folder, sha
    finally:
        # Never use an executor-supplied path. rmtree refuses symlink roots.
        clean = f"python3 -IB -c 'import shutil,sys; shutil.rmtree(sys.argv[1])' {folder}"
        try:
            cleaned = _run(ex, clean).ok
        except (OSError, TimeoutError):
            cleaned = False
        if not cleaned:
            emit("未能清理本次 VPS 源码临时目录，请检查服务器磁盘")
