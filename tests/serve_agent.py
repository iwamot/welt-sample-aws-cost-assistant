"""Run app/agent/main.py as AgentCore Runtime does, but where a test can reach it.

Two things differ from a plain `python main.py`:

- It listens on a free port, which it logs, in place of the fixed 8080.
- It signs for the Gateway's service and Region whatever the URL is. main.py reads
  them from the host name, and the fake Gateway's 127.0.0.1 doesn't hold them.
"""

import runpy
from pathlib import Path
from unittest.mock import patch

import uvicorn
from fastapi import FastAPI

serve = uvicorn.run


def serve_on_a_free_port(app: FastAPI, host: str, port: int) -> None:
    serve(app, host=host, port=0)


with (
    patch("uvicorn.run", serve_on_a_free_port),
    patch(
        "mcp_proxy_for_aws.utils.get_service_name_and_region_from_endpoint",
        return_value=("bedrock-agentcore", "us-east-1"),
    ),
):
    runpy.run_path(
        str(Path(__file__).parents[1] / "app/agent/main.py"), run_name="__main__"
    )
