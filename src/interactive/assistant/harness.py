"""Feishu host policy for the shared provider-neutral agent loop."""

# Shared standard modules retained for compatible instrumentation/patch points.
import shutil  # noqa: F401
import subprocess  # noqa: F401
import time  # noqa: F401
from pathlib import Path

from ...agent_runtime.harness import (
    ConversationHarness as _PortableHarness,
)
from ...agent_runtime.harness import (
    compact_messages as _compact_messages,
)
from .client import AssistantAPIError

RETRIEVAL_TOOLS = frozenset(
    {
        "data_find",
        "data_read",
        "data_search",
        "report_find",
        "report_get",
        "project_capabilities",
        "project_status",
        "get_dataset_details",
        "query_dataset_documents",
        "search_report_text",
        "read_dataset_text",
        "search_repository",
        "read_repository_file",
        "search_project_docs",
        "read_project_doc",
        "read_configuration",
        "query_tasks",
        "valuation_get",
        "valuation_assumption",
        "valuation_report",
    }
)


def compact_messages(messages, limit):
    return _compact_messages(messages, limit, error_type=AssistantAPIError)


class ConversationHarness(_PortableHarness):
    def __init__(self, client, settings, root, stop_event):
        root = Path(root)
        super().__init__(
            client,
            settings,
            root,
            stop_event,
            bridge_path=root / "tools/feishu-pi/bridge.mjs",
            retrieval_tools=RETRIEVAL_TOOLS,
            repeatable_prefixes=("personal_monitor_",),
            error_type=AssistantAPIError,
        )
