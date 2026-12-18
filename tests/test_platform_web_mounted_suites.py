"""Run the mounted-UI vitest files the gate would otherwise never execute.

The gate and CI run pytest only, so a ``web/tests/*.test.js`` file runs there
only through a wrapper like this one (issue #507: its regressions for the chat
cursor, digest rows, the question badge, the status strip and the settings
dialog live in these files; issue #617 added the answer box and the per-launch
resume rows, whose disabled-send reasons are only observable here; issue #510
the Send Privately editor; issue #465 the operator channel dock's retention;
issue #646 the rotate-every-assistant modal; issue #650 the outdated-daemon
banner; issue #315 the usage strip's headroom chips, the run view's usage
section, the rollup panel, the fleet card's burn reading and ranking, and the
list's "most expensive now" order; issue #663 Enter-to-send in the three
message boxes; issue #649 the thread release dialog; issue #699 the terminal's
silence towards xterm's automatic replies, including through the minifier;
issue #631 forgetRun's session route for a row with no run identity; issue
#755 the tab title and the "need you" split; issue #771 eleven suites that
had no runner at all).
"""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from tests.conftest import node_binary, require_node_toolchain

WEB = Path(__file__).resolve().parents[1] / "web"

SUITES = [
    "tests/ActivityChip.test.js",
    "tests/AnswerBox.test.js",
    "tests/ApiAnswerResume.test.js",
    "tests/ApiForget.test.js",
    "tests/AskChannel.test.js",
    "tests/AssistantHistory.test.js",
    "tests/AssistantChatDocuments.test.js",
    "tests/AssistantSettings.test.js",
    "tests/AttachmentCards.test.js",
    "tests/Broadcast.test.js",
    "tests/Chat.test.js",
    "tests/Clipboard.test.js",
    "tests/ComposerKeys.test.js",
    "tests/Conversation.test.js",
    "tests/DocumentComments.test.js",
    "tests/DocumentCommentsView.test.js",
    "tests/DocumentRender.test.js",
    "tests/DocumentStrip.test.js",
    "tests/DocumentViewer.test.js",
    "tests/FleetOrder.test.js",
    "tests/FleetRelationsFallback.test.js",
    "tests/FleetTitle.test.js",
    "tests/ForgetCompleted.test.js",
    "tests/HarnessAuthSettings.test.js",
    "tests/HostStops.test.js",
    "tests/numberField.test.js",
    "tests/OperatorChat.test.js",
    "tests/OperatorTasks.test.js",
    "tests/PeopleAccess.test.js",
    "tests/PrivateSend.test.js",
    "tests/Projects.test.js",
    "tests/ProjectSlots.test.js",
    "tests/Ratchet.test.js",
    "tests/RequestRecovery.test.js",
    "tests/RotateAll.test.js",
    "tests/RunCardUsage.test.js",
    "tests/RunKeyUid.test.js",
    "tests/RunRefUid.test.js",
    "tests/RunRowChips.test.js",
    "tests/SessionsPerTarget.test.js",
    "tests/StaleDaemon.test.js",
    "tests/StatusStrip.test.js",
    "tests/TemporaryOrders.test.js",
    "tests/TerminalBundle.test.js",
    "tests/TerminalQueries.test.js",
    "tests/TerminalReplies.test.js",
    "tests/ThreadLinks.test.js",
    "tests/ThreadRelease.test.js",
    "tests/TimeEntries.test.js",
    "tests/TimeSettings.test.js",
    "tests/TimeTracking.test.js",
    "tests/UnassignedRuns.test.js",
    "tests/UsageRollup.test.js",
    "tests/UsageStrip.test.js",
    "tests/UsageTab.test.js",
    "tests/WorkRepoSchema.test.js",
]


@pytest.mark.parametrize("suite", SUITES)
def test_the_mounted_suite_passes(suite):
    node = node_binary()
    if not node:
        require_node_toolchain("Node is required for mounted UI tests")
    result = subprocess.run(
        [node, "node_modules/vitest/vitest.mjs", "run", suite],
        cwd=WEB, capture_output=True, text=True, timeout=600,
        env={**os.environ, "PROJECT_TEST_PYTHON": sys.executable},
    )
    assert result.returncode == 0, result.stdout + result.stderr
