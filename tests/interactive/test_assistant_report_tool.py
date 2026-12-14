"""The assistant reads archived materials without fetching new filings."""

from unittest.mock import Mock

import pytest

from src.interactive.assistant.service import FeishuAssistant
from src.interactive.assistant.settings import AssistantSettings
from src.interactive.assistant.store import ProposalStore


@pytest.fixture
def report_bot(tmp_path):
    bot = FeishuAssistant(
        {},
        Mock(return_value=(True, "ok")),
        project_root=tmp_path,
        configuration=Mock(),
        research=Mock(),
        client=Mock(),
        store=ProposalStore(tmp_path / "assistant.sqlite3"),
        start_workers=False,
    )
    yield bot
    bot.stop()


def test_report_tool_keeps_archive_reads_and_rejects_investment_research(report_bot):
    names = {tool["function"]["name"] for tool in report_bot.tool_schema()}
    assert {"data_read", "data_search", "report_attachment_parse"} <= names
    assert "fetch_a_share_report" not in names
    with pytest.raises(ValueError, match="未开放"):
        report_bot.call_tool(
            "chat",
            "sender",
            "fetch_a_share_report",
            {"code": "002594", "report_type": "half_year", "year": 2025},
        )


def test_vision_client_sends_page_images_to_flash_as_user_content(monkeypatch):
    from src.interactive.assistant import client as client_module

    response = Mock()
    response.status_code = 200
    response.json.return_value = {
        "choices": [{"message": {"content": "[PAGE 3] 资产总计"}}]
    }
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    request = Mock(return_value=response)
    monkeypatch.setattr(client_module.requests, "post", request)
    client = client_module.DeepSeekAssistantClient(
        {"llm": {"api_key": "test-key"}},
        AssistantSettings(request_retries=0),
    )
    result = client.read_report_images([{"page": 3, "image": b"jpeg-bytes"}])
    payload = request.call_args.kwargs["json"]
    assert result.startswith("[PAGE 3]")
    assert payload["model"] == "deepseek-flash"
    content = payload["messages"][0]["content"]
    assert content[0]["type"] == "text"
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
