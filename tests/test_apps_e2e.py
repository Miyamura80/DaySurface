"""L4 rendered-iframe e2e (real ChatGPT desktop app) as a guarded pytest entry.

This is the pytest face of ``make test_apps_e2e``: it makes the heavy L4 tier a
first-class, collectable member of the suite while staying **skipped by default**
so ``make ci`` / ``make test`` remain fast and free of Node/Electron.

Opt in with ``RUN_APPS_E2E=1`` once the ChatGPT app is installed
(``bash .agents/skills/chatgpt-app-e2e/scripts/setup.sh``) and ``OPENROUTER_API_KEY``
is set. The body shells out to the harness, which drives the real desktop host and asserts the ``ui://`` app
render + the click -> ``callServerTool`` -> re-render round-trip. The scripts own
all the assertions; a non-zero exit fails this test.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests.test_template import slow_test

_HARNESS = (
    Path(__file__).resolve().parents[1] / ".agents/skills/chatgpt-app-e2e/scripts"
)
# setup.sh's two install modes (lib.sh's CHATGPT_INSTALL): extract into
# ~/chatgpt-e2e/app (default) or apt into /usr/lib/chatgpt.
_CHATGPT_BINS = [
    Path.home() / "chatgpt-e2e/app/usr/lib/chatgpt/ChatGPT",
    Path("/usr/lib/chatgpt/ChatGPT"),
]

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_APPS_E2E") != "1",
    reason="L4 ChatGPT-app e2e is opt-in; set RUN_APPS_E2E=1 (needs the installed app)",
)


@slow_test
def test_apps_e2e_scenarios():
    """Bring the stack up and run every scenario against the real ChatGPT app."""
    if not any(b.exists() for b in _CHATGPT_BINS):
        pytest.skip(f"ChatGPT app not installed; run {_HARNESS}/setup.sh first")
    if not os.environ.get("OPENROUTER_API_KEY"):
        pytest.skip("OPENROUTER_API_KEY is not set; the app's agent runs on OpenRouter")
    subprocess.run(["bash", str(_HARNESS / "up.sh")], check=True)
    subprocess.run(["bash", str(_HARNESS / "run_all.sh")], check=True)
