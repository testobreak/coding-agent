# llm/ollama_client.py

import requests

from requests.exceptions import (
    ConnectionError,
    Timeout,
    RequestException
)


import os


# Sampling temperature per task. Ollama's default (~0.8) makes code edits
# non-deterministic; edits and structured outputs should be near-greedy.
_TASK_TEMPERATURE = {
    "chat": 0.3,
    "retrieval": 0.0,
    "plan": 0.1,
    "edit_small": 0.1,
    "edit_complex": 0.1,
    "reflection": 0.2,
}
_DEFAULT_TEMPERATURE = 0.2

# Context windows we round up to. Changing num_ctx makes Ollama reload the model,
# so use a few fixed buckets rather than an exact size per request.
_NUM_CTX_BUCKETS = (4096, 8192, 16384, 32768, 65536, 131072)
_DEFAULT_RESPONSE_TOKENS = 2048


def _estimate_tokens(messages) -> int:
    chars = sum(len(str(m.get("content", ""))) for m in messages or [])
    # Code tokenizes densely; ~3 chars/token errs on the side of a larger window.
    return chars // 3 + 16 * len(messages or [])


class OllamaClient:

    DEFAULT_TIMEOUT = 120
    # Upper bound for num_ctx (bounded by the model and by memory); override with
    # AGENT_MAX_NUM_CTX.
    MAX_NUM_CTX = int(os.environ.get("AGENT_MAX_NUM_CTX", 32768))

    def build_options(self, messages, task_type=None, **overrides) -> dict:
        """Ollama `options` for a request.

        Without an explicit num_ctx Ollama uses its small default window and
        silently truncates longer prompts from the front, dropping the
        instructions; size the window to the prompt instead.
        """
        task_key = getattr(task_type, "value", None)
        temperature = _TASK_TEMPERATURE.get(task_key, _DEFAULT_TEMPERATURE)

        response_tokens = overrides.get("num_predict") or _DEFAULT_RESPONSE_TOKENS
        needed = _estimate_tokens(messages) + response_tokens
        num_ctx = next((b for b in _NUM_CTX_BUCKETS if b >= needed), _NUM_CTX_BUCKETS[-1])
        num_ctx = min(num_ctx, self.MAX_NUM_CTX)
        if needed > num_ctx:
            print(f"[OllamaClient] Warning: prompt needs ~{needed} tokens but num_ctx is capped at "
                  f"{num_ctx}; Ollama will truncate the beginning of the prompt.")

        options = {"temperature": temperature, "num_ctx": num_ctx}
        for key in ("temperature", "num_ctx", "num_predict", "top_p", "top_k", "seed", "stop"):
            if overrides.get(key) is not None:
                options[key] = overrides[key]
        if isinstance(overrides.get("options"), dict):
            options.update(overrides["options"])
        return options

    def __init__(
        self,
        model="qwen2.5-coder:7b",
        host="http://localhost:11434"
    ):

        self.model = model

        self.host = host.rstrip("/")
        from inference.router import ModelRouter
        self.router = ModelRouter(host=self.host, default_model=self.model)

    def speculative_chat(
        self,
        messages,
        task_type=None,
        on_progress=None,
        *args,
        **kwargs
    ):
        """
        Runs speculative decoding chat by resolving target and draft models.
        """
        target_model = self.model
        if task_type is not None:
            from inference.router import TaskType
            if isinstance(task_type, TaskType):
                target_model = self.router.route(task_type)

        from inference.router import TaskType
        draft_model = self.router.route(TaskType.RETRIEVAL)

        if target_model == draft_model:
            return self.chat(messages, task_type=task_type, *args, **kwargs)

        target_client = OllamaClient(model=target_model, host=self.host)
        draft_client = OllamaClient(model=draft_model, host=self.host)

        from inference.speculative import SpeculativeDecoder
        decoder = SpeculativeDecoder(target_client=target_client, draft_client=draft_client)

        prompt = messages[-1]["content"] if messages else ""
        context = ""
        if len(messages) > 1:
            context = "\n".join([f"{msg['role']}: {msg['content']}" for msg in messages[:-1]])

        return decoder.generate_speculative_line(prompt=prompt, context=context, on_progress=on_progress)

    def chat(
        self,
        messages,
        task_type=None,
        stream=False,
        *args,
        **kwargs
    ):

        model_to_use = self.model
        if task_type is not None:
            from inference.router import TaskType
            if isinstance(task_type, TaskType):
                model_to_use = self.router.route(task_type)

        options = self.build_options(messages, task_type=task_type, **kwargs)

        try:
            if stream:
                response = requests.post(
                    f"{self.host}/api/chat",
                    json={
                        "model":
                            model_to_use,
                        "messages":
                            messages,
                        "stream":
                            True,
                        "options":
                            options
                    },
                    stream=True,
                    timeout=self.DEFAULT_TIMEOUT
                )
                response.raise_for_status()

                def token_generator():
                    import json
                    for line in response.iter_lines():
                        if not line:
                            continue
                        try:
                            chunk = json.loads(line.decode('utf-8'))
                        except ValueError:
                            continue  # tolerate a garbled keep-alive line
                        # Ollama reports mid-stream failures (model crash, OOM,
                        # context overflow) as {"error": ...}; surface them
                        # instead of silently ending the answer early.
                        if chunk.get("error"):
                            raise RuntimeError(f"Ollama stream error: {chunk['error']}")
                        content = chunk.get("message", {}).get("content", "")
                        if content:
                            yield content
                return token_generator()

            response = requests.post(

                f"{self.host}/api/chat",

                json={

                    "model":
                        model_to_use,

                    "messages":
                        messages,

                    "stream":
                        False,

                    "options":
                        options
                },

                timeout=self.DEFAULT_TIMEOUT
            )

            response.raise_for_status()

        except ConnectionError as exc:

            raise RuntimeError(
                "Unable to connect to Ollama. "
                "Ensure the Ollama server is running."
            ) from exc

        except Timeout as exc:

            raise RuntimeError(
                f"Ollama request exceeded "
                f"{self.DEFAULT_TIMEOUT} seconds."
            ) from exc

        except RequestException as exc:

            raise RuntimeError(
                f"Ollama request failed: {exc}"
            ) from exc

        #
        # JSON parsing
        #

        try:

            data = response.json()

        except ValueError as exc:

            raise RuntimeError(
                "Ollama returned invalid JSON."
            ) from exc

        #
        # Response validation
        #

        message = data.get(
            "message"
        )

        if not isinstance(
            message,
            dict
        ):

            raise RuntimeError(
                "Ollama response missing "
                "'message' object."
            )

        content = message.get(
            "content"
        )

        if content is None:

            raise RuntimeError(
                "Ollama response missing "
                "'content'."
            )

        return str(content)

    # =====================================================
    # HEALTH CHECK
    # =====================================================

    def ping(
        self
    ):

        try:

            response = requests.get(

                f"{self.host}/api/tags",

                timeout=10
            )

            return (
                response.status_code == 200
            )

        except Exception:

            return False
