"""Wire member transports into Hermes' existing authorized session lifecycle."""
import asyncio
import json
import re


_RATE_LIMIT_FAILURES = frozenset({"rate_limit", "upstream_rate_limit", "overloaded"})
_MODEL_FAILURES = frozenset({
    "auth", "auth_permanent", "billing", "billing_unverified",
    "server_error", "model_not_found", "invalid_response", "incomplete_response",
    "context_overflow", "launch_credentials_unavailable",
    "upstream_blocked", "payload_too_large", "ssl_cert_verification",
    "content_policy_blocked", "data_policy_denied", "guardrail_blocked",
    "model_entitlement",
})


# Hermes 0.23.2 collapses connection failures and slow reads into "timeout".
# Use only the bound, failed admission's transport summary, never reply prose.
_CONNECTION = re.compile(
    r"hermes can't reach the model provider|connection to the provider timed out before it was established|"
    r"\b(?:connection (?:error|refused|reset|aborted|failed)|connecttimeout|connecterror|econnrefused|"
    r"econnreset|eai_again|enotfound|getaddrinfo failed|name or service not known|"
    r"temporary failure in name resolution|network is unreachable|no route to host|"
    r"server disconnected|upstream connect error|all connection attempts failed)\b", re.I)
_RESPONSE_TIMEOUT = re.compile(
    r"\b(?:request timed out|read timed out|readtimeout|read timeout|upstream timed out|"
    r"operation timed out|turn timed out|stream timed out|timed out waiting for|"
    r"deadline exceeded|deadline_exceeded|"
    r"provider stream stalled|non-streaming api call timed out|"
    r"stale non-streaming call killed|codex stream killed|"
    r"http 408|api timeout|apitimeouterror)\b", re.I)


def exception_failure_code(error):
    # SDK wrappers can report a read timeout when the underlying socket never connected.
    if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
        return "AGENT_HERMES_TIMEOUT"
    if type(error).__module__.partition(".")[0] not in ("openai", "anthropic") and type(error).__name__ not in (
            "APIConnectionError", "APITimeoutError", "RateLimitError"):
        return "AGENT_PROVIDER_FAILED"  # e.g. a tool's failed network request
    if type(error).__name__ == "RateLimitError":
        return "AGENT_MODEL_RATE_LIMITED"
    current, read_timeout = error, False
    for _ in range(6):
        if current is None:
            break
        name = type(current).__name__
        if name in ("ConnectTimeout", "ConnectTimeoutError", "ConnectError", "gaierror") or isinstance(current, ConnectionError):
            return "AGENT_MODEL_CONNECTION_FAILED"
        if name in ("ReadTimeout", "ReadTimeoutError", "APITimeoutError"):
            read_timeout = True
        current = current.__cause__
    if read_timeout:
        return "AGENT_MODEL_RESPONSE_TIMEOUT"
    if type(error).__name__ == "APIConnectionError":
        return "AGENT_MODEL_CONNECTION_FAILED"
    return "AGENT_MODEL_ERROR"


def _failure_code(result):
    reason = result.get("failure_reason")
    if reason == "empty_response":
        return "AGENT_EMPTY_REPLY"
    if reason == "timeout":
        error = result.get("error")
        if isinstance(error, str):
            summary = error[:1024]
            if _CONNECTION.search(summary):
                return "AGENT_MODEL_CONNECTION_FAILED"
            if _RESPONSE_TIMEOUT.search(summary):
                return "AGENT_MODEL_RESPONSE_TIMEOUT"
        return "AGENT_TASK_TIMEOUT"
    if isinstance(reason, str) and reason in _RATE_LIMIT_FAILURES:
        return "AGENT_MODEL_RATE_LIMITED"
    if isinstance(reason, str) and reason in _MODEL_FAILURES:
        return "AGENT_MODEL_ERROR"
    # 0.23.2's inactivity watchdog does not stamp failure_reason. Match both
    # localized sentinels only inside an already failed, settled execution.
    if not reason and not result.get("error") and isinstance(result.get("final_response"), str):
        from agent.i18n import t
        first, _, detail = result["final_response"].partition("\n")
        header = t("gateway.progress.timeout_header", minutes="MINUTES")
        if ("MINUTES" in header and detail.endswith("\n" + t("gateway.progress.timeout_hint"))
                and re.fullmatch(re.escape(header).replace("MINUTES", r"[0-9]+"), first)):
            return "AGENT_HERMES_TIMEOUT"
    return "AGENT_PROVIDER_FAILED"


