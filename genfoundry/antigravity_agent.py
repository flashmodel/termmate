"""
Antigravity Agent SDK Client - Standard Library Implementation
A standard library implementation of the Antigravity Agent SDK that calls the agy CLI in headless mode.
Reference: https://antigravity.google/docs/cli/headless
"""

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import sys
import datetime
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.request import url2pathname
from typing import Optional, Dict, Any, AsyncIterator, List, Set, Tuple

# logger by package name
LOG = logging.getLogger("TermMate")

from .base_agent import (
    MessageType,
    Message,
    TextBlock,
    AssistantMessage,
    PermissionResultAllow,
    PermissionResultDeny,
    ToolPermissionContext,
    AgentOptions,
    BaseAgent,
)


def find_antigravity_cli() -> Optional[str]:
    """Search PATH and common default install locations for the agy/antigravity CLI."""
    # 1. First check PATH for 'agy' and 'antigravity'
    which_agy = shutil.which("agy")
    if which_agy:
        return which_agy

    which_antigravity = shutil.which("antigravity")
    if which_antigravity:
        return which_antigravity

    # 2. Check candidate directories
    candidates = []
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        localappdata = os.environ.get("LOCALAPPDATA")
        userprofile = os.environ.get("USERPROFILE") or os.path.expanduser("~")

        if localappdata:
            candidates.append(os.path.join(localappdata, "agy", "bin", "agy.exe"))
            candidates.append(os.path.join(localappdata, "agy", "bin", "agy.cmd"))
            candidates.append(os.path.join(localappdata, "Programs", "antigravity", "bin", "agy.exe"))
            candidates.append(os.path.join(localappdata, "Programs", "antigravity", "bin", "agy.cmd"))
        if userprofile:
            candidates.append(os.path.join(userprofile, ".local", "bin", "agy.exe"))
            candidates.append(os.path.join(userprofile, ".local", "bin", "agy.cmd"))
            candidates.append(os.path.join(userprofile, ".local", "bin", "agy"))
            candidates.append(os.path.join(userprofile, ".gemini", "antigravity-cli", "bin", "agy.exe"))
        if appdata:
            candidates.extend([
                os.path.join(appdata, "npm", "agy.cmd"),
                os.path.join(appdata, "npm", "agy"),
                os.path.join(appdata, "npm", "antigravity.cmd"),
                os.path.join(appdata, "npm", "antigravity"),
            ])
    else:
        home = os.path.expanduser("~")
        candidates = [
            os.path.join(home, ".local", "bin", "agy"),
            os.path.join(home, ".local", "bin", "antigravity"),
            os.path.join(home, ".gemini", "antigravity-cli", "bin", "agy"),
            os.path.join(home, ".npm-global", "bin", "agy"),
            os.path.join(home, ".npm-global", "bin", "antigravity"),
            os.path.join(home, ".cargo", "bin", "agy"),
            "/usr/local/bin/agy",
            "/usr/bin/agy",
            "/opt/homebrew/bin/agy",
            "/home/linuxbrew/.linuxbrew/bin/agy",
            "/usr/local/bin/antigravity",
            "/usr/bin/antigravity",
            "/opt/homebrew/bin/antigravity",
            "/home/linuxbrew/.linuxbrew/bin/antigravity",
        ]

    for path_str in candidates:
        if os.path.isfile(path_str) and os.access(path_str, os.X_OK):
            LOG.info(f"Found Antigravity CLI at default location: {path_str}")
            return path_str

PLAN_MODE_SYSTEM_PROMPT = (
    "<system_instructions>\n"
    "[PLANNING MODE]\n"
    "You can explore the codebase and write an implementation plan. "
    "Do NOT proceed to implement the plan.\n"
    "Do NOT edit workspace files or run commands; "
    "STOP calling tools after writing the plan artifact.\n"
    "</system_instructions>"
)


