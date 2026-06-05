from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..llm import LLMTransport, Message
from ..memory import MemoryLoader
from ..tools import ToolRegistry
from .protocol import ManualJsonProtocol, ParseError
from .trace import TraceRecorder


# ---------------------------------------------------------------------------
# Token estimation helpers – prefer actual LLM usage when available
# ---------------------------------------------------------------------------

def _char_token_weight(ch: str) -> float:
    """Rough per-character token multiplier by Unicode range."""
    cp = ord(ch)
    if cp < 0x80:
        return 0.25       # ASCII ≈ 4 chars / token
    if cp < 0x0800:
        return 0.5        # Latin extensions, Greek, Cyrillic, Arabic
    if cp < 0x10000:
        return 1.5        # CJK, Hangul, most BMP
    return 2.0            # Supplementary planes (emoji, rare han)


def estimate_content_tokens(text: str) -> int:
    """Fast per-character token estimate without an external tokenizer."""
    if not text:
        return 0
    total = 0.0
    for ch in text:
        total += _char_token_weight(ch)
    return max(1, int(total))


def estimate_message_tokens(msg: Message) -> int:
    """Estimate tokens for a single message including role overhead."""
    content = msg.get("content", "")
    if isinstance(content, str):
        tokens = estimate_content_tokens(content)
    else:
        tokens = len(str(content)) // 4
    return tokens + 4  # ~4 tokens for role label


