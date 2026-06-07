from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..llm import LLMTransport, Message
from ..memory import MemoryLoader
from ..tools import ToolRegistry
from .protocol import ManualJsonProtocol, ParseError
from .trace import TraceRecorder


# ---------------------------------------------------------------------------
# Token estimation helpers
# ---------------------------------------------------------------------------

def _char_token_weight(ch: str) -> float:
    cp = ord(ch)
    if cp < 0x80: return 0.25
    if cp < 0x0800: return 0.5
    if cp < 0x10000: return 1.5
    return 2.0


def estimate_content_tokens(text: str) -> int:
    if not text: return 0
    total = sum(_char_token_weight(ch) for ch in text)
    return max(1, int(total))


def estimate_message_tokens(msg: Message) -> int:
    content = msg.get("content", "")
    if isinstance(content, str):
        tokens = estimate_content_tokens(content)
    else:
        tokens = len(str(content)) // 4
    return tokens + 4


def estimate_messages_tokens(messages: list[Message]) -> int:
    return sum(estimate_message_tokens(m) for m in messages)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class AgentConfig:
    max_steps: int = 100
    max_parse_repairs: int = 2
    compact_after_messages: int = 6
    compact_recent_messages: int = 5
    compact_summary_limit: int = 800
    tool_result_limit: int = 1200
    estimated_token_limit: int = 12000
    llm_compact_high_water: int = 4000
    llm_compact_low_water: int = 2000
    llm_compact_cooldown_steps: int = 2
    tool_history_compact_after_tool_calls: int = 10
    micro_compact_result_chars: int = 2500
    llm_summary_input_chars: int = 600
    max_repair_input_chars: int = 2000


