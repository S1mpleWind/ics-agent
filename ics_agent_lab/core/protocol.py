from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Literal


@dataclass(frozen=True)
class ParsedMessage:
    kind: Literal["tool_call", "final"]
    name: str | None = None
    arguments: dict[str, Any] | None = None
    content: str | None = None


@dataclass(frozen=True)
class ParseError:
    raw: str
    reason: str


class ManualJsonProtocol:

    def build_system_prompt(
        self,
        tool_docs: str,
        skill_docs: str = "(none)",
        memory_docs: str = "(none)",
    ) -> str:
        parts = [
            "Always Answer in exactly one JSON object.\n"
            '  {"type":"tool_call","name":"name","arguments":{}}\n'
            '  {"type":"final","content":"answer"}\n'
            "Use 'tool_call' for tools, 'final' when done.\n"
            "For workflows load skill first. Use memory tools for facts across sessions.\n"
            f"Tools:\n{tool_docs}",
        ]
        if skill_docs and skill_docs != "(none)":
            parts.append(f"Skills:\n{skill_docs}")
        if memory_docs and memory_docs != "(none)":
            parts.append(f"Memories:\n{memory_docs}")
        return "\n\n".join(parts)

    def parse(self, text: str) -> ParsedMessage | ParseError:
        raw = text.strip()
        if not raw:
            return ParseError(raw=text, reason="Empty assistant response.")
        
        #* tolerate some cases
        # TODO: are there more efficient ways?
        # the form of "```json{}```"
        if raw.startswith("```"):
            fenced = re.match(r"^```(?:json)?\s*(.*?)\s*```\s*$", raw, re.DOTALL)
            if fenced:
                raw = fenced.group(1).strip()
        
        # pair the brackets
        candidate_texts = [raw]
        if raw and not raw.startswith("{"):
            start = raw.find("{")
            end = raw.rfind("}")
            if start != -1 and end != -1 and end > start:
                candidate_texts.append(raw[start : end + 1].strip())

        last_error = "Invalid JSON response."
        # 容错：模型有时一次输出多个 JSON 对象（如用换行分隔）
        # 拆分成单独行，取第一个合法的 JSON
        multi_candidates = list(candidate_texts)
        for base in candidate_texts:
            for line in base.strip().splitlines():
                line = line.strip()
                if line.startswith("{"):
                    multi_candidates.append(line)

        for candidate in multi_candidates:
            try:
                payload = json.loads(candidate)
            except json.JSONDecodeError as exc:
                last_error = f"Invalid JSON: {exc.msg}."
                continue

            if not isinstance(payload, dict):
                last_error = "Top-level JSON value must be an object."
                continue
            
            # go in the right way
            kind = payload.get("type")
            if kind == "tool_call":
                name = payload.get("name")
                arguments = payload.get("arguments")
                if not isinstance(name, str) or not name.strip():
                    return ParseError(raw=text, reason="tool_call is missing a valid string `name`.")
                if not isinstance(arguments, dict):
                    return ParseError(raw=text, reason="tool_call `arguments` must be a JSON object.")
                return ParsedMessage(kind="tool_call", name=name, arguments=arguments)
            
            if kind == "final":
                content = payload.get("content")
                if not isinstance(content, str):
                    return ParseError(raw=text, reason="final `content` must be a string.")
                return ParsedMessage(kind="final", content=content)

            last_error = "JSON object must have `type` equal to `tool_call` or `final`."

        # 纯文本 fallback：模型有时忘记 JSON 包裹，直接当 final 处理
        if raw.strip():
            return ParsedMessage(kind="final", content=raw.strip())
        return ParseError(raw=text, reason=last_error)

    def repair_prompt(self, bad_text: str, reason: str) -> str:
        return (
            "Your previous response was invalid for the JSON protocol.\n"
            f"Reason: {reason}\n\n"
            "Repair it now. Output exactly one JSON object and no Markdown.\n"
            f"Previous response:\n{bad_text}"
        )
