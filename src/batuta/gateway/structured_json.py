import copy
import json
import re
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from batuta.gateway.agy_runner import build_deliverable_json_schema
from batuta.gateway.model_registry import ModelRegistry

_TModel = TypeVar("_TModel", bound=BaseModel)

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
_OUTER_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Extracts and parses the outermost JSON object from raw model output."""
    text = raw_text.strip()
    if not text:
        raise ValueError("Model output did not contain valid JSON object")

    # 1. Try direct parse first so embedded markdown fences inside JSON strings are never hijacked
    try:
        direct = json.loads(text)
        if isinstance(direct, dict):
            return direct
    except json.JSONDecodeError:
        pass

    # 2. If the entire response is wrapped in an outer markdown fence, unwrap it first
    outer_match = _OUTER_FENCE_RE.match(text)
    if outer_match:
        inner = outer_match.group(1).strip()
        try:
            parsed_outer = json.loads(inner)
            if isinstance(parsed_outer, dict):
                return parsed_outer
        except json.JSONDecodeError:
            text = inner

    # 3. Try outermost {...} slice (handles leading/trailing prose around JSON containing fences)
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end >= start:
        try:
            parsed_slice = json.loads(text[start : end + 1])
            if isinstance(parsed_slice, dict):
                return parsed_slice
        except json.JSONDecodeError:
            pass

    # 4. Fall back to non-greedy fenced JSON blocks
    for fence_match in _CODE_FENCE_RE.finditer(text):
        try:
            parsed_fence = json.loads(fence_match.group(1).strip())
            if isinstance(parsed_fence, dict):
                return parsed_fence
        except json.JSONDecodeError:
            continue

    # 5. Scan `{` offsets via JSONDecoder.raw_decode for prose containing stray braces
    decoder = json.JSONDecoder()
    pos = text.find("{")
    while pos != -1:
        try:
            obj, _ = decoder.raw_decode(text, pos)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        pos = text.find("{", pos + 1)

    raise ValueError("Model output did not contain valid JSON object")


def extract_message_content(response: dict[str, Any]) -> str:
    choices = response.get("choices") or []
    if not choices:
        return ""
    msg = choices[0].get("message") or {}
    return str(msg.get("content") or "")


def invoke_structured_json(
    registry: ModelRegistry,
    *,
    requested_rank: int,
    agent_name: str,
    messages: list[dict[str, Any]],
    schema_cls: type[_TModel],
    escalated_from_rank: int | None = None,
    extra_fields: dict[str, Any] | None = None,
    default_fields: dict[str, Any] | None = None,
    temperature: float = 0.1,
    inject_model_routing: bool = True,
    max_attempts: int = 2,
    repair_hint: str | None = None,
    workspace_path: str | Path | None = None,
) -> _TModel:
    """Invokes ModelRegistry (or a workspace-aware `agy` planning/review subagent) for structured output."""
    if registry.resolves_to_agy_cli(requested_rank, agent_name):
        if workspace_path is None or not Path(workspace_path).is_dir():
            raise ValueError(
                f"Workspace directory is required to delegate '{agent_name}' to a local agy "
                "subagent (empty scratch directories are prohibited)."
            )
        role_parts = [
            str(m.get("content") or "").strip()
            for m in messages
            if str(m.get("role") or "").strip().lower() == "system"
            and str(m.get("content") or "").strip()
        ]
        brief_parts = [
            str(m.get("content") or "").strip()
            for m in messages
            if str(m.get("role") or "").strip().lower() != "system"
            and str(m.get("content") or "").strip()
        ]
        exclude_fields = ("model_routing",) if inject_model_routing else ()
        deliverable_schema = build_deliverable_json_schema(
            schema_cls, exclude_fields=exclude_fields
        )
        role_text = "\n\n".join(role_parts)
        base_brief = "\n\n".join(brief_parts)
        current_brief = base_brief
        agy_attempts = max(1, int(max_attempts))
        agy_last_err: Exception | None = None

        for attempt in range(agy_attempts):
            turn_res, metadata = registry.invoke_agy_subagent(
                requested_rank=requested_rank,
                workspace_path=workspace_path,
                role_instructions=role_text,
                task_brief=current_brief,
                agent_name=agent_name,
                escalated_from_rank=escalated_from_rank,
                json_schema=deliverable_schema,
            )
            try:
                parsed = (
                    dict(turn_res.structured_output)
                    if isinstance(turn_res.structured_output, dict)
                    else extract_json_object(turn_res.response_text)
                )
                if default_fields:
                    for key, val in default_fields.items():
                        parsed.setdefault(key, copy.deepcopy(val))
                if extra_fields:
                    parsed.update(extra_fields)
                if inject_model_routing:
                    parsed["model_routing"] = metadata.model_dump()
                return schema_cls(**parsed)
            except (ValueError, ValidationError) as exc:
                agy_last_err = exc
                if attempt + 1 < agy_attempts:
                    hint = repair_hint or (
                        "Your previous response failed JSON/schema validation with error:\n"
                        "{exc}\n\n"
                        "Return ONLY a single valid JSON object fixing every schema error."
                    )
                    prev_snippet = (turn_res.response_text or "").strip()[:2000]
                    repair_block = (
                        "## Schema Repair Follow-Up\n"
                        + (f"Previous output snippet:\n{prev_snippet}\n\n" if prev_snippet else "")
                        + hint.format(exc=exc)
                    )
                    current_brief = f"{base_brief}\n\n{repair_block}"
                    continue
                log_suffix = f" (log={turn_res.log_file})" if turn_res.log_file else ""
                if isinstance(exc, ValidationError):
                    raise
                raise ValueError(
                    f"{exc} [agent={agent_name}, model={metadata.resolved_model}{log_suffix}]"
                ) from exc

        assert agy_last_err is not None
        raise agy_last_err

    convo = list(messages)
    last_err: Exception | None = None
    attempts = max(1, int(max_attempts))

    for attempt in range(attempts):
        response, metadata = registry.chat_completion(
            requested_rank=requested_rank,
            messages=convo,
            agent_name=agent_name,
            escalated_from_rank=escalated_from_rank,
            temperature=temperature,
        )
        raw_content = extract_message_content(response)
        try:
            parsed = extract_json_object(raw_content)
            if default_fields:
                for key, val in default_fields.items():
                    parsed.setdefault(key, copy.deepcopy(val))
            if extra_fields:
                parsed.update(extra_fields)
            if inject_model_routing:
                parsed["model_routing"] = metadata.model_dump()
            return schema_cls(**parsed)
        except (ValueError, ValidationError) as exc:
            last_err = exc
            if attempt + 1 < attempts:
                convo.append({"role": "assistant", "content": raw_content[:6000]})
                hint = repair_hint or (
                    "Your previous response failed JSON/schema validation with error:\n"
                    "{exc}\n\n"
                    "Return ONLY a single valid JSON object fixing every schema error."
                )
                convo.append({"role": "user", "content": hint.format(exc=exc)})
                continue
            raise

    assert last_err is not None
    raise last_err
