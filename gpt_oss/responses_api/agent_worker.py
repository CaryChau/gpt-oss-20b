
import asyncio
import logging
import os
import signal
from typing import Any

import httpx

from .serve import create_agent_app
from .api_server import ResponsesRequest


# ---------------------------------------------------------
# Configuration
# ---------------------------------------------------------

AGENT_POLL_URL = os.environ["AGENT_POLL_URL"]
AGENT_RESPONSE_URL = os.environ["AGENT_RESPONSE_URL"]
AGENT_HEARTBEAT_URL = os.environ["AGENT_HEARTBEAT_URL"]

AGENT_TOKEN = os.environ["AGENT_TOKEN"]

POLL_INTERVAL = float(os.getenv("AGENT_POLL_INTERVAL", "3"))
HEARTBEAT_INTERVAL = float(os.getenv("AGENT_HEARTBEAT_INTERVAL", "30"))

SLOT_ID = int(os.getenv("AGENT_SLOT_ID", "0"))

MAX_OUTPUT_TOKENS = int(
    os.getenv("AGENT_MAX_OUTPUT_TOKENS", "8192")
)

ENABLE_PYTHON_TOOL = (
    os.getenv("AGENT_ENABLE_PYTHON_TOOL", "true").lower()
    in ("1", "true", "yes")
)

AGENT_INSTRUCTIONS = os.getenv(
    "AGENT_INSTRUCTIONS",
    "You are a helpful technical assistant. "
    "Answer clearly and accurately."
)


# ---------------------------------------------------------
# Logging
# ---------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

logger = logging.getLogger("agent-worker")


# ---------------------------------------------------------
# Slot manager
# One worker process, one inference slot initially.
# ---------------------------------------------------------

class SlotManager:

    def __init__(self, slot_ids=(0,)):
        self.locks = {
            slot_id: asyncio.Lock()
            for slot_id in slot_ids
        }

    async def acquire(self, slot_id=0):
        return self.locks[slot_id]


# ---------------------------------------------------------
# HTTP client
# ---------------------------------------------------------

class AgentAPI:

    def __init__(self):
        self.http = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=15.0,
                read=60.0,
                write=30.0,
                pool=15.0,
            ),
            headers={
                "Authorization": f"Bearer {AGENT_TOKEN}",
                "Content-Type": "application/json",
            },
        )

    async def poll(self):
        response = await self.http.post(
            AGENT_POLL_URL,
            json={},
        )
        response.raise_for_status()

        data = response.json()

        if not data.get("success"):
            raise RuntimeError(f"Poll API returned: {data}")

        return data.get("job")

    async def heartbeat(self, job):
        response = await self.http.post(
            AGENT_HEARTBEAT_URL,
            json={
                "jobId": job["id"],
                "leaseToken": job["leaseToken"],
            },
        )

        if response.status_code == 409:
            return False

        response.raise_for_status()
        return True

    async def submit_response(self, job, response_text):
        response = await self.http.post(
            AGENT_RESPONSE_URL,
            json={
                "jobId": job["id"],
                "leaseToken": job["leaseToken"],
                "response": response_text,
            },
        )

        if response.status_code == 409:
            logger.warning(
                "Job %s lease was lost before response submission",
                job["id"],
            )
            return False

        response.raise_for_status()

        result = response.json()

        if not result.get("success"):
            raise RuntimeError(
                f"Response API returned: {result}"
            )

        return True

    async def close(self):
        await self.http.aclose()


# ---------------------------------------------------------
# Conversation construction
# ---------------------------------------------------------

def build_responses_request(job) -> ResponsesRequest:

    messages = job.get("messages") or []

    # Fallback if the poll API does not return history.
    if not messages:
        messages = [
            {
                "role": "user",
                "content": job["userText"],
            }
        ]

    input_messages = []

    for message in messages:

        role = message.get("role")
        content = message.get("content", "")

        if role not in ("user", "assistant"):
            continue

        input_messages.append({
            "type": "message",
            "role": role,
            "content": content,
        })

    if not input_messages:
        raise ValueError(
            f"Job {job['id']} has no usable conversation messages"
        )

    request_options = job.get("request") or {}

    tools = []

    if ENABLE_PYTHON_TOOL:
        tools.append({
            "type": "code_interpreter",
        })

    return ResponsesRequest(
        instructions=request_options.get(
            "instructions",
            AGENT_INSTRUCTIONS,
        ),
        input=input_messages,
        max_output_tokens=request_options.get(
            "max_output_tokens",
            MAX_OUTPUT_TOKENS,
        ),
        temperature=request_options.get(
            "temperature",
            0.0,
        ),
        tools=tools,
        stream=False,
        store=False,
        previous_response_id=None,
    )


