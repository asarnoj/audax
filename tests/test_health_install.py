import json
import stat
import subprocess
import sys

from cryptography.fernet import Fernet

from agent.health import seal, unseal
from agent.health_install import REMOTE, fits, take


def test_pasted_lines_are_recognised_and_checked_against_each_other():
    key = Fernet.generate_key()
    got: dict[str, str] = {}
    assert take(f"mkdir -p ~/.config/audax && (umask 077; echo '{key.decode()}' > ~/.config/audax/health.key)", got) == "key"
    assert take("\x1b[200~HEALTH_CLIENT_ID=1-a.apps.googleusercontent.com", got) == "HEALTH_CLIENT_ID"
    assert take("  HEALTH_CLIENT_SECRET=s \n", got) == "HEALTH_CLIENT_SECRET"
    assert take(f"HEALTH_REFRESH_TOKEN={seal('hemlig', key)}", got) == "HEALTH_REFRESH_TOKEN"
    assert take("", got) is None and take("2. Lägg in de här tre raderna", got) is None
    assert got["key"] == key.decode() and got["HEALTH_CLIENT_ID"].startswith("1-a") and fits(got)
    assert not fits({**got, "key": Fernet.generate_key().decode()})
    assert not fits({**got, "HEALTH_REFRESH_TOKEN": "hemlig"})


def test_the_pi_keeps_its_other_lines_and_a_second_time_replaces(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# mine\nTELEGRAM_TOKEN=t\nHEALTH_CLIENT_ID=\nHEALTH_REFRESH_TOKEN=old\nA=b=c\n")
    for n in ("1", "2"):
        key = Fernet.generate_key()
        sent = {"key": key.decode(), "env": {"HEALTH_CLIENT_ID": n, "HEALTH_CLIENT_SECRET": "s", "HEALTH_REFRESH_TOKEN": seal("hemlig", key)}}
        subprocess.run([sys.executable, "-c", REMOTE], input=json.dumps(sent), text=True, check=True, cwd=tmp_path, env={"HOME": str(tmp_path)})
    lines = env.read_text().splitlines()
    assert lines[:3] == ["# mine", "TELEGRAM_TOKEN=t", "A=b=c"] and lines[3:5] == ["HEALTH_CLIENT_ID=2", "HEALTH_CLIENT_SECRET=s"] and len(lines) == 6
    path = tmp_path / ".config" / "audax" / "health.key"
    assert unseal(lines[5].removeprefix("HEALTH_REFRESH_TOKEN="), path) == "hemlig"
    assert {stat.S_IMODE(p.stat().st_mode) for p in (env, path)} == {0o600}