def _settled_failure(authority, session_id, principal, request_id, receipt_count, stream_extractor, empty_notice):
    from hermes_state_runtime import find_session_admission
    from gateway.session_results import admission_result
    row = find_session_admission(authority.db, principal_id=principal,
                                 session_id=authority.logical_owner(session_id), request_id=request_id)
    if not row or row["status"] != "terminal":
        return None
    if row["outcome"] == "completed" and (stream_extractor or empty_notice):
        # Post-stream Hermes uses the base media filter directly, so a rejected
        # explicit file can disappear without a send callback. No path probes.
        saved = admission_result(authority.db, row["admission_id"]) or {}
        result = saved.get("result") or {}
        response = result.get("final_response")
        if empty_notice and not receipt_count and result.get("failure_reason") == "empty_response":
            return "AGENT_EMPTY_REPLY"
        if (stream_extractor and result.get("already_sent") and not result.get("media_already_delivered")
                and isinstance(response, str) and len(response) <= 131_072 and "MEDIA:" in response):
            outputs, _ = stream_extractor(response)
            if len(outputs) > receipt_count:
                return "AGENT_FILE_DELIVERY_FAILED"
    if row["outcome"] != "failed":
        return None
    try:
        saved = admission_result(authority.db, row["admission_id"]) or {}
        return _failure_code(saved.get("result") or {})
    except Exception:
        # A failed receipt is authoritative even when its details have expired.
        return "AGENT_PROVIDER_FAILED"


async def settled_failure_code(adapter, event):
    """Hermes may report delivery SUCCESS for its own failure notice. Consult
    only this native turn's exact receipt; never scan history or infer from prose."""
    runner = getattr(adapter, "gateway_runner", None)
    if not runner or not getattr(event, "_gateway_accepted", False):
        return None
    try:
        from gateway.session_authorities import active_authority
        authority = active_authority(runner)
        source = event.source
        session = adapter._session
        if (not authority or not session or str(source.chat_id) != session["conversationId"]
                or str(source.user_id) != str(session["ownerIdentityId"]) or source.platform.value != "heming"):
            return None
        session_id = runner.session_store.peek_session_id(adapter._event_session_key(event))
        if not session_id:
            return None
        # Same durable key as SessionAuthority._admit_native, including the profile.
        identity = [source.profile, source.platform.value, source.chat_id, source.thread_id, source.user_id]
        principal = "messaging:" + json.dumps(identity, separators=(",", ":"))
        request_id = str(event.message_id)
        if getattr(event, "edit_revision", None):
            request_id += ":edit:" + event.edit_revision
        receipts = len(adapter._request.get("sentOutputs", ()))
        stream_extractor = adapter.extract_media if adapter._stream_turn else None
        from agent.i18n import t
        empty_notice = len(adapter._parts) == 1 and next(iter(adapter._parts.values())) == t("gateway.errors.no_response")
        return await asyncio.to_thread(_settled_failure, authority, session_id, principal, request_id,
                                       receipts, stream_extractor, empty_notice)
    except Exception:
        # Older runtimes may have no native admission API. Do not break a
        # successful reply or leak a runtime/store exception into the channel.
        return None

# Hermes' runner inspects these native session-keyed maps on the registered
# adapter (shutdown, /stop, resume, debounce). Members share those *indexes*, not
# reply buffers, approval records, credentials, ratchets or task ledgers.
SESSION_INDEXES = (
    "_active_sessions", "_pending_messages", "_requeue_counts", "_pending_text_batches",
    "_pending_text_batch_tasks", "_session_tasks", "_text_debounce", "_background_tasks",
    "_post_delivery_callbacks", "_expected_cancelled_tasks", "_typing_paused", "_status_text",
    "_streaming_tts_completed_turns", "_auto_tts_enabled_chats", "_auto_tts_disabled_chats",
)
RUNNER_SETTINGS = (
    "_message_handler", "_reaction_handler", "_platform_event_handler", "_topic_recovery_fn",
    "_busy_session_handler", "_authorization_check", "_session_store", "_owner_profile",
    "_busy_text_mode", "_busy_text_debounce_seconds", "_busy_text_hard_cap_seconds",
    "_human_delay_range_ms", "_auto_tts_default", "gateway_runner",
)
# Hermes 0.23 pins both source provenance and canonical transport identity.
# Only the registered team transport can own these. Child reply/approval state
# remains private; delegating identity never grants a member another owner.
TRANSPORT_IDENTITY = ("build_source", "_canonicalize")


def wire_member(router, member):
    # Called before connect and on registry refresh; reflects runner reconfiguration
    # without ever approving an unknown user or manufacturing an internal event.
    for name in SESSION_INDEXES + RUNNER_SETTINGS + TRANSPORT_IDENTITY:
        if hasattr(router, name):
            setattr(member, name, getattr(router, name))
