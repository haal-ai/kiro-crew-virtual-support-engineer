"""Tests never call the real local verifier (Ollama on this Mac)."""
import os

os.environ.setdefault("VSE_VERIFY_DISABLED", "1")