class Agent:
    def __init__(
        self,
        llm: LLMTransport,
        tools: ToolRegistry,
        *,
        config: AgentConfig | None = None,
        protocol: ManualJsonProtocol | None = None,
        trace: TraceRecorder | None = None,
        skill_docs: str = "(no skills available)",
        memory_docs: str = "(no memory available)",
        name: str = "main",
    ) -> None:
        self.llm = llm
        self.tools = tools
        self.config = config or AgentConfig()
        self.protocol = protocol or ManualJsonProtocol()
        self.trace = trace or TraceRecorder()
        self.skill_docs = skill_docs
        self.memory_docs = memory_docs
        self.name = name
        self._system_prompt_base: str = ""

    def save_trace(self, path: Path) -> None:
        self.trace.save_jsonl(path)

    def run(self, user_input: str) -> str:
        messages = self.new_session()
        return self.run_turn(messages, user_input)

    def new_session(self) -> list[Message]:
        loader = MemoryLoader.current()
        if loader is not None:
            loader.reload()
            self.memory_docs = loader.descriptions()

        system_content = self.protocol.build_system_prompt(
            self.tools.docs(), self.skill_docs, self.memory_docs
        )
        self._system_prompt_base = system_content
        return [{"role": "system", "content": system_content}]

    def run_turn(self, messages: list[Message], user_input: str) -> str:
        messages.append({"role": "user", "content": user_input})

        parse_repairs_used = 0
        last_llm_compact_step = -10**9
        last_actual_total_tokens: int | None = None

        for step in range(self.config.max_steps):
            num_msgs = len(messages)
            est_tokens = self._estimate_tokens_smart(messages, last_actual_total_tokens)

            # Micro-compact: truncate old oversized tool results (zero LLM cost)
            # if self._should_micro_compact(messages):
            #     messages = self.micro_compact_tool_history(messages)

            # LLM compact: compress old context via summary
            if self._should_llm_compact(messages, num_msgs, est_tokens, step, last_llm_compact_step):
                messages = self.compact_context(messages, est_tokens)
                last_llm_compact_step = step

            response = self.llm.complete(messages)
            self.trace.add(step, "llm_response", agent=self.name, raw=response)

            usage = getattr(self.llm, "last_usage", None)
            if isinstance(usage, dict):
                last_actual_total_tokens = usage.get("total_tokens")

            parsed_res = self.protocol.parse(response)

            if isinstance(parsed_res, ParseError):
                self.trace.add(step, "parse_error", agent=self.name, raw=parsed_res.raw, reason=parsed_res.reason)
                if parse_repairs_used >= self.config.max_parse_repairs:
                    fallback = "I could not produce a valid JSON response after several retries."
                    self.trace.add(step, "final", agent=self.name, content=fallback)
                    return fallback
                parse_repairs_used += 1
                messages.append({"role": "user", "content": self._build_repair_prompt(parsed_res.raw, parsed_res.reason)})
                continue

            if parsed_res.kind == "tool_call":
                tool_name = parsed_res.name or ""
                tool_arguments = parsed_res.arguments or {}
                raw_tool_result = self.tools.run(tool_name, tool_arguments)
                self._record_memory_trace(step, tool_name, raw_tool_result)

                tool_result = raw_tool_result
                if len(tool_result) > self.config.tool_result_limit:
                    tool_result = tool_result[:self.config.tool_result_limit] + "..."

                self.trace.add(step, "tool_call", agent=self.name, name=tool_name, arguments=tool_arguments, result=tool_result)
                messages.append({"role": "assistant", "content": json.dumps(
                    {"type": "tool_call", "name": tool_name, "arguments": tool_arguments},
                    separators=(",", ":"),
                )})
                messages.append({
                    "role": "user",
                    "content": f"Tool `{tool_name}` result:\n{tool_result}"
                })
                continue

            if parsed_res.kind == "final":
                final_content = parsed_res.content or ""
                self.trace.add(step, "final", agent=self.name, content=final_content)
                return final_content

            fallback = "Unsupported protocol message."
            self.trace.add(step, "final", agent=self.name, content=fallback)
            return fallback

        fallback = "Agent stopped after reaching maximum steps."
        self.trace.add(self.config.max_steps, "final", agent=self.name, content=fallback)
        return fallback

    # ------------------------------------------------------------------
    # Smart token estimation (anchor-based)
    # ------------------------------------------------------------------

    def _estimate_tokens_smart(self, messages: list[Message], last_actual_total: int | None) -> int:
        if last_actual_total is not None:
            new_count = len(messages)
            added = min(2, new_count)
            if added > 0 and new_count >= added:
                extra = estimate_messages_tokens(messages[-added:])
                return last_actual_total + extra
            return last_actual_total
        return estimate_messages_tokens(messages)

    # ------------------------------------------------------------------
    # Repair prompt builder (with truncation)
    # ------------------------------------------------------------------

    def _build_repair_prompt(self, bad_text: str, reason: str) -> str:
        max_len = self.config.max_repair_input_chars
        truncated = bad_text if len(bad_text) <= max_len else bad_text[:max_len] + "...[truncated]"
        return self.protocol.repair_prompt(truncated, reason)

    # ------------------------------------------------------------------
    # Memory trace
    # ------------------------------------------------------------------

    def _record_memory_trace(self, step: int, tool_name: str, tool_result: str) -> None:
        if tool_name not in {"read_memory", "save_memory"}:
            return
        payload = self._parse_tool_json(tool_result)
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            return
        key = payload.get("key")
        if not isinstance(key, str) or not key.strip():
            return
        event = "memory_retrieve" if tool_name == "read_memory" else "memory_write"
        self.trace.add(step, event, agent=self.name, key=key)

    @staticmethod
    def _parse_tool_json(text: str) -> dict[str, Any] | None:
        try:
            payload = json.loads(text)
            return payload if isinstance(payload, dict) else None
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Micro-compact: truncate old oversized tool results (zero LLM cost)
    # ------------------------------------------------------------------

    def _should_micro_compact(self, messages: list[Message]) -> bool:
        tool_result_count = sum(1 for m in messages if self._is_tool_result_message(m))
        return tool_result_count >= self.config.tool_history_compact_after_tool_calls

    def micro_compact_tool_history(self, messages: list[Message]) -> list[Message]:
        keep_recent = max(0, int(self.config.compact_recent_messages))
        if len(messages) <= keep_recent:
            return messages

        threshold = self.config.micro_compact_result_chars
        truncated_count = 0
        # Reverse: newest tool result first, so oldest get truncated first
        new_msgs: list[Message] = [messages[0]]
        kept = 0

        #注意使用reversed，来遍历
        for msg in reversed(messages[1:]):
            if self._is_tool_result_message(msg):
                kept += 1
                content = msg.get("content", "")
                if kept > keep_recent and len(content) > threshold:
                    msg = msg.copy()
                    msg["content"] = content[:threshold - 50] + "... [trunc]"
                    truncated_count += 1
            new_msgs.insert(1, msg)

        if truncated_count:
            self.trace.add(0, "tool_history_compacted", agent=self.name,
                           original_count=len(messages), truncated_count=truncated_count)
        return new_msgs

    # ------------------------------------------------------------------
    # LLM compact: compress old context via summary
    # ------------------------------------------------------------------

    def _should_llm_compact(
        self, messages: list[Message], num_msgs: int, est_tokens: int,
        step: int, last_llm_compact_step: int,
    ) -> bool:
        keep = max(0, int(self.config.compact_recent_messages))
        if len(messages) <= 1 + keep:
            return False
        if step - last_llm_compact_step < max(0, int(self.config.llm_compact_cooldown_steps)):
            return False

        if keep > 0:
            recent_tokens = estimate_messages_tokens(messages[-keep:])
            old_tokens = est_tokens - recent_tokens
        else:
            old_tokens = est_tokens
            recent_tokens = 0

        if num_msgs >= self.config.compact_after_messages:
            return old_tokens >= self.config.llm_compact_high_water
        if est_tokens >= self.config.llm_compact_high_water:
            return True
        if old_tokens >= self.config.llm_compact_high_water:
            return True
        if old_tokens >= self.config.compact_summary_limit:
            return False
        if old_tokens >= self.config.llm_compact_low_water and old_tokens >= 2 * max(1, recent_tokens):
            return True
        return False

    def compact_context(self, messages: list[Message], estimate: int) -> list[Message]:
        max_limit = int(min(self.config.compact_summary_limit, 0.3 * estimate))
        min_limit = int(min(max(300, estimate * 0.05), max_limit))

        keep = max(0, int(self.config.compact_recent_messages))
        if len(messages) <= 1 + keep:
            return messages

        base_system = self._system_prompt_base or self.protocol.build_system_prompt(
            self.tools.docs(), self.skill_docs, self.memory_docs
        )

        if keep > 0:
            recent_msgs = messages[-keep:]
            old_msgs = messages[:-keep]
        else:
            recent_msgs = []
            old_msgs = messages

        input_chars = self.config.llm_summary_input_chars

        def render(msg: Message) -> str:
            content = msg.get("content", "")
            if isinstance(content, str) and len(content) > input_chars:
                content = content[:input_chars] + "...[truncated]"
            return f"[{msg.get('role', '')}] {content}"

        old_text = "\n\n".join(render(m) for m in old_msgs)
        recent_text = "\n\n".join(render(m) for m in recent_msgs)

        instruct = (
            f"Summarize OLD history. Keep: goal, actions & outcomes, files, "
            f"next step. Target {min_limit}-{max_limit} chars."
        )
        summary_messages = [
            {"role": "system", "content": instruct},
            {"role": "user", "content": f"OLD HISTORY:\n{old_text}\n\nRECENT_CTX:\n{recent_text}"},
        ]
        try:
            summary = (self.llm.complete(summary_messages) or "").strip()
            if len(summary) > max_limit:
                summary = summary[:max_limit].rstrip() + "..."
        except Exception:
            summary = "(summary failed)"

        if isinstance(base_system, str) and "[HISTORY SUMMARY]" in base_system:
            base_system = base_system.split("[HISTORY SUMMARY]")[-1].lstrip()

        new_system_content = f"[HISTORY SUMMARY]\n{summary}\n\n{base_system}"
        new_system_msg: Message = {"role": "system", "content": new_system_content}
        new_messages = [new_system_msg] + recent_msgs

        self.trace.add(0, "context_compacted", agent=self.name, original_count=len(messages))
        return new_messages

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _is_tool_result_message(message: Message) -> bool:
        content = message.get("content", "")
        return (
            message.get("role") == "user"
            and isinstance(content, str)
            and content.startswith("Tool `")
            and "result:" in content
        )