from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from typing import Any, cast

import jsonschema
from openai import APIStatusError, AsyncOpenAI
from openai.types.chat import ChatCompletionMessageParam, ChatCompletionToolParam

from app.agent.prompts import DONE_TOOL, GIVE_UP_TOOL, build_messages
from app.agent.run import (
    Autonomy,
    Decision,
    Outcome,
    PendingConfirmation,
    Run,
    RunAborted,
    RunStatus,
    RunTimedOut,
    Vision,
)
from app.browser.session import ActionRejected, ActionResult, Session, SessionLimits
from app.browser.toolset import call_tool, tool_specs
from app.logging_setup import log_context, set_step
from app.policy.network import DomainPolicy
from app.policy.risky import RiskFinding
from app.storage.screenshots import ScreenshotStore

logger = logging.getLogger(__name__)

# Actions whose identical repetition means the agent is going in circles.
REPEAT_GUARDED = {"navigate", "find", "search", "download_url", "download_ref"}
REPEAT_WARNING = 3
REPEAT_LIMIT = 5

NUDGE = (
    "You did not call a tool. Call done() with the answer, or give_up() with the reason, "
    "or keep working with a browser tool."
)


class RunLoop:
    def __init__(
        self,
        run: Run,
        session: Session,
        *,
        search_client: Any = None,
        screenshots: ScreenshotStore | None = None,
        stuck_threshold: int = 2,
    ) -> None:
        self.run = run
        self.session = session
        self._search = search_client
        self._screenshots = screenshots
        self._stuck_threshold = stuck_threshold

        spec = run.spec
        self._client = AsyncOpenAI(api_key=spec.api_key or "unset", base_url=spec.base_url)
        self._vision_on = spec.vision is not Vision.OFF
        self._messages: list[Any] = build_messages(spec.task, spec.output_schema)
        self._tools = self._build_tools()
        self._step = 0
        self._consecutive_failures = 0
        self._nudged = False
        self._deadline = time.monotonic() + spec.timeout_seconds
        self._source_offset = len(session.visited_urls)
        self._restore: dict[str, Any] | None = None
        self._download_ids: list[str] = []
        self._repeats: dict[str, int] = {}
        self._selected_download_ids: list[str] = []
        self._last_download_progress: dict[str, int] = {}

    async def execute(self) -> None:
        run = self.run
        self._apply_session_policy()
        with log_context(run_id=run.id, session_id=self.session.id):
            await self._execute_within_context()

    async def _execute_within_context(self) -> None:
        run = self.run
        await run.emit("run.started", {"task": run.spec.task, "session_id": self.session.id})
        try:
            await self._drive()
        except RunTimedOut as exc:
            await self._finish(Outcome.FAILED, error=str(exc))
        except RunAborted as exc:
            await self._finish(Outcome.ABORTED, error=str(exc))
        except asyncio.CancelledError:
            await self._finish(Outcome.ABORTED, error="run was cancelled")
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("run failed", extra={"run_id": run.id})
            await self._finish(Outcome.FAILED, error=f"{type(exc).__name__}: {exc}")
        finally:
            self._restore_session_policy()

    async def _drive(self) -> None:
        spec = self.run.spec
        while True:
            self._check_interrupts()
            if self._step >= spec.max_steps:
                await self._finish(
                    Outcome.FAILED, error=f"step limit of {spec.max_steps} steps reached"
                )
                return
            self._step += 1
            set_step(self._step)
            self.run.record.steps = self._step
            await self.run.emit("step.started", {"step": self._step})

            message = await self._complete()
            if message is None:
                return

            if message.get("content"):
                await self.run.emit(
                    "step.reasoning", {"step": self._step, "text": message["content"]}
                )

            tool_calls = message.get("tool_calls") or []
            if not tool_calls:
                if await self._handle_no_tool_call(message.get("content") or ""):
                    return
                continue

            self._messages.append(message)
            for call in tool_calls:
                finished = await self._run_tool_call(call)
                if finished:
                    return

    def _check_interrupts(self) -> None:
        if self.run.aborted:
            raise RunAborted("the caller aborted this run")
        if time.monotonic() > self._deadline:
            raise RunTimedOut("the run exceeded its time limit")

    async def _complete(self) -> dict[str, Any] | None:
        try:
            response = await self._client.chat.completions.create(
                model=self.run.spec.model,
                messages=cast("list[ChatCompletionMessageParam]", self._messages),
                tools=cast("list[ChatCompletionToolParam]", self._tools),
                tool_choice="auto",
            )
        except APIStatusError as exc:
            if self._is_image_rejection(exc) and self.run.spec.vision is Vision.AUTO:
                await self._disable_vision()
                return await self._complete()
            await self._finish(Outcome.FAILED, error=f"the model endpoint failed: {exc}")
            return None
        except Exception as exc:  # noqa: BLE001
            await self._finish(Outcome.FAILED, error=f"the model endpoint failed: {exc}")
            return None

        choice = response.choices[0].message
        payload: dict[str, Any] = {"role": "assistant", "content": choice.content}
        if choice.tool_calls:
            payload["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.function.name,
                        "arguments": call.function.arguments,
                    },
                }
                for call in _function_calls(choice.tool_calls)
            ]
        return payload

    def _is_image_rejection(self, exc: APIStatusError) -> bool:
        text = str(exc).lower()
        return any(word in text for word in ("image", "vision", "multimodal"))

    async def _disable_vision(self) -> None:
        self._vision_on = False
        self._messages = [_strip_images(message) for message in self._messages]
        await self.run.emit(
            "vision.disabled",
            {"reason": "the model endpoint rejected image content; continuing without screenshots"},
        )

    async def _handle_no_tool_call(self, content: str) -> bool:
        if not self._nudged:
            self._nudged = True
            self._messages.append({"role": "assistant", "content": content})
            self._messages.append({"role": "user", "content": NUDGE})
            return False
        if self.run.spec.output_schema is None and content.strip() and not self._download_ids:
            await self._finish(Outcome.COMPLETED, result=content.strip())
            return True
        await self._finish(
            Outcome.FAILED, error="the model stopped without calling done() or give_up()"
        )
        return True

    def _build_tools(self) -> list[dict[str, Any]]:
        specs = tool_specs(include_search=self._search is not None)
        tools = [
            {
                "type": "function",
                "function": {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": spec.json_schema(),
                },
            }
            for spec in specs
        ]
        tools.extend([DONE_TOOL, GIVE_UP_TOOL])
        return tools

    async def _run_tool_call(self, call: dict[str, Any]) -> bool:
        name = call["function"]["name"]
        raw_args = call["function"].get("arguments") or "{}"
        try:
            args = json.loads(raw_args) if raw_args.strip() else {}
        except json.JSONDecodeError:
            await self._reply(
                call, {"ok": False, "error": f"arguments were not valid JSON: {raw_args}"}
            )
            return False

        await self.run.emit("action.called", {"step": self._step, "action": name, "args": args})

        if name == "done":
            return await self._handle_done(call, args)
        if name == "give_up":
            reason = str(args.get("reason") or "no reason given")
            outcome = Outcome.BLOCKED if args.get("blocked") else Outcome.FAILED
            await self._finish(outcome, error=reason)
            return True

        result = await self._call_action(name, args)
        if name in ("download_url", "download_ref") and result.ok:
            download = result.data.get("download")
            if download:
                self._download_ids.append(download["id"])
                self.run.download_ids.append(download["id"])
        await self._record_result(name, result)
        reply = result.as_dict()
        if name in REPEAT_GUARDED:
            key = f"{name} {json.dumps(args, sort_keys=True)}"
            self._repeats[key] = count = self._repeats.get(key, 0) + 1
            if count >= REPEAT_LIMIT:
                await self._finish(
                    Outcome.FAILED, error=f"stuck: repeated {name} {count} times without progress"
                )
                return True
            if count >= REPEAT_WARNING:
                reply["warning"] = (
                    f"You have called {name} with these exact arguments {count} times and got the "
                    "same result. Do not repeat it: try a different approach, or give_up."
                )
        await self._reply(call, reply)

        if result.screenshot and self._vision_on:
            await self._attach_image(result.screenshot)
        return False

    async def _call_action(self, name: str, args: dict[str, Any]) -> ActionResult:
        self._check_interrupts()
        try:
            result = await call_tool(name, args, session=self.session, search_client=self._search)
        except (RunAborted, RunTimedOut, asyncio.CancelledError):
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("action raised", extra={"action": name})
            return ActionResult(ok=False, error=f"{type(exc).__name__}: {exc}")

        if not result.screenshot and self._should_look():
            shot = await self.session.screenshot()
            if shot.ok:
                result.screenshot = shot.screenshot
        return result

    async def _record_result(self, name: str, result: ActionResult) -> None:
        self._consecutive_failures = 0 if result.ok else self._consecutive_failures + 1
        await self.run.emit(
            "action.result",
            {
                "step": self._step,
                "action": name,
                "ok": result.ok,
                "detail": result.detail,
                "error": result.error,
            },
        )
        if result.observation is not None:
            await self.run.emit(
                "observation",
                {"step": self._step, "text": result.observation},
            )
        if result.screenshot and self._screenshots and self.run.spec.store_screenshots:
            await self._screenshots.save(self.run.id, self._step, result.screenshot)
            await self.run.emit("screenshot.stored", {"step": self._step})

    def _should_look(self) -> bool:
        return self._vision_on and self._consecutive_failures >= self._stuck_threshold

    async def _reply(self, call: dict[str, Any], payload: dict[str, Any]) -> None:
        self._messages.append(
            {
                "role": "tool",
                "tool_call_id": call["id"],
                "content": json.dumps(payload, ensure_ascii=False),
            }
        )

    async def _attach_image(self, image: bytes) -> None:
        encoded = base64.b64encode(image).decode("ascii")
        self._messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Screenshot of the current viewport."},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{encoded}"},
                    },
                ],
            }
        )

    async def _handle_done(self, call: dict[str, Any], args: dict[str, Any]) -> bool:
        selected = args.get("download_ids", [])
        if self._download_ids and (not isinstance(selected, list) or not selected):
            await self._reply(
                call,
                {"ok": False, "error": "include download_ids for all requested files, or give up"},
            )
            return False
        if selected and (
            not isinstance(selected, list)
            or any(not isinstance(i, str) or i not in self._download_ids for i in selected)
        ):
            await self._reply(
                call, {"ok": False, "error": "unknown download_ids; use IDs from this run"}
            )
            return False
        self._selected_download_ids = selected
        result = args.get("result")
        schema = self.run.spec.output_schema
        if schema is not None:
            if isinstance(result, str):
                try:
                    result = json.loads(result)
                except json.JSONDecodeError:
                    pass
            try:
                jsonschema.validate(result, schema)
            except jsonschema.ValidationError as exc:
                await self._reply(
                    call,
                    {
                        "ok": False,
                        "error": f"the result does not match the caller's schema: {exc.message}. "
                        "Fix it and call done() again.",
                    },
                )
                await self.run.emit(
                    "action.result",
                    {
                        "step": self._step,
                        "action": "done",
                        "ok": False,
                        "error": exc.message,
                        "detail": "",
                    },
                )
                return False
        await self._finish(Outcome.COMPLETED, result=result)
        return True

    def _apply_session_policy(self) -> None:
        session = self.session
        spec = self.run.spec
        self._restore = {
            "limits": session.limits,
            "domain_policy": session.domain_policy,
            "risky_url_patterns": session.risky_url_patterns,
        }
        session.limits = SessionLimits(
            snapshot_token_budget=spec.snapshot_token_budget,
            text_token_budget=spec.text_token_budget,
            action_timeout_seconds=session.limits.action_timeout_seconds,
        )
        session.domain_policy = DomainPolicy(
            allowed=[*session.domain_policy.allowed, *spec.allowed_domains],
            blocked=[*session.domain_policy.blocked, *spec.blocked_domains],
            operator_blocked=session.domain_policy.operator_blocked,
        )
        session.risky_url_patterns = [
            *session.risky_url_patterns,
            *spec.risky_url_patterns,
        ]
        session.forget_host_decisions()
        session.risk_gate = self._risk_gate
        session.download_progress = self._download_progress

    def _restore_session_policy(self) -> None:
        self.session.risk_gate = None
        self.session.download_progress = None
        if self._restore is None:
            return
        self.session.limits = self._restore["limits"]
        self.session.domain_policy = self._restore["domain_policy"]
        self.session.risky_url_patterns = self._restore["risky_url_patterns"]
        self.session.forget_host_decisions()
        self._restore = None

    async def _risk_gate(self, finding: RiskFinding, action: str, context: dict[str, Any]) -> None:
        await self.run.emit(
            "risky_action.detected",
            {
                "step": self._step,
                "action": action,
                "source": str(finding.source),
                "purpose": finding.detail,
                **context,
            },
        )
        if self.run.spec.autonomy is not Autonomy.CONFIRM_RISKY:
            return

        loop = asyncio.get_running_loop()
        pending = PendingConfirmation(
            step=self._step,
            action=action,
            purpose=finding.detail,
            source=str(finding.source),
            snapshot=self.session.last_snapshot,
            future=loop.create_future(),
        )
        self.run.pending = pending
        self.run.record.status = str(RunStatus.AWAITING_CONFIRMATION)
        self.session.idle_suspended = True
        await self.run.persist()
        await self.run.emit("confirmation.requested", self.run.confirmation_view() or {})

        try:
            decision, note = await asyncio.wait_for(
                pending.future, timeout=self.run.spec.confirmation_timeout_seconds
            )
        except TimeoutError:
            decision, note = Decision.TIMEOUT, None
        finally:
            self.run.pending = None
            self.session.idle_suspended = False
            self.run.record.status = str(RunStatus.RUNNING)
            await self.run.persist()

        await self.run.emit(
            "confirmation.resolved", {"step": self._step, "decision": str(decision), "note": note}
        )
        if decision is Decision.APPROVE:
            return
        if decision is Decision.REJECT:
            raise ActionRejected(
                f"the caller rejected this action{f': {note}' if note else ''}. Find another way "
                "or give up."
            )
        if decision is Decision.TIMEOUT:
            raise RunAborted("nobody answered the confirmation request in time")
        raise RunAborted("the caller aborted this run")

    async def _finish(
        self, outcome: Outcome, *, result: Any = None, error: str | None = None
    ) -> None:
        downloads = []
        if outcome is Outcome.COMPLETED:
            finalization_deadline = (
                time.monotonic() + self.session.downloads.finalization_seconds
                if self._selected_download_ids
                else 0.0
            )
            for file_id in self._download_ids:
                if file_id not in self._selected_download_ids:
                    await self.session.downloads.cancel(file_id)
                    record = self.session.downloads.get(file_id)
                    if record:
                        downloads.append(record)
                    continue
                remaining = max(0.0, finalization_deadline - time.monotonic())
                try:
                    record = await asyncio.wait_for(
                        self.session.downloads.wait(file_id), timeout=remaining
                    )
                except TimeoutError:
                    await self.session.downloads.cancel(file_id)
                    record = self.session.downloads.get(file_id)
                if record:
                    downloads.append(record)
            failed = [
                d
                for d in downloads
                if d["id"] in self._selected_download_ids and d["status"] != "completed"
            ]
            if failed:
                outcome = Outcome.FAILED
                error = "; ".join(f"{d['source_url']}: {d['error'] or d['status']}" for d in failed)
        else:
            for file_id in self._download_ids:
                await self.session.downloads.cancel(file_id)
                record = self.session.downloads.get(file_id)
                if record:
                    downloads.append(record)
        if self.run.aborted:
            outcome = Outcome.ABORTED
            error = "the caller aborted this run"
        self.run.record.downloads = downloads
        self.run.record.sources = list(
            dict.fromkeys(
                [
                    *self.session.visited_urls[self._source_offset :],
                    *(d["source_url"] for d in downloads),
                ]
            )
        )
        await self.run.mark_finished(outcome, result=result, error=error)
        event = {
            Outcome.COMPLETED: "run.completed",
            Outcome.FAILED: "run.failed",
            Outcome.ABORTED: "run.aborted",
            Outcome.BLOCKED: "run.blocked",
        }[outcome]
        await self.run.emit(
            event,
            {
                "outcome": str(outcome),
                "result": result,
                "error": error,
                "sources": self.run.record.sources,
                "steps": self._step,
                "downloads": downloads,
                "completed_downloads": [d for d in downloads if d["status"] == "completed"],
                "failed_downloads": [d for d in downloads if d["status"] != "completed"],
            },
        )

    async def _download_progress(self, record: dict[str, Any]) -> None:
        file_id = record["id"]
        previous = self._last_download_progress.get(file_id, 0)
        if record["status"] == "completed" or record["bytes_received"] - previous >= 1024 * 1024:
            self._last_download_progress[file_id] = record["bytes_received"]
            await self.run.emit(
                "download.progress",
                {
                    "download_id": file_id,
                    "bytes_received": record["bytes_received"],
                    "total_bytes": record["total_bytes"],
                },
            )


def _function_calls(calls: Any) -> list[Any]:
    return [call for call in calls if getattr(call, "type", "function") == "function"]


def _strip_images(message: dict[str, Any]) -> dict[str, Any]:
    content = message.get("content")
    if not isinstance(content, list):
        return message
    text = " ".join(part.get("text", "") for part in content if part.get("type") == "text")
    return {**message, "content": text or "(screenshot omitted)"}
