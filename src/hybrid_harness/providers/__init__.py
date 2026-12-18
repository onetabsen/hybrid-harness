"""Interpreter-free code generation adapters."""

from .context import ContextPolicy
from .deepseek import DeepSeekProvider, PreparedRequest, ProviderError


class MockProvider:
    model = "mock"

    def __init__(self, generator):
        self._generator = generator

    async def generate(self, task, context, *, feedback="", previous=None, on_enter=None) -> dict:
        if on_enter is not None:
            await on_enter()
        return {
            "result": self._generator(task, context, feedback, previous),
            "model": self.model,
            "usage": {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "prompt_cache_hit_tokens": 0,
                "prompt_cache_miss_tokens": 0,
            },
        }


__all__ = ["ContextPolicy", "DeepSeekProvider", "MockProvider", "PreparedRequest", "ProviderError"]
