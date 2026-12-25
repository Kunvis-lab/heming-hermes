"""Exact-task controls using Hermes' normal owner /stop and clarify resolver."""
import asyncio
import json
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from gateway.platforms.event import MessageEvent, MessageType
from .task_commands import dispatch_task_command


# Only fixed labels leave this process. Never relay the activity description,
# tool name, arguments, thinking tokens or the mere existence of a busy worker.
_SUBSTANTIVE_PHASES = (
    (r"starting API call #\d+$", "正在请求模型"),
    (r"model reading the prompt$", "正在处理输入内容"),
    (r"local model loading$", "正在加载模型"),
    (r"receiving stream response$", "正在接收模型响应"),
    (r"API call #\d+ completed$", "已收到模型响应"),
    (r"executing (?:tool:|\d+ tools concurrently:)", "正在调用工具"),
    (r"tool completed:", "工具调用已结束"),
    (r"tool results posted,", "正在整理工具结果"),
    (r"(?:stream retry \d+/\d+|API error recovery \(attempt \d+/\d+\)|stale stream detected after \d+s, reconnecting)", "正在重试模型请求"),
    (r"resumed after the computer slept for \d+s$", "已从休眠恢复"),
)
_HEARTBEAT_PHASES = (
    (r"sequential tool running \(\d+s\):", "正在调用工具"),
    (r"concurrent tools running \(\d+s,", "正在调用工具"),
    (r"waiting for (?:provider|stream|non-streaming API|first stream event)", "正在等待模型响应"),
)
MAX_HEARTBEAT_EXTENSION_S = 1200


def _same_turn(original, current):
    if current is original:
        return True
    # The native admission layer can reconstruct the event. Match the same
    # identity tuple as the execution receipt plus the precise message revision.
    if (not current or not original.message_id or getattr(current, "message_id", None) != original.message_id
            or getattr(current, "edit_revision", None) != getattr(original, "edit_revision", None)):
        return False
    return all(getattr(original.source, key) == getattr(current.source, key)
               for key in ("profile", "platform", "chat_id", "thread_id", "user_id"))


def turn_progress(adapter, event):
    runner = getattr(adapter, "gateway_runner", None)
    if not runner or not hasattr(runner, "_peek_session_state"):
        return None
    state = runner._peek_session_state(adapter._event_session_key(event))
    if not state or not _same_turn(event, state.turn.running_event()):
        return None
    snapshot = getattr(state.turn.agent, "get_activity_summary", None)
    if not callable(snapshot):
        return None
    info = snapshot()
    stamp = info.get("last_activity_at")
    desc = info.get("last_activity_description")
    if isinstance(stamp, (int, float)) and stamp > 0 and isinstance(desc, str):
        for pattern, label in _SUBSTANTIVE_PHASES:
            if re.match(pattern, desc):
                return stamp, label, "progress"
        for pattern, label in _HEARTBEAT_PHASES:
            if re.match(pattern, desc):
                return stamp, label, "heartbeat"
    return None


