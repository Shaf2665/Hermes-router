"""Opt-in routes for application-key-owned sessions."""
import json
import re
import sqlite3

from flask import Response, jsonify, request, stream_with_context

import responses_api
from session_store import SessionQuotaError, SessionTurnError


def _valid_text(value, max_length):
    return isinstance(value, str) and len(value) <= max_length and not any(
        0xD800 <= ord(character) <= 0xDFFF for character in value
    )


def _metadata_fields(body):
    if not isinstance(body, dict) or set(body) - {"title", "metadata"}:
        raise ValueError
    if "title" in body and not _valid_text(body["title"], 200):
        raise ValueError
    metadata = body.get("metadata", {})
    if not isinstance(metadata, dict) or len(metadata) > 16 or any(
        not key or not _valid_text(key, 64) or not _valid_text(value, 256)
        for key, value in metadata.items()
    ):
        raise ValueError
    return body


def _turn_fields(body):
    if (not isinstance(body, dict) or set(body) - {"content", "max_tokens", "context", "tools", "tool_results", "stream"}
            or type(body.get("stream", False)) is not bool
            or body.get("context", "reject") not in ("reject", "window", "summarize")
            or type(body.get("max_tokens")) is not int or not 1 <= body["max_tokens"] <= 16384
            or ("content" in body) == ("tool_results" in body)):
        raise ValueError
    turn = dict(body)
    if "content" in body:
        if not _valid_text(body["content"], 16384) or not body["content"].strip():
            raise ValueError
    else:
        results = body["tool_results"]
        if not isinstance(results, list) or not 1 <= len(results) <= 32:
            raise ValueError
        ids = set()
        normalized = []
        for result in results:
            if (not isinstance(result, dict) or set(result) != {"call_id", "content"}
                    or not _valid_text(result["call_id"], 256) or not result["call_id"]
                    or result["call_id"] in ids or not _valid_text(result["content"], 16384)):
                raise ValueError
            ids.add(result["call_id"])
            normalized.append({"role": "tool", "tool_call_id": result["call_id"], "content": result["content"]})
        if sum(len(result["content"]) for result in normalized) > 32768:
            raise ValueError
        turn["tool_results"] = sorted(normalized, key=lambda item: item["tool_call_id"])
    if "tools" in body:
        tools = body["tools"]
        if (not isinstance(tools, list) or not 1 <= len(tools) <= 32 or
                any(not isinstance(tool, dict) or tool.get("type") != "function" for tool in tools)):
            raise ValueError
        # Validate the existing stateless Responses tool format and reuse its translation.
        encoded = json.dumps(tools, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(encoded) > 32768:
            raise ValueError
        translated, _ = responses_api.to_chat({"input": "validate", "tools": tools}, "hermes-router")
        turn["tools"] = translated["tools"]
    turn.setdefault("context", "reject")
    return turn


def _safe_tool_output(calls, tools, history):
    if not isinstance(calls, list) or not 1 <= len(calls) <= 32:
        raise ValueError
    known = {tool["function"]["name"] for tool in tools}
    used_ids = {call["id"] for message in history for call in message.get("tool_calls", [])}
    normalized = []
    size = 0
    for call in calls:
        if not isinstance(call, dict) or call.get("type") != "function":
            raise ValueError
        call_id, function = call.get("id"), call.get("function")
        if (not _valid_text(call_id, 256) or not call_id or call_id in used_ids
                or not isinstance(function, dict) or not isinstance(function.get("name"), str)
                or function["name"] not in known or not _valid_text(function.get("arguments"), 32768)
                or not isinstance(json.loads(function["arguments"]), dict)):
            raise ValueError
        size += len(function["arguments"])
        if size > 32768:
            raise ValueError
        normalized.append({"id": call_id, "type": "function",
                           "function": {"name": function["name"], "arguments": function["arguments"]}})
        used_ids.add(call_id)
    return normalized


def _event(kind, value):
    return f"event: {kind}\ndata: {json.dumps(value)}\n\n"


def _validate_output(result, tools, history):
    content = result.get("content")
    if content is not None and not _valid_text(content, 32768):
        raise ValueError
    if "tool_calls" in result:
        result["tool_calls"] = _safe_tool_output(result["tool_calls"], tools, history)
    elif not content or not content.strip():
        raise ValueError
    return result


def _stream_turn(stream, tools, history, commit):
    """Only a committed terminal event can expose executable tool calls."""
    names = [tool["function"]["name"] for tool in tools]
    builder = responses_api.ResponseBuilder(stream["model"], names=names)
    text_size = 0
    usage = {}
    source = stream["source"]
    try:
        for chunk in responses_api._chunks(source, require_done=True):
            reported = chunk.get("usage") if isinstance(chunk, dict) else None
            if isinstance(reported, dict):
                usage.update({field: reported[field] for field in ("prompt_tokens", "completion_tokens", "total_tokens")
                              if type(reported.get(field)) is int and reported[field] >= 0})
            for event in builder.feed(chunk):
                if event["type"] == "response.output_text.delta":
                    text = event["delta"]
                    text_size += len(text)
                    if text_size > 32768:
                        raise ValueError("Session output too large")
                    yield _event("session.delta", {"content": text})
        for _ in builder.complete():
            pass
        completed = builder.response
        if completed["status"] != "completed":
            raise ValueError("Incomplete provider response")
        content, calls = [], []
        for output in completed["output"]:
            if output["type"] == "message":
                content.extend(part["text"] for part in output["content"])
            elif output["type"] == "function_call":
                calls.append({"id": output["call_id"], "type": "function", "function": {
                    "name": output["name"], "arguments": output["arguments"]}})
        result = {"content": "".join(content) or None, "provider": stream["provider"],
                  "model": stream["model"], "omitted_turns": stream["omitted_turns"], "usage": usage}
        if "checkpoint" in stream:
            result["checkpoint"] = stream["checkpoint"]
        if "context_usage" in stream:
            result["context_usage"] = stream["context_usage"]
        if calls:
            result["tool_calls"] = calls
        output = commit(_validate_output(result, tools, history))
        yield _event("session.committed", output)
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, OSError,
            RuntimeError, sqlite3.Error, SessionTurnError):
        yield _event("session.error", {"error": "session_stream_incomplete"})
    finally:
        source.close()


