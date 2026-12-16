
import asyncio
from http import client

from inference.llama_client import LlamaCppClient
from openai_harmony import HarmonyEncoding, HarmonyEncodingName, load_harmony_encoding

async def main():
    client = LlamaCppClient(
        server_url="http://127.0.0.1:9931"
    )
    encoding = load_harmony_encoding(HarmonyEncodingName.HARMONY_GPT_OSS)

    try:
        print("Checking llama.cpp...")

        print(await client.health_check())

        print("\nAvailable slots:")
        print(await client.get_slots())

        # Clear slot 0 for this isolated test.
        # print("\nResetting slot 0...")
        # print(await client.erase_slot(0))

        prompt_tokens = [
            # Use your actual valid prompt token IDs here.
            200006,
            200008
        ]

        tokens = prompt_tokens.copy()

        for i in range(20):
            next_token = await client.infer_next_token(
                tokens,
                temperature=0.0,
                slot_id=0,
                new_request=(i == 0),
            )
            print("\nPrompt token count:", len(prompt_tokens))
            print("Generated token count:", len(tokens) - len(prompt_tokens))

            try:
                print("\nDecoded output:")
                print(encoding.decode(tokens))
            except Exception as e:
                print("Decode failed:", repr(e))

            tokens.append(next_token)

            print(f"Token {i + 1}: {next_token}")

    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