class WorkCards:
    def __init__(self, adapter):
        self.adapter = adapter
        self.records = {}
        self.stopping = set()
        self.lock = asyncio.Lock()

    async def observe(self, request, event):
        # A cached session agent can still carry the previous turn's snapshot.
        started_at = float(request.get("startedAt") or time.time())
        last_seen = None
        heartbeat_budget_start = None
        sequence = 0
        while self.adapter._request is request:
            await asyncio.sleep(5)
            if self.adapter._request is not request:
                return
            try:
                progress = turn_progress(self.adapter, event)
            except (AttributeError, TypeError, ValueError, RuntimeError):
                return  # Older runtimes still deliver snapshots and commentary.
            if not progress:
                continue
            stamp, label, kind = progress
            if stamp < started_at or (last_seen is not None and stamp <= last_seen):
                continue
            last_seen = stamp
            if kind == "progress":
                heartbeat_budget_start = None
            else:
                if heartbeat_budget_start is None:
                    heartbeat_budget_start = stamp
                if stamp - heartbeat_budget_start > MAX_HEARTBEAT_EXTENSION_S:
                    continue
            sequence += 1
            await self.adapter._write({"type": "progress", "requestId": event.message_id, "sequence": sequence})
            if self.adapter._request is request:
                self.adapter._record_stage(request, label)

    async def status(self, status, can_stop=False, task_commands=None):
        request = self.adapter._request
        if request:
            await self.adapter._bridge_send({"type": "task", "requestId": request["requestId"],
                "update": {"status": status, "canStop": can_stop,
                    **({"taskCommands": task_commands} if task_commands is not None else {})}})

    async def question(self, chat_id, question, choices, clarify_id, session_key):
        from tools import clarify_gateway as cg
        a = self.adapter
        if not a._request or not a._session or str(chat_id) != a._session["conversationId"]:
            raise RuntimeError("HEMING_TASK_CLOSED")
        request = a._request
        with cg._lock:
            entry = cg._entries.get(clarify_id)
            if not entry or entry.session_key != session_key or entry.question != question or entry.event.is_set():
                raise RuntimeError("HEMING_QUESTION_CLOSED")
            multi = bool(entry.multi_select)
        timeout_fn = getattr(cg, "get_clarify_timeout", lambda: 300)
        timeout = float(timeout_fn())
        # The question retains its own bounded lifetime, independent of progress.
        timeout = min(600, timeout) if timeout > 0 else 600
        card = {"version": 1, "kind": "question", "id": str(clarify_id),
            "requestMessageId": a._request["requestId"], "ownerIdentityId": str(a._session["ownerIdentityId"]),
            "question": str(question), "choices": list(choices or []), "multiSelect": multi, "answerFormat": "choices-v1",
            "status": "pending", "revision": 0,
            "expiresAt": (datetime.now(timezone.utc) + timedelta(seconds=timeout)).isoformat()}
        if clarify_id in self.records:
            raise RuntimeError("HEMING_QUESTION_DUPLICATE")
        record = self.records[clarify_id] = {"card": card, "session": session_key, "message": None}
        try:
            result = await a._bridge_send({"type": "question", "requestId": card["requestMessageId"], "card": card})
        except (RuntimeError, asyncio.TimeoutError):
            self.records.pop(clarify_id, None)
            request["questionDeliveryFailed"] = True
            raise
        record["message"] = result["messageId"]
        await self.status("waiting", True)
        return record["message"]

    async def retire(self, clarify_id, answer=None):
        record = self.records.get(str(clarify_id))
        if not record or record["card"]["status"] != "pending":
            return
        record["card"] = {**record["card"], "status": "answered" if answer is not None else "closed", "revision": 1}
        if answer is not None:
            record["card"]["answer"] = answer
        await self.adapter._bridge_send({"type": "question", "requestId": record["card"]["requestMessageId"],
            "card": record["card"], "targetMessageId": record["message"]})

    async def handle(self, event):
        async with self.lock:
            a = self.adapter
            request, session = a._request, a._session
            if not request or not session or event.get("requestMessageId") != request["requestId"] or (
                    event.get("conversationId") != session["conversationId"] or
                    str(event.get("senderIdentityId")) != str(session["ownerIdentityId"])):
                return
            if event.get("kind") == "task" and event.get("action") == "stop":
                await self.stop(request["requestId"])
                return
            if event.get("kind") == "task" and event.get("commandId"):
                accepted = False
                try:
                    accepted = await asyncio.wait_for(dispatch_task_command(a, event), 8)
                except Exception:
                    pass  # Return a bounded failure; never forward a Gateway exception.
                await a._write({"type": "task-command-result", "requestId": request["requestId"],
                    "commandId": event["commandId"], "accepted": accepted})
                return
            if event.get("kind") != "question" or event.get("action") != "answer":
                return
            record = self.records.get(str(event.get("interactionId")))
            if not record or record["card"]["status"] != "pending" or record["message"] != event.get("targetMessageId"):
                return
            card = record["card"]
            if card["requestMessageId"] != request["requestId"] or datetime.now(timezone.utc) >= datetime.fromisoformat(card["expiresAt"]):
                await self.retire(card["id"])
                return
            answer = format_answer(card, event.get("answer"))
            if answer is None:
                return
            native, display = answer
            from tools import clarify_gateway as cg
            with cg._lock:
                entry = cg._entries.get(card["id"])
                valid = entry and entry.session_key == record["session"] and not entry.event.is_set()
            if not valid:
                await self.retire(card["id"])
                return
            if cg.resolve_gateway_clarify(card["id"], native):
                # Completion takes this same lock: the resolver wins before the
                # UI says answered, and its ACK precedes the final output.
                await self.retire(card["id"], display)
                await self.status("working", True)
            else:
                await self.retire(card["id"])

    async def stop(self, request_id, notify=True):
        a = self.adapter
        original = a._request_event
        if not a._request or a._request["requestId"] != request_id:
            return
        if not original:
            await a._approvals.close_request(request_id)
            a._clear_request()
            return
        key = a._event_session_key(original)
        task = a._session_tasks.get(key)
        if not task or task.done():
            if not notify:
                await a._approvals.close_request(request_id)
                a._clear_request()
            return
        self.stopping.add(request_id)
        try:
            if notify:
                await self.status("stopping")
            # This goes through the same authorized command path as a real
            # owner's /stop. Never impersonate an internal/trust-all message.
            event = MessageEvent(text="/stop", message_type=MessageType.TEXT,
                source=original.source, message_id=str(uuid.uuid4()))
            await a.handle_message(event)
            if not task.done():
                await asyncio.wait_for(asyncio.shield(task), 5)
            if notify:
                await a._write({"type": "stopped", "requestId": request_id})
        except asyncio.CancelledError:
            if notify and task.done():
                await a._write({"type": "stopped", "requestId": request_id})
            else:
                raise
        except Exception:
            if notify:
                await a._write({"type": "failed", "requestId": request_id})
        finally:
            self.stopping.discard(request_id)
            await a._approvals.close_request(request_id)
            if a._request and a._request["requestId"] == request_id:
                a._clear_request()

    def reset(self):
        self.records.clear()
        self.stopping.clear()


