"""Conversation title operations backed by the centralized LLM router."""

from .llm_router_support import (
    LLM_ROUTER_DEFAULT_MODEL,
    Mapping,
)


class ConversationTitlesMixin:
    async def generate_conversation_title(self, message: str, model: str) -> str:
        """Generate one small title through the centralized model router."""
        payload = await self._request(
            "POST",
            "/chat/completions",
            {
                "model": model or LLM_ROUTER_DEFAULT_MODEL,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "Write a concise title for this conversation. Use 3 to 7 words and "
                            "at most 48 characters. Return only the title, without quotes, a "
                            "label, or ending punctuation."
                        ),
                    },
                    {"role": "user", "content": str(message)[:4000]},
                ],
                "max_tokens": 48,
                "stream": False,
            },
        )
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
            return ""
        response = choices[0].get("message")
        if not isinstance(response, Mapping):
            return ""
        content = response.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return " ".join(
                str(part.get("text") or "") for part in content if isinstance(part, Mapping)
            )
        return ""

    async def generate_next_messages(self, message: str, output: str, model: str) -> str:
        """Generate up to three short suggested user messages beside the run."""
        payload = await self._request(
            "POST",
            "/chat/completions",
            {
                "model": model or LLM_ROUTER_DEFAULT_MODEL,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "Suggest up to 3 short quick-reply messages written strictly from the "
                            "USER's perspective (what the user would click to send next to the "
                            "assistant). Match the user's language.\n"
                            "Rules:\n"
                            "- Keep each reply natural, direct, and concise (3 to 10 words, at "
                            "most 60 characters).\n"
                            "- If the assistant offered options or asked a question, turn those "
                            "into short user answers/commands (e.g. 'Giữ Brain làm điều phối', "
                            "'Gỡ Brain khỏi điều phối', 'Chạy thử task ngay').\n"
                            "- NEVER write from the assistant's perspective or offer help (never "
                            "start with 'Bạn muốn tôi...', 'Bạn có muốn tôi...', 'Tôi có thể...', "
                            "'Would you like me to...', 'Do you want me to...', 'Should I...').\n"
                            "- Output one message per line, with no numbering, bullets, quotes, "
                            "or extra commentary."
                        ),
                    },
                    {
                        "role": "user",
                        "content": (
                            f"User: {str(message)[:4000]}\n\nAssistant: {str(output)[:4000]}"
                        ),
                    },
                ],
                "max_tokens": 160,
                "stream": False,
            },
        )
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
            return ""
        response = choices[0].get("message")
        if not isinstance(response, Mapping):
            return ""
        content = response.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return " ".join(
                str(part.get("text") or "") for part in content if isinstance(part, Mapping)
            )
        return ""
