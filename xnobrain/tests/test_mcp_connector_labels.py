import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from xnobrain.integrations import conversations, managed_mcp
from xnobrain.integrations.extension_policy import save_state


class McpConnectorLabelsTest(unittest.TestCase):
    def test_connector_name_resolves_platform_server_from_profile_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "big-brother"
            profile.mkdir(parents=True, exist_ok=True)
            generation = "a" * 32
            save_state(profile, {"profile_generation": generation, "plugins": {}})

            server_id = managed_mcp._server_id(
                profile, generation, "xnobrain-xno-financial-statements"
            )
            opaque = server_id.replace("-", "_")
            tool_name = f"mcp__{opaque}__vn_latest_price_board"

            self.assertEqual(
                managed_mcp.connector_name(tool_name, profile=profile),
                "xnobrain-xno-financial-statements",
            )

    def test_enrich_tool_connectors_adds_connector_to_mcp_and_tool_describe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "big-brother"
            profile.mkdir(parents=True, exist_ok=True)
            generation = "b" * 32
            save_state(profile, {"profile_generation": generation, "plugins": {}})

            server_id = managed_mcp._server_id(
                profile, generation, "xnobrain-xno-financial-statements"
            )
            opaque = server_id.replace("-", "_")
            mcp_tool = f"mcp__{opaque}__vn_latest_price_board"
            describe_target = f"mcp__{opaque}__vn_latest_stock_quotes"

            row = {
                "role": "assistant",
                "tool_calls": json.dumps(
                    [
                        {
                            "id": "call_1",
                            "function": {
                                "name": "tool_describe",
                                "arguments": json.dumps({"name": describe_target}),
                            },
                        },
                        {
                            "id": "call_2",
                            "function": {"name": mcp_tool, "arguments": "{}"},
                        },
                    ]
                ),
            }
            enriched = conversations._enrich_tool_connectors(dict(row), profile)
            calls = json.loads(enriched["tool_calls"])
            self.assertEqual(calls[0]["connector"], "xnobrain-xno-financial-statements")
            self.assertEqual(calls[1]["connector"], "xnobrain-xno-financial-statements")

            tool_row = {"role": "tool", "tool_name": mcp_tool, "content": "{}"}
            enriched_tool = conversations._enrich_tool_connectors(dict(tool_row), profile)
            self.assertEqual(enriched_tool["connector"], "xnobrain-xno-financial-statements")

    def test_a_conversation_looks_up_each_server_once(self) -> None:
        tool = f"mcp__xnb_{'c' * 32}__vn_latest_price_board"
        names: dict[str, str] = {}
        with patch.object(managed_mcp, "connector_name", return_value="xnobrain-x") as lookup:
            for _ in range(5):
                row = {"role": "tool", "tool_name": tool, "content": "{}"}
                enriched = conversations._enrich_tool_connectors(row, Path("/unused"), names)
                self.assertEqual(enriched["connector"], "xnobrain-x")
        lookup.assert_called_once()


if __name__ == "__main__":
    unittest.main()