def _normalize_single(u: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Normalize a raw token usage dictionary into the standard format expected by
    the chat UI and TokenSummaryPhantom:

    {
        "inputTokens": int,            # Total prompt tokens (uncached + cached)
        "outputTokens": int,           # Output tokens produced by the model
        "cachedInputTokens": int,      # Cached prompt tokens read from cache
        "totalTokens": int,            # Total tokens (inputTokens + outputTokens)
        "reasoningOutputTokens": int,  # Optional thinking tokens (within output)
    }
    """
    if not u:
        return {
            "inputTokens": 0,
            "outputTokens": 0,
            "cachedInputTokens": 0,
            "totalTokens": 0,
        }
    in_tok = u.get("input_tokens") or u.get("inputTokens") or 0
    out_tok = u.get("output_tokens") or u.get("outputTokens") or 0
    cached_tok = (
        u.get("cache_read_tokens")
        or u.get("cachedInputTokens")
        or u.get("cache_read_input_tokens")
        or 0
    )
    if in_tok < cached_tok:
        in_tok = in_tok + cached_tok

    total_tok = in_tok + out_tok
    data: Dict[str, Any] = {
        "inputTokens": in_tok,
        "outputTokens": out_tok,
        "cachedInputTokens": cached_tok,
        "totalTokens": total_tok,
    }
    thinking = u.get("thinking_tokens") or u.get("reasoningOutputTokens")
    if thinking is not None:
        data["reasoningOutputTokens"] = thinking
    return data


class AntigravityAgent(BaseAgent):
    """
    Client for bidirectional, interactive conversations with the Antigravity CLI (agy)
    using headless streaming JSON protocol.
    """

    _normalize_single = staticmethod(_normalize_single)

    def __init__(self, options: Optional[AgentOptions] = None):
        super().__init__(options)
        self.options = options or AgentOptions()
        self.process: Optional[asyncio.subprocess.Process] = None
        self.is_connected = False
        self._read_task: Optional[asyncio.Task] = None
        self._read_stderr_task: Optional[asyncio.Task] = None
        self._message_queue: asyncio.Queue = asyncio.Queue()
        self._session_id: Optional[str] = self.options.session_id
        self.plan_mode: bool = getattr(self.options, "plan_mode", False)
        self._stderr_lines: List[str] = []
        self._interrupted: bool = False
        self._restart_pending: bool = False
        self._turn_has_result: bool = False
        self._turn_step_usages: List[Dict[str, Any]] = []
        self._last_step_usage: Optional[Dict[str, Any]] = None
        self.available_models: List[Dict[str, Any]] = []

        # Resolve executable path
        if self.options.cli_path:
            self.cli_path = shutil.which(self.options.cli_path) or self.options.cli_path
        else:
            self.cli_path = find_antigravity_cli() or "agy"
        if not self.cli_path:
            raise FileNotFoundError(
                "Antigravity CLI ('agy') not found in PATH or standard installation locations."
            )

    def set_model(self, model: str) -> None:
        """Dynamically switch the model; takes effect on next turn or restart."""
        if self.options.model != model:
            self.options.model = model
            self._restart_pending = True
            LOG.info(f"Antigravity pending model switched to: {model}")

    def set_think_level(self, level: Optional[str]) -> None:
        """Dynamically switch reasoning effort (low, medium, high); takes effect on next turn."""
        if self.options.think_level != level:
            self.options.think_level = level
            self._restart_pending = True
            LOG.info(f"Antigravity pending reasoning effort switched to: {level}")

    def set_plan_mode(self, plan_mode: bool) -> None:
        """Dynamically toggle plan mode."""
        if self.plan_mode != plan_mode:
            self.plan_mode = plan_mode
            self.options.plan_mode = plan_mode
            self._restart_pending = True
            LOG.info(f"Antigravity plan_mode set to: {plan_mode}")

    def new_session(self) -> None:
        """Clear the current session ID for a fresh connection."""
        self._session_id = None
        self.options.session_id = None
        self._restart_pending = True
        LOG.info("Antigravity pending fresh session scheduled on next turn")

    @classmethod
    def _parse_models_output(cls, text: str) -> List[Dict[str, Any]]:
        """Parse raw output from `agy models` command."""
        models: Dict[str, Dict[str, Any]] = {}
        for line in (text or "").splitlines():
            line = re.sub(r"^.*Fetching available models\.\.\.", "", line).strip()
            m = re.match(r"^([a-zA-Z0-9._-]+)\s+(.+)$", line)
            if not m or line.startswith(("ERROR:", "Failed to")):
                continue

            raw_id, display_name = m.group(1), m.group(2).strip()
            effort_m = re.search(r"-(high|medium|low|xhigh|max)$", raw_id)
            effort = effort_m.group(1) if effort_m else None
            base_id = raw_id[:-len(effort)-1] if effort else raw_id
            clean_name = re.sub(
                r"\s*\((High|Medium|Low|XHigh|Max)\)$", "", display_name, flags=re.I
            ).strip()

            item = models.setdefault(base_id, {
                "modelId": base_id,
                "value": base_id,
                "name": clean_name,
                "displayName": clean_name,
                "description": "",
                "supportsEffort": bool(effort),
                "supportedReasoningEfforts": [],
            })
            if effort and effort not in item["supportedReasoningEfforts"]:
                item["supportedReasoningEfforts"].append(effort)

        return list(models.values())

    def _model_supports_effort(
        self, model_id: Optional[str], effort: Optional[str] = None
    ) -> bool:
        """Check if the given model supports the reasoning effort flag (and optional level)."""
        if not model_id or model_id == "default":
            return False
        clean_id = re.sub(r"-(high|medium|low|xhigh|max)$", "", model_id)
        if not self.available_models:
            return True
        for m in self.available_models:
            if m.get("value") in (model_id, clean_id) or m.get("modelId") in (model_id, clean_id):
                if not m.get("supportsEffort"):
                    return False
                allowed = m.get("supportedReasoningEfforts") or []
                return not effort or not allowed or effort in allowed
        return False

    async def _fetch_models(self) -> None:
        """Asynchronously fetch available models from `agy models`."""
        cli = self.cli_path or find_antigravity_cli()
        if not cli:
            return

        env = os.environ.copy()
        cli_dir = os.path.dirname(cli) if os.path.isabs(cli) else ""
        if cli_dir:
            env["PATH"] = cli_dir + os.pathsep + env.get("PATH", "")
        local_bin = os.path.join(os.path.expanduser("~"), ".local", "bin")
        if local_bin not in env.get("PATH", ""):
            env["PATH"] = local_bin + os.pathsep + env.get("PATH", "")
        if self.options.extra_env:
            env.update(self.options.extra_env)

        creationflags = 0
        if sys.platform == "win32":
            import subprocess
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

        try:
            cmd = [cli, "models"]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                creationflags=creationflags,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            if proc.returncode == 0 and stdout:
                parsed = self._parse_models_output(
                    stdout.decode("utf-8", errors="replace")
                )
                if parsed:
                    self.available_models = parsed
                    LOG.info(f"Loaded {len(parsed)} models from '{cli} models'")
                    await self._message_queue.put(
                        Message("models_update", content={"models": parsed})
                    )
        except Exception as e:
            LOG.debug(f"Failed to fetch models from {cli}: {e}")

    async def _write_json(self, data: Dict[str, Any]) -> None:
        """Write an NDJSON dictionary line to the subprocess stdin."""
        if not self.is_connected or not self.process or not self.process.stdin:
            return
        line = json.dumps(data) + "\n"
        self.process.stdin.write(line.encode("utf-8"))
        await self.process.stdin.drain()

    async def send_approval_response(self, request_id: str, response_data: Dict[str, Any]) -> None:
        """Send a permission/approval response to Antigravity CLI."""
        payload = {
            "event": "approval_response",
            "request_id": request_id,
            "response": response_data,
        }
        await self._write_json(payload)

    async def _spawn_process(self) -> None:
        """Spawn the Antigravity CLI subprocess and start stdout/stderr reader tasks."""
        if self._read_task and not self._read_task.done():
            self._read_task.cancel()
            try:
                await self._read_task
            except asyncio.CancelledError:
                pass
        if self._read_stderr_task and not self._read_stderr_task.done():
            self._read_stderr_task.cancel()
            try:
                await self._read_stderr_task
            except asyncio.CancelledError:
                pass

        # Drain any leftover messages from the previous process before starting new readers
        while not self._message_queue.empty():
            try:
                self._message_queue.get_nowait()
            except Exception:
                break

        cmd = [
            self.cli_path,
            "--input-format", "stream-json",
            "--output-format", "stream-json",
        ]

        # Model selection
        model = self.options.model
        suffix_effort = None
        if model:
            if "/" in model:
                model = model.split("/")[-1]
            effort_suffix_match = re.search(r'-(high|medium|low|xhigh|max)$', model)
            if effort_suffix_match:
                suffix_effort = effort_suffix_match.group(1)
                model = model[:-len(suffix_effort) - 1]
            cmd.extend(["--model", model])

        # Reasoning effort
        effort = suffix_effort
        if self.options.think_level:
            level = self.options.think_level.lower()
            effort = level if level in ("low", "medium", "high", "xhigh", "max") else None

        if effort and (not model or self._model_supports_effort(model, effort)):
            cmd.extend(["--effort", effort])

        # Session / conversation resumption
        session_id = self.options.session_id or self._session_id
        if session_id:
            cmd.extend(["--conversation", session_id])

        # Tool permissions
        approve_mode = getattr(self.options, "approve_mode", "") or ""
        permission_mode = getattr(self.options, "permission_mode", "") or ""
        # In plan mode, omit --dangerously-skip-permissions to avoid triggering
        # Antigravity CLI's stop hook review policy, which auto-approves plan
        # feedback and prematurely executes steps without user confirmation.
        if (
            not self.plan_mode
            and (
                approve_mode in ("accept-all", "allow-edit")
                or permission_mode in ("bypass", "accept-all")
            )
        ):
            cmd.append("--dangerously-skip-permissions")

        # Terminal sandbox
        sandbox = getattr(self.options, "sandbox_mode", False)
        if sandbox and sandbox not in ("danger-full-access", "none", "off", "disabled", "false"):
            cmd.append("--sandbox")

        # Workspace directories
        if getattr(self.options, "add_dirs", None):
            for d in self.options.add_dirs:
                if d:
                    cmd.extend(["--add-dir", d])

        # Plan mode: CLI mode-level lock
        if self.plan_mode:
            cmd.extend(["--mode", "plan"])

        # Environment setup
        env = os.environ.copy()
        cli_dir = os.path.dirname(self.cli_path)
        if cli_dir:
            env["PATH"] = cli_dir + os.pathsep + env.get("PATH", "")
        local_bin = os.path.join(os.path.expanduser("~"), ".local", "bin")
        if local_bin not in env.get("PATH", ""):
            env["PATH"] = local_bin + os.pathsep + env.get("PATH", "")
        if self.options.extra_env:
            env.update(self.options.extra_env)

        LOG.info(f"Connecting AntigravityAgent with cmd: {cmd} (cwd: {self.options.cwd})")

        creationflags = 0
        if sys.platform == "win32":
            import subprocess
            creationflags = subprocess.CREATE_NO_WINDOW

        self.process = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self.options.cwd,
            env=env,
            creationflags=creationflags,
        )

        self._read_task = asyncio.create_task(self._read_stdout())
        self._read_stderr_task = asyncio.create_task(self._read_stderr())

    async def connect(self, prompt: Optional[str] = None) -> None:
        """Connect to Antigravity CLI in headless stream-json mode."""
        if self.is_connected and self.process and self.process.returncode is None:
            raise RuntimeError("Client is already connected")

        await self._spawn_process()
        self.is_connected = True
        self._restart_pending = False

        if not self.available_models:
            asyncio.create_task(self._fetch_models())

        if prompt:
            await self.send_message(prompt)

    async def send_message(
        self,
        content: str,
        parent_tool_use_id: Optional[str] = None,
        proceed_plan: bool = False,
    ) -> None:
        """Send a user prompt to the Antigravity CLI process on stdin."""
        if not self.is_connected:
            await self.connect()

        if proceed_plan:
            was_plan_mode = self.plan_mode
            self.plan_mode = False
            self.options.plan_mode = False
            stripped = content.strip()
            if stripped.startswith("/plan"):
                content = stripped[len("/plan"):].strip() or "Implement the plan."
            if PLAN_MODE_SYSTEM_PROMPT in content:
                content = content.replace(PLAN_MODE_SYSTEM_PROMPT, "").strip()
            if "<system_instructions>" in content and "[PLANNING MODE]" in content:
                content = re.sub(
                    r"<system_instructions>\s*\[PLANNING MODE\].*?</system_instructions>\s*",
                    "",
                    content,
                    flags=re.DOTALL,
                ).strip()
            # Since --mode plan is a CLI mode-level lock, cleanly terminate the old process
            # and drop any premature messages from it.
            if was_plan_mode:
                self._restart_pending = True
                await self._terminate_subprocess()

        # If process was interrupted, restart was pending, or process exited, clean up and respawn
        is_dead = (
            self.process.returncode is not None
            and isinstance(self.process.returncode, int)
            if self.process
            else True
        )
        if self._interrupted or self._restart_pending or not self.process or is_dead:
            if self.process:
                await self._terminate_subprocess()
            self._interrupted = False
            self._restart_pending = False
            if self._session_id:
                self.options.session_id = self._session_id
            await self._spawn_process()

        self._turn_has_result = False
        self._turn_step_usages = []
        self._last_step_usage = None
        payload_content = content
        prefixes = []
        if self.plan_mode and not proceed_plan:
            if (
                PLAN_MODE_SYSTEM_PROMPT not in payload_content
                and "[PLANNING MODE]" not in payload_content
            ):
                prefixes.append(PLAN_MODE_SYSTEM_PROMPT)
        if self.options.system_prompt and self.options.system_prompt not in payload_content:
            prefixes.append(self.options.system_prompt)
        if prefixes:
            prefix_text = "\n\n".join(prefixes)
            payload_content = (
                f"{prefix_text}\n\n{payload_content}"
                if payload_content
                else prefix_text
            )

        message = {
            "event": "user",
            "message": {
                "content": payload_content,
            },
        }
        await self._write_json(message)

    @property
    def message_queue(self) -> asyncio.Queue:
        return self._message_queue

    async def _handle_json_event(self, event: Dict[str, Any]) -> None:
        """Process a single event dictionary and enqueue resulting messages."""
        if self._interrupted:
            # Drop all trailing events from dying process after user interrupted
            return
        messages = self._parse_event(event)
        for msg in messages:
            if self.options.debug_agent_message:
                LOG.info(f"agy received: {msg}")
            await self._message_queue.put(msg)

    async def _read_stdout(self) -> None:
        """Read and parse NDJSON messages from agy stdout."""
        proc = self.process
        if not proc or not proc.stdout:
            return

        try:
            while self.is_connected and self.process is proc:
                line = await proc.stdout.readline()
                if not line:
                    break

                line_str = line.decode("utf-8").strip()
                if not line_str:
                    continue

                try:
                    data = json.loads(line_str)
                    await self._handle_json_event(data)
                except json.JSONDecodeError:
                    LOG.error(f"agy non-json msg: {line_str[:200]}...")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            if not self._interrupted:
                LOG.error(f"Reading agy stdout error: {e}")
                await self._message_queue.put(Message("error", content=str(e)))

    async def _read_stderr(self) -> None:
        """Read diagnostics from agy stderr."""
        proc = self.process
        if not proc or not proc.stderr:
            return

        try:
            while self.is_connected and self.process is proc:
                line = await proc.stderr.readline()
                if not line:
                    break

                line_str = line.decode("utf-8").strip()
                if line_str:
                    self._stderr_lines.append(line_str)
                    if len(self._stderr_lines) > 50:
                        self._stderr_lines.pop(0)
                    LOG.debug(f"agy stderr: {line_str}")
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    @property
    def session_id(self) -> Optional[str]:
        return self._session_id

    def _parse_event(self, data: Dict[str, Any]) -> List[Message]:
        """Convert an Antigravity headless streaming JSON event into Message objects."""
        event_type = data.get("event")
        messages: List[Message] = []

        if event_type == "init":
            self._session_id = data.get("conversation_id") or self._session_id
            self.options.session_id = self._session_id
            init_payload = data.get("init") or {}
            messages.append(
                Message(
                    "system",
                    content={
                        "subtype": "init",
                        "session_id": self._session_id,
                        "cwd": init_payload.get("cwd"),
                        "tools": init_payload.get("tools", []),
                    },
                    msg_id=self._session_id,
                    raw_data=data,
                )
            )

        elif event_type == "step_update":
            step_update = data.get("step_update") or data
            step_type = step_update.get("step_type")
            state = step_update.get("state")
            step_index = step_update.get("step_index")
            msg_id = str(step_index) if step_index is not None else None

            usage = step_update.get("usage") or data.get("usage")
            if usage and state == "DONE":
                self._last_step_usage = usage
                self._turn_step_usages.append(usage)

            if (step_type or "").lower() == "user_input":
                messages.append(
                    Message(
                        "user_message_id",
                        content={"message_id": msg_id, "step_index": step_index},
                        msg_id=msg_id,
                        raw_data=step_update,
                    )
                )

            elif step_type == "agent_response":
                text_delta = step_update.get("text_delta") or step_update.get("content")
                if text_delta:
                    messages.append(
                        Message(
                            "text_delta",
                            content=text_delta,
                            msg_id=msg_id,
                            raw_data=step_update,
                        )
                    )

            elif step_type == "tool":
                tool_call = step_update.get("tool_call") or {}
                tool_result = step_update.get("tool_result") or {}
                tool_info = step_update.get("tool_info") or {}

                tool_name = (
                    step_update.get("tool_name")
                    or tool_call.get("name")
                    or tool_info.get("name")
                    or "tool"
                )
                params = (
                    tool_call.get("args")
                    or tool_call.get("parameters")
                    or tool_info.get("parameters")
                    or {}
                )
                if isinstance(params, str):
                    try:
                        params = json.loads(params)
                    except Exception:
                        pass
                output = (
                    tool_result.get("output")
                    or tool_info.get("output")
                    or ""
                )
                error = (
                    tool_result.get("error")
                    or tool_info.get("error")
                )

                messages.append(
                    Message(
                        "tool_use",
                        content={
                            "id": tool_call.get("id") or tool_result.get("id") or msg_id,
                            "name": tool_name,
                            "parameters": params,
                            "output": output,
                            "error": error,
                            "tool_info": tool_info,
                            "state": state,
                        },
                        msg_id=msg_id,
                        raw_data=step_update,
                    )
                )

            elif step_type == "thinking":
                thinking_text = (
                    step_update.get("text_delta")
                    or step_update.get("thinking")
                    or step_update.get("content")
                    or ""
                )
                if thinking_text:
                    messages.append(
                        Message(
                            "thinking",
                            content=thinking_text,
                            msg_id=msg_id,
                            raw_data=step_update,
                        )
                    )

        elif event_type == "result":
            self._turn_has_result = True
            result = data.get("result") or data
            status = result.get("status")
            if status == "ERROR":
                err_msg = result.get("error") or "Antigravity agent execution failed."
                response_text = result.get("response") or ""
                has_response = bool(response_text.strip())
                err_lower = err_msg.lower()
                is_cancellation = (
                    "context canceled" in err_lower
                    or "stream was interrupted" in err_lower
                    or self._interrupted
                )
                is_trailing_conn_err = bool(
                    has_response
                    and any(
                        term in err_lower
                        for term in (
                            "eof",
                            "closed network connection",
                            "connection reset",
                            "broken pipe",
                        )
                    )
                )
                if is_cancellation:
                    LOG.info(
                        f"Antigravity execution was interrupted or canceled: {err_msg}"
                    )
                elif is_trailing_conn_err:
                    LOG.info(
                        "Antigravity trailing socket error suppressed "
                        f"(response present): {err_msg}"
                    )
                else:
                    messages.append(
                        Message(
                            "error",
                            content=err_msg,
                            msg_id=self._session_id,
                            raw_data=result,
                        )
                    )

            token_usage = self._extract_token_usage(result, raw_data=data)
            if token_usage:
                messages.append(
                    Message(
                        MessageType.TOKEN_USAGE.value,
                        content=token_usage,
                        msg_id=self._session_id,
                        raw_data=result,
                    )
                )
            self._turn_step_usages = []
            self._last_step_usage = None

            messages.append(
                Message(
                    "result",
                    content=result,
                    msg_id=self._session_id,
                    raw_data=result,
                )
            )

        return messages

    def _extract_token_usage(
        self,
        result: Optional[Dict[str, Any]] = None,
        raw_data: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Extract and normalize token metrics from Antigravity events into
        the structure expected by TokenSummaryPhantom:
          last:  metrics for the current turn (accumulated across all steps)
          total: cumulative session metrics
        """
        res = result or {}
        raw = raw_data or {}
        total_usage = res.get("usage") or raw.get("usage")
        if not self._turn_step_usages and not self._last_step_usage and not total_usage:
            return None

        # Aggregate across all steps in this turn if available:
        # - inputTokens: sum across all steps in the turn
        # - outputTokens: sum across all steps in the turn
        # - cachedInputTokens: sum across all steps in the turn
        # - reasoningOutputTokens: sum across all steps in the turn
        # - activeContextTokens: context size from the latest step
        if self._turn_step_usages:
            norm_steps = [_normalize_single(u) for u in self._turn_step_usages]
            total_turn_in = sum(s["inputTokens"] for s in norm_steps)
            total_turn_out = sum(s["outputTokens"] for s in norm_steps)
            total_turn_cached = sum(s["cachedInputTokens"] for s in norm_steps)
            total_turn_thinking = sum(s.get("reasoningOutputTokens", 0) for s in norm_steps)

            last_data: Dict[str, Any] = {
                "inputTokens": total_turn_in,
                "outputTokens": total_turn_out,
                "cachedInputTokens": total_turn_cached,
                "totalTokens": total_turn_in + total_turn_out,
                "activeContextTokens": norm_steps[-1]["inputTokens"],
            }
            if total_turn_thinking > 0 or any("reasoningOutputTokens" in s for s in norm_steps):
                last_data["reasoningOutputTokens"] = total_turn_thinking
        elif self._last_step_usage:
            last_data = _normalize_single(self._last_step_usage)
        else:
            last_data = _normalize_single(total_usage)

        total_data = _normalize_single(total_usage or last_data)

        token_usage = {
            "last": last_data,
            "total": total_data,
        }
        cost = res.get("cost_usd") or res.get("costUsd") or raw.get("cost_usd")
        if cost is not None:
            token_usage["costUsd"] = cost
        return token_usage

    def _extract_exit_error(self) -> str:
        """Extract the most relevant user-facing error message from stderr on abnormal exit."""
        for line in reversed(self._stderr_lines):
            low = line.lower()
            if "error:" in low or "please sign in" in low or "authentication" in low:
                return line
        if self._stderr_lines:
            return self._stderr_lines[-1]
        rc = self.process.returncode if self.process else "unknown"
        return f"Antigravity CLI process exited unexpectedly (code {rc})."

    async def receive_messages(self) -> AsyncIterator[Message]:
        """Receive a stream of messages from the agent."""
        if not self.is_connected:
            raise RuntimeError("Client is not connected. Call connect() first.")

        while self.is_connected:
            try:
                message = await asyncio.wait_for(
                    self._message_queue.get(),
                    timeout=0.1,
                )
                if self._interrupted and message.type in (
                    "tool_use", "thinking", "text_delta", "text"
                ):
                    continue
                yield message
            except asyncio.TimeoutError:
                if self.process and self.process.returncode is not None:
                    # Drain remaining queue before handling exit
                    while not self._message_queue.empty():
                        msg = self._message_queue.get_nowait()
                        # If interrupted, drop trailing tool_use, text, thinking from the dying proc
                        if self._interrupted and msg.type in (
                            "tool_use", "thinking", "text_delta", "text"
                        ):
                            continue
                        yield msg

                    if self._interrupted:
                        # Clean up process reference, reset flag, and guarantee stop message
                        self._interrupted = False
                        self.process = None
                        yield Message("stop")
                        continue

                    if self._restart_pending:
                        self.process = None
                        continue

                    if self.process.returncode != 0 and not self._turn_has_result:
                        err_text = self._extract_exit_error()
                        if "context canceled" in err_text.lower():
                            LOG.info(
                                f"Antigravity process exited with cancellation: {err_text}"
                            )
                        else:
                            yield Message("error", content=err_text)
                        yield Message("stop")
                    break
                continue

    async def steer(self, text: str, proceed_plan: bool = False) -> None:
        """Send a steering message to the agent."""
        await self.send_message(text, proceed_plan=proceed_plan)

    async def interrupt(self) -> None:
        """Interrupt the active agent run."""
        if not self.is_connected:
            return

        self._interrupted = True
        proc = self.process
        if proc and proc.returncode is None:
            try:
                if sys.platform == "win32":
                    proc.terminate()
                else:
                    proc.send_signal(signal.SIGINT)
            except ProcessLookupError:
                pass
            except Exception as e:
                LOG.error(f"Failed to interrupt AntigravityAgent: {e}")

        # Clear any stale in-flight messages in queue before queueing stop
        while not self._message_queue.empty():
            try:
                self._message_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

        # Immediately enqueue stop message so UI stops loading animation
        await self._message_queue.put(Message("stop"))

    async def rewind(
        self, user_message_id: str, restore_files: bool = True
    ) -> Optional[str]:
        """
        Rewind conversation in-place to just before the turn identified by user_message_id.
        user_message_id is the step_index of the prompt.
        """
        del restore_files  # Antigravity rewind only truncates conversation history.
        sid = self.options.session_id or self._session_id
        if not sid:
            raise RuntimeError("No active Antigravity session ID to rewind.")

        try:
            target_step = int(user_message_id)
        except (ValueError, TypeError):
            raise RuntimeError(f"Invalid Antigravity step identifier: {user_message_id}")

        if self.process:
            await self._terminate_subprocess()

        loop = asyncio.get_event_loop()
        await loop.run_in_executor(
            None, truncate_antigravity_session, sid, target_step
        )

        LOG.info(
            f"[rewind] Antigravity in-place truncated session {sid} before step {target_step}"
        )
        return sid

    async def _terminate_subprocess(self) -> None:
        """Cleanly terminate and detach the current CLI process, reader tasks, and drop residual messages."""
        if self._read_task and not self._read_task.done():
            self._read_task.cancel()
            try:
                await self._read_task
            except asyncio.CancelledError:
                pass
        self._read_task = None

        if self._read_stderr_task and not self._read_stderr_task.done():
            self._read_stderr_task.cancel()
            try:
                await self._read_stderr_task
            except asyncio.CancelledError:
                pass
        self._read_stderr_task = None

        proc = self.process
        self.process = None

        if proc:
            if proc.stdin:
                try:
                    proc.stdin.close()
                    if hasattr(proc.stdin, "wait_closed"):
                        await proc.stdin.wait_closed()
                except Exception:
                    pass

            if proc.returncode is None:
                try:
                    proc.terminate()
                    wait_coro = proc.wait()
                    if asyncio.iscoroutine(wait_coro):
                        await asyncio.wait_for(wait_coro, timeout=1.0)
                except Exception:
                    try:
                        proc.kill()
                        kill_wait = proc.wait()
                        if asyncio.iscoroutine(kill_wait):
                            await kill_wait
                    except Exception:
                        pass

        # Drain any residual messages (premature stop/result) from the terminated process
        while not self._message_queue.empty():
            try:
                self._message_queue.get_nowait()
            except Exception:
                break

    async def disconnect(self) -> None:
        """Disconnect and cleanly shut down the subprocess."""
        if not self.is_connected:
            return

        self.is_connected = False
        self._interrupted = True
        self._restart_pending = False
        await self._terminate_subprocess()


async def query(
    prompt: str,
    options: Optional[AgentOptions] = None,
) -> AsyncIterator[Message]:
    """Convenience async generator to run a single prompt query against Antigravity CLI."""
    if options is None:
        options = AgentOptions()

    client = AntigravityAgent(options=options)
    try:
        await client.connect(prompt=prompt)
        async for message in client.receive_messages():
            yield message
            msg_type = getattr(message, "type", None)
            if msg_type in ("stop", "result"):
                break
    finally:
        await client.disconnect()


def _get_base_dir() -> str:
    """Return default ~/.gemini/antigravity-cli directory."""
    return os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-cli")


def _get_history_file() -> str:
    """Return default history.jsonl file path."""
    return os.path.join(_get_base_dir(), "history.jsonl")


def _get_transcript_paths(session_id: str) -> List[str]:
    """
    Return candidate transcript log paths for a conversation ID (antigravity-cli only).
    Prefers transcript_full.jsonl (lossless full turns) over transcript.jsonl (compact, contains <truncated N bytes>).
    """
    return [
        # Full untruncated transcript log (lossless)
        os.path.join(_get_base_dir(), "brain", session_id, ".system_generated", "logs", "transcript_full.jsonl"),
        # Compact transcript log fallback (token-optimized, contains <truncated N bytes>)
        os.path.join(_get_base_dir(), "brain", session_id, ".system_generated", "logs", "transcript.jsonl"),
    ]


def truncate_antigravity_session(session_id: str, target_step_index: int) -> None:
    """Truncate conversation transcript logs and databases in-place up to target_step_index."""
    base_dir = _get_base_dir()
    log_dir = os.path.join(base_dir, "brain", session_id, ".system_generated", "logs")
    if os.path.isdir(log_dir):
        for name in ("transcript_full.jsonl", "transcript.jsonl"):
            file_path = os.path.join(log_dir, name)
            if not os.path.isfile(file_path):
                continue
            try:
                retained = []
                with open(file_path, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        line_s = line.strip()
                        if not line_s:
                            continue
                        try:
                            record = json.loads(line_s)
                            if record.get("step_index", 0) < target_step_index:
                                retained.append(line_s + "\n")
                        except Exception:
                            continue
                with open(file_path, "w", encoding="utf-8") as f:
                    f.writelines(retained)
            except Exception as e:
                LOG.warning(f"[rewind] Failed to truncate {file_path}: {e}")

        # Remove chunk caches to prevent offset mismatch in virtual scrolling
        chunks_dir = os.path.join(log_dir, "chunks")
        if os.path.isdir(chunks_dir):
            shutil.rmtree(chunks_dir, ignore_errors=True)

    # 1. Prune session SQLite DB to prevent PRIMARY KEY collisions on steps.idx
    session_db_candidates = [
        os.path.join(base_dir, "conversations", f"{session_id}.db"),
        os.path.join(
            os.path.expanduser("~"),
            ".gemini",
            "antigravity-ide",
            "conversations",
            f"{session_id}.db",
        ),
    ]
    for db_path in session_db_candidates:
        if not os.path.isfile(db_path):
            continue
        try:
            with closing(sqlite3.connect(db_path, timeout=3.0)) as conn:
                with conn:
                    cur = conn.cursor()
                    for tbl in ("steps", "gen_metadata", "executor_metadata"):
                        try:
                            cur.execute(
                                f"DELETE FROM {tbl} WHERE idx >= ?",
                                (target_step_index,),
                            )
                        except sqlite3.OperationalError:
                            pass
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            LOG.info(f"[rewind] Pruned session database: {db_path} (idx >= {target_step_index})")
        except Exception as e:
            LOG.warning(f"[rewind] Failed to prune session db {db_path}: {e}")

    # 2. Synchronize step_count in conversation_summaries.db (simplified single-query update)
    sum_db = os.path.join(base_dir, "conversation_summaries.db")
    if os.path.isfile(sum_db):
        try:
            with closing(sqlite3.connect(sum_db, timeout=3.0)) as conn:
                with conn:
                    conn.execute(
                        "UPDATE conversation_summaries SET step_count = ? "
                        "WHERE conversation_id = ?",
                        (target_step_index, session_id),
                    )
        except Exception as e:
            LOG.warning(f"[rewind] Failed to update summary db {sum_db}: {e}")


def _clean_antigravity_prompt(content: str) -> str:
    """Strip XML wrappers like <USER_REQUEST> and normalize whitespace."""
    if not content:
        return ""
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.DOTALL)
    if m:
        text = m.group(1).strip()
    else:
        text = re.sub(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", "", content, flags=re.DOTALL)
        text = re.sub(r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>", "", text, flags=re.DOTALL)
        text = re.sub(r"<user_information>.*?</user_information>", "", text, flags=re.DOTALL)
        text = text.strip()
    return " ".join(text.split())


def _parse_iso_timestamp(ts_str: str) -> float:
    """Parse ISO-8601 UTC timestamp to unix epoch float."""
    try:
        norm = ts_str.replace("Z", "+00:00")
        s = re.sub(r"\.(\d+)", lambda m: "." + m.group(1).ljust(6, "0")[:6], norm)
        dt = datetime.datetime.fromisoformat(s)
        return float(dt.timestamp()) if dt.year > 1 else 0.0
    except Exception:
        return 0.0


def _is_workspace_match(ws_path: str, norm_cwd: str) -> bool:
    """Check if a workspace path matches the target cwd (equal or parent/child)."""
    if not ws_path or not norm_cwd:
        return False
    norm_ws = os.path.normcase(os.path.realpath(ws_path))
    return (
        norm_ws == norm_cwd
        or norm_cwd.startswith(norm_ws + os.sep)
        or norm_ws.startswith(norm_cwd + os.sep)
    )


def _file_uri_to_path(u: str) -> str:
    """Convert file:// URI to normalized filesystem path (cross-platform)."""
    if not isinstance(u, str) or not u.startswith("file://"):
        return ""
    raw = u[16:] if u.startswith("file://localhost/") else u[7:]
    path = url2pathname(raw)
    return path[1:] if re.match(r"^/[a-zA-Z]:", path) else path


def _read_transcript_summary_and_mtime(session_id: str) -> Tuple[str, float]:
    """
    Read first valid USER_INPUT prompt and file mtime from brain transcript logs.
    Returns: (summary: str, mtime: float)
    """
    for t_path in _get_transcript_paths(session_id):
        if not os.path.isfile(t_path):
            continue
        try:
            mtime = os.path.getmtime(t_path)
        except OSError:
            mtime = 0.0

        summary = ""
        try:
            with open(t_path, "r", encoding="utf-8", errors="replace") as f:
                for idx, line in enumerate(f):
                    if idx > 15:
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if rec.get("type") == "USER_INPUT":
                        cleaned = _clean_antigravity_prompt(rec.get("content") or "")
                        if cleaned and not cleaned.startswith("/"):
                            summary = cleaned
                            break
        except Exception:
            pass
        return summary, mtime
    return "", 0.0


def _connect_sqlite_ro(db_file: str) -> sqlite3.Connection:
    """Connect to SQLite database in read-only mode with fallback to read-write."""
    try:
        db_uri = Path(os.path.abspath(db_file)).as_uri() + "?mode=ro"
        return sqlite3.connect(db_uri, uri=True, timeout=3.0)
    except Exception:
        return sqlite3.connect(db_file, timeout=3.0)


def _load_sessions_from_db(db_file: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """
    Read session summaries from Antigravity's conversation_summaries.db SQLite database.
    Returns mapping of session_id -> {session_id, summary, mtime, workspaces, steps}.
    """
    if db_file is None:
        db_file = os.path.join(_get_base_dir(), "conversation_summaries.db")

    sessions: Dict[str, Dict[str, Any]] = {}
    if not os.path.isfile(db_file):
        return sessions

    try:
        with closing(_connect_sqlite_ro(db_file)) as conn:
            cur = conn.cursor()
            cur.execute("PRAGMA table_info(conversation_summaries)")
            cols = {row[1] for row in cur.fetchall()}

            where_clauses = ["step_count > 0"]
            if "parent_conversation_id" in cols:
                where_clauses.append(
                    "(parent_conversation_id = '' OR parent_conversation_id IS NULL)"
                )
            if "nesting_depth" in cols:
                where_clauses.append("(nesting_depth = 0 OR nesting_depth IS NULL)")

            where_sql = " AND ".join(where_clauses)
            cur.execute(f"""
                SELECT conversation_id, title, preview, step_count, last_modified_time,
                       workspace_uris
                FROM conversation_summaries
                WHERE {where_sql}
                ORDER BY last_modified_time DESC
            """)
            for cid, title, preview, num_steps, last_mod, ws_json in cur.fetchall():
                if not cid:
                    continue
                summary_text = (title or preview or "").strip()
                mtime = _parse_iso_timestamp(last_mod or "")

                ws_set: Set[str] = set()
                if ws_json:
                    try:
                        uris = json.loads(ws_json) if isinstance(ws_json, str) else ws_json
                        if isinstance(uris, list):
                            for u in uris:
                                path = _file_uri_to_path(u)
                                if path:
                                    ws_set.add(path)
                    except Exception:
                        pass

                sessions[cid] = {
                    "session_id": cid,
                    "summary": summary_text,
                    "mtime": mtime,
                    "workspaces": ws_set,
                    "steps": num_steps or 0,
                }
    except Exception as e:
        LOG.debug(f"Error reading conversation_summaries.db: {e}")

    return sessions


def list_antigravity_sessions(cwd: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    List past Antigravity conversations from ~/.gemini/antigravity-cli cache, brain, and history.
    Returns list of {'session_id': str, 'summary': str, 'mtime': float, ...} sorted newest-first.
    """
    base_dir = _get_base_dir()
    history_file = _get_history_file()
    last_conv_file = os.path.join(base_dir, "cache", "last_conversations.json")
    meta_file = os.path.join(base_dir, "cache", "conversation_metadata.json")
    db_file = os.path.join(base_dir, "conversation_summaries.db")

    # 1. Primary live store: conversation_summaries.db (authoritative real-time summaries)
    sessions_by_id: Dict[str, Dict[str, Any]] = _load_sessions_from_db(db_file)

    # 2. Secondary/fallback metadata: bulk load structured sessions (conversation_metadata.json)
    if os.path.isfile(meta_file):
        try:
            with open(meta_file, "r", encoding="utf-8", errors="replace") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    for cid, c_data in data.get("conversations", {}).items():
                        if not isinstance(c_data, dict):
                            continue
                        summary = c_data.get("summary") or {}
                        num_steps = summary.get("NumSteps", 0)
                        if num_steps <= 0:
                            continue

                        uris = summary.get("WorkspaceURIs") or []
                        ws_set: Set[str] = set()
                        for u in uris:
                            path = _file_uri_to_path(u)
                            if path:
                                ws_set.add(path)

                        title = (summary.get("Title") or summary.get("Preview") or "").strip()
                        mtime = _parse_iso_timestamp(summary.get("UpdatedAt") or "")
                        if mtime <= 0:
                            mtime = _parse_iso_timestamp(c_data.get("last_modified_time") or "")

                        if cid in sessions_by_id:
                            curr = sessions_by_id[cid]
                            if ws_set:
                                curr["workspaces"].update(ws_set)
                            if not curr.get("summary") and title:
                                curr["summary"] = title
                            if mtime > curr.get("mtime", 0.0):
                                curr["mtime"] = mtime
                        else:
                            sessions_by_id[cid] = {
                                "session_id": cid,
                                "summary": title,
                                "mtime": mtime,
                                "workspaces": ws_set,
                                "steps": num_steps,
                            }
        except Exception as e:
            LOG.debug(f"Error reading conversation metadata: {e}")

    # 3. Single-pass merge: history.jsonl (augments workspaces and missing active sessions)
    if os.path.isfile(history_file):
        try:
            with open(history_file, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except Exception:
                        continue

                    cid = entry.get("conversationId")
                    if not cid:
                        continue

                    ws = entry.get("workspace")
                    timestamp_ms = entry.get("timestamp") or 0
                    mtime = float(timestamp_ms) / 1000.0 if timestamp_ms else 0.0
                    display = entry.get("display") or ""
                    cleaned = _clean_antigravity_prompt(display)
                    is_slash = (
                        entry.get("type") == "slash_command"
                        or cleaned.startswith("/")
                    )

                    if cid in sessions_by_id:
                        curr = sessions_by_id[cid]
                        if ws:
                            curr["workspaces"].add(ws)
                        if not curr.get("summary") and cleaned and not is_slash:
                            curr["summary"] = cleaned
                        if mtime > curr.get("mtime", 0.0):
                            curr["mtime"] = mtime
                    else:
                        ws_set = {ws} if ws else set()
                        sessions_by_id[cid] = {
                            "session_id": cid,
                            "summary": "" if is_slash else cleaned,
                            "mtime": mtime,
                            "workspaces": ws_set,
                            "steps": 0,
                        }
        except Exception as e:
            LOG.warning(f"Failed to read antigravity history: {e}")

    # 4. Active mappings: last_conversations.json (augments active workspace mapping per directory)
    if os.path.isfile(last_conv_file):
        try:
            with open(last_conv_file, "r", encoding="utf-8", errors="replace") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    for ws, cid in data.items():
                        if isinstance(cid, str) and isinstance(ws, str) and ws:
                            if cid in sessions_by_id:
                                sessions_by_id[cid]["workspaces"].add(ws)
                            else:
                                sessions_by_id[cid] = {
                                    "session_id": cid,
                                    "summary": "",
                                    "mtime": 0.0,
                                    "workspaces": {ws},
                                    "steps": 0,
                                }
        except Exception as e:
            LOG.debug(f"Error reading last conversations: {e}")

    # 5. Fast targeted fallback & transcript mtime calibration
    for cid, s in sessions_by_id.items():
        if not s.get("summary"):
            fb_summary, fb_mtime = _read_transcript_summary_and_mtime(cid)
            if fb_summary:
                s["summary"] = fb_summary
            if fb_mtime > s.get("mtime", 0.0):
                s["mtime"] = fb_mtime
        else:
            for t_path in _get_transcript_paths(cid):
                if os.path.isfile(t_path):
                    try:
                        mt = os.path.getmtime(t_path)
                        if mt > s.get("mtime", 0.0):
                            s["mtime"] = mt
                    except OSError:
                        pass
                    break

    # 6. Filter by cwd if requested
    results = []
    norm_cwd = os.path.normcase(os.path.realpath(cwd)) if cwd else None

    for s in sessions_by_id.values():
        if not s.get("summary") and s.get("steps", 0) <= 0:
            continue
        ws_set = s.get("workspaces") or set()
        matched_ws = None
        if norm_cwd:
            if not ws_set:
                continue
            for ws in ws_set:
                if _is_workspace_match(ws, norm_cwd):
                    matched_ws = ws
                    break
            if not matched_ws:
                continue
        else:
            matched_ws = next(iter(ws_set), None) if ws_set else None

        results.append({
            "session_id": s["session_id"],
            "summary": s["summary"] or "(empty)",
            "mtime": s["mtime"],
            "steps": s.get("steps", 0),
            "workspace": matched_ws,
        })

    # 7. Sort newest first (reverse chronological order)
    results.sort(key=lambda s: s["mtime"], reverse=True)
    return results


def get_antigravity_session_tail(
    session_id: str,
    cwd: Optional[str] = None,
    history_limit: int = 50,
) -> Optional[Dict[str, Any]]:
    """Retrieve tail information for an Antigravity conversation."""
    sessions = list_antigravity_sessions(cwd)
    meta = next((s for s in sessions if s["session_id"] == session_id), None)
    if not meta and cwd:
        all_sessions = list_antigravity_sessions(None)
        meta = next((s for s in all_sessions if s["session_id"] == session_id), None)

    transcript_paths = _get_transcript_paths(session_id)

    turns = []
    current_prompt = None
    current_response = ""
    current_uid = None
    file_mtime = 0.0

    for path in transcript_paths:
        if os.path.isfile(path):
            try:
                file_mtime = os.path.getmtime(path)
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            record = json.loads(line)
                        except Exception:
                            continue
                        rec_type = record.get("type")
                        content = record.get("content") or ""
                        if rec_type == "USER_INPUT":
                            if current_prompt is not None:
                                turns.append({
                                    "prompt": current_prompt,
                                    "response": current_response.strip(),
                                    "user_message_id": current_uid,
                                })
                            current_prompt = _clean_antigravity_prompt(content)
                            step_idx = record.get("step_index")
                            current_uid = str(step_idx) if step_idx is not None else None
                            current_response = ""
                        elif rec_type in ("PLANNER_RESPONSE", "AGENT_RESPONSE"):
                            if content:
                                current_response += "\n" + content
                if current_prompt is not None:
                    turns.append({
                        "prompt": current_prompt,
                        "response": current_response.strip(),
                        "user_message_id": current_uid,
                    })
                break
            except Exception as e:
                LOG.warning(f"Error reading transcript for session {session_id}: {e}")

    if not meta and not turns:
        return None

    if history_limit > 0 and len(turns) > history_limit:
        turns = turns[-history_limit:]

    summary = (meta.get("summary") if meta else "") or (turns[0]["prompt"][:60] if turns else "")
    mtime = (meta.get("mtime") if meta else None) or file_mtime

    return {
        "summary": summary,
        "mtime": mtime,
        "turns": turns,
    }
