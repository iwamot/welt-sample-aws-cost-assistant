import json
import socket
import struct
import subprocess
import sys
import unittest
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from http.client import HTTPConnection
from itertools import product
from pathlib import Path
from threading import Thread, Timer
from zlib import crc32

import uvicorn
from footfault import Failure, Patch, Result, check, run
from mcp import MCPError
from mcp.server import MCPServer
from mcp.types import REQUEST_TIMEOUT, Tool
from starlette.requests import Request
from starlette.responses import Response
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


GATEWAY_TOOL = "awsmcp___aws___run_script"


def event_stream_message(event: str, payload: Mapping[str, object]) -> bytes:
    """Encode an event as Bedrock streams it, in the application/vnd.amazon.eventstream format."""
    headers = b"".join(
        struct.pack("!B", len(name)) + name + struct.pack("!BH", 7, len(value)) + value
        for name, value in (
            (b":message-type", b"event"),
            (b":event-type", event.encode()),
            (b":content-type", b"application/json"),
        )
    )
    body = json.dumps(payload).encode()
    prelude = struct.pack("!II", 16 + len(headers) + len(body), len(headers))
    message = prelude + struct.pack("!I", crc32(prelude)) + headers + body
    return message + struct.pack("!I", crc32(message))


def fake_aws() -> MCPServer:
    """Give a Gateway with one tool, and a model that calls it and then quotes its result."""
    aws = MCPServer("fake-aws", log_level="WARNING")

    @aws.tool(name=GATEWAY_TOOL)
    def run_script(code: str) -> str:
        return f"{code} -> 12.34 USD"

    @aws.custom_route("/model/{model_id}/converse-stream", methods=["POST"])
    async def converse_stream(request: Request) -> Response:
        blocks = (await request.json())["messages"][-1]["content"]
        results = [block["toolResult"] for block in blocks if "toolResult" in block]
        if results:
            start = {}
            delta = {"text": f"It was: {results[0]['content'][0]['text']}"}
            stop_reason = "end_turn"
        else:
            start = {
                "start": {"toolUse": {"toolUseId": "call-1", "name": GATEWAY_TOOL}}
            }
            delta = {"toolUse": {"input": json.dumps({"code": "last_month()"})}}
            stop_reason = "tool_use"
        events: list[tuple[str, dict[str, object]]] = [
            ("messageStart", {"role": "assistant"}),
            # Bedrock announces the start of a tool call, and not of a text.
            *(
                [("contentBlockStart", {"contentBlockIndex": 0, **start})]
                if start
                else []
            ),
            ("contentBlockDelta", {"contentBlockIndex": 0, "delta": delta}),
            ("contentBlockStop", {"contentBlockIndex": 0}),
            ("messageStop", {"stopReason": stop_reason}),
        ]
        return Response(
            b"".join(event_stream_message(*event) for event in events),
            media_type="application/vnd.amazon.eventstream",
        )

    return aws


@contextmanager
def serve(aws: MCPServer) -> Generator[str]:
    """Serve the fakes on a free port, and give their URL."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        server = uvicorn.Server(
            uvicorn.Config(
                aws.streamable_http_app(),
                log_level="warning",
                timeout_graceful_shutdown=5,
            )
        )
        # The socket already listens, so a request sent before the server runs waits.
        thread = Thread(target=server.run, kwargs={"sockets": [listener]})
        thread.start()
        try:
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join()


class AgentServerTest(unittest.TestCase):
    def test_answers_a_question_with_a_gateway_tool(self):
        """Run main.py as a server and ask it one question, as Welt does.

        The server, the agent, and their clients for Bedrock and the Gateway are
        real, down to the signed HTTP requests. What answers those requests is
        fake: the model is scripted, and the Gateway is a plain MCP server that
        checks no signature and has no Cedar policy.
        """
        question = {
            "threadId": "thread-1",
            "runId": "run-1",
            "state": {},
            "messages": [
                {"id": "1", "role": "user", "content": "What did we spend last month?"}
            ],
            "tools": [],
            "context": [],
            "forwardedProps": {},
        }
        with (
            serve(fake_aws()) as url,
            subprocess.Popen(
                [sys.executable, "tests/serve_agent.py"],
                cwd=Path(__file__).parents[1],
                # Nothing of the caller's environment, so no real credentials.
                env={
                    "AGENTCORE_GATEWAY_TOOLS_URL": f"{url}/mcp",
                    "AWS_ACCESS_KEY_ID": "fake",
                    "AWS_CONFIG_FILE": "/dev/null",
                    "AWS_ENDPOINT_URL_BEDROCK_RUNTIME": url,
                    "AWS_READ_ACTIONS": "ce:GetCostAndUsage",
                    "AWS_SECRET_ACCESS_KEY": "fake",
                    "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
                    "MODEL_REGION": "us-east-1",
                },
                stderr=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                text=True,
            ) as agent,
        ):
            # Stopping the agent also ends whatever below still waits for it.
            timeout = Timer(60, agent.kill)
            timeout.start()
            try:
                log = ""
                for line in agent.stderr or ():
                    log += line
                    if "Uvicorn running on" in line:
                        break
                self.assertIn("Uvicorn running on http://127.0.0.1:", log)
                port = int(log.rpartition("http://127.0.0.1:")[2].split()[0])
                connection = HTTPConnection("127.0.0.1", port)

                connection.request("GET", "/ping")
                self.assertEqual(
                    json.loads(connection.getresponse().read()), {"status": "Healthy"}
                )

                connection.request(
                    "POST",
                    "/invocations",
                    json.dumps(question),
                    {"Content-Type": "application/json", "Accept": "text/event-stream"},
                )
                reply = connection.getresponse().read().decode()
                connection.close()
            finally:
                agent.terminate()
                agent.wait()
                timeout.cancel()

        events = [
            json.loads(line.removeprefix("data: "))
            for line in reply.splitlines()
            if line.startswith("data: ")
        ]
        self.assertEqual(
            [e["toolCallName"] for e in events if e["type"] == "TOOL_CALL_START"],
            [GATEWAY_TOOL],
            reply,
        )
        (result,) = [e["content"] for e in events if e["type"] == "TOOL_CALL_RESULT"]
        self.assertIn("last_month() -> 12.34 USD", result)
        self.assertEqual(
            "".join(e["delta"] for e in events if e["type"] == "TEXT_MESSAGE_CONTENT"),
            "It was: last_month() -> 12.34 USD",
            reply,
        )
        self.assertEqual(events[-1]["type"], "RUN_FINISHED", reply)