def register_session_routes(api, store, auth_check, caller_token, infer):
    api.before_request(auth_check)

    @api.after_request
    def private_response(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    @api.errorhandler(sqlite3.Error)
    def storage_error(_error):
        return jsonify(error="session_storage_unavailable"), 503

    @api.route("", methods=["GET", "POST"])
    def sessions():
        key = caller_token()
        if request.method == "POST":
            try:
                fields = _metadata_fields(request.get_json(silent=True))
            except ValueError:
                return jsonify(error="invalid_session_metadata"), 400
            try:
                return jsonify(store.create(key, fields.get("title", ""), fields.get("metadata", {}))), 201
            except SessionQuotaError:
                return jsonify(error="session_quota_exceeded"), 429
        after = request.args.get("cursor", "")
        limit = request.args.get("limit", "25")
        if not re.fullmatch(r"[0-9]{1,3}", limit) or not 1 <= int(limit) <= 100 or (
            after and not re.fullmatch(r"[0-9a-f]{32}", after)
        ):
            return jsonify(error="invalid_session_pagination"), 400
        search = request.args.get("q", "").strip()
        if not _valid_text(search, 200):
            return jsonify(error="invalid_session_search"), 400
        return jsonify(store.list(key, after, int(limit), search))

    @api.route("/<session_id>", methods=["GET", "PATCH", "DELETE"])
    def session(session_id):
        key = caller_token()
        if not re.fullmatch(r"[0-9a-f]{32}", session_id):
            return jsonify(error="session_not_found"), 404
        if request.method == "DELETE":
            if store.delete(key, session_id):
                return "", 204
            return jsonify(error="session_not_found"), 404
        if request.method == "PATCH":
            try:
                fields = _metadata_fields(request.get_json(silent=True))
            except ValueError:
                return jsonify(error="invalid_session_metadata"), 400
            try:
                result = store.update(key, session_id, fields)
            except SessionQuotaError:
                return jsonify(error="session_quota_exceeded"), 429
        else:
            result = store.get(key, session_id)
        if result is None:
            return jsonify(error="session_not_found"), 404
        if request.method == "GET" and request.args.get("usage") == "1":
            result["usage"] = store.overview(key, session_id)
        return jsonify(result)


    @api.errorhandler(SessionTurnError)
    def turn_error(error):
        return jsonify(error=error.code), error.status

    @api.route("/<session_id>/messages", methods=["GET", "POST"])
    def messages(session_id):
        key = caller_token()
        if not re.fullmatch(r"[0-9a-f]{32}", session_id):
            return jsonify(error="session_not_found"), 404
        if request.method == "GET":
            after = request.args.get("cursor", "0")
            limit = request.args.get("limit", "25")
            if not re.fullmatch(r"[0-9]{1,18}", after) or not re.fullmatch(
                r"[0-9]{1,3}", limit
            ) or not 1 <= int(limit) <= 100:
                return jsonify(error="invalid_session_pagination"), 400
            return jsonify(store.turns(key, session_id, int(after), int(limit)))

        retry_key = request.headers.get("Idempotency-Key", "")
        if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", retry_key):
            return jsonify(error="invalid_idempotency_key"), 400
        try:
            body = _turn_fields(request.get_json(silent=True))
        except (ValueError, TypeError, KeyError, RecursionError):
            return jsonify(error="invalid_session_message"), 400
        seq, state = store.begin_turn(
            key, session_id, retry_key, body, request.headers.get("X-Hermes-Reasoning")
        )
        streaming = body.get("stream", False)
        if seq is None:
            if streaming:
                return Response(_event("session.committed", state), mimetype="text/event-stream")
            return jsonify(state)
        history, inputs = state
        tools = body.get("tools", [])
        options = {}
        if body["context"] == "summarize":
            options["checkpoint"] = store.latest_checkpoint(key, session_id)
            def save_checkpoint(value):
                value["generated_on_turn"] = seq
                store.save_checkpoint(key, session_id, seq, value)
            options["save_checkpoint"] = save_checkpoint
        result, error = infer(key, history + inputs, body["max_tokens"], body["context"], tools, streaming, **options)
        if error is not None:
            store.finish_turn(key, session_id, seq)
            return error
        def commit(result):
            output = {"id": seq, **result}
            store.finish_turn(key, session_id, seq, inputs=inputs, output=output)
            return output

        if streaming:
            response = Response(stream_with_context(_stream_turn(result, tools, history, commit)),
                                mimetype="text/event-stream",
                                headers={"X-Accel-Buffering": "no"})
            response.call_on_close(result["source"].close)
            return response
        try:
            valid = _validate_output(result, tools, history)
        except (ValueError, TypeError, RecursionError):
            store.finish_turn(key, session_id, seq)
            return jsonify(error="invalid_session_completion"), 502
        return jsonify(commit(valid))
