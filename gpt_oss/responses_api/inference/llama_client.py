
import httpx
from typing import Optional


DEFAULT_TEMPERATURE = 0.0
DEFAULT_SERVER_URL = "http://127.0.0.1:9931"


class LlamaCppClient:

    def __init__(
        self,
        server_url: str = DEFAULT_SERVER_URL,
        timeout: float = 300.0,
    ):
        self.server_url = server_url.rstrip("/")

        self.http = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout),
        )

    async def health_check(self):
        response = await self.http.get(
            f"{self.server_url}/health"
        )
        response.raise_for_status()
        return response.json()

    async def get_slots(self):
        response = await self.http.get(
            f"{self.server_url}/slots"
        )
        response.raise_for_status()
        return response.json()

    async def erase_slot(self, slot_id: int):
        """
        Clear the previous conversation from a slot.

        Call this only when assigning the slot to a NEW
        conversation, not between messages in the same topic.
        """
        response = await self.http.post(
            f"{self.server_url}/slots/{slot_id}",
            params={"action": "erase"},
        )
        response.raise_for_status()
        return response.json()

    async def infer_next_token(
        self,
        tokens: list[int],
        temperature: float = DEFAULT_TEMPERATURE,
        slot_id: int = 0,
        new_request: bool = False,
    ) -> int:

        if not tokens:
            raise ValueError("tokens must not be empty")

        payload = {
            "prompt": tokens,
            "n_predict": 1,
            "temperature": float(temperature),
            "id_slot": slot_id,
            "cache_prompt": True,
            "return_tokens": True,
            "stream": False,
        }

        response = await self.http.post(
            f"{self.server_url}/completion",
            json=payload,
        )

        response.raise_for_status()

        result = response.json()

        print("\n--- llama.cpp response metadata ---")
        print("stop:", result.get("stop"))
        print("stopped_eos:", result.get("stopped_eos"))
        print("stopped_limit:", result.get("stopped_limit"))
        print("timings:", result.get("timings"))
        print("tokens:", result.get("tokens"))
        generated_tokens = result.get("tokens", [])

        if not generated_tokens:
            raise RuntimeError(
                "llama.cpp returned no token. "
                f"Response: {result}"
            )

        token = generated_tokens[0]

        # Support both integer IDs and token objects.
        if isinstance(token, dict):
            token = token.get("id")

        if token is None:
            raise RuntimeError(
                f"Invalid generated token: {generated_tokens[0]}"
            )

        return int(token)

    async def close(self):
        await self.http.aclose()