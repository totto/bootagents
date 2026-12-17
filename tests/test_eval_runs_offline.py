"""The eval rig starts real agents in sandboxes and talks to them; its plain roles need no model, so they run offline.
This keeps a change to how agents are called (a token, a port, a protocol detail) from silently breaking the rig."""
import os, subprocess, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_the_plain_roles_pass_their_cases_offline(tmp_path):
    env = {**os.environ, "BOOTAGENTS_WORKS": str(tmp_path / "works"), "PYTHONPATH": os.pathsep.join([str(ROOT / "src"), str(ROOT)])}
    env.pop("LLM_CORE_API_KEY", None)
    done = subprocess.run([sys.executable, "-m", "evals", "word_counter", "dummy", "--offline"], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=240)
    assert done.returncode == 0, done.stdout[-1500:] + done.stderr[-1500:]
    assert "runs passed" in done.stdout and "0 of" not in done.stdout
