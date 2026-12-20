"""Codex app-server items, approvals and questions as pepo chat events and card inputs.

Shapes are codex-cli 0.178.0's (ThreadItem, the *RequestApprovalParams and
ToolRequestUserInputParams of `codex app-server generate-json-schema`). orca's translation lives in
tmp/orca/src/main/codex/structured/items/codex-structured-item-translation.ts and
structured/prompts/; pepo maps each item to the Claude tool name its card and its tool policy
already know (Bash, Edit, WebSearch, Agent), and keeps Codex's own name where none fits.
"""

from __future__ import annotations

from typing import Any

from .provider import Reply, clip, one_line, question_id, tool_result, tool_use

Event = tuple[str, dict[str, Any]]


def text_input(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text, "text_elements": []}


def error_text(err: dict[str, Any]) -> str:
    msg = str(err.get("message") or "").strip()
    more = str(err.get("additionalDetails") or "").strip()
    return f"{msg} ({more})" if msg and more else msg or more


def usage_summary(usage: dict[str, Any] | None) -> dict[str, Any] | None:
    """ThreadTokenUsage.last (the turn's own numbers) in snake case, for turn_finished.usage."""
    last = (usage or {}).get("last")
    if not isinstance(last, dict):
        return None
    out = {
        "input_tokens": last.get("inputTokens"),
        "cached_input_tokens": last.get("cachedInputTokens"),
        "output_tokens": last.get("outputTokens"),
        "reasoning_output_tokens": last.get("reasoningOutputTokens"),
        "total_tokens": last.get("totalTokens"),
    }
    return {k: v for k, v in out.items() if isinstance(v, int)} or None


# ---------------------------------------------------------------------------- items


def _change_kind(change: dict[str, Any]) -> str:
    kind = change.get("kind")
    return str(kind.get("type") if isinstance(kind, dict) else kind or "update")


def _changes_input(changes: list[Any]) -> dict[str, Any]:
    files = [
        {"path": c.get("path"), "kind": _change_kind(c), "diff": clip(c.get("diff"))}
        for c in changes
        if isinstance(c, dict)
    ]
    inp: dict[str, Any] = {"changes": files}
    if files:
        inp["file_path"] = files[0]["path"]
        if len(files) > 1:
            inp["description"] = f"{len(files)} files: " + ", ".join(
                str(f["path"]) for f in files[:6]
            )
    return inp


