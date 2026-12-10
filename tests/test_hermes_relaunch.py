"""The Hermes helper must survive a re-exec of the interpreter during `import hermes_bootstrap` (Hermes 1.0)."""

import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "tools/hermes_generate.py"
BOOTSTRAP = """
import os, sys
if not os.environ.get("RELAUNCHED"):
    os.environ["RELAUNCHED"] = "1"
    os.execv(sys.executable, [sys.executable, "-I", *sys.argv])
"""
AGENT = """
class AIAgent:
    valid_tool_names = ()
    def __init__(self, **kwargs): pass
    def run_conversation(self, message): return {"final_response": f"got: {message}"}
    def close(self): pass
"""


def test_request_is_read_after_hermes_relaunch(tmp_path):
    (tmp_path / "hermes_bootstrap.py").write_text(BOOTSTRAP)
    (tmp_path / "run_agent.py").write_text(AGENT)
    cli = tmp_path / "hermes_cli"
    cli.mkdir()
    (cli / "__init__.py").write_text("")
    (cli / "config.py").write_text("def load_env(): pass\n")
    (cli / "runtime_provider.py").write_text(
        "def resolve_runtime_with_fallback(*a, **k): return {}, None\n"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("SSH_ORIGINAL_COMMAND", "RELAUNCHED")}
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), str(tmp_path), "provider", "model"],
        input=b"hello",
        capture_output=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr.decode()
    assert proc.stdout.decode().strip() == "got: hello"
