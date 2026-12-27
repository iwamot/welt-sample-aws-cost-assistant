import unittest
from itertools import product

from footfault import Failure, Patch, Result, check, run
from mcp import MCPError
from mcp.types import REQUEST_TIMEOUT, Tool
from strands.tools.mcp import MCPAgentTool, MCPClient
from strands.types import PaginatedList
from strands.types.exceptions import MCPClientInitializationError

from app.agent.main import gateway_tools, system_prompt


class SystemPromptTest(unittest.TestCase):
    def test_names_every_read_action_once_and_in_order(self):
        actions = ["ce:GetCostAndUsage", "budgets:ViewBudget", "ec2:DescribeInstances"]
        openings = set()
        for size in range(1, 4):
            for listed in product(actions, repeat=size):
                opening, _, named = system_prompt(",".join(listed)).rpartition(": ")
                self.assertEqual(named.removesuffix(".").split(", "), list(listed))
                openings.add(opening)
        # The rest is the same whatever the actions are.
        (opening,) = openings
        for told in (
            "this AWS account's costs",
            "in a Slack thread",
            "only when someone messages you",
            "can't monitor, notify, or change anything",
            "read-only and limited to these actions",
        ):
            self.assertIn(told, opening)


class GatewayToolsTest(unittest.TestCase):
    def test_lists_the_tools_of_every_page_or_raises(self):
        gateway = MCPClient(url="https://gateway.example.com/mcp")

        def tools(*names: str) -> list[MCPAgentTool]:
            return [
                MCPAgentTool(Tool(name=name, input_schema={}), gateway)
                for name in names
            ]

        # An empty page can have another after it, and a token can be an empty string.
        pages = {
            None: PaginatedList(tools("run_script", "get_tasks"), "second"),
            "second": PaginatedList(tools(), ""),
            "": PaginatedList(tools("list_regions")),
        }

        def page(pagination_token: str | None = None) -> PaginatedList[MCPAgentTool]:
            return pages[pagination_token]

        results = run(
            gateway_tools,
            args=[gateway],
            patches=[
                Patch(
                    gateway.list_tools_sync,
                    fake=page,
                    failures=[
                        Failure(MCPError(REQUEST_TIMEOUT, "Timed out")),
                        Failure(
                            RuntimeError("Connection to the MCP server was closed")
                        ),
                        Failure(MCPClientInitializationError("session not running")),
                    ],
                )
            ],
        )

        self.assertEqual(
            [tool.tool_name for tool in next(results).return_value],
            ["run_script", "get_tasks", "list_regions"],
        )

        def the_failure_is_raised_in_place_of_a_shorter_list(result: Result):
            self.assertIn(result.raised, [way.effect for way in result.failures()])

        self.assertEqual(
            check(results, the_failure_is_raised_in_place_of_a_shorter_list),
            3 * len(pages),
        )
