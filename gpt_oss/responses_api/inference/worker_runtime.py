from inference.llama_client import LlamaCppClient
from inference.slot_manager import SlotManager

LLAMA_SERVER_URL = "http://127.0.0.1:9931"

llama_client = LlamaCppClient(LLAMA_SERVER_URL)
slot_manager = SlotManager(slot_ids=(0,))