def format_answer(card, answer):
    """Map a verified choice position to Hermes' exact registered label."""
    choices, multi = card["choices"], card["multiSelect"]
    if isinstance(answer, str):
        if not answer.strip() or len(answer) > 2000:
            return None
        if multi and answer.startswith("["):
            try:
                values = json.loads(answer)
                if (not isinstance(values, list) or not values or
                        any(not isinstance(value, str) or value not in choices for value in values) or
                        len(set(values)) != len(values)):
                    return None
            except (ValueError, TypeError):
                return None
        return answer, answer
    if not isinstance(answer, dict):
        return None
    indices, note = answer.get("selections"), answer.get("note")
    if (not isinstance(indices, list) or not isinstance(note, str) or len(note) > 2000 or
            any(type(index) is not int or index < 0 or index >= len(choices) for index in indices) or
            len(set(indices)) != len(indices) or (not multi and len(indices) > 1)):
        return None
    note = note.strip()
    picked = [choices[index] for index in sorted(indices)]
    if not picked and not note:
        return None
    # 0.23.2 accepts a JSON array for multi-select. A supplement is a separate
    # free-text item, never wrapped into an offered label.
    extra = f"补充说明：{note}" if note and picked else note
    parts = picked + ([extra] if extra else [])
    display = "\n".join(parts)
    native = json.dumps(parts, ensure_ascii=False) if multi else display
    return native, display[:1000]
