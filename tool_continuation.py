"""Process-local, expiring private state for tool results.

The client carries a random capability in the ordinary tool-call id. Only its
digest indexes the store. A completed conversation keeps portable tool pairs.
"""
import copy
import hashlib
import json
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

PREFIX = "call_hr_"
MAX_TURN_BYTES = 2 * 1024 * 1024


class ContinuationError(ValueError):
    def __init__(self):
        super().__init__("Invalid, expired, used or incompatible private tool continuation")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).digest()


def _portable(msg):
    out = {"role": msg.get("role"), "content": msg.get("content") or ""}
    for key, value in msg.items():
        if value is not None and key not in {"role", "content", "tool_calls", "hermes_continuation",
                                              "hermes_reasoning_summary", "extra_content"}:
            out[key] = value
    if msg.get("extra_content") not in (None, {}, {"google": {}}):
        out["extra_content"] = msg["extra_content"]
    if msg.get("tool_calls"):
        calls = []
        for call in msg["tool_calls"]:
            fn = call.get("function", {})
            args = fn.get("arguments", "")
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    pass
            calls.append((call.get("id"), fn.get("name"), args))
        out["tool_calls"] = calls
    return out


def prefixes(messages, tools):
    # Fixed-length message digests make every prefix available in one pass.
    state = hashlib.sha256(digest(tools or []))
    result = [state.digest()]
    for msg in messages:
        state.update(digest(_portable(msg)))
        result.append(state.digest())
    return result


def destination(provider, model):
    return (provider["name"], model, provider.get("protocol", "openai"),
            provider.get("base_url", "").rstrip("/"))


@dataclass
class Turn:
    owner: bytes
    origin: tuple
    prefix: bytes
    assistant: bytes
    native: object
    ids: dict
    key: bytes
    expires: float
    size: int
    ready: bool
    credential: bytes | None
    used: bool = False


class Vault:
    def __init__(self, ttl=900, max_bytes=32 * 1024 * 1024):
        self.ttl = ttl
        self.max_bytes = max_bytes
        self.size = 0
        self.turns = OrderedDict()
        self.answers = {}
        self.lock = threading.Lock()

    def _prune(self, incoming=0):
        now = time.monotonic()
        while self.turns:
            first = next(iter(self.turns.values()))
            if (first.expires > now and self.size + incoming <= self.max_bytes
                    and (not incoming or len(self.turns) < 2048)):
                break
            self._remove(first)

    def _remove(self, turn):
        del self.turns[turn.key]
        self.size -= turn.size
        lookup = (turn.owner, turn.origin, turn.prefix, turn.assistant)
        if self.answers.get(lookup) is turn:
            del self.answers[lookup]

    def issue(self, owner, origin, messages, tools, public, native, *, ready=True, credential=None):
        size = len(json.dumps(native).encode())
        calls = public.get("tool_calls") or []
        if (len(calls) > 128 or size > min(self.max_bytes, MAX_TURN_BYTES)
                or any(not isinstance(c.get("id"), str) or not c["id"] for c in calls)
                or len({c["id"] for c in calls}) != len(calls)):
            raise ContinuationError()
        for call in calls:
            fn = call.get("function") or {}
            if (call.get("type", "function") != "function" or not isinstance(fn.get("name"), str)
                    or not fn["name"] or not isinstance(fn.get("arguments"), str)
                    or not isinstance(json.loads(fn["arguments"]), dict)):
                raise ContinuationError()
        native = copy.deepcopy(native)
        token = PREFIX + secrets.token_urlsafe(24)
        ids = {}
        for i, call in enumerate(calls):
            ref = f"{token}_{i}"
            ids[ref] = call["id"]
            call["id"] = ref
        if not calls:
            public["hermes_continuation"] = token
        key = digest(token)
        turn = Turn(owner, origin, prefixes(messages, tools)[-1], digest(_portable(public)),
                    native, ids, key, time.monotonic() + self.ttl, size, ready, credential)
        with self.lock:
            self._prune(size)
            self.turns[key] = turn
            if not calls:
                self.answers[owner, origin, turn.prefix, turn.assistant] = turn
            self.size += size
        return turn

    def finish(self, turns, complete):
        with self.lock:
            for turn in turns:
                if self.turns.get(turn.key) is turn:
                    if complete:
                        turn.ready = True
                    else:
                        self._remove(turn)

    def history(self, owner, messages, tools, origin, *, session=False):
        """Restore prior completed turns only when sending to their exact origin."""
        end = max((i for i, msg in enumerate(messages) if msg.get("role") == "user"), default=0)
        past = {}
        if not end or not (session or any(msg.get("tool_calls") or msg.get("hermes_continuation") for msg in messages[:end])):
            return past
        fingerprints = prefixes(messages[:end], tools)
        with self.lock:
            self._prune()
            for index, msg in enumerate(messages[:end]):
                if msg.get("role") != "assistant":
                    continue
                token = msg.get("hermes_continuation")
                calls = msg.get("tool_calls") or []
                if calls and isinstance(calls, list) and isinstance(calls[0], dict):
                    ref = calls[0].get("id")
                    if isinstance(ref, str) and ref.startswith(PREFIX):
                        token = ref.rsplit("_", 1)[0]
                if isinstance(token, str) and token.startswith(PREFIX):
                    turn = self.turns.get(digest(token))
                elif session:
                    # Some SDKs transmit only standard message fields. An explicit
                    # session can recover a text-only answer by its exact transcript.
                    turn = self.answers.get((owner, origin, fingerprints[index], digest(_portable(msg))))
                else:
                    continue
                if (turn and turn.ready and turn.owner == owner and turn.origin == origin
                        and (not turn.ids or turn.used) and turn.assistant == digest(_portable(msg))
                        and turn.prefix == fingerprints[index]):
                    past[index] = turn
        return past

    def claim(self, owner, messages, tools):
        # Only the current chain of tool invocations needs private history.
        start = max((i + 1 for i, msg in enumerate(messages)
                     if msg.get("role") == "user"), default=0)
        if not any(msg.get("tool_calls") or msg.get("tool_call_id") for msg in messages[start:]):
            return {}
        fingerprints = prefixes(messages, tools)
        turns = {}
        pending = None
        final = None
        origin = None
        with self.lock:
            self._prune()
            for idx in range(start, len(messages)):
                msg = messages[idx]
                if msg.get("role") == "tool":
                    ref = msg.get("tool_call_id")
                    if pending is not None:
                        if ref not in pending:
                            raise ContinuationError()
                        pending.remove(ref)
                    elif isinstance(ref, str) and ref.startswith(PREFIX):
                        raise ContinuationError()
                    continue
                if pending:
                    raise ContinuationError()
                pending, final = None, None
                calls = msg.get("tool_calls") or []
                refs = [c.get("id") for c in calls if isinstance(c, dict)]
                if not any(isinstance(ref, str) and ref.startswith(PREFIX) for ref in refs):
                    continue
                if msg.get("role") != "assistant" or not isinstance(refs[0], str):
                    raise ContinuationError()
                turn = self.turns.get(digest(refs[0].rsplit("_", 1)[0]))
                if (not turn or not turn.ready or turn.owner != owner or list(turn.ids) != refs
                        or (origin and origin != turn.origin)
                        or turn.prefix != fingerprints[idx]
                        or turn.assistant != digest(_portable(msg))):
                    raise ContinuationError()
                turns[idx] = turn
                origin = turn.origin
                pending, final = set(refs), turn
            if turns and (pending or final is None or final.used
                          or any(not past.used for past in list(turns.values())[:-1])):
                raise ContinuationError()
        return turns

    def consume(self, turn):
        with self.lock:
            self._prune()
            if turn.used or self.turns.get(turn.key) is not turn:
                raise ContinuationError()
            turn.used = True

