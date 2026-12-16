# torchrun --nproc-per-node=4 serve.py

import argparse

import uvicorn
from openai_harmony import (
    HarmonyEncodingName,
    load_harmony_encoding,
)

from gpt_oss.responses_api.inference.llama_client import LlamaCppClient

from .api_server import create_api_server

def create_agent_app():
    encoding = load_harmony_encoding(
        HarmonyEncodingName.HARMONY_GPT_OSS
    )

    llama_client = LlamaCppClient(
        server_url="http://127.0.0.1:9931"
    )

    app = create_api_server(
        infer_next_token=llama_client.infer_next_token,
        encoding=encoding,
    )

    app.state.llama_client = llama_client
    return app

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Responses API server")
    parser.add_argument(
        "--port",
        metavar="PORT",
        type=int,
        default=8000,
        help="Port to run the server on",
    )

    args = parser.parse_args()


    app = create_agent_app()
    uvicorn.run(app, port=args.port)