# ---------------------------------------------------------
# Extract final assistant text
# Do not persist reasoning or internal tool calls.
# ---------------------------------------------------------

def extract_final_text(response) -> str:

    output = (
        response.get("output", [])
        if isinstance(response, dict)
        else getattr(response, "output", [])
    )

    final_parts = []

    for item in output:

        if isinstance(item, dict):
            item_type = item.get("type")
            role = item.get("role")
            content = item.get("content", [])
        else:
            item_type = getattr(item, "type", None)
            role = getattr(item, "role", None)
            content = getattr(item, "content", [])

        if item_type != "message" or role != "assistant":
            continue

        for part in content:

            if isinstance(part, dict):
                part_type = part.get("type")
                text_value = part.get("text", "")
            else:
                part_type = getattr(part, "type", None)
                text_value = getattr(part, "text", "")

            if part_type == "output_text" and text_value:
                final_parts.append(text_value)

    return "\n".join(final_parts).strip()


# ---------------------------------------------------------
# Lease heartbeat
# ---------------------------------------------------------

async def heartbeat_loop(api, job, lease_lost):

    while True:

        await asyncio.sleep(HEARTBEAT_INTERVAL)

        try:
            valid = await api.heartbeat(job)

            if not valid:
                logger.warning(
                    "Lease lost for job %s",
                    job["id"],
                )
                lease_lost.set()
                return

            logger.debug(
                "Heartbeat renewed for job %s",
                job["id"],
            )

        except asyncio.CancelledError:
            raise

        except Exception:
            logger.exception(
                "Heartbeat failed for job %s",
                job["id"],
            )


# ---------------------------------------------------------
# Process one job
# ---------------------------------------------------------

async def process_job(app, api, slot_manager, job):

    job_id = job["id"]
    topic_id = job["topicId"]

    logger.info(
        "Received job=%s topic=%s attempts=%s",
        job_id,
        topic_id,
        job.get("attempts"),
    )

    lease_lost = asyncio.Event()

    heartbeat_task = asyncio.create_task(
        heartbeat_loop(api, job, lease_lost)
    )

    try:

        request_body = build_responses_request(job)

        lock = await slot_manager.acquire(SLOT_ID)

        # Lock covers the entire response pipeline:
        # generation + PythonTool + continuation.
        async with lock:

            if lease_lost.is_set():
                logger.warning(
                    "Skipping job %s because its lease was lost",
                    job_id,
                )
                return

            logger.info(
                "Starting inference for job %s on slot %s",
                job_id,
                SLOT_ID,
            )

            response = await app.state.run_agent_response(
                request_body,
                None,
            )

        if lease_lost.is_set():
            logger.warning(
                "Not submitting job %s because its lease was lost",
                job_id,
            )
            return

        response_text = extract_final_text(response)

        if not response_text:
            raise RuntimeError(
                f"Job {job_id} generated no final assistant text"
            )

        submitted = await api.submit_response(
            job,
            response_text,
        )

        if submitted:
            logger.info(
                "Completed job=%s topic=%s response_length=%s",
                job_id,
                topic_id,
                len(response_text),
            )

    finally:

        heartbeat_task.cancel()

        try:
            await heartbeat_task
        except asyncio.CancelledError:
            pass


# ---------------------------------------------------------
# Worker loop
# ---------------------------------------------------------

async def worker_loop():

    app = create_agent_app()

    api = AgentAPI()

    slot_manager = SlotManager(
        slot_ids=(SLOT_ID,)
    )

    logger.info("Agent worker started")
    logger.info("Inference slot: %s", SLOT_ID)
    logger.info("Poll URL: %s", AGENT_POLL_URL)

    try:

        health = await app.state.llama_client.health_check()

        logger.info(
            "llama.cpp health: %s",
            health,
        )

        while True:

            try:

                job = await api.poll()

                if job is None:
                    await asyncio.sleep(POLL_INTERVAL)
                    continue

                await process_job(
                    app,
                    api,
                    slot_manager,
                    job,
                )

            except asyncio.CancelledError:
                raise

            except Exception:
                logger.exception(
                    "Worker job processing error"
                )

                # If processing fails, the job remains recoverable
                # through the lease expiration mechanism.
                await asyncio.sleep(POLL_INTERVAL)

    finally:

        await api.close()
        await app.state.llama_client.close()

        logger.info("Agent worker stopped")


# ---------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------

if __name__ == "__main__":

    try:
        asyncio.run(worker_loop())

    except KeyboardInterrupt:
        logger.info("Worker interrupted")
