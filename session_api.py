"""Opt-in routes for application-key-owned sessions."""
import re
import sqlite3

from flask import jsonify, request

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
        return jsonify(store.list(key, after, int(limit)))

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
            result = store.update(key, session_id, fields)
        else:
            result = store.get(key, session_id)
        if result is None:
            return jsonify(error="session_not_found"), 404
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
        body = request.get_json(silent=True)
        if (not isinstance(body, dict) or set(body) - {"content", "max_tokens", "context"}
                or body.get("context", "reject") not in ("reject", "window")
                or not _valid_text(body.get("content"), 16384) or not body["content"].strip()
                or type(body.get("max_tokens")) is not int or not 1 <= body["max_tokens"] <= 16384):
            return jsonify(error="invalid_session_message"), 400
        body.setdefault("context", "reject")
        content = body["content"]
        seq, history = store.begin_turn(
            key, session_id, retry_key, body, request.headers.get("X-Hermes-Reasoning")
        )
        if seq is None:
            return jsonify(history)
        history.append({"role": "user", "content": content})
        result, error = infer(key, history, body["max_tokens"], body["context"])
        if error is not None:
            store.finish_turn(key, session_id, seq)
            return error
        if not _valid_text(result.get("content"), 32768) or not result["content"].strip():
            store.finish_turn(key, session_id, seq)
            return jsonify(error="invalid_session_completion"), 502
        output = {"id": seq, **result}
        store.finish_turn(key, session_id, seq, content=content, output=output)
        return jsonify(output)
