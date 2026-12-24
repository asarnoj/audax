"""Puts the keys from agent.health_auth on the Pi (docs/TRAINING.md). Run on the computer you deploy from:

    uv run python -m agent.health_install

Paste the three HEALTH_ lines when asked; nothing pasted is shown. The encryption key is taken from
~/.config/audax/health.key here, or pasted too. They are checked against each other before anything is sent, go to
the Pi over ssh, and never on a command line. Every other line in the Pi's .env is left as it was.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from agent.health import ENV, SEALED

KEY = re.compile(r"(?<![\w-])[\w-]{43}=(?![\w=-])")
# Runs on the Pi. The secrets come on stdin; both files are written whole and readable by their owner alone.
REMOTE = r"""
import json, os, sys
from pathlib import Path
d = json.load(sys.stdin)
def write(path, text):
    tmp = path.with_name(path.name + ".new")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(text)
    tmp.replace(path)
env = Path(".env")
if not env.is_file():
    sys.exit("hittar ingen .env i " + os.getcwd())
key = Path.home() / ".config" / "audax" / "health.key"
key.parent.mkdir(parents=True, exist_ok=True)
write(key, d["key"] + "\n")
kept = [l for l in env.read_text().splitlines() if l.split("=", 1)[0].strip() not in d["env"]]
write(env, "\n".join(kept + [k + "=" + v for k, v in d["env"].items()]) + "\n")
"""


def take(line: str, got: dict[str, str]) -> str | None:
    """The name of what a pasted line held, if anything."""
    line = line.replace("\x1b[200~", "").replace("\x1b[201~", "").strip()   # some terminals wrap what is pasted
    name, _, value = line.partition("=")
    if name in ENV and value.strip():
        got[name] = value.strip()
        return name
    if name not in ENV and (m := KEY.search(line)):
        got["key"] = m.group()
        return "key"
    return None


def fits(got: dict[str, str]) -> bool:
    try:
        Fernet(got["key"]).decrypt(got["HEALTH_REFRESH_TOKEN"].removeprefix(SEALED).encode())
        return got["HEALTH_REFRESH_TOKEN"].startswith(SEALED)
    except (InvalidToken, ValueError):
        return False


@contextmanager
def unseen():
    """Nothing typed or pasted is echoed."""
    if not sys.stdin.isatty():
        yield
        return
    import termios

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    new = termios.tcgetattr(fd)
    new[3] &= ~termios.ECHO
    termios.tcsetattr(fd, termios.TCSADRAIN, new)
    try:
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def pi() -> tuple[str, str]:
    """Host and folder, as deploy/deploy.sh finds them."""
    conf = dict(os.environ)
    path = Path(__file__).resolve().parent.parent / ".deploy.env"
    if path.is_file():
        for line in path.read_text().splitlines():
            name, eq, value = line.removeprefix("export ").partition("=")
            if eq and not name.lstrip().startswith("#"):
                conf[name.strip()] = value.strip().strip("\"'")
    if not conf.get("PI_HOST"):
        sys.exit("Sätt PI_HOST=user@host i .deploy.env.")
    return conf["PI_HOST"], conf.get("PI_DIR") or "Projekt/audax"


def main() -> None:
    host, folder = pi()
    got: dict[str, str] = {}
    local = Path.home() / ".config" / "audax" / "health.key"
    if local.is_file():
        take(local.read_text(), got)
    need = [*ENV, "key"]
    print("Klistra in de tre raderna som börjar med HEALTH_ och tryck Enter. Det du klistrar in syns inte."
          + ("" if "key" in got else "\nKlistra också in raden som börjar med mkdir."))
    with unseen():
        while missing := [n for n in need if n not in got]:
            line = sys.stdin.readline()
            if not line:
                sys.exit("Avbrutet. Det här saknas: " + ", ".join(missing))
            if name := take(line, got):
                print(f"  ✓ {'krypteringsnyckeln' if name == 'key' else name}", flush=True)
    if not fits(got):
        sys.exit("Krypteringsnyckeln och HEALTH_REFRESH_TOKEN hör inte ihop. De måste komma från samma körning av "
                 "agent.health_auth. Inget är skickat.")
    print("Nycklarna hör ihop. Skickar till Pi:n …", flush=True)
    r = subprocess.run(["ssh", "-o", "ConnectTimeout=10", host, f"cd {shlex.quote(folder)} && python3 -c {shlex.quote(REMOTE)}"],
                       input=json.dumps({"key": got["key"], "env": {n: got[n] for n in ENV}}), text=True)
    if r.returncode:
        sys.exit("Det gick inte. Pi:n svarade med felet ovan.")
    print("Klart. Nycklarna ligger på Pi:n och börjar gälla när motorn startas om.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nAvbrutet. Inget är skickat.")