def estimate_messages_tokens(messages: list[Message]) -> int:
    return sum(estimate_message_tokens(m) for m in messages)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class AgentConfig:
    max_steps: int = 100
    max_parse_repairs: int = 2
    tool_history_compact_after_tool_calls: int = 10
    compact_after_messages: int = 20
    compact_recent_messages: int = 5
    compact_summary_limit: int = 6000
    tool_result_limit: int = 5800
    estimated_token_limit: int = 12000
    llm_compact_high_water: int = 18000
    llm_compact_low_water: int = 10000
    llm_compact_cooldown_steps: int = 7
    # Non-LLM compaction options
    use_non_llm_compact: bool = True
    non_llm_compact_snippet_len: int = 200
    # micro-compact truncation threshold per tool result (chars)
    micro_compact_result_chars: int = 1500
    # max chars to feed into LLM summary per old message
    llm_summary_input_chars: int = 3000
    # max repair prompt chars
    max_repair_input_chars: int = 4000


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

        # Cached system prompt – rebuilt only when dependencies change.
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

            if self._should_micro_compact(messages):
                messages = self.micro_compact_tool_history(messages, est_tokens)

            # if self._should_non_llm_compact(messages, num_msgs, est_tokens):
            #     messages = self.compact_context_nonllm(messages, est_tokens)

            if self._should_llm_compact(messages, num_msgs, est_tokens, step, last_llm_compact_step):
                messages = self.compact_context(messages, est_tokens)
                last_llm_compact_step = step

            response = self.llm.complete(messages)
            self.trace.add(step, "llm_response", agent=self.name, raw=response)

            # Capture actual token usage for smarter estimation next round.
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
                    tool_result = tool_result[: self.config.tool_result_limit] + "..."

                self.trace.add(step, "tool_call", agent=self.name, name=tool_name, arguments=tool_arguments, result=tool_result)
                messages.append({"role": "assistant", "content": response})
                messages.append({
                    "role": "user",
                    "content": f"Tool `{tool_name}` result:\n{tool_result}"
                })
                continue

            if parsed_res.kind == "final":
                final_content = parsed_res.content or ""
                self.trace.add(step, "final", agent=self.name, content=final_content)
                messages.append({"role": "assistant", "content": response})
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

    def _estimate_tokens_smart(
        self, messages: list[Message], last_actual_total: int | None
    ) -> int:
        """Estimate tokens using LLM's reported usage as anchor."""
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
        truncated = bad_text
        if len(bad_text) > max_len:
            truncated = bad_text[:max_len] + "...[truncated]"
        return self.protocol.repair_prompt(truncated, reason)

    def _record_memory_trace(self, step: int, tool_name: str, tool_result: str) -> None:
        if tool_name not in {"read_memory", "save_memory"}: return
        payload = self._parse_tool_json(tool_result)
        if not isinstance(payload, dict) or payload.get("ok") is not True: return
        key = payload.get("key")
        if not isinstance(key, str) or not key.strip(): return
        event = "memory_retrieve" if tool_name == "read_memory" else "memory_write"
        self.trace.add(step, event, agent=self.name, key=key)

    def _parse_tool_json(self, text: str) -> dict[str, Any] | None:
        try:
            payload = json.loads(text)
            return payload if isinstance(payload, dict) else None
        except: return None
    
    def micro_compact_tool_history(self, messages: list[Message], estimate: int) -> list[Message]:
        """Tier 1: Intelligent local truncation using Tool Registry metadata."""
        keep_recent = max(0, int(self.config.compact_recent_messages))
        if len(messages) <= keep_recent:
            return messages

        threshold_chars = self.config.micro_compact_result_chars
        tool_count = 0
        truncated_count = 0

        # Forward traversal – O(n) instead of O(n²) insert(1,…)
        new_msgs: list[Message] = [messages[0]]  # system prompt
        for msg in messages[1:]:
            if self._is_tool_result_message(msg):
                tool_count += 1
                content = msg.get("content", "")
                if (
                    tool_count > self.config.tool_history_compact_after_tool_calls
                    and tool_count > keep_recent
                    and len(content) > threshold_chars
                ):
                    msg = msg.copy()
                    msg["content"] = (
                        content[: threshold_chars - 50]
                        + "... [truncated]"
                    )
                    truncated_count += 1
            new_msgs.append(msg)

        if truncated_count:
            self.trace.add(
                0,
                "tool_history_compacted",
                agent=self.name,
                original_count=len(messages),
                truncated_count=truncated_count,
            )

        return new_msgs

    def compact_context(self, messages: list[Message], estimate: int) -> list[Message]:
        max_limit = int(min(self.config.compact_summary_limit, 0.3 * estimate))
        min_limit = int(max(2000, estimate * 0.2))

        keep = max(0, int(self.config.compact_recent_messages))
        if len(messages) <= 1 + keep:
            return messages

        # Use cached base system prompt (built once per session).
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

        # Compact summary instruction (~40 tokens vs ~150 before).
        instruct = (
            "Summarize OLD history as a structured list. "
            "Be brief. Preserve: 1) goal, 2) key actions & outcomes, "
            "3) file paths & symbols, 4) decisions/constraints, "
            "5) next step. "
            f"Target {min_limit}-{max_limit} chars."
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


    def _should_micro_compact(self, messages: list[Message]) -> bool:
        tool_result_count = sum(1 for msg in messages if self._is_tool_result_message(msg))
        if tool_result_count >= self.config.tool_history_compact_after_tool_calls:
            return True

        return any(
            isinstance(msg.get("content", ""), str)
            and len(msg.get("content", "")) > self.config.tool_result_limit
            for msg in messages
        )

    def _should_non_llm_compact(self, messages: list[Message], num_msgs: int, est_tokens: int) -> bool:
        if not getattr(self.config, "use_non_llm_compact", False):
            return False

        keep = max(0, int(self.config.compact_recent_messages))
        if len(messages) <= 1 + keep:
            return False

        return (
            num_msgs >= self.config.compact_after_messages
            or est_tokens >= self.config.estimated_token_limit
        )

    def _should_llm_compact(
        self,
        messages: list[Message],
        num_msgs: int,
        est_tokens: int,
        step: int,
        last_llm_compact_step: int,
    ) -> bool:
        keep = max(0, int(self.config.compact_recent_messages))
        if len(messages) <= 1 + keep:
            return False

        if step - last_llm_compact_step < max(0, int(self.config.llm_compact_cooldown_steps)):
            return False

        # Reuse already-computed est_tokens instead of re-traversing.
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

    def _is_tool_result_message(self, message: Message) -> bool:
        content = message.get("content", "")
        return (
            message.get("role") == "user"
            and isinstance(content, str)
            and content.startswith("Tool `")
            and "result:" in content
        )
    
    #? some aborted functions

    # def _is_history_summary_message(self, message: Message) -> bool:
    #     return (
    #         message.get("role") == "system"
    #         and isinstance(message.get("content"), str)
    #         and message["content"].startswith("[HISTORY SUMMARY]")
    #     )


    def compact_context_nonllm(self, messages: list[Message], estimate: int) -> list[Message]:
        """Non-LLM compaction: deterministic, low-cost summarization that
        extracts key IDs, paths, tool outputs, failures, evidence lines and
        next-steps without calling an external model.
        """
        keep = max(0, int(self.config.compact_recent_messages))
        if len(messages) <= 1 + keep:
            return messages

        # base system prompt (clean build)
        system_msg = messages[0]
        if isinstance(system_msg, dict):
            base_system = system_msg.get("content", "")
        else:
            base_system = str(system_msg)

        retained = messages[1:]
        recent_msgs = retained[-keep:] if keep > 0 else []
        old_msgs = retained[:-keep] if keep > 0 else retained

        key_ids: set[str] = set()
        paths: set[str] = set()
        tool_summaries: list[dict[str, Any]] = []
        failures: list[str] = []
        evidences: list[str] = []
        next_steps: list[str] = []

        err_re = re.compile(r"error|failed|exception|traceback|timeout|denied|forbidden|\bok\":\s*false|status:\s*failed", re.I)
        path_re = re.compile(r"(/[A-Za-z0-9_./\-]+)")
        id_re = re.compile(r"\b[A-Za-z0-9_-]{8,}\b")
        next_re = re.compile(r"\b(next steps?|todo|plan|follow up)\b", re.I)

        snippet_len = int(self.config.non_llm_compact_snippet_len)

        for msg in old_msgs:
            content = msg.get("content", "") if isinstance(msg, dict) else str(msg)
            role = msg.get("role", "") if isinstance(msg, dict) else ""

            if self._is_tool_result_message(msg):
                # try to extract JSON payload from the text
                parsed = None
                idx = content.find("{")
                if idx != -1:
                    candidate = content[idx:]
                    try:
                        parsed = json.loads(candidate)
                    except Exception:
                        parsed = None

                info: dict[str, Any] = {
                    "role": role,
                    "size": len(content),
                    "snippet_head": content[:snippet_len],
                    "snippet_tail": content[-snippet_len:],
                }
                if isinstance(parsed, dict):
                    info["keys"] = list(parsed.keys())[:10]
                    if "key" in parsed and isinstance(parsed["key"], str):
                        key_ids.add(parsed["key"])
                    info["ok"] = parsed.get("ok")
                tool_summaries.append(info)
                # evidence may include status-like fields
                if parsed and isinstance(parsed, dict):
                    for k, v in parsed.items():
                        if isinstance(v, str) and len(v) > 0 and path_re.search(v):
                            paths.add(v)

            else:
                # free text: scan for failures, paths, ids, next-steps
                lines = [ln.strip() for ln in str(content).splitlines() if ln.strip()]
                matched_flag = False
                for ln in lines:
                    if err_re.search(ln):
                        failures.append(ln)
                        evidences.append(ln)
                        matched_flag = True
                    for m in path_re.findall(ln):
                        paths.add(m)
                    for iid in id_re.findall(ln):
                        key_ids.add(iid)
                    if next_re.search(ln):
                        next_steps.append(ln)
                        matched_flag = True
                if not matched_flag and lines:
                    # keep a small snippet as evidence
                    evidences.append(lines[0][:snippet_len])

        parts: list[str] = []
        # Goal: prefer the first non-empty line of the base system prompt
        goal = (base_system or "").splitlines()
        if goal:
            first_goal = goal[0].strip()
            if first_goal:
                parts.append("GOAL: " + first_goal)

        if key_ids:
            parts.append("KEY_IDS: " + ", ".join(list(key_ids)[:20]))
        if paths:
            parts.append("PATHS: " + ", ".join(list(paths)[:20]))

        if failures:
            parts.append("FAILURES:")
            for f in failures[:20]:
                parts.append("- " + f)

        if tool_summaries:
            parts.append("TOOL_OUTPUTS:")
            for t in tool_summaries[:50]:
                keys = t.get("keys") or []
                parts.append(
                    "- size={size}, keys={keys}, head={head}...".format(
                        size=t.get("size"), keys=keys, head=t.get("snippet_head", "")[:120]
                    )
                )

        if evidences:
            parts.append("EVIDENCE:")
            for e in evidences[:50]:
                parts.append("- " + e)

        if next_steps:
            parts.append("NEXT_STEPS:")
            for n in next_steps[:20]:
                parts.append("- " + n)

        summary = "\n".join(parts).strip()
        limit = int(self.config.compact_summary_limit)
        if len(summary) > limit:
            summary = summary[: max(0, limit - 3)] + "..."

        new_system_content = "[HISTORY SUMMARY]\n" + summary + "\n\n" + base_system
        new_system_msg = {"role": "system", "content": new_system_content}
        new_messages = [new_system_msg] + recent_msgs

        self.trace.add(0, "context_compacted_nonllm", agent=self.name, original_count=len(messages), retained_recent=len(recent_msgs))
        return new_messages