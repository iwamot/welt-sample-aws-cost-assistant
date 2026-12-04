"""Stream AWS cost answers from AgentCore Runtime to Welt over AG-UI."""

import os
from datetime import UTC, datetime

import uvicorn
from ag_ui_strands import StrandsAgent, add_strands_fastapi_endpoint
from fastapi import FastAPI
from mcp_proxy_for_aws.client import aws_iam_streamablehttp_client
from mcp_proxy_for_aws.utils import get_service_name_and_region_from_endpoint
from strands import Agent
from strands.injection.types import InjectionContext
from strands.models import BedrockModel, CacheConfig
from strands.tools.mcp import MCPAgentTool, MCPClient
from strands.vended_plugins.context_injector import ContextInjector

DEFAULT_MODEL_ID = "global.anthropic.claude-sonnet-4-6"


def gateway_client(url: str) -> MCPClient:
    """Connect to the Gateway with SigV4 for the service and Region in its URL."""
    service, region = get_service_name_and_region_from_endpoint(url)
    return MCPClient(
        lambda: aws_iam_streamablehttp_client(
            url, aws_service=service, aws_region=region
        ),
    )


def system_prompt(read_actions: str) -> str:
    """Tell the model where it runs, who reads it, and which AWS actions its scripts can call."""
    actions = ", ".join(read_actions.split(","))
    return (
        "You answer questions about this AWS account's costs in a Slack thread, "
        "for the people in the channel. You run only when someone messages you: "
        "you can read cost and usage data, but you can't monitor, notify, or change "
        "anything in the account. "
        f"Your AWS access is read-only and limited to these actions: {actions}."
    )


def today(context: InjectionContext) -> str:
    """Tell the model today's date, which it needs for periods like this month."""
    return f"<today>{datetime.now(UTC).date().isoformat()} (UTC)</today>"


def gateway_tools(gateway: MCPClient) -> list[MCPAgentTool]:
    """List the tools that the Gateway's Cedar policy lets the agent see, page by page."""
    tools: list[MCPAgentTool] = []
    token = None
    while True:
        page = gateway.list_tools_sync(token)
        tools.extend(page)
        token = page.pagination_token
        if token is None:
            return tools


def new_agent(model: BedrockModel, tools: list[MCPAgentTool], prompt: str) -> Agent:
    return Agent(
        model=model,
        system_prompt=prompt,
        tools=[*tools],
        callback_handler=None,
    )


def new_app(agent: Agent) -> FastAPI:
    app = FastAPI()
    # ag-ui-strands builds an agent for each AG-UI thread from this one, with its
    # model, system prompt, and tools, and gives it the plugins passed here.
    add_strands_fastapi_endpoint(
        app,
        StrandsAgent(
            agent, name="welt_cost_assistant", plugins=[ContextInjector(today)]
        ),
        "/invocations",
    )

    @app.get("/ping")
    def ping() -> dict[str, str]:
        """Tell AgentCore Runtime that the agent is up, in the wording it reads."""
        return {"status": "Healthy"}

    return app


if __name__ == "__main__":
    # The system prompt, the tool definitions, and earlier messages stay the same from
    # call to call, so the model caches them.
    model = BedrockModel(
        model_id=os.environ.get("MODEL_ID") or DEFAULT_MODEL_ID,
        region_name=os.environ.get("MODEL_REGION"),
        cache_config=CacheConfig(strategy="auto"),
        additional_request_fields={"thinking": {"type": "adaptive"}},
    )
    gateway = gateway_client(os.environ["AGENTCORE_GATEWAY_TOOLS_URL"])
    prompt = system_prompt(os.environ["AWS_READ_ACTIONS"])
    # The Gateway connection stays open for as long as the server runs.
    with gateway:
        agent = new_agent(model, gateway_tools(gateway), prompt)
        # AgentCore Runtime reaches the agent from outside its container, on port
        # 8080, so the stack sets HOST to listen on every interface there.
        uvicorn.run(new_app(agent), host=os.environ.get("HOST", "127.0.0.1"), port=8080)