def collect_chat(events):
    """Reconstruct only fields used by the published chat tool-call contracts."""
    choices, usage, meta = {}, {}, {}
    for event in events:
        if not isinstance(event, dict) or event.get("error"):
            raise ContinuationError()
        meta.update({k: event[k] for k in ("id", "model", "created") if k in event})
        usage = event.get("usage") or usage
        for choice in event.get("choices", []):
            index = choice.get("index", 0)
            state = choices.setdefault(index, {"index": index, "message": {"role": "assistant"}})
            msg = state["message"]
            delta = choice.get("delta") or {}
            if state.get("finish_reason") and delta:
                raise ContinuationError()
            for field in ("content", "reasoning_content"):
                if delta.get(field):
                    msg[field] = msg.get(field, "") + delta[field]
            if delta.get("extra_content"):
                msg.setdefault("extra_content", {}).update(delta["extra_content"])
            for piece in delta.get("tool_calls") or []:
                calls = msg.setdefault("tool_calls", [])
                number = piece.get("index", 0)
                if type(number) is not int or not 0 <= number <= len(calls):
                    raise ContinuationError()
                if number == len(calls):
                    calls.append({"type": "function", "function": {"name": "", "arguments": ""}})
                call = calls[number]
                if piece.get("id"):
                    if call.get("id") and call["id"] != piece["id"]:
                        raise ContinuationError()
                    call["id"] = piece["id"]
                for field in ("name", "arguments"):
                    call["function"][field] += (piece.get("function") or {}).get(field) or ""
                if piece.get("extra_content"):
                    call.setdefault("extra_content", {}).update(piece["extra_content"])
            if choice.get("finish_reason"):
                state["finish_reason"] = choice["finish_reason"]
    if not choices or any(choice.get("finish_reason") not in ("stop", "tool_calls", "content_filter")
                          for choice in choices.values()):
        raise ContinuationError()
    return {**meta, "object": "chat.completion", "choices": list(choices.values()), "usage": usage}


def collect_anthropic(events):
    """Reassemble ordered signed blocks, including fragmented signatures and tool JSON."""
    raw, blocks, fragments, open_blocks = {}, [], {}, set()
    for event in events:
        kind, index = event.get("type"), event.get("index")
        if kind == "message_start":
            raw = dict(event["message"])
        elif kind == "content_block_start":
            if not raw or index != len(blocks) or index in open_blocks:
                raise ContinuationError()
            blocks.append(dict(event["content_block"]))
            open_blocks.add(index)
        elif kind == "content_block_delta":
            delta = event["delta"]
            fields = {"text_delta": "text", "thinking_delta": "thinking", "signature_delta": "signature"}
            typ = delta["type"]
            if type(index) is not int or index not in open_blocks:
                raise ContinuationError()
            if typ in fields:
                field = fields[typ]
                blocks[index][field] = blocks[index].get(field, "") + delta[field]
            elif typ == "input_json_delta":
                fragments[index] = fragments.get(index, "") + delta["partial_json"]
            else:
                raise ContinuationError()
        elif kind == "content_block_stop":
            if index not in open_blocks:
                raise ContinuationError()
            open_blocks.remove(index)
            if index in fragments:
                blocks[index]["input"] = json.loads(fragments.pop(index))
        elif kind == "message_delta":
            raw.update(event.get("delta") or {})
            raw.setdefault("usage", {}).update(event.get("usage") or {})
        elif kind == "error":
            raise ContinuationError()
        elif kind == "message_stop":
            if open_blocks or fragments or raw.get("stop_reason") not in ("end_turn", "tool_use", "stop_sequence"):
                raise ContinuationError()
            return {**raw, "content": blocks}
    raise ContinuationError()