def _tool_of(item: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """(tool name, input) for an item that is a tool call; None for the others."""
    match item.get("type"):
        case "commandExecution":
            inp = {"command": item.get("command") or ""}
            if item.get("cwd"):
                inp["cwd"] = item["cwd"]
            return "Bash", inp
        case "fileChange":
            return "Edit", _changes_input(item.get("changes") or [])
        case "mcpToolCall":
            args = item.get("arguments")
            return (
                f"mcp__{item.get('server')}__{item.get('tool')}",
                args if isinstance(args, dict) else {"arguments": args},
            )
        case "dynamicToolCall":
            args = item.get("arguments")
            return str(item.get("tool") or "tool"), (
                args if isinstance(args, dict) else {"arguments": args}
            )
        case "webSearch":
            return "WebSearch", {"query": item.get("query") or ""}
        case "imageView":
            return "ViewImage", {"path": item.get("path") or ""}
        case "collabAgentToolCall":
            inp = {"prompt": item.get("prompt") or "", "tool": item.get("tool")}
            if item.get("model"):
                inp["model"] = item["model"]
            return "Agent", inp
    return None


def _result_of(item: dict[str, Any]) -> tuple[str, bool]:
    """(text, is_error) of a finished tool item."""
    status = item.get("status")
    match item.get("type"):
        case "commandExecution":
            out = str(item.get("aggregatedOutput") or "")
            code = item.get("exitCode")
            if status == "declined":
                return out or "declined", True
            failed = status == "failed" or (isinstance(code, int) and code != 0)
            if failed and isinstance(code, int) and not out:
                out = f"exit code {code}"
            return out, failed
        case "fileChange":
            if status in ("failed", "declined"):
                return str(status), True
            return "applied", False
        case "mcpToolCall":
            err = item.get("error")
            if isinstance(err, dict) and err:
                return str(err.get("message") or err), True
            return _content_text((item.get("result") or {}).get("content")), status == "failed"
        case "dynamicToolCall":
            return _content_text(item.get("contentItems")), item.get("success") is False
        case "webSearch":
            results = item.get("results") or []
            lines = [
                str(r.get("title") or r.get("url") or "") for r in results if isinstance(r, dict)
            ]
            return "\n".join(x for x in lines if x), False
        case "collabAgentToolCall":
            return str(status or ""), status == "failed"
    return "", False


def _content_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for b in content if isinstance(content, list) else [content]:
        if isinstance(b, dict):
            if isinstance(b.get("text"), str):
                parts.append(b["text"])
            elif b.get("type") in ("image", "inputImage"):
                parts.append("[image]")
        else:
            parts.append(str(b))
    return "\n".join(parts)


class ItemTranslator:
    """item/started and item/completed as chat events. A tool item is a tool_use when it starts
    and a tool_result when it ends; an item first seen finished gets both."""

    def __init__(self) -> None:
        self._open: dict[str, dict[str, Any]] = {}

    def started(self, item: dict[str, Any]) -> list[Event]:
        iid = item.get("id")
        tool = _tool_of(item)
        if not isinstance(iid, str) or tool is None or iid in self._open:
            return []
        self._open[iid] = item
        return [tool_use(iid, tool[0], tool[1])]

    def completed(self, item: dict[str, Any]) -> list[Event]:
        iid = str(item.get("id") or "")
        match item.get("type"):
            case "agentMessage" | "plan":
                text = str(item.get("text") or "")
                return [("assistant_text", {"text": text})] if text.strip() else []
            case "reasoning":
                parts = item.get("summary") or item.get("content") or []
                text = "\n\n".join(str(p) for p in parts if str(p).strip())
                return [("thinking", {"text": text})] if text else []
            case "contextCompaction":
                return [("system", {"text": "conversation compacted"})]
            case "enteredReviewMode":
                return [("system", {"text": f"review started: {one_line(item.get('review'))}"})]
            case "exitedReviewMode":
                text = str(item.get("review") or "")
                return [("assistant_text", {"text": text})] if text.strip() else []
        tool = _tool_of(item)
        if tool is None or not iid:
            return []
        out: list[Event] = []
        if self._open.pop(iid, None) is None:
            out.append(tool_use(iid, tool[0], tool[1]))
        text, is_error = _result_of(item)
        out.append(tool_result(iid, text, is_error=is_error))
        return out

    def file_change_input(self, params: dict[str, Any]) -> dict[str, Any]:
        """The card of a fileChange approval: the request names only the item, whose changes came
        with item/started."""
        item = self._open.get(str(params.get("itemId"))) or {}
        inp = _changes_input(item.get("changes") or [])
        if params.get("reason"):
            inp["description"] = params["reason"]
        if params.get("grantRoot"):
            inp["grant_root"] = params["grantRoot"]
        return inp


# ---------------------------------------------------------------------------- approvals


def command_input(params: dict[str, Any]) -> dict[str, Any]:
    inp: dict[str, Any] = {"command": params.get("command") or ""}
    if params.get("cwd"):
        inp["cwd"] = params["cwd"]
    if params.get("reason"):
        inp["description"] = params["reason"]
    net = params.get("networkApprovalContext")
    if isinstance(net, dict) and net.get("host"):
        inp["network_host"] = net["host"]
        inp.setdefault("description", f"network access to {net['host']}")
    return inp


def decision(reply: Reply) -> str:
    """CommandExecutionApprovalDecision / FileChangeApprovalDecision. cancel also ends the turn;
    decline lets the agent go on (orca CODEX_APPROVAL_DECISIONS,
    codex-structured-prompt-replies.ts:12)."""
    return {
        "allow": "accept",
        "allow_session": "acceptForSession",
        "deny": "decline",
        "answers": "accept",
    }.get(reply.kind, "cancel")


def legacy_command_input(params: dict[str, Any]) -> dict[str, Any]:
    cmd = params.get("command")
    text = " ".join(str(w) for w in cmd) if isinstance(cmd, list) else str(cmd or "")
    inp: dict[str, Any] = {"command": text}
    if params.get("cwd"):
        inp["cwd"] = params["cwd"]
    if params.get("reason"):
        inp["description"] = params["reason"]
    return inp


def legacy_patch_input(params: dict[str, Any]) -> dict[str, Any]:
    changes = []
    for path, change in (params.get("fileChanges") or {}).items():
        change = change if isinstance(change, dict) else {}
        changes.append(
            {
                "path": path,
                "kind": {"type": change.get("type") or "update"},
                "diff": change.get("unified_diff") or change.get("content") or "",
            }
        )
    inp = _changes_input(changes)
    if params.get("reason"):
        inp["description"] = params["reason"]
    return inp


def legacy_decision(reply: Reply) -> Any:
    """ReviewDecision of the v1 approval requests; a denial may carry its reason."""
    if reply.kind in ("allow", "answers"):
        return "approved"
    if reply.kind == "allow_session":
        return "approved_for_session"
    if reply.kind == "deny":
        return {"denied": {"rejection": reply.message or "denied by the user"}}
    return "abort"


# ---------------------------------------------------------------------------- questions


def user_input_questions(params: dict[str, Any]) -> dict[str, Any]:
    """item/tool/requestUserInput as an AskUserQuestion input. `id` is kept for the reply."""
    qs = []
    for q in params.get("questions") or []:
        if not isinstance(q, dict):
            continue
        qs.append(
            {
                "id": q.get("id"),
                "question": q.get("question") or q.get("header") or "",
                "header": q.get("header") or None,
                "options": [
                    {"label": o.get("label"), "description": o.get("description") or None}
                    for o in q.get("options") or []
                    if isinstance(o, dict) and o.get("label")
                ],
                "multiSelect": False,
            }
        )
    return {"questions": qs}


def user_input_answers(inp: dict[str, Any], reply: Reply) -> dict[str, Any]:
    """ToolRequestUserInputResponse.answers: {question id: {answers: [text]}}. An unanswered or
    canceled card answers nothing, which Codex reads as no input."""
    if reply.kind != "answers" or not reply.answers:
        return {}
    out: dict[str, Any] = {}
    for i, q in enumerate(inp.get("questions") or []):
        got = reply.answers.get(question_id(q, i))
        if got is None:
            continue
        out[str(q.get("id") or f"q{i + 1}")] = {"answers": got if isinstance(got, list) else [got]}
    return out


def elicitation_questions(params: dict[str, Any]) -> dict[str, Any] | None:
    """A form elicitation's fields as questions; None when it has no field to fill in."""
    schema = params.get("requestedSchema")
    props = schema.get("properties") if isinstance(schema, dict) else None
    if params.get("mode") != "form" or not isinstance(props, dict) or not props:
        return None
    message = str(params.get("message") or "").strip()
    qs = []
    for name, field in props.items():
        field = field if isinstance(field, dict) else {}
        label = str(field.get("title") or field.get("description") or name)
        options: list[dict[str, Any]] = []
        if field.get("type") == "boolean":
            options = [{"label": "Yes"}, {"label": "No"}]
        for v in field.get("enum") or []:
            options.append({"label": str(v)})
        for o in field.get("oneOf") or field.get("anyOf") or []:
            if isinstance(o, dict) and "const" in o:
                options.append({"label": str(o.get("title") or o["const"]), "value": o["const"]})
        items = field.get("items") if isinstance(field.get("items"), dict) else {}
        for v in items.get("enum") or []:
            options.append({"label": str(v)})
        qs.append(
            {
                "id": name,
                "question": f"{message}\n{label}" if message and len(props) == 1 else label,
                "header": one_line(name, 24),
                "options": options,
                "multiSelect": field.get("type") == "array",
            }
        )
    return {"questions": qs}


def _coerce(field: dict[str, Any], q: dict[str, Any], value: Any) -> Any:
    def one(v: Any) -> Any:
        for o in q.get("options") or []:
            if o.get("label") == v and "value" in o:
                return o["value"]
        kind = field.get("type")
        if kind == "boolean":
            return str(v).strip().lower() in ("yes", "true", "y", "1")
        if kind in ("number", "integer"):
            try:
                return int(v) if kind == "integer" else float(v)
            except (TypeError, ValueError):
                return v
        return v

    if field.get("type") == "array":
        return [one(v) for v in (value if isinstance(value, list) else [value])]
    return one(value[0] if isinstance(value, list) and value else value)


def elicitation_content(
    params: dict[str, Any], form: dict[str, Any], reply: Reply
) -> dict[str, Any]:
    props = (params.get("requestedSchema") or {}).get("properties") or {}
    out: dict[str, Any] = {}
    for i, q in enumerate(form.get("questions") or []):
        got = (reply.answers or {}).get(question_id(q, i))
        if got is None:
            continue
        name = str(q.get("id"))
        field = props.get(name) if isinstance(props.get(name), dict) else {}
        out[name] = _coerce(field, q, got)
    return out
