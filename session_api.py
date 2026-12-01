"""Opt-in routes for application-key-owned session metadata."""
import re
import sqlite3

from flask import jsonify, request

from session_store import SessionQuotaError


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


def register_session_routes(api, store, auth_check, caller_token):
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
