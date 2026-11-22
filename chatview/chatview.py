import html
import logging
import enum
import os
import re
import shutil
import asyncio
import threading
import sublime
import sublime_plugin

from . import utils as plugin
from ..genfoundry import (
    ClaudeCodeAgent, CodexAgent, PiAgent, OpenCodeAgent, AntigravityAgent, AgentOptions, AssistantMessage, TextBlock,
    PermissionResultAllow, PermissionResultDeny, list_sessions_for_cwd, list_codex_sessions,
    list_pi_sessions, list_opencode_sessions, get_opencode_session_info,
    list_antigravity_sessions, get_antigravity_session_tail)
from ..genfoundry.claude_agent import get_claude_session_tail
from ..genfoundry.codex_agent import get_codex_session_info
from ..genfoundry.opencode_agent import stop_sublime_opencode_server
from ..genfoundry.pi_agent import get_pi_session_tail
from .chatprocessor import (
    BaseChatMessageProcessor,
    ClaudeMessageProcessor, CodexMessageProcessor, PiMessageProcessor,
    OpenCodeMessageProcessor, AntigravityMessageProcessor,
    _parse_markdown_file_target,
)
from .chatpanel import (
    LoadingAnimation, NoticePhantom, RewindConfirmPanel, StatusHint,
    TablePhantomManager, TokenSummaryPhantom,
)

from .md_render import MarkdownFormatter
from .chatrender import (
    extract_diff_fold_ranges,
    quick_popup_manager,
    resolve_markdown_preview_raw_mode,
    ResponsePhantomManager,
)
from .artifact import FileChangesArtifact, DIFF_VIEW_PATH_KEY, diff_view_click
from .install import run_install, find_existing_cli, get_agent_list_items
from .autocomplete import AutoComplete

def get_available_agents(settings):
    """Returns a list of available agents."""
    from .install import AGENT_FIND_FN
    return [agent for agent in AGENT_FIND_FN if find_existing_cli(agent, settings)]

# Constants for gutter highlights
PROMPT_HIGHLIGHT_KEY = "chatview_prompt_highlight"
PROMPT_HIGHLIGHT_SCOPE = "region.purplish"
PROMPT_HIGHLIGHT_ICON = "dot"
PROMPT_HIGHLIGHT_FLAGS = sublime.DRAW_NO_FILL | sublime.DRAW_NO_OUTLINE | sublime.PERSISTENT


# logger by package name
LOG = logging.getLogger("TermMate")

CHAT_VIEW_FLAG = "chatview_chat"
CHAT_QUICK_PROMPT_FLAG = "chatview_quick_prompt"
CHAT_INPUT_START = "chatview_input_start"
CHAT_INPUT_ANCHOR = "chatview_input_anchor"
CHAT_WORKSPACE = "chatview_active_workspace"
CHAT_CWD = "chatview_cwd"
CHAT_MODEL = "chatview_model"
CHAT_THINK_LEVEL = "chatview_think_level"
CHAT_PLAN_MODE = "chatview_plan_mode"
CHAT_AGENT = "chatview_agent_provider"
CHAT_SESSION_ID = "chatview_session_id"
CHAT_LAST_Y = "chatview_last_y"
CHAT_AUTOSCROLL = "chatview_autoscroll"
CHAT_STATUS_KEY = "termmate.agent_model"
PACKAGE_NAME = "TermMate"
PROMPT_PREFIX = "\n❯ "  # transcript prefix for submitted prompts; the live input line uses InputPromptMarker instead
AGENT_SEPARATOR = "⋅⋅⋅"
PREFERENCES_CHANGE_KEY = "termmate_chatview_preferences"
preferences_redraw_scheduled = False

from .chatthread import (
    SessionRole,
    CHAT_VIEW_NAME,
    CHAT_THREAD_NAME,
    CHAT_THREAD_LABEL,
    CHAT_THREAD_COUNTER,
    CHAT_THREAD_ID,
    CHAT_THREAD_TITLE,
    ChatThreadSet,
    chat_threads,
    chatview_sessions,
    window_primary_chat,
    window_last_active_chat,
    chatview_clients,
    is_chat_view,
    get_chat_view_role,
    is_primary_chat_view,
    is_task_chat_view,
    TermChatNewThreadCommand,
    TermChatSwitchThreadCommand,
    TermChatRenameThreadCommand,
)


def set_input_start(view, pos):
    """Record the input start position (the newline preceding the input line).

    Besides the settings value, an anchor region is placed over that newline.
    Regions shift automatically with buffer modifications, so the position
    stays correct even when text before it changes
    """
    view.settings().set(CHAT_INPUT_START, pos)
    if pos + 1 <= view.size():
        view.add_regions(CHAT_INPUT_ANCHOR, [sublime.Region(pos, pos + 1)],
                         flags=sublime.HIDDEN | sublime.PERSISTENT)
    else:
        # No newline to anchor on yet; drop any stale anchor so it can't
        # shadow the settings value.
        view.erase_regions(CHAT_INPUT_ANCHOR)


def get_input_start(view, default=None):
    """Current input start position.

    The anchor region is the source of truth; the settings value is a
    fallback (restored views, older sessions) and is re-synced whenever the
    two drift apart."""
    if default is None:
        default = view.size()
    regions = view.get_regions(CHAT_INPUT_ANCHOR)
    if regions and not regions[0].empty():
        pos = regions[0].begin()
        if view.settings().get(CHAT_INPUT_START) != pos:
            view.settings().set(CHAT_INPUT_START, pos)
        return pos
    if not view.settings().has(CHAT_INPUT_START):
        return default
    pos = min(view.settings().get(CHAT_INPUT_START), view.size())
    # Re-anchor lazily (view restored from a session, or anchor lost)
    set_input_start(view, pos)
    return pos


def format_model_display_name(agent_provider, model, max_length=20):
    """Return a compact model name suitable for UI labels."""
    display_model = model
    if agent_provider in ("pi", "opencode") and "/" in display_model:
        display_model = display_model.split("/", 1)[-1]
    if len(display_model) > max_length:
        display_model = f"{display_model[:max_length - 1]}…"
    return display_model


def _format_session_status(window, session):
    """Build status bar indicator text for a given session."""
    if not session:
        return None
    agent_provider = (
        chat_threads.get_setting_for_session(window, session, CHAT_AGENT, "claude")
        or "claude"
    )
    model = chat_threads.get_setting_for_session(
        window, session, f"chatview_model_{agent_provider}"
    ) or "default"
    display_model = format_model_display_name(agent_provider, model)

    think_level = chat_threads.get_setting_for_session(
        window, session, f"chatview_think_level_{agent_provider}"
    )
    has_annotation = any(
        m.get("value") == model and m.get("annotation") for m in session.available_models
    )
    if think_level and has_annotation:
        display_model = f"{display_model} :{think_level}"

    return f"▣ {agent_provider}({display_model})"


def update_agent_model_status(window, view=None):
    """Refresh the agent/model status in one view or the whole window."""
    if not window:
        return

    settings = sublime.load_settings(f"{PACKAGE_NAME}.sublime-settings")
    show_status = settings.get("show_status_indicator", True)

    primary_session = chat_threads.get_primary_session(window) if show_status else None
    primary_status = _format_session_status(window, primary_session) if primary_session else None

    for target in [view] if view else window.views():
        # Clear the status key used by earlier versions of this feature.
        target.erase_status(CHAT_VIEW_NAME)
        if not show_status or target.settings().get("is_widget"):
            target.erase_status(CHAT_STATUS_KEY)
            continue

        target_session = chatview_sessions.get(target.id())
        status = (
            _format_session_status(window, target_session)
            if target_session is not None
            else primary_status
        )
        if status is None:
            target.erase_status(CHAT_STATUS_KEY)
        else:
            target.set_status(CHAT_STATUS_KEY, status)


def input_editable_start(view):
    """Start of the editable input text. The input start points at the newline
    that precedes the input line; the ❯ marker is a phantom, not buffer text."""
    return get_input_start(view, 0) + 1


class PlanMode(enum.Enum):
    FAST = "fast"
    PLANNING = "planning"


CHAT_APPROVE_MODE = "chatview_approve_mode"


class ApproveMode(enum.Enum):
    DEFAULT = "default"
    ALLOW_EDIT = "allow-edit"
    ACCEPT_ALL = "accept-all"


def plugin_loaded():
    """
    Called by Sublime Text when the plugin is loaded.
    """
    settings = sublime.load_settings(f"{PACKAGE_NAME}.sublime-settings")
    plugin.update_log_level(settings)
    LOG.info("TermMate plugin loaded")
    _watch_preferences()
    # Defer scan to allow ST to finish restoring all scratch views
    sublime.set_timeout(_restore_chat_sessions, 500)


def plugin_unloaded():
    """
    Called by Sublime Text when the plugin is unloaded.
    Cleans up active ChatSessions.
    """
    _unwatch_preferences()

    for view_id, session in list(chatview_sessions.items()):
        try:
            LOG.info(f"Stopping ChatView session for view {view_id} on unload")
            agent_thread = getattr(session, "agent_thread", None)
            agent = agent_thread.agent if agent_thread else None
            if isinstance(agent, OpenCodeAgent):
                agent.terminate_server_now()
            session.stop()
        except Exception as e:
            LOG.error(f"Failed to stop ChatView session on plugin unload: {e}")

    stop_sublime_opencode_server()
    chat_threads.clear()
    for window in sublime.windows():
        update_agent_model_status(window)


def _watch_preferences():
    """Watch preference changes that can invalidate minihtml."""
    settings = sublime.load_settings("Preferences.sublime-settings")
    settings.clear_on_change(PREFERENCES_CHANGE_KEY)
    settings.add_on_change(
        PREFERENCES_CHANGE_KEY,
        _on_preferences_changed,
    )


def _unwatch_preferences():
    """Remove the preferences callback registered by this plugin instance."""
    settings = sublime.load_settings("Preferences.sublime-settings")
    settings.clear_on_change(PREFERENCES_CHANGE_KEY)


def _on_preferences_changed():
    """Redraw input phantoms after preferences change."""
    global preferences_redraw_scheduled

    if preferences_redraw_scheduled:
        return

    preferences_redraw_scheduled = True
    LOG.info("TermMate scheduling chat view on preferences changed")
    sublime.set_timeout(_refresh_input_phantoms, 500)


def _refresh_input_phantoms():
    """Force a redraw after Sublime finishes rebuilding package resources."""
    global preferences_redraw_scheduled

    try:
        for view_id, session in list(chatview_sessions.items()):
            session.model_phantom.update()
            session.input_marker.update()
            session.table_phantoms.refresh()
            session.refresh_prompt_buttons()
            session.response_phantoms.refresh()
            LOG.debug(f"Redrew chat view input phantoms for view {view_id}")
    finally:
        preferences_redraw_scheduled = False


def _restore_chat_sessions():
    """Scan all windows for orphaned chat views and reconnect their agents."""
    for window in sublime.windows():
        for view in window.views():
            if (view.settings().get(CHAT_VIEW_FLAG, False) and
                    view.id() not in chatview_sessions):
                _reconnect_chat_view(view)


def _reconnect_chat_view(view):
    """
    Reconnect an existing chat view to a new ChatSession after a restart.
    Restores persisted response toggle phantoms in raw mode and appends a notice.
    """
    window = view.window()
    if not window:
        return
    view_id = view.id()
    if view_id in chatview_sessions:
        return

    role = get_chat_view_role(view) or SessionRole.PRIMARY
    if role == SessionRole.PRIMARY and window.id() in window_primary_chat:
        return

    settings = sublime.load_settings(f"{PACKAGE_NAME}.sublime-settings")
    share_folders = settings.get("share_workspace_folders", False)

    cwd = get_best_dir(view)
    add_dirs = get_all_folders(view) if share_folders else []
    session_id = ChatSession.get_view_session_id(view)

    # Don't draw the NBSP fold terminator appended after the artifact list
    view.settings().set("draw_unicode_white_space", "none")
    view.settings().set("highlight_gutter", False)
    view.settings().set("highlight_line", False)

    session = ChatSession(
        window, view, cwd, add_dirs=add_dirs, session_id=session_id, role=role
    )
    chat_threads.register(window, view, session)
    update_agent_model_status(window)
    if session.is_response_markdown_enabled():
        session.response_phantoms.restore()
    # Restore the input phantoms at the existing CHAT_INPUT_START position
    session.notice_phantom.show("conversation restored after restart")
    session.model_phantom.update()
    # Scroll after phantom layout so the restored view reaches the end.
    sublime.set_timeout(lambda: view.show(view.size()), 0)
    LOG.info(
        f"Reconnected ChatView ({role.value}) for window {window.id()}, "
        f"view {view_id}, cwd={cwd}, add_dirs={add_dirs}, session_id={session_id}"
    )


def get_all_folders(view):
    window = view.window()
    if window:
        return window.folders()
    return []


def get_best_dir(view):
    window = view.window()
    if window:
        # Check for cwd associated with the specific chat view
        chat_cwd = view.settings().get(CHAT_CWD)
        if chat_cwd and os.path.isdir(chat_cwd):
            return chat_cwd

        # Check for explicitly set workspace on the window
        custom_cwd = window.settings().get(CHAT_WORKSPACE)
        if custom_cwd and os.path.isdir(custom_cwd):
            return custom_cwd

        folders = get_all_folders(view)
        if folders:
            return folders[0]
    return ""


def get_top_level_dir(window, path):
    """Finds the top-level directory for a given path from the window's folders.

    Returns the matching workspace folder if found; otherwise returns the path
    itself (if a directory) or its parent directory.
    """
    if not path or not window:
        return ""

    norm_path = os.path.abspath(os.path.expanduser(path))

    custom_cwd = window.settings().get(CHAT_WORKSPACE)
    if custom_cwd and os.path.isdir(custom_cwd):
        norm_custom = os.path.abspath(custom_cwd)
        if norm_path == norm_custom or norm_path.startswith(norm_custom + os.sep):
            return custom_cwd

    folders = window.folders()
    if folders:
        for folder in folders:
            norm_folder = os.path.abspath(folder)
            if norm_path == norm_folder or norm_path.startswith(norm_folder + os.sep):
                return folder

    if os.path.isdir(norm_path):
        return norm_path
    return os.path.dirname(norm_path)


class AgentThread(threading.Thread):
    """
    Background thread to run the asyncio Claude Agent.
    """
    def __init__(self, cwd, on_message, cli_path=None, anthropic_config=None, add_dirs=None):
        super().__init__()
        self.cwd = cwd
        self.on_message = on_message
        self.cli_path = cli_path
        self.anthropic_config = anthropic_config or {}
        self.add_dirs = add_dirs or []
        self.loop = None
        self.agent = None
        self.input_queue = None
        self._pending_inputs = []
        self._input_lock = threading.Lock()
        self.running = True
        self.daemon = True

    def run(self):
        """Run the asyncio loop."""
        try:
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            self.input_queue = asyncio.Queue()
            # A prompt can be submitted immediately after the Chat View is
            # created, before this background thread has finished starting.
            with self._input_lock:
                for text in self._pending_inputs:
                    self.input_queue.put_nowait(text)
                self._pending_inputs.clear()
            self.loop.run_until_complete(self._agent_loop())
        finally:
            if self.loop:
                # Drain pending callbacks and async generators so subprocess
                # transports are closed while the loop is still alive, preventing
                try:
                    self.loop.run_until_complete(self.loop.shutdown_asyncgens())
                except Exception:
                    pass
                self.loop.close()

    async def _agent_loop(self):
        """Main async loop for the agent."""
        options = AgentOptions(
            cwd=self.cwd,
            add_dirs=self.add_dirs,
            cli_path=self.cli_path,
            model=self.anthropic_config.get("model"),
            can_use_tool=getattr(self, 'agent_options_callback', None),
            plan_mode=self.anthropic_config.get("plan_mode", False),
            allowed_tools=self.anthropic_config.get("allowed_tools"),
            disallowed_tools=self.anthropic_config.get("disallowed_tools"),
            approve_mode=self.anthropic_config.get("approve_mode"),
            session_id=self.anthropic_config.get("session_id"),
            extra_env=self.anthropic_config.get("env"),
            debug_agent_message=self.anthropic_config.get("debug_agent_message", False),
            enable_file_checkpoint=(
                self.anthropic_config.get("agent_provider", "claude") == "claude"
                and self.anthropic_config.get("enable_file_checkpoint", True)
            ),
            think_level=self.anthropic_config.get("think_level"),
            sandbox_mode=self.anthropic_config.get("sandbox_mode"),
        )

        agent_provider = self.anthropic_config.get("agent_provider", "claude")
        if agent_provider == "codex":
            AgentClass = CodexAgent
        elif agent_provider == "pi":
            AgentClass = PiAgent
        elif agent_provider == "opencode":
            AgentClass = OpenCodeAgent
        elif agent_provider == "antigravity":
            AgentClass = AntigravityAgent
        else:
            AgentClass = ClaudeCodeAgent

        agent = AgentClass(options)
        self.agent = agent
        try:
            await agent.connect()

            # Create tasks for reading inputs and handling agent messages
            input_task = asyncio.create_task(self._process_inputs())
            receive_task = asyncio.create_task(self._receive_messages())

            # Wait until we are stopped
            while self.running:
                await asyncio.sleep(0.1)

            # Cleanup
            input_task.cancel()
            receive_task.cancel()
            try:
                await input_task
                await receive_task
            except asyncio.CancelledError:
                pass

        except Exception as e:
            LOG.error(f"Agent error: {e}")
            error_msg = str(e)
            sublime.set_timeout(lambda: self.on_message(("error", error_msg)), 0)
        finally:
            try:
                await agent.disconnect()
            except Exception as e:
                LOG.error(f"Failed to disconnect agent: {e}")

    async def _process_inputs(self):
        """Read from input queue and send to agent."""
        while self.running:
            text = await self.input_queue.get()
            if text:
                try:
                    await self.agent.send_message(text)
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    # A failed prompt must not terminate the only consumer of
                    # input_queue, otherwise every later prompt is enqueued
                    # successfully but is never delivered to the agent.
                    LOG.error(
                        "Agent input failed: provider=%s error=%s",
                        self.anthropic_config.get("agent_provider", "claude"),
                        error,
                        exc_info=True,
                    )

    async def _steer(self, text, proceed_plan=False):
        """Send steering message to agent."""
        if self.agent:
            await self.agent.steer(text, proceed_plan=proceed_plan)

    def steer(self, text, proceed_plan=False):
        """Proxy steer call through the loop."""
        if self.loop and self.running:
            self.loop.call_soon_threadsafe(
                lambda: asyncio.create_task(self._steer(text, proceed_plan=proceed_plan))
            )

    def rewind(
        self,
        user_message_id: str,
        on_done: callable = None,
        restore_files: bool = True,
    ) -> None:
        """Run the rewind sequence on the live agent loop.

        on_done(new_session_id) is called on the Sublime main thread when complete.
        on_done(None) is called if rewind is not supported or fails.
        """
        if not self.loop or not self.running or not self.agent:
            if on_done:
                sublime.set_timeout(lambda: on_done(None), 0)
            return

        async def _run():
            new_session_id = None
            if hasattr(self.agent, "rewind"):
                try:
                    if restore_files:
                        new_session_id = await self.agent.rewind(user_message_id)
                    else:
                        new_session_id = await self.agent.rewind(
                            user_message_id, restore_files=False
                        )
                except Exception as e:
                    error_msg = str(e)
                    LOG.error(f"[rewind] agent.rewind failed: {error_msg}")
                    sublime.set_timeout(
                        lambda: self.on_message(("error", f"Rewind failed: {error_msg}")), 0
                    )
            if on_done:
                sublime.set_timeout(lambda: on_done(new_session_id), 0)

        self.loop.call_soon_threadsafe(lambda: asyncio.create_task(_run()))

    @property
    def session_id(self):
        """Get the session id of the current running agent."""
        if self.agent:
            sid = getattr(self.agent, "_session_id", None) or getattr(self.agent, "thread_id", None)
            if sid:
                return sid
        return self.anthropic_config.get("session_id")

    async def _receive_messages(self):
        """Read messages from agent and callback."""
        async for message in self.agent.receive_messages():
            if not self.running:
                break

            # Dispatch to main thread
            sublime.set_timeout(lambda m=message: self.on_message(m), 0)

    async def _reset_agent(self):
        """Clear conversation context while keeping the agent thread running."""
        try:
            if isinstance(self.agent, OpenCodeAgent):
                # OpenCode can create a new server-side session while keeping
                # the HTTP/SSE connection and message receiver alive.
                await self.agent.new_session()
                LOG.info("OpenCode agent switched to a fresh session")
            elif isinstance(self.agent, AntigravityAgent):
                self.agent.new_session()
                LOG.info("Antigravity agent switched to a fresh session")
            else:
                # Other providers reset by replacing their live connection.
                if hasattr(self.agent, "new_session"):
                    self.agent.new_session()
                await self.agent.disconnect()
                LOG.info("Agent disconnected for reset")
                await self.agent.connect()
                LOG.info("Agent reconnected with fresh session")

            # Notify UI that reset is complete
            sublime.set_timeout(
                lambda: self.on_message(("reset_complete", "Session reset successfully")), 0
            )
        except Exception as e:
            error_msg = str(e)
            LOG.error(f"Error resetting agent: {error_msg}")
            sublime.set_timeout(
                lambda: self.on_message(("error", f"Failed to reset session: {error_msg}")), 0
            )

    async def _send_permission_response(self, request_id, response_data, is_extension_ui=False):
        """Internal async method to send a permission response."""
        if isinstance(self.agent, (CodexAgent, OpenCodeAgent)):
            # Server-backed agents route through their approval handlers.
            await self.agent.send_approval_response(request_id, response_data)
        elif isinstance(self.agent, AntigravityAgent):
            if hasattr(self.agent, "send_approval_response"):
                await self.agent.send_approval_response(request_id, response_data)
        elif isinstance(self.agent, PiAgent) or is_extension_ui:
            # Pi agent only supports extension_ui_request/response protocol
            # (no control_request/response). Also used for explicit extension UI responses.
            if is_extension_ui:
                # Already in extension_ui_response shape (confirmed/cancelled/value)
                pi_response_data = response_data
            else:
                # Convert allow/deny behavior to extension_ui_response shape
                behavior = response_data.get("behavior", "deny")
                if behavior == "allow":
                    pi_response_data = {"confirmed": True}
                else:
                    pi_response_data = {"cancelled": True}
            response = {
                "type": "extension_ui_response",
                "id": request_id,
                **pi_response_data
            }
            try:
                await self.agent._write_json(response)
            except Exception as e:
                LOG.error(f"Failed to send extension ui response: {e}")
        else:
            # Claude agent: send control_response JSON
            response = {
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "request_id": request_id,
                    "response": response_data
                }
            }
            try:
                await self.agent._write_json(response)
            except Exception as e:
                LOG.error(f"Failed to send permission response: {e}")

    def send_permission_response(self, request_id, response_data, is_extension_ui=False):
        """Schedule a permission response to be sent."""
        if self.loop and self.agent:
            asyncio.run_coroutine_threadsafe(
                self._send_permission_response(request_id, response_data, is_extension_ui),
                self.loop
            )

    def send(self, text):
        """Queue input to be sent."""
        LOG.debug(f"Send to agent msg: {text}")
        with self._input_lock:
            if not self.loop or not self.input_queue:
                self._pending_inputs.append(text)
                return
            loop = self.loop
            input_queue = self.input_queue
        loop.call_soon_threadsafe(input_queue.put_nowait, text)

    def stop(self):
        """Signal the agent thread to stop without blocking the caller."""
        self.running = False

        # Wake the event loop immediately instead of waiting for its polling
        # interval. The agent loop's finally block performs the actual cleanup.
        if self.loop and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(lambda: None)

    def reset(self):
        """Reset the agent session by disconnecting and reconnecting."""
        if self.loop and self.agent:
            # Schedule the reset in the agent's event loop
            asyncio.run_coroutine_threadsafe(self._reset_agent(), self.loop)

    def update_config(self, **kwargs):
        """Update the agent configuration dynamically."""
        self.anthropic_config.update(kwargs)
        if not self.agent:
            return

        if "plan_mode" in kwargs:
            plan_mode = kwargs["plan_mode"]
            if isinstance(self.agent, CodexAgent):
                self.agent.plan_mode = plan_mode
                LOG.info(f"Updated Codex plan_mode to: {plan_mode}")
            elif isinstance(self.agent, OpenCodeAgent):
                asyncio.run_coroutine_threadsafe(
                    self.agent.set_plan_mode(plan_mode),
                    self.loop
                )
                LOG.info(f"Updated OpenCode plan_mode to: {plan_mode}")
            elif isinstance(self.agent, PiAgent):
                asyncio.run_coroutine_threadsafe(
                    self.agent.set_plan_mode(plan_mode),
                    self.loop
                )
                LOG.info(f"Updated Pi plan_mode to: {plan_mode}")
            elif isinstance(self.agent, ClaudeCodeAgent):
                # Map boolean plan_mode to CLI permission mode
                # If plan_mode is True, use 'plan'
                # If plan_mode is False, use 'default'
                mode = "plan" if plan_mode else "default"
                asyncio.run_coroutine_threadsafe(
                    self.agent.set_permission_mode(mode),
                    self.loop
                )
                LOG.info(f"Updated Claude plan_mode to: {plan_mode} (perm: {mode})")
            elif isinstance(self.agent, AntigravityAgent):
                self.agent.set_plan_mode(plan_mode)
                LOG.info(f"Updated Antigravity plan_mode to: {plan_mode}")

        if "model" in kwargs:
            model = kwargs["model"]
            if isinstance(self.agent, CodexAgent):
                self.agent.set_model(model)
                LOG.info(f"Updated Codex model to: {model}")
            elif isinstance(self.agent, OpenCodeAgent):
                self.agent.set_model(model)
                LOG.info(f"Updated OpenCode model to: {model}")
            elif isinstance(self.agent, ClaudeCodeAgent):
                asyncio.run_coroutine_threadsafe(
                    self.agent.set_model(model),
                    self.loop
                )
                LOG.info(f"Updated Claude model to: {model}")
            elif isinstance(self.agent, PiAgent):
                asyncio.run_coroutine_threadsafe(
                    self.agent.set_model(model),
                    self.loop
                )
                LOG.info(f"Updated Pi model to: {model}")
            elif isinstance(self.agent, AntigravityAgent):
                self.agent.set_model(model)
                LOG.info(f"Updated Antigravity model to: {model}")

        if "think_level" in kwargs:
            think_level = kwargs["think_level"]
            if isinstance(self.agent, CodexAgent):
                self.agent.set_think_level(think_level)
                LOG.info(f"Updated Codex think_level to: {think_level}")
            elif isinstance(self.agent, ClaudeCodeAgent):
                asyncio.run_coroutine_threadsafe(
                    self.agent.set_think_level(think_level),
                    self.loop
                )
                LOG.info(f"Updated Claude think_level to: {think_level}")
            elif isinstance(self.agent, AntigravityAgent):
                self.agent.set_think_level(think_level)
                LOG.info(f"Updated Antigravity think_level to: {think_level}")
            elif hasattr(self.agent, "set_think_level"):
                res = self.agent.set_think_level(think_level)
                if asyncio.iscoroutine(res):
                    asyncio.run_coroutine_threadsafe(res, self.loop)
                LOG.info(f"Updated think_level to: {think_level}")


class InputPromptMarker:
    """
    Renders the ❯ prompt as an inline phantom at the start of the input line,
    keeping the marker out of the buffer text so the editable region starts at
    column 0.
    """
    HTML = (
        "<body id='chatview-input-marker' style='margin:0;padding:0'>"
        "<span style='color:var(--foreground);font-size:0.95em;padding-right:0em'>❯</span>"
        "</body>"
    )

    def __init__(self, view):
        self.view = view
        self.phantom_set = sublime.PhantomSet(view, "chatview_input_marker")

    def update(self):
        """Pin the marker at the input line start."""
        start = input_editable_start(self.view)
        if start > self.view.size():
            # Input line not created yet (fresh view before term_chat_input_prompt)
            return
        phantom = sublime.Phantom(
            sublime.Region(start, start),
            self.HTML,
            sublime.LAYOUT_INLINE,
        )
        self.phantom_set.update([phantom])

    def clear(self):
        self.phantom_set.update([])


class ModelPanel:
    """
    Displays the current model name as a phantom above the prompt area.
    """
    def __init__(self, view, window):
        self.view = view
        self.window = window
        self.phantom_set = sublime.PhantomSet(view, "chatview_model")
        self.status_hint = StatusHint()

    def _on_navigate(self, href):
        """Handle actions from links in the model panel."""
        view_id = self.view.id() if self.view else None
        if self.view and self.view.is_valid():
            self.window.focus_view(self.view)
        if href == "set_agent":
            self.window.run_command("term_chat_set_agent", {"view_id": view_id})
        elif href == "set_model":
            self.window.run_command("term_chat_set_model", {"view_id": view_id})
        elif href == "toggle_plan":
            self.window.run_command("term_chat_toggle_plan_mode", {"view_id": view_id})
        elif href == "stop_conversation":
            self.window.run_command("term_chat_interrupt", {"confirm": True, "view_id": view_id})
        elif href == "switch_thread":
            self.window.run_command("term_chat_switch_thread")

    def set_running(self, running):
        """Show the stop hint only while the agent is processing a turn."""
        if self.status_hint.visible == running:
            return
        self.status_hint.set_visible(running)
        self.update()
        chat_threads.update_window_model_phantoms(self.window)

    def set_stopping(self, stopping, text=None):
        """Update the stop label while the agent processes an interrupt."""
        if self.status_hint.visible and self.status_hint.set_stopping(stopping, text):
            self.update()

    def update(self):
        """Update the model phantom display."""
        session = chatview_sessions.get(self.view.id()) if self.view else None
        plan_mode_value = chat_threads.get_setting_for_session(
            self.window, session, CHAT_PLAN_MODE, PlanMode.FAST.value
        )
        try:
            plan_mode = PlanMode(plan_mode_value)
        except ValueError:
            plan_mode = PlanMode.FAST

        input_start = get_input_start(self.view)
        region = sublime.Region(input_start, input_start)

        agent_provider = chat_threads.get_setting_for_session(
            self.window, session, CHAT_AGENT, "claude"
        )
        model = (
            chat_threads.get_setting_for_session(
                self.window, session, f"chatview_model_{agent_provider}"
            )
            or "default"
        )
        # Keep the display key in sync
        chat_threads.set_setting_for_session(self.window, session, CHAT_MODEL, model)

        display_model = format_model_display_name(agent_provider, model)

        display_plan_mode = plan_mode.value
        plan_tag_html = (
            f'<a href="toggle_plan" class="model-tag">'
            f'<span class="label">PlanMode:</span>'
            f'<span class="value">{display_plan_mode}</span></a>'
        )

        # Check for other active sessions in the same window
        win_id = self.window.id() if self.window else None
        other_sessions = [
            s for s in chatview_sessions.values()
            if s.window and s.window.id() == win_id
            and s.chat_view and s.chat_view.id() != self.view.id()
        ]
        task_tag_html = ""
        if other_sessions:
            task_tag_html = (
                f'<span class="model-divider">│</span>'
                f'<a href="switch_thread" class="model-tag">'
                f'<span class="label">Chats</span>'
                f'<span class="thread-count">+{len(other_sessions)}</span></a>'
            )

        stop_hint_html = self.status_hint.render()

        agent_tag = (
            f'<a href="set_agent" class="model-tag">'
            f'<span class="icon">✨</span>'
            f'<span class="value">{agent_provider}</span></a>'
        )
        model_tag = (
            f'<a href="set_model" class="model-tag">'
            f'<span class="label">Model:</span>'
            f'<span class="value">{html.escape(display_model)}</span></a>'
        )

        tags = [agent_tag, model_tag, plan_tag_html]
        buttons_html = "&nbsp;".join(tags)
        if task_tag_html:
            buttons_html += task_tag_html

        panel_html = f"""
        <body id="chatview-model" style="margin: 0; padding: 0;">
            <style>
                .model-row {{
                    padding: 2px 0 6px 0;
                    margin: 0;
                    border-bottom: 1px solid color(var(--foreground) alpha(0.06));
                }}
                .model-divider {{
                    display: inline-block;
                    color: color(var(--foreground) alpha(0.22));
                    padding-left: 4px;
                    padding-right: 1px;
                    font-size: 0.85em;
                }}
                .model-tag {{
                    display: inline-block;
                    color: var(--accent);
                    background-color: color(var(--accent) alpha(0.08));
                    border: 1px solid color(var(--accent) alpha(0.15));
                    border-radius: 3px;
                    padding: 2px 2px;
                    font-size: 0.9em;
                    text-decoration: none;
                }}
                .stop-hint {{
                    color: var(--accent);
                    display: inline-block;
                    text-decoration: none;
                    margin-left: 9px;
                    padding: 2px 2px;
                    font-size: 1.1em;
                    line-height: 1.2;
                }}
                .icon {{
                    padding-right: 4px;
                }}
                .label {{
                    opacity: 0.7;
                    padding-right: 2px;
                }}
                .value {{
                    font-weight: bold;
                }}
                .thread-count {{
                    color: var(--foreground);
                    padding-left: 2px;
                }}
            </style>
            <div class="model-row">
                {buttons_html}{stop_hint_html}
            </div>
        </body>
        """

        phantom = sublime.Phantom(
            region,
            panel_html,
            sublime.LAYOUT_BLOCK,
            self._on_navigate
        )
        self.phantom_set.update([phantom])

    def clear(self):
        """Clear the model phantom."""
        self.phantom_set.update([])


class PermissionPanel:
    """
    Displays permission request phantoms for tool authorization.
    """
    def __init__(self, view, window, on_action):
        """
        :param view: Sublime View object.
        :param window: Sublime Window object.
        :param on_action: Callback function(request_id, action) for handling user actions.
        """
        self.view = view
        self.window = window
        self.on_action = on_action
        self.phantom_sets = {}  # Map of request_id -> PhantomSet
        self.diff_data = {}  # Map of request_id -> (old_text, new_text, name)

    @property
    def is_visible(self):
        """True if any permission phantom is currently showing."""
        return bool(self.phantom_sets)

    def show(self, request_id, tool_name, input_data, approve_mode=None):
        """Show a permission phantom for a tool request."""
        input_start = get_input_start(self.view)
        region = sublime.Region(input_start - 1, input_start)

        phantom_set = sublime.PhantomSet(self.view, f"permission_{request_id}")
        self.phantom_sets[request_id] = phantom_set

        def on_navigate(action):
            self._handle_navigate(request_id, action)

        # Prepare display content based on tool type
        display_content = self._prepare_display_content(request_id, tool_name, input_data)
        has_diff = request_id in self.diff_data

        html = self._build_html(request_id, tool_name, display_content, has_diff, approve_mode)
        phantom_set.update([sublime.Phantom(region, html, sublime.LAYOUT_BLOCK, on_navigate)])

        # Scroll to bottom to show request
        self.view.show(self.view.size())

    @staticmethod
    def _html_escape(text):
        """Escape HTML special characters in text."""
        return (text
                .replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
                .replace('"', "&quot;"))

    def _focus_plan_if_exists(self, request_id, plan_path=None):
        """Focus an existing plan view for this request and return True if found."""
        for v in self.window.views():
            if v.settings().get("chatview_plan_request_id") == request_id or (plan_path and v.file_name() == plan_path):
                self.window.focus_view(v)
                return True
        return False

    def _open_plan(self, request_id, plan, name, background=False):
        """Open a new plan view for this request."""
        active_view = self.window.active_view()

        plan_view = self.window.new_file()
        plan_view.set_name(name)
        plan_view.settings().set("chatview_plan_request_id", request_id)
        plan_view.run_command("append", {"characters": plan})
        plan_view.set_syntax_file("Packages/Markdown/Markdown.sublime-syntax")
        plan_view.set_scratch(True)

        if background and active_view:
            self.window.focus_view(active_view)

    def _prepare_display_content(self, request_id, tool_name, input_data):
        """Prepare the display content for a permission request."""
        if tool_name == "Edit":
            old_text = input_data.get("old_string", "")
            new_text = input_data.get("new_string", "")
            file_path = input_data.get("file_path", "unknown")
            name = os.path.basename(file_path)
            self.diff_data[request_id] = (old_text, new_text, name)
            return f'📄 <a href="show_diff" class="file-link">{self._html_escape(name)}</a>'

        elif tool_name in ("ExitPlanMode", "CodexImplementPlan", "ImplementPlan", "AntigravityImplementPlan"):
            plan = input_data.get("plan", "")
            plan_path = input_data.get("plan_path", "")
            summary = input_data.get("summary", "")
            first_line = summary or (plan.split("\n")[0] if plan else "Implementation Plan")
            self.diff_data[request_id] = (plan_path, plan, "Implementation Plan")

            # Automatically open the plan in a new view in the background
            def _open():
                if plan_path and os.path.isfile(plan_path):
                    active_view = self.window.active_view()
                    self.window.open_file(plan_path)
                    if active_view:
                        self.window.focus_view(active_view)
                elif plan:
                    self._open_plan(request_id, plan, "Implementation Plan", background=True)

            sublime.set_timeout(_open, 0)

            return (
                f'📄 <a href="show_plan" class="file-link">plan</a>\n\n'
                f'{self._html_escape(first_line)}'
            )

        elif tool_name == "Write":
            file_path = input_data.get("file_path", "")
            new_text = input_data.get("content", "")
            old_text = ""
            if file_path and os.path.exists(file_path):
                try:
                    with open(file_path, 'r', encoding='utf-8') as f:
                        old_text = f.read()
                except Exception as e:
                    LOG.error(f"Failed to read file for diff: {e}")
            name = os.path.basename(file_path) if file_path else "new_file"
            self.diff_data[request_id] = (old_text, new_text, name)
            return f'📄 <a href="show_diff" class="file-link">{self._html_escape(name)}</a>'
        elif tool_name in ("command_execution", "Bash", "bash"):
            command = input_data.get("command", "")
            cwd = input_data.get("cwd", "")
            display = self._html_escape(command)
            if cwd:
                display += f'\n<span style="opacity:0.6">cwd: {self._html_escape(cwd)}</span>'
            return display

        elif tool_name == "fileChange":
            processed_diff = input_data.get("processed_diff")
            if not processed_diff:
                return f"<b>{tool_name}</b> (no changes)"

            old_text = processed_diff.get("old_text", "")
            new_text = processed_diff.get("new_text", "")
            display_name = processed_diff.get("display_name", "file")
            self.diff_data[request_id] = (old_text, new_text, display_name)

            files = processed_diff.get("files", [])
            count = processed_diff.get("count", 1)
            summary = f'📄 <a href="show_diff" class="file-link">{self._html_escape(display_name)}</a>'
            if count > 1:
                limit = 5
                details = "<br>".join([f"&nbsp;&nbsp;- {self._html_escape(f)}" for f in files[:limit]])
                if len(files) > limit:
                    details += f"<br>&nbsp;&nbsp;- ... and {len(files) - limit} more"
                return f"{summary}<br>{details}"
            return summary

        else:
            # Format input data line by line
            display_lines = []
            for k, v in input_data.items():
                if isinstance(v, str):
                    display_lines.append(f"{self._html_escape(k)}: {self._html_escape(v)}")
            return "\n".join(display_lines)

    def _build_html(self, request_id, tool_name, display_content, has_diff, approve_mode=None):
        """Build the HTML for the permission phantom."""
        allow_chat_btn = ""
        if approve_mode in (ApproveMode.DEFAULT.value, ApproveMode.ALLOW_EDIT.value):
            allow_chat_btn = '<a href="allow_chat" class="btn btn-chat">Allow this chat</a>'

        allow_btn_text = "Implement the Plan" if tool_name in ("ExitPlanMode", "CodexImplementPlan", "ImplementPlan", "AntigravityImplementPlan") else "Allow"

        return f"""
        <body id="permission-{request_id}">
            <style>
                .permission-box {{
                    background-color: color(var(--background) blend(var(--foreground) 92%));
                    padding: 10px 10px 15px 10px;
                    border: 1px solid var(--accent);
                    border-radius: 4px;
                    margin: 10px 0;
                }}
                .header {{
                    font-weight: bold;
                    color: var(--accent);
                    margin-bottom: 5px;
                }}
                .content {{
                    font-family: var(--font-mono);
                    font-size: 0.9em;
                    white-space: pre-wrap;
                    margin-bottom: 20px;
                }}
                .file-link {{
                    text-decoration: none;
                    color: var(--accent);
                    font-weight: bold;
                    font-size: 1.1em;
                    background-color: color(var(--background) blend(var(--foreground) 85%));
                    padding: 2px 6px;
                    border-radius: 3px;
                }}
                .actions {{
                    display: block;
                    margin-top: 15px;
                    margin-bottom: 5px;
                }}
                .btn {{
                    display: inline-block;
                    text-decoration: none;
                    padding: 4px 6px;
                    border-radius: 3px;
                    font-weight: bold;
                }}
                .btn-allow {{
                    background-color: var(--greenish);
                    color: var(--background);
                }}
                .btn-deny {{
                    background-color: var(--redish);
                    color: var(--background);
                    margin-left: 4px;
                }}
                .btn-chat {{
                    background-color: color(var(--background) blend(var(--foreground) 75%));
                    color: var(--foreground);
                    margin-left: 10px;
                    border: 1px solid color(var(--foreground) alpha(0.2));
                }}
                .btn-diff {{
                    background-color: var(--accent);
                    color: var(--background);
                    margin-left: 4px;
                }}
                .btn-settings {{
                    display: inline-block;
                    color: var(--foreground);
                    font-size: 1.2em;
                    margin-left: 15px;
                    text-decoration: none;
                    padding: 4px 0px 4px 6px;
                }}
            </style>
            <div class="permission-box">
                <div class="header">Tool Permission: {tool_name}</div>
                <div class="content">{display_content}</div>
                <div class="actions">
                    <a href="allow" class="btn btn-allow">{allow_btn_text}</a>
                    <a href="deny" class="btn btn-deny">Deny</a>
                    {allow_chat_btn}
                    <a href="set_approve_mode" class="btn-settings" title="Configure approval behavior">⚙</a>
                </div>
            </div>
        </body>
        """

    def _handle_navigate(self, request_id, action):
        """Handle navigation actions from the phantom."""
        if action == "show_diff":
            if request_id in self.diff_data:
                old_text, new_text, name = self.diff_data[request_id]
                plugin.show_diff(self.window, old_text, new_text, name)
            return
        elif action == "show_plan":
            if request_id in self.diff_data:
                plan_path, plan, name = self.diff_data[request_id]
                if plan_path and os.path.isfile(plan_path):
                    self.window.open_file(plan_path)
                    return
                if not self._focus_plan_if_exists(request_id, plan_path=plan_path):
                    self._open_plan(request_id, plan, name)
            return
        elif action == "set_approve_mode":
            view_id = self.view.id() if self.view else None
            if self.view and self.view.is_valid():
                self.window.focus_view(self.view)
            self.window.run_command("term_chat_set_approve_mode", {"view_id": view_id})
            return

        # For allow/deny actions, delegate to the callback
        self.on_action(request_id, action)

    def clear(self, request_id):
        """Remove a permission phantom."""
        if request_id in self.phantom_sets:
            self.phantom_sets[request_id].update([])
            del self.phantom_sets[request_id]
        if request_id in self.diff_data:
            del self.diff_data[request_id]

    def clear_all(self):
        """Remove all permission phantoms."""
        for phantom_set in self.phantom_sets.values():
            phantom_set.update([])
        self.phantom_sets.clear()
        self.diff_data.clear()


class SelectPanel:
    """
    A generic UI component for showing a Sublime Quick Panel.
    Supports both single and multi-select modes.
    """
    def __init__(self, window, items, on_done, placeholder="", multi_select=False):
        """
        :param window: Sublime Window object.
        :param items: List of (label, description) tuples.
        :param on_done: Callback function(indices or None).
        :param placeholder: Text to show in the input.
        :param multi_select: Boolean, if True allows selecting multiple items.
        """
        self.window = window
        self.items = items
        self.on_done = on_done
        self.placeholder = placeholder
        self.multi_select = multi_select
        self.selected_indices = set()

    def show(self):
        """Show the quick panel."""
        display_items = []

        if self.multi_select:
            # Add Done option for multi-select
            display_items.append(sublime.QuickPanelItem("Done", "Finish selection", kind=sublime.KIND_ID_AMBIGUOUS))
            for i, (label, desc) in enumerate(self.items):
                prefix = "✅ " if i in self.selected_indices else "⬜ "
                display_items.append(sublime.QuickPanelItem(prefix + label, desc))
        else:
            # Single select items
            for label, desc in self.items:
                display_items.append(sublime.QuickPanelItem(label, desc))

        # Show panel
        flags = sublime.KEEP_OPEN_ON_FOCUS_LOST if self.multi_select else 0
        self.window.show_quick_panel(
            display_items,
            self._handle_done,
            flags=flags,
            placeholder=self.placeholder
        )

    def _handle_done(self, index):
        """Internal callback for the quick panel."""
        if index == -1:
            # User cancelled (Esc)
            self.on_done(None)
            return

        if self.multi_select:
            # Handle Done option (index 0)
            if index == 0:
                self.on_done(list(self.selected_indices))
                return

            # Toggle selection (adjust index for "Done" item)
            real_index = index - 1
            if real_index in self.selected_indices:
                self.selected_indices.remove(real_index)
            else:
                self.selected_indices.add(real_index)

            # Re-show panel to allow more selections
            sublime.set_timeout(self.show, 0)
        else:
            # Single select - Submit immediately
            self.on_done([index])


class AskUserQuestionHandler:
    """
    Handles the AskUserQuestion tool using SelectPanel.
    """
    def __init__(self, session, request_id, input_data):
        self.session = session
        self.request_id = request_id
        self.input_data = input_data

    def run(self):
        """Start the question flow."""
        questions = self.input_data.get("questions", [])
        if not questions:
            self._cleanup()
            return

        # Currently only handling the first question as per original implementation
        question_data = questions[0]
        options = question_data.get("options", [])
        items = [(opt.get("label", ""), opt.get("description", "")) for opt in options]
        multi_select = question_data.get("multiSelect", False)
        question_text = question_data.get("question", "")

        def on_done(indices):
            if indices is None:
                # User cancelled (Esc) - Deny permission
                self.session.send_permission_response(self.request_id, {
                    "behavior": "deny",
                    "message": "User cancelled selection"
                })
            else:
                # Submit selections
                self._submit(indices, question_data)
            self._cleanup()

        SelectPanel(
            self.session.window,
            items,
            on_done,
            placeholder=question_text,
            multi_select=multi_select
        ).show()

    def _submit(self, indices, question_data):
        """Submit the selected options back to the agent."""
        options = question_data.get("options", [])
        selected_labels = [options[i]["label"] for i in indices if i < len(options)]

        answers = {}
        if selected_labels:
            # Use 'id' if present (e.g. for Codex), otherwise fallback to the question text (e.g. for Claude)
            question_key = question_data.get("id", question_data.get("question", ""))
            multi_select = question_data.get("multiSelect", False)
            if multi_select:
                answers[question_key] = selected_labels
            else:
                answers[question_key] = selected_labels[0]

        # Update the input_data with answers
        updated_input = self.input_data.copy()
        updated_input["answers"] = answers

        self.session.send_permission_response(self.request_id, {
            "behavior": "allow",
            "updatedInput": updated_input
        })

    def _cleanup(self):
        """Remove the request from the session's pending list."""
        if self.request_id in self.session.permission_requests:
            del self.session.permission_requests[self.request_id]


class ChatSession:
    """
    Manages the state and UI for a single ChatView session.
    """
    def __init__(self, window, view, cwd, add_dirs=None, session_id=None, role=SessionRole.PRIMARY):
        self.window = window
        self.chat_view = view
        if isinstance(role, str):
            try:
                role = SessionRole(role)
            except ValueError:
                role = SessionRole.PRIMARY
        self.role = role
        if self.chat_view:
            self.chat_view.settings().set(CHAT_THREAD_LABEL, self.role.value)
        self.current_resp_start = None
        self.cwd = cwd
        self.add_dirs = add_dirs or []
        self.table_phantoms = TablePhantomManager(self.chat_view)
        self.response_phantoms = ResponsePhantomManager(
            self.chat_view,
            max_width_getter=self._get_current_view_width,
            on_navigate_link=self._handle_response_link,
            default_raw_mode_getter=self.is_response_preview_default_raw,
            show_toolbar_getter=self.is_preview_toolbar_enabled,
            table_manager=self.table_phantoms,
        )
        self._reset_markdown_formatter()
        self.loading_animation = LoadingAnimation(self.chat_view)

        self.notice_phantom = NoticePhantom(
            self.chat_view,
            lambda: get_input_start(self.chat_view),
        )
        self.token_usage = None
        self.token_summary_phantom = TokenSummaryPhantom(
            self.chat_view,
            lambda: get_input_start(self.chat_view),
        )
        self.model_phantom = ModelPanel(self.chat_view, self.window)
        self.input_marker = InputPromptMarker(self.chat_view)
        if self.chat_view.settings().has(CHAT_INPUT_START):
            # Reconnect case: input line already exists, pin the marker now
            self.input_marker.update()
        self.rewind_confirm_panel = RewindConfirmPanel(self.chat_view)
        self.permission_panel = PermissionPanel(
            self.chat_view, self.window, self._handle_permission_decision
        )
        self.history = []
        self.history_index = 0
        self.history_stash = ""
        self.permission_requests = {} # Map of request_id -> (tool_name, input_data)
        self.available_models = []  # Will be populated from control_response
        self.prompt_regions = [] # List of (Region, uuid, phantom_index) for submitted prompts
        self.prompt_button_phantoms = [] # List of PhantomSet, parallel to prompt_regions
        self.session_allow_all = False
        self.pending_response_separator = False
        # Only persist session_id and show post-turn phantoms after the first user message
        self.has_sent_message = False

        # End-of-turn file changes artifact (records edit diffs, renders file list)
        self.artifact = FileChangesArtifact(self.chat_view, self.window, get_input_start)

        self.implement_plan_phantoms = sublime.PhantomSet(self.chat_view, "implement_plan")
        self.implement_plan_buttons = [] # List of (region, phantom) tuples

        self.agent_thread = None

        settings = sublime.load_settings(f"{PACKAGE_NAME}.sublime-settings")
        self.available_agents = get_available_agents(settings)

        if not self.available_agents:
            self.chat_view.run_command("term_chat_output_append", {
                "text": f"\n\n⚠️ Error: No agent CLI found.\nPlease install Claude Code, Codex, Pi, OpenCode, or Antigravity; alternatively configure its command or OpenCode server URL in {PACKAGE_NAME} settings.\n\n"
            })
            self.window.run_command("term_chat_install_agent")
            return

        # Determine agent provider early
        agent_provider = self.get_setting(CHAT_AGENT, settings.get("agent_provider", "claude"))

        if agent_provider not in self.available_agents:
            agent_provider = self.available_agents[0]
        self.set_setting(CHAT_AGENT, agent_provider)

        self.message_processor = BaseChatMessageProcessor.for_provider(agent_provider)(self)

        # Load cli_path from settings (provider-specific only, no fallback to avoid mixing CLIs)
        cli_path = settings.get(f"{agent_provider}_command")
        if not cli_path:
            cli_path = None  # Let the agent class find its own CLI

        # Use provider-specific model key so switching agents won't carry over incompatible models
        model = self.get_setting(f"chatview_model_{agent_provider}") or None
        think_level = self.get_setting(f"chatview_think_level_{agent_provider}") or None
        plan_mode_val = self.get_setting(CHAT_PLAN_MODE, PlanMode.FAST.value)
        approve_mode_val = self.get_setting(CHAT_APPROVE_MODE, ApproveMode.ALLOW_EDIT.value)

        # Persist initial settings on view so Task sessions remain isolated
        if self.chat_view:
            self.chat_view.settings().set(CHAT_PLAN_MODE, plan_mode_val)
            self.chat_view.settings().set(CHAT_APPROVE_MODE, approve_mode_val)
            if model:
                self.chat_view.settings().set(f"chatview_model_{agent_provider}", model)
            if think_level:
                self.chat_view.settings().set(f"chatview_think_level_{agent_provider}", think_level)

        disallowed_tools = self._get_disallowed_tools(settings)

        anthropic_config = {
            "model": model,
            "think_level": think_level,
            "plan_mode": plan_mode_val == PlanMode.PLANNING.value,
            "allowed_tools": settings.get("allowed_tools"),
            "disallowed_tools": disallowed_tools,
            "agent_provider": agent_provider,
            "approve_mode": approve_mode_val,
            "session_id": session_id,
            "env": settings.get("env", {}),
            "debug_agent_message": settings.get("debug_agent_message", False),
            "enable_file_checkpoint": settings.get("enable_file_checkpoint", True),
            "sandbox_mode": self._get_sandbox_mode(settings, agent_provider),
        }

        # Initialize background agent thread
        self.agent_thread = AgentThread(
            cwd,
            self._handle_agent_message,
            cli_path=cli_path,
            anthropic_config=anthropic_config,
            add_dirs=self.add_dirs
        )
        self.agent_thread.start()

    def get_setting(self, key, default=None):
        """Read setting for this session (view settings first, then window settings)."""
        return chat_threads.get_setting_for_session(self.window, self, key, default)

    def set_setting(self, key, value):
        """Write setting for this session (updates window settings only if primary)."""
        chat_threads.set_setting_for_session(self.window, self, key, value)

    def on_available_models_updated(self):
        """Called when available models are loaded or updated from the agent."""
        update_agent_model_status(self.window)

    def _reset_markdown_formatter(self):
        self.markdown_formatter = MarkdownFormatter(
            max_width_getter=self._get_current_view_width,
        )

    def is_response_markdown_enabled(self):
        """Return True if full-response Markdown preview rendering is active."""
        if not self.response_phantoms.is_available:
            return False
        settings = sublime.load_settings(f"{PACKAGE_NAME}.sublime-settings")
        return bool(settings.get("enable_markdown_preview", True))

    def is_response_preview_default_raw(self):
        """Return True when completed responses start in raw mode."""
        settings = sublime.load_settings(f"{PACKAGE_NAME}.sublime-settings")
        return resolve_markdown_preview_raw_mode(
            settings.get("markdown_preview_mode", "raw")
        )

    def is_preview_toolbar_enabled(self):
        """Return True when top response toggles use the full switch toolbar."""
        settings = sublime.load_settings(f"{PACKAGE_NAME}.sublime-settings")
        return bool(settings.get("show_preview_toolbar", False))

    def _should_format_tables(self):
        """Format tables unless preview is enabled with destructive 'bordered' style."""
        if not self.is_response_markdown_enabled():
            return True
        return self.markdown_formatter._get_table_style() != "bordered"

    def mark_response_start(self, pos):
        """Record the start offset of the active agent response body."""
        if self.current_resp_start is None and self.is_response_markdown_enabled():
            self.current_resp_start = pos

    def finalize_response_render(self):
        """Register the completed agent response for Markdown preview or raw toggle."""
        resp_start = self.current_resp_start
        self.current_resp_start = None
        if resp_start is None or not self.is_response_markdown_enabled():
            return
        if not self.chat_view:
            return
        fmt = self.markdown_formatter
        if fmt.remaining_text or fmt.table_buffer:
            format_tables = self._should_format_tables()
            tail = fmt.format("", flush=True, format_tables=format_tables)
            tail_tables = fmt.take_html_tables() if format_tables else []
            if tail:
                self.chat_view.run_command(
                    "term_chat_output_append",
                    {"text": tail, "html_tables": tail_tables, "scroll": False},
                )
        region = self.response_phantoms.resolve_region(
            resp_start, get_input_start(self.chat_view, 0) - 1
        )
        if region is None:
            return
        md_text = self.chat_view.substr(region)
        if not md_text or not md_text.strip():
            return
        follow = _should_autoscroll(self.chat_view)
        self.response_phantoms.add(region, md_text)
        if follow and not self.is_response_preview_default_raw():
            # Fold clamps y upward; clear CHAT_LAST_Y so follow-up appends stay
            # attached, then scroll once after async phantom layout finishes.
            self.chat_view.settings().erase(CHAT_LAST_Y)

            def _scroll_bottom(v=self.chat_view):
                if v and v.is_valid() and v.settings().get(CHAT_AUTOSCROLL, True):
                    v.show(v.size())
                    v.settings().set(CHAT_LAST_Y, v.viewport_position()[1])

            sublime.set_timeout(_scroll_bottom, 50)

    def _open_file_target(self, abs_path, line, column):
        """Open a resolved file target in the session window."""
        window = self.chat_view.window() if self.chat_view else None
        if not window:
            return
        if line is not None:
            encoded = f"{abs_path}:{line}:{column or 0}"
            window.open_file(encoded, sublime.ENCODED_POSITION)
        else:
            window.open_file(abs_path)

    def _handle_response_link(self, href):
        """Handle clickable links inside rendered response phantoms."""
        if not href:
            return
        target = href[len("toolfile:"):] if href.startswith("toolfile:") else href
        cwd = self.agent_thread.cwd if self.agent_thread else self.cwd
        result = _parse_markdown_file_target(target, cwd)
        if result is None:
            return
        abs_path, line, column = result
        self._open_file_target(abs_path, line, column)

    def _get_current_view_width(self):
        view = self.chat_view
        try:
            wrap_width = view.settings().get("wrap_width", 0)
            if (isinstance(wrap_width, int)
                    and not isinstance(wrap_width, bool)
                    and wrap_width > 0):
                return max(20, wrap_width - 4)

            viewport_width, _ = view.viewport_extent()
            character_width = view.em_width()
            if viewport_width > 0 and character_width > 0:
                return max(
                    20,
                    int(viewport_width / character_width) - 4,
                )
        except Exception:
            pass
        return None

    def append_markdown(self, text, flush=False, is_tool=False):
        """Format and append Markdown content to the chat view."""
        mark_resp_start = False
        if self.pending_response_separator and text:
            self.pending_response_separator = False
            mark_resp_start = True
            clean = text.lstrip("\r\n")
            text = (
                f"{AGENT_SEPARATOR}\n\n{clean}"
                if clean else f"{AGENT_SEPARATOR}\n\n"
            )
        format_tables = self._should_format_tables()
        formatted_text = self.markdown_formatter.format(
            text or "", flush=flush, format_tables=format_tables
        )
        html_tables = (
            self.markdown_formatter.take_html_tables() if format_tables else []
        )
        if formatted_text:
            def _append(
                ft=formatted_text,
                ht=html_tables,
                it=is_tool,
                ms=mark_resp_start,
            ):
                self.chat_view.run_command(
                    "term_chat_output_append",
                    {
                        "text": ft,
                        "html_tables": ht,
                        "is_tool": it,
                        "mark_resp_start": ms,
                    },
                )

            sublime.set_timeout(_append, 0)

    @staticmethod
    def get_view_session_id(view):
        return view.settings().get(CHAT_SESSION_ID)

    def set_view_session_id(self, view, session_id):
        """Persist session_id only if the user has sent message."""
        if not self.has_sent_message:
            return
        view.settings().set(CHAT_SESSION_ID, session_id)

    def sync_pi_approve_mode(self, mode):
        """Sends a phantom command to pi agent to sync approve mode."""
        if self.agent_thread and self.agent_thread.agent and self.agent_thread.agent.is_connected:
            if isinstance(self.message_processor, PiMessageProcessor):
                import uuid
                message = {
                    "type": "prompt",
                    "message": f"/termchat-setting approve_mode={mode}",
                    "id": str(uuid.uuid4())
                }
                if hasattr(self.agent_thread.agent, "_write_json"):
                    import asyncio
                    asyncio.run_coroutine_threadsafe(
                        self.agent_thread.agent._write_json(message),
                        self.agent_thread.loop
                    )

    def _get_disallowed_tools(self, settings):
        """Returns a list of disallowed tools based on settings."""
        disallowed_tools = settings.get("disallowed_tools", [])
        if settings.get("disable_ask_user", False):
            if "AskUserQuestion" not in disallowed_tools:
                disallowed_tools = disallowed_tools + ["AskUserQuestion"]
        return disallowed_tools

    def _get_sandbox_mode(self, settings, agent_provider):
        """Determine sandbox_mode preference for the given provider."""
        sandbox_mode = self.get_setting(f"chatview_sandbox_mode_{agent_provider}")
        if sandbox_mode is None:
            sandbox_mode = self.get_setting("chatview_sandbox_mode")
        if sandbox_mode is None:
            sandbox_mode = settings.get("sandbox_mode", True)
        return sandbox_mode

    def show_permission_phantom(self, request_id, tool_name, input_data):
        """Show a phantom asking for permission."""
        if tool_name == "AskUserQuestion":
            self.handle_ask_user_question(request_id, input_data)
            return

        if self.session_allow_all:
            self._auto_approve(request_id, input_data)
            return

        approve_mode = self.get_setting(CHAT_APPROVE_MODE, ApproveMode.ALLOW_EDIT.value)

        always_confirm_tools = ("ExitPlanMode",)
        if tool_name in always_confirm_tools:
            self.permission_panel.show(request_id, tool_name, input_data, approve_mode=approve_mode)
            return

        if approve_mode == ApproveMode.ACCEPT_ALL.value:
            self._auto_approve(request_id, input_data)
            return

        if approve_mode == ApproveMode.ALLOW_EDIT.value:
            if not self.message_processor.is_risky_tool(tool_name):
                self._auto_approve(request_id, input_data)
                return

        self.permission_panel.show(request_id, tool_name, input_data, approve_mode=approve_mode)
        chat_threads.update_window_model_phantoms(self.window)

    def _auto_approve(self, request_id, input_data):
        """Auto-approve a permission request without showing a phantom."""
        if request_id in self.permission_requests:
            response_data = {
                "behavior": "allow",
                "updatedInput": input_data
            }
            self.send_permission_response(request_id, response_data)
            del self.permission_requests[request_id]

    def handle_ask_user_question(self, request_id, input_data):
        """Handle AskUserQuestion tool using Quick Panel."""
        handler = AskUserQuestionHandler(self, request_id, input_data)
        handler.run()

    def clear_permission_phantom(self, request_id):
        """Remove the permission phantom."""
        self.permission_panel.clear(request_id)
        chat_threads.update_window_model_phantoms(self.window)

    def _handle_permission_decision(self, request_id, action):
        """Handle allow/deny decision from PermissionPanel."""
        LOG.info(f"Permission decision: {action} for request {request_id}")

        if request_id in self.permission_requests:
            tool_name, input_data = self.permission_requests[request_id]
            view_id = self.chat_view.id() if self.chat_view else None

            if tool_name in ("CodexImplementPlan", "ImplementPlan", "AntigravityImplementPlan"):
                if action == "allow":
                    self.window.run_command("term_chat_implement_plan", {"view_id": view_id})
                self.clear_permission_phantom(request_id)
                del self.permission_requests[request_id]
                return

            if tool_name == "ExitPlanMode":
                # Claude CLI's ExitPlanMode is a real control_request that needs a response
                if action == "allow":
                    self.send_permission_response(request_id, {
                        "behavior": "allow",
                        "updatedInput": input_data
                    })
                    # Force UI out of plan mode so subsequent turns use fast mode
                    self.window.run_command(
                        "term_chat_toggle_plan_mode",
                        {"mode": "fast", "view_id": view_id}
                    )
                else:
                    self.send_permission_response(request_id, {
                        "behavior": "deny",
                        "message": "User chose to stay in plan mode"
                    })
                self.clear_permission_phantom(request_id)
                del self.permission_requests[request_id]
                return

            if tool_name == "termchat_tool_permission":
                if action in ("allow", "allow_chat"):
                    response_data = {"confirmed": True}
                else:
                    response_data = {"cancelled": True}
                self.send_permission_response(request_id, response_data, is_extension_ui=True)
                self.clear_permission_phantom(request_id)
                del self.permission_requests[request_id]
                return

            if tool_name.startswith("extension_ui_"):
                is_confirm = tool_name == "extension_ui_confirm"
                if action in ("allow", "allow_chat"):
                    response_data = {"confirmed": True} if is_confirm else {"value": "Allow"}
                else:
                    response_data = {"cancelled": True}
                self.send_permission_response(request_id, response_data, is_extension_ui=True)
                self.clear_permission_phantom(request_id)
                del self.permission_requests[request_id]
                return

            if action == "allow":
                response_data = {
                    "behavior": "allow",
                    "updatedInput": input_data
                }
            elif action == "allow_chat":
                self.session_allow_all = True
                response_data = {
                    "behavior": "allow",
                    "updatedInput": input_data
                }
            else:
                response_data = {
                    "behavior": "deny",
                    "message": "User denied permission via UI"
                }

            self.send_permission_response(request_id, response_data)

            # Cleanup
            self.clear_permission_phantom(request_id)
            del self.permission_requests[request_id]

    def send_permission_response(self, request_id, response_data, is_extension_ui=False):
        """Send a control response back to the agent via agent_thread."""
        if self.agent_thread:
            self.agent_thread.send_permission_response(request_id, response_data, is_extension_ui)

    def _handle_agent_message(self, message):
        """Handle messages received from the agent thread."""
        self.message_processor.handle_message(message)

    def set_token_usage(self, usage: dict):
        """Record token metrics; if currently idle, display phantom."""
        self.token_usage = usage
        if self.has_sent_message and not self.loading_animation.is_loading:
            sublime.set_timeout(lambda: self.token_summary_phantom.show(usage), 0)

    def start_loading(self, text=None):
        """Start the loading animation."""
        def start():
            self.token_summary_phantom.clear()
            self.loading_animation.start(self.loading_region, text)
            self.model_phantom.set_running(True)

        sublime.set_timeout(start, 0)

    def stop_loading(self):
        def stop():
            quick_popup_manager.finish(self.chat_view.id())
            self.loading_animation.stop()
            self.model_phantom.set_running(False)
            if self.has_sent_message and self.token_usage:
                self.token_summary_phantom.show(self.token_usage)

        sublime.set_timeout(stop, 0)

    def loading_region(self):
        """Get the region where the loading animation should be displayed."""
        input_start = get_input_start(self.chat_view)
        return sublime.Region(input_start-1, input_start)

    def stop(self):
        quick_popup_manager.close(self.chat_view.id())
        self.loading_animation.stop()
        self.notice_phantom.clear()
        self.token_summary_phantom.clear()
        self.current_resp_start = None
        self.response_phantoms.clear()
        self.model_phantom.set_running(False)
        self.model_phantom.clear()
        self.input_marker.clear()
        self.rewind_confirm_panel.clear()
        self.permission_panel.clear_all()
        self.implement_plan_phantoms.update([])
        if self.agent_thread:
            self.agent_thread.stop()

    def show_implement_plan_button(self, plan_text="", tool_name="CodexImplementPlan", plan_path=None, summary=""):
        """Show a phantom button to trigger plan implementation via PermissionPanel."""
        request_id = f"codex_plan_{id(self)}"
        input_data = {"plan": plan_text}
        if plan_path:
            input_data["plan_path"] = plan_path
        if summary:
            input_data["summary"] = summary
        self.permission_requests[request_id] = (tool_name, input_data)
        self.permission_panel.show(request_id, tool_name, input_data)

    @property
    def plan_mode(self):
        val = self.get_setting(CHAT_PLAN_MODE, PlanMode.FAST.value)
        try:
            return PlanMode(val)
        except ValueError:
            return PlanMode.FAST

    @plan_mode.setter
    def plan_mode(self, value):
        if isinstance(value, PlanMode):
            self.set_setting(CHAT_PLAN_MODE, value.value)
        else:
            self.set_setting(CHAT_PLAN_MODE, value)

    def send_input(self, user_input, region=None):
        """Start animation and send to agent."""
        self.rewind_confirm_panel.clear()
        self.token_summary_phantom.clear()
        self.finalize_response_render()
        if not self.agent_thread:
            self.chat_view.run_command("term_chat_output_append",
                {"text": f"\n\n⚠️ Error: No agent CLI found.\n\n"})
            self.stop_loading()
            return

        if region:
            self.add_prompt_highlight(region)
        self.message_processor._plan_text = ""
        self.has_sent_message = True
        s_id = self.agent_thread.session_id
        if s_id:
            self.chat_view.settings().set(CHAT_SESSION_ID, s_id)
        self.pending_response_separator = True
        self._reset_markdown_formatter()
        self.agent_thread.send(user_input)

    def steer(self, text, proceed_plan=False):
        """Send steering message to agent."""
        self.token_summary_phantom.clear()
        self.finalize_response_render()
        if self.agent_thread:
            self.has_sent_message = True
            self.pending_response_separator = True
            self._reset_markdown_formatter()
            self.agent_thread.steer(text, proceed_plan=proceed_plan)

    def record_file_change(self, abs_path, rel_path, diff_text):
        """Record an edit diff so the file is listed in the end-of-turn artifact."""
        extra_env = self.agent_thread.anthropic_config.get("env") if self.agent_thread else None
        self.artifact.record(abs_path, rel_path, diff_text, extra_env=extra_env)

    def record_plan_artifact(self, abs_path, name, summary="", content="", can_execute=True, icon=None):
        """Record a plan or user artifact so it is listed in the end-of-turn artifact."""
        self.artifact.record_plan(abs_path, name, summary, content, can_execute=can_execute, icon=icon)

    def show_file_changes_artifact(self):
        """Append the collapsed file changes artifact for the finished turn."""
        self.finalize_response_render()
        self.artifact.show()
        if self.has_sent_message and self.token_usage:
            self.token_summary_phantom.show(self.token_usage)

    def is_artifact_execute_at(self, point):
        """True if point is on an artifact [Execute] button."""
        return self.artifact.is_execute_at(point)

    def is_artifact_plan_at(self, point):
        """True if point is on an artifact plan line."""
        return self.artifact.is_plan_at(point)

    def open_artifact_diff_at(self, point):
        """If point is on an artifact (file name or plan), open its view or execute. Returns True if handled."""
        return self.artifact.open_artifact_at(point)

    def add_prompt_highlight(self, region, user_message_uuid=None):
        """Add a gutter highlight and an end-of-line rewind button for a submitted prompt."""
        region_index = len(self.prompt_regions)
        phantom_index = len(self.prompt_button_phantoms)
        self.prompt_regions.append((region, user_message_uuid, phantom_index))
        phantom_set = sublime.PhantomSet(self.chat_view, f"chatview_rewind_btn_{region_index}")
        self.prompt_button_phantoms.append(phantom_set)
        self._redraw_prompt_highlights()
        self._draw_prompt_button(region_index, active=bool(user_message_uuid))

    def update_last_prompt_uuid(self, uuid):
        """Attach the echoed user message UUID to the most recent prompt region."""
        if not self.prompt_regions:
            return
        region_index = len(self.prompt_regions) - 1
        region, _, phantom_index = self.prompt_regions[region_index]
        self.prompt_regions[region_index] = (region, uuid, phantom_index)
        # Activate the button now that we have a uuid
        self._draw_prompt_button(region_index, active=True)

    def _draw_prompt_button(self, region_index, active):
        """Draw (or redraw) the end-of-line rewind button phantom for prompt at region_index."""
        region, _uuid, phantom_index = self.prompt_regions[region_index]
        if phantom_index >= len(self.prompt_button_phantoms):
            return
        phantom_set = self.prompt_button_phantoms[phantom_index]

        # Anchor at the end of the last line of the user's text.
        # region.end() may point past the user's text if the view grew after
        # submit (next prompt appended), so clamp to the line boundary.
        last_char = max(region.begin(), region.end() - 1)
        end_point = self.chat_view.line(last_char).end()
        anchor = sublime.Region(end_point, end_point)

        if active:
            html = (
                "<body style='margin:0;padding:0'>"
                "<a href='rewind' title='Rewind conversation to this point' "
                "style='color:var(--orangish);text-decoration:none;"
                "font-size:0.85em;opacity:0.7;padding:2px 10px;"
                "display:inline-block;'>↩&nbsp;</a>"
                "</body>"
            )
            def on_navigate(href, idx=region_index, anchor_point=end_point):
                if href != "rewind":
                    return
                if self.rewind_confirm_panel.visible:
                    self.rewind_confirm_panel.clear()
                    return
                r, *_ = self.prompt_regions[idx]
                _, y = self.chat_view.text_to_layout(anchor_point)
                visual_start = self.chat_view.layout_to_text((0.0, y))
                popup_point = min(anchor_point, visual_start + 2)
                self.show_rewind_confirm(r, idx, location=popup_point)
        else:
            html = (
                "<body style='margin:0;padding:0'>"
                "<span style='color:var(--foreground);"
                "font-size:0.85em;opacity:0.25;padding:2px 10px;"
                "display:inline-block;'>↩&nbsp;</span>"
                "</body>"
            )
            on_navigate = None

        phantom_set.update([sublime.Phantom(
            anchor, html, sublime.LAYOUT_INLINE, on_navigate
        )])

    def refresh_prompt_buttons(self):
        """Redraw end-of-line rewind buttons after resource/preference reload."""
        if not self.chat_view or not self.chat_view.is_valid():
            return
        for i, (_region, uuid, phantom_index) in enumerate(self.prompt_regions):
            if phantom_index < len(self.prompt_button_phantoms):
                self._draw_prompt_button(i, active=bool(uuid))

    def _redraw_prompt_highlights(self):
        """Redraw all gutter dots from prompt_regions."""
        self.chat_view.add_regions(
            PROMPT_HIGHLIGHT_KEY,
            [r for r, *_ in self.prompt_regions],
            PROMPT_HIGHLIGHT_SCOPE,
            PROMPT_HIGHLIGHT_ICON,
            PROMPT_HIGHLIGHT_FLAGS
        )

    def clear_prompt_buttons(self):
        """Remove all rewind button phantoms; keep gutter dots but disable rewind."""
        for phantom_set in self.prompt_button_phantoms:
            phantom_set.update([])
        # Null UUIDs so gutter clicks are blocked
        self.prompt_regions = [(r, None, pi) for r, _, pi in self.prompt_regions]
        self.prompt_button_phantoms = []

    def clear_prompt_highlights(self):
        """Clear all prompt gutter highlights and inline buttons."""
        self.prompt_regions = []
        self.chat_view.erase_regions(PROMPT_HIGHLIGHT_KEY)
        self.clear_prompt_buttons()

    def _support_file_rewind(self):
        """Return True if the active agent can also restore modified workspace files."""
        agent = self.agent_thread.agent if self.agent_thread else None
        return bool(agent and getattr(agent, "support_file_rewind", False))

    def show_rewind_confirm(self, region, prompt_index, location=None):
        """Show the rewind confirmation popup with buttons matching agent capability."""
        def on_confirm(restore_files=False, idx=prompt_index):
            sublime.status_message(f"Rewinding to prompt {idx + 1}...")
            self.rewind_to_prompt(idx, restore_files=restore_files)

        self.rewind_confirm_panel.show(
            region,
            prompt_index,
            on_confirm,
            support_file_rewind=self._support_file_rewind(),
            location=location,
        )

    def rewind_to_prompt(self, prompt_index, restore_files=False):
        """Rewind the session up to prompt_index and restart the agent on the target."""
        if prompt_index < 0 or prompt_index >= len(self.prompt_regions):
            return

        _region, user_message_uuid, *_ = self.prompt_regions[prompt_index]
        session_id = self.agent_thread.session_id if self.agent_thread else None

        if not session_id:
            LOG.warning("[rewind] no active session ID")
            sublime.status_message("Rewind: no active session ID found")
            return

        if not user_message_uuid:
            LOG.warning(f"[rewind] no uuid for prompt {prompt_index}")
            sublime.status_message("Rewind: message UUID not yet available for this prompt")
            return

        self.stop_loading()

        def _on_rewind(new_session_id):
            if new_session_id is None:
                sublime.status_message("Rewind failed: see console for details")
                return
            self._on_rewind_complete(
                new_session_id, prompt_index, restore_files=restore_files
            )

        self.agent_thread.rewind(
            user_message_uuid, on_done=_on_rewind, restore_files=restore_files
        )

    def _on_rewind_complete(self, new_session_id, prompt_index, restore_files=False):
        """Called on main thread after rewind completes; restarts agent on session."""
        region, _uuid, phantom_index = self.prompt_regions[prompt_index]
        cut_point = region.begin() - len(PROMPT_PREFIX)

        # Clear button phantoms for trimmed prompts
        for phantom_set in self.prompt_button_phantoms[phantom_index:]:
            phantom_set.update([])
        self.prompt_regions = self.prompt_regions[:prompt_index]
        self.prompt_button_phantoms = self.prompt_button_phantoms[:phantom_index]
        self._redraw_prompt_highlights()

        self.artifact.truncate(cut_point)
        self.current_resp_start = None
        self.response_phantoms.truncate(cut_point)
        self.token_summary_phantom.clear()


        rewind_text = self.chat_view.substr(region)

        self.session_allow_all = False
        self.has_sent_message = True
        self.chat_view.settings().set(CHAT_SESSION_ID, new_session_id)

        if cut_point >= 0:
            self.chat_view.run_command("term_chat_rewind_truncate", {"cut_point": cut_point, "rewind_text": rewind_text})
        else:
            self.chat_view.run_command("term_chat_input_prompt", {"text": rewind_text})

        self.chat_view.run_command(
            "term_chat_output_append",
            {"text": "■ Rewind conversation to earlier checkpoint\n"}
        )

        self.reload_agent(session_id_override=new_session_id, quiet=True)

    def reset_session(self):
        """Reset the chat session by restarting the agent and notifying in UI."""
        if not self.agent_thread:
            return

        # Stop any ongoing loading animation
        self.stop_loading()
        self.token_usage = None
        self.token_summary_phantom.clear()
        self.current_resp_start = None
        self.response_phantoms.clear()
        self.clear_prompt_highlights()
        self.artifact.clear()
        self.session_allow_all = False
        self.has_sent_message = False
        self.chat_view.settings().set(CHAT_SESSION_ID, None)

        # Show reset message in the history
        reset_msg = f"\n\n{PACKAGE_NAME} session reset...\n"
        self.chat_view.run_command("term_chat_output_append", {"text": reset_msg})

        cwd = get_best_dir(self.chat_view)
        if cwd:
            self.chat_view.run_command("term_chat_output_append", {"text": f"cwd: {cwd}\n\n"})

        # Reset the agent (disconnect and reconnect)
        self.agent_thread.reset()

    def switch_agent(self, new_agent_provider):
        """Stop the current agent thread and start a new one with the given provider."""
        self.stop_loading()
        self.token_usage = None
        self.token_summary_phantom.clear()
        self.current_resp_start = None
        self.response_phantoms.clear()
        self.session_allow_all = False
        self.has_sent_message = False
        # Clear stale models and session_id from previous agent
        self.available_models = []
        self.chat_view.settings().set(CHAT_SESSION_ID, None)
        self.clear_prompt_buttons()
        self.artifact.clear()

        if self.agent_thread:
            self.agent_thread.stop()
            self.agent_thread = None

        settings = sublime.load_settings(f"{PACKAGE_NAME}.sublime-settings")
        # Update available agents
        self.available_agents = get_available_agents(settings)
        if new_agent_provider not in self.available_agents:
            self.chat_view.run_command("term_chat_output_append", {"text": f"\n\n⚠️ Error: Agent '{new_agent_provider}' not found on system.\n\n"})
            return

        cli_path = settings.get(f"{new_agent_provider}_command") or None
        model = self.get_setting(f"chatview_model_{new_agent_provider}") or None
        think_level = self.get_setting(f"chatview_think_level_{new_agent_provider}") or None

        disallowed_tools = self._get_disallowed_tools(settings)

        anthropic_config = {
            "model": model,
            "think_level": think_level,
            "plan_mode": self.get_setting(CHAT_PLAN_MODE) == PlanMode.PLANNING.value,
            "allowed_tools": settings.get("allowed_tools"),
            "disallowed_tools": disallowed_tools,
            "agent_provider": new_agent_provider,
            "approve_mode": self.get_setting(CHAT_APPROVE_MODE, ApproveMode.ALLOW_EDIT.value),
            "env": settings.get("env", {}),
            "debug_agent_message": settings.get("debug_agent_message", False),
            "enable_file_checkpoint": settings.get("enable_file_checkpoint", True),
            "sandbox_mode": self._get_sandbox_mode(settings, new_agent_provider),
        }

        self._reset_markdown_formatter()
        self.message_processor = BaseChatMessageProcessor.for_provider(new_agent_provider)(self)

        cwd = get_best_dir(self.chat_view)
        self.agent_thread = AgentThread(
            cwd, self._handle_agent_message, cli_path=cli_path,
            anthropic_config=anthropic_config, add_dirs=self.add_dirs
        )
        self.agent_thread.start()
        LOG.info(f"Switched agent to: {new_agent_provider}")

        switch_msg = f"\n\n[Switched agent to: {new_agent_provider}]\n\n"
        self.chat_view.run_command("term_chat_output_append", {"text": switch_msg})

    def reload_agent(self, plan_mode=None, session_id_override=None, quiet=False):
        """Restart the current agent process, optionally with a new plan mode or resuming session."""
        self.stop_loading()

        # Get current session_id to resume if possible
        if session_id_override is not None:
            old_session_id = session_id_override
        elif self.agent_thread:
            old_session_id = self.agent_thread.session_id
        else:
            old_session_id = None

        current_agent_provider = self.get_setting(CHAT_AGENT, "claude")

        if self.agent_thread:
            self.agent_thread.stop()
            self.agent_thread = None

        settings = sublime.load_settings(f"{PACKAGE_NAME}.sublime-settings")
        # Update available agents
        self.available_agents = get_available_agents(settings)
        if current_agent_provider not in self.available_agents:
            self.chat_view.run_command("term_chat_output_append", {"text": f"\n\n⚠️ Error: Agent '{current_agent_provider}' not found on system.\n\n"})
            return

        cli_path = settings.get(f"{current_agent_provider}_command") or None
        model = self.get_setting(f"chatview_model_{current_agent_provider}") or None
        think_level = self.get_setting(f"chatview_think_level_{current_agent_provider}") or None

        if plan_mode is None:
            plan_mode = self.plan_mode

        disallowed_tools = self._get_disallowed_tools(settings)

        anthropic_config = {
            "model": model,
            "think_level": think_level,
            "plan_mode": plan_mode == PlanMode.PLANNING,
            "allowed_tools": settings.get("allowed_tools"),
            "disallowed_tools": disallowed_tools,
            "agent_provider": current_agent_provider,
            "approve_mode": self.get_setting(CHAT_APPROVE_MODE, ApproveMode.ALLOW_EDIT.value),
            "session_id": old_session_id,
            "env": settings.get("env", {}),
            "debug_agent_message": settings.get("debug_agent_message", False),
            "enable_file_checkpoint": settings.get("enable_file_checkpoint", True),
            "sandbox_mode": self._get_sandbox_mode(settings, current_agent_provider),
        }

        cwd = get_best_dir(self.chat_view)
        self.agent_thread = AgentThread(
            cwd, self._handle_agent_message, cli_path=cli_path,
            anthropic_config=anthropic_config, add_dirs=self.add_dirs
        )
        self.agent_thread.start()
        LOG.info(f"Reconnected agent: {current_agent_provider} (resume: {bool(old_session_id)})")

        if not quiet:
            if old_session_id:
                session_info = self._fetch_session_info(current_agent_provider, old_session_id, cwd)
                self._append_resume_history(current_agent_provider, old_session_id, session_info)
            else:
                self.chat_view.run_command(
                    "term_chat_output_append", {"text": "\n\n[reconnecting agent...]\n\n"}
                )

    def _replay_prompt(self, prompt_text, user_message_uuid=None, scroll=True):
        """Append a previously-submitted prompt with gutter highlight, as if the user had just sent it."""
        text = f"{PROMPT_PREFIX}{prompt_text}\n"
        pos_before = get_input_start(self.chat_view, 0) - 1
        self.chat_view.run_command(
            "term_chat_output_append", {"text": text, "scroll": scroll}
        )
        pos_after = get_input_start(self.chat_view, 0) - 1
        region_start = pos_before + len(PROMPT_PREFIX)
        region_end = pos_after - 1  # exclude trailing \n
        if region_end > region_start:
            self.add_prompt_highlight(
                sublime.Region(region_start, region_end),
                user_message_uuid=user_message_uuid,
            )

    def _fetch_session_info(self, agent, session_id, cwd):
        """Fetch session metadata and recent turns. Returns a unified dict or None.

        Keys: summary (str|None), mtime (float), turns (list).
        """
        settings = sublime.load_settings(f"{PACKAGE_NAME}.sublime-settings")
        history_limit = settings.get("session_history_limit", 1)

        if agent == "codex":
            info = get_codex_session_info(
                session_id,
                cwd,
                history_limit=history_limit,
                cli_path=settings.get("codex_command") or None,
                extra_env=settings.get("env", {}),
            )
            if info:
                return {"summary": info.get("summary"), "mtime": info.get("updated_at", 0),
                        "turns": info.get("turns", [])}
            return None

        if agent == "claude":
            sessions = list_sessions_for_cwd(cwd)
            meta = next((s for s in sessions if s["session_id"] == session_id), None)
            tail = get_claude_session_tail(session_id, cwd, history_limit)
            if meta or tail:
                return {"summary": (meta or {}).get("summary"), "mtime": (meta or {}).get("mtime", 0),
                        "turns": (tail or {}).get("turns", [])}
            return None

        if agent == "pi":
            sessions = list_pi_sessions(cwd)
            meta = next((s for s in sessions if s["session_id"] == session_id), None)
            tail = get_pi_session_tail(session_id, cwd, history_limit)
            if meta or tail:
                return {"summary": (meta or {}).get("summary"), "mtime": (meta or {}).get("mtime", 0),
                        "turns": (tail or {}).get("turns", [])}
            return None

        if agent == "opencode":
            return get_opencode_session_info(
                session_id,
                cwd,
                extra_env=settings.get("env", {}),
                cli_path=settings.get("opencode_command") or None,
                history_limit=history_limit,
            )

        if agent == "antigravity":
            return get_antigravity_session_tail(session_id, cwd, history_limit)

        return None

    def _append_resume_history(self, agent, session_id, session_info):
        """Render resume banner and recent turns to the chat view. Pure display — no I/O."""
        import datetime
        self.chat_view.settings().set(CHAT_AUTOSCROLL, True)
        self.chat_view.settings().erase(CHAT_LAST_Y)

        self.chat_view.run_command(
            "term_chat_output_append",
            {"text": f"\n[Resuming session for {agent}]\n\n", "scroll": False},
        )

        md_enabled = self.is_response_markdown_enabled()
        for turn in (session_info or {}).get("turns", []):
            has_prompt = bool(turn.get("prompt"))
            if has_prompt:
                self._replay_prompt(
                    turn["prompt"],
                    user_message_uuid=turn.get("user_message_id"),
                    scroll=False,
                )
                if turn.get("response"):
                    self.chat_view.run_command(
                        "term_chat_output_append",
                        {"text": f"\n{AGENT_SEPARATOR}\n\n", "scroll": False},
                    )
            if turn.get("response"):
                if md_enabled:
                    resp_start = (
                        get_input_start(self.chat_view, 0) - 3
                        if has_prompt
                        else get_input_start(self.chat_view, 0) - 1
                    )
                formatter = self.markdown_formatter
                formatter.reset()
                format_tables = self._should_format_tables()
                response = formatter.format(
                    turn["response"] + "\n\n\n",
                    flush=True,
                    format_tables=format_tables,
                )
                html_tables = (
                    formatter.take_html_tables() if format_tables else []
                )
                self.chat_view.run_command("term_chat_output_append", {
                    "text": response,
                    "html_tables": html_tables,
                    "scroll": False,
                })
                if md_enabled:
                    region = self.response_phantoms.resolve_region(
                        resp_start, get_input_start(self.chat_view, 0) - 1
                    )
                    if region is not None:
                        md_text = self.chat_view.substr(region)
                        if md_text and md_text.strip():
                            # Keep resumed history unfolded in raw mode so initial
                            # resume avoids heavy mdpopups/fold layout cost.
                            self.response_phantoms.add(
                                region, md_text, raw_mode=True
                            )

        if session_info and session_info.get("mtime"):
            dt = datetime.datetime.fromtimestamp(session_info["mtime"]).strftime("%Y-%m-%d %H:%M")
            self.chat_view.run_command("term_chat_output_append",
                {"text": f"\n■ ResumeConversation ({session_id[:8]} : {dt})\n\n"})
        else:
            self.chat_view.run_command("term_chat_output_append",
                {"text": f"\n■ ResumeConversation ({session_id[:8]})\n\n"})

    def update_plan_mode(self, plan_mode):
        """Update the plan mode for the current session."""
        self.stop_loading()
        # support dynamic plan mode updates
        is_planning = (plan_mode == PlanMode.PLANNING)
        if self.agent_thread:
            self.agent_thread.update_config(plan_mode=is_planning)
        LOG.info(f"Dynamically updated plan mode to: {plan_mode}")


def _create_chat_view_and_session(
    window,
    role=SessionRole.PRIMARY,
    view_name=CHAT_VIEW_NAME,
    initial_msg="",
    send_immediate=False,
    cwd="",
    target_group=None,
):
    """Create a new chat view, initialize its ChatSession, and focus it."""
    chat_view = window.new_file()
    if target_group is not None and 0 <= target_group < window.num_groups():
        window.set_view_index(
            chat_view, target_group, len(window.views_in_group(target_group))
        )

    chat_view.set_name(view_name)
    chat_view.set_scratch(True)
    chat_view.set_syntax_file(f"Packages/{PACKAGE_NAME}/chatview/ChatMD.sublime-syntax")

    chat_view.settings().set("draw_minimap", False)
    chat_view.settings().set("line_numbers", False)
    chat_view.settings().set("word_wrap", True)
    # Needed so the file-changes artifact can be expanded via the gutter
    chat_view.settings().set("fold_buttons", True)
    # Don't draw the NBSP fold terminator appended after the artifact list
    chat_view.settings().set("draw_unicode_white_space", "none")
    chat_view.settings().set("highlight_gutter", False)
    chat_view.settings().set("highlight_line", False)
    chat_view.settings().set(CHAT_VIEW_FLAG, True)
    chat_view.settings().set(CHAT_THREAD_LABEL, role.value)

    shortcut = "Command+Enter" if sublime.platform() == "osx" else "Ctrl+Enter"
    welcome_text = "\nType your message and press %s to send.\n" % shortcut

    chat_view.run_command("append", {"characters": f"Starting {PACKAGE_NAME} agent\n"})

    settings = sublime.load_settings(f"{PACKAGE_NAME}.sublime-settings")
    share_folders = settings.get("share_workspace_folders", False)

    resolved_cwd = cwd or get_best_dir(chat_view)
    add_dirs = get_all_folders(chat_view) if share_folders else []

    if resolved_cwd:
        chat_view.settings().set(CHAT_CWD, resolved_cwd)
        chat_view.run_command("append", {"characters": f"cwd: {resolved_cwd}\n"})

    chat_view.run_command("append", {"characters": welcome_text})

    # Set input start position
    set_input_start(chat_view, chat_view.size())

    # Create and start the ChatSession
    session = ChatSession(window, chat_view, resolved_cwd, add_dirs=add_dirs, role=role)
    chat_threads.register(window, chat_view, session)
    update_agent_model_status(window)

    # Show initial prompt (this will also update the model phantom)
    chat_view.run_command("term_chat_input_prompt", {"text": initial_msg})
    if initial_msg and send_immediate:
        chat_view.run_command("term_chat_send_input")
    window.focus_view(chat_view)
    return chat_view


class TermChatCliCommand(sublime_plugin.WindowCommand):
    """
    A Sublime Text plugin command for calling the Primary ChatView.
    """
    def run(self, initial_msg="", send_immediate=False, cwd=""):
        # Try to find and focus existing primary chat view
        view = chat_threads.find_primary_chat_view(self.window)
        if view is not None:
            self.window.focus_view(view)
            # Reconnect if session was lost (e.g., after a restart)
            if view.id() not in chatview_sessions:
                _reconnect_chat_view(view)
            if initial_msg:
                view.run_command("term_chat_input_prompt", {"text": initial_msg})
                if send_immediate:
                    view.run_command("term_chat_send_input")
            self.window.focus_view(view)
            return

        _create_chat_view_and_session(
            self.window,
            role=SessionRole.PRIMARY,
            view_name=CHAT_VIEW_NAME,
            initial_msg=initial_msg,
            send_immediate=send_immediate,
            cwd=cwd,
        )


class TermChatSplitChatCommand(sublime_plugin.WindowCommand):
    """
    Splits the window and moves the chat view to the left-most group.
    """
    def is_visible(self, group=-1, index=-1):
        try:
            group, index = int(group), int(index)
        except (TypeError, ValueError):
            group, index = -1, -1
        # Called from tab context menu
        if group >= 0 and index >= 0:
            views = self.window.views_in_group(group)
            if index < len(views):
                view = views[index]
                return view.settings().get(CHAT_VIEW_FLAG, False)
            return False
        # Called from command palette
        for view in self.window.views():
            if view.settings().get(CHAT_VIEW_FLAG, False):
                return True
        return False

    def run(self, group=-1, index=-1):
        try:
            group, index = int(group), int(index)
        except (TypeError, ValueError):
            group, index = -1, -1
        chat_view = None
        if group >= 0 and index >= 0:
            views = self.window.views_in_group(group)
            if index < len(views) and is_chat_view(views[index]):
                chat_view = views[index]
        if not chat_view:
            active_view = self.window.active_view()
            if is_chat_view(active_view):
                chat_view = active_view
            else:
                chat_view = chat_threads.find_primary_chat_view(self.window)
        if not chat_view:
            for view in self.window.views():
                if is_chat_view(view):
                    chat_view = view
                    break

        if chat_view:
            self._split_and_move(chat_view)
        else:
            sublime.status_message(f"No active {PACKAGE_NAME} found to split")

    def _split_and_move(self, view):
        window = self.window
        layout = window.get_layout()
        cols = layout.get("cols", [0.0, 1.0])
        
        if len(cols) < 3:
            # It's a single column layout. Let's split it into two columns with equal width.
            window.set_layout({
                "cols": [0.0, 0.5, 1.0],
                "rows": [0.0, 1.0],
                "cells": [[0, 0, 1, 1], [1, 0, 2, 1]]
            })
            
            # Since we just split, all existing views are in group 0.
            # Move all views EXCEPT the chat view to group 1 (right side).
            for v in list(window.views_in_group(0)):
                if v.id() != view.id():
                    window.set_view_index(v, 1, 0)
            
            
        # Ensure the chat view is in the left-most group (group 0)
        window.set_view_index(view, 0, 0)
        # Focus the chat view
        window.focus_group(0)
        window.focus_view(view)


class TermChatSendInputCommand(sublime_plugin.TextCommand):
    """
    Handles the input submission (bound to Ctrl+Enter).
    """
    def run(self, edit):
        window = self.view.window()
        if not window:
            return

        session = chatview_sessions.get(self.view.id())
        if not session:
            sublime.status_message(f"No active {PACKAGE_NAME} session found")
            return

        editable_start = input_editable_start(self.view)
        raw_region = sublime.Region(editable_start, self.view.size())
        user_input = self.view.substr(raw_region).rstrip()

        if not user_input:
            return

        session.finalize_response_render()

        if sublime.platform() == "osx":
            sublime.status_message("Sending... (Cmd+Esc to stop)")
        else:
            sublime.status_message("Sending... (Shift+Esc to stop)")

        self.view.replace(edit, raw_region, user_input)

        # Materialize the phantom marker as text so the transcript keeps the
        # "❯ " prefix (replay and rewind cut_point math rely on it)
        self.view.insert(edit, editable_start, "❯ ")
        input_region = sublime.Region(editable_start + 2, self.view.size())

        # Show input text and next prompt (simulated local echo/confirmation)
        self.view.run_command("term_chat_input_prompt", {"text": ""})

        # Send to session
        session.history.append(user_input)
        session.history_index = len(session.history)
        session.history_stash = ""
        session.send_input(user_input, region=input_region)
        LOG.info(f"User enter prompt {user_input}")


class TermChatHistoryUpCommand(sublime_plugin.TextCommand):
    def run(self, edit):
        session = chatview_sessions.get(self.view.id())
        if not session:
            return

        editable_start = input_editable_start(self.view)

        # History navigation
        if session.history_index == len(session.history):
            # Stash current input
            current_input_region = sublime.Region(editable_start, self.view.size())
            session.history_stash = self.view.substr(current_input_region)

        if session.history_index > 0:
            session.history_index -= 1
            self._replace_input(edit, session.history[session.history_index], editable_start)

    def _replace_input(self, edit, text, start_point):
        region = sublime.Region(start_point, self.view.size())
        self.view.replace(edit, region, text)
        self.view.sel().clear()
        self.view.sel().add(sublime.Region(self.view.size()))
        self.view.show(self.view.size())


class TermChatHistoryDownCommand(sublime_plugin.TextCommand):
    def run(self, edit):
        session = chatview_sessions.get(self.view.id())
        if not session:
            return

        # History navigation
        if session.history_index < len(session.history):
            session.history_index += 1

            text_to_show = ""
            if session.history_index == len(session.history):
                text_to_show = session.history_stash
            else:
                text_to_show = session.history[session.history_index]

            editable_start = input_editable_start(self.view)
            self._replace_input(edit, text_to_show, editable_start)

    def _replace_input(self, edit, text, start_point):
        region = sublime.Region(start_point, self.view.size())
        self.view.replace(edit, region, text)
        self.view.sel().clear()
        self.view.sel().add(sublime.Region(self.view.size()))
        self.view.show(self.view.size())


class TermChatTogglePreviewCommand(sublime_plugin.TextCommand):
    """Toggle Markdown preview/raw mode for the response in viewport or at cursor."""

    def _resolve_cursor_target(self, entries, point, input_start=None):
        """Fallback cursor-based resolution when layout geometry is unavailable."""
        if point is not None:
            if input_start is not None and point >= input_start:
                return (entries[-1][0], False)
            for key, raw_mode, reg in entries:
                line_begin = self.view.line(reg.begin()).begin()
                line_end = self.view.line(reg.end()).end()
                if point <= line_end:
                    if point >= line_begin and raw_mode:
                        is_top = (point - line_begin) <= (line_end - point)
                        return (key, is_top)
                    return (key, True)
        return (entries[-1][0], False)

    def _resolve_visible_cursor_target(self, entries, point, input_start=None):
        """Resolve target when the cursor is visible in the viewport."""
        if point is None:
            return None
        if input_start is not None and point >= input_start:
            return (entries[-1][0], False)
        for key, raw_mode, reg in entries:
            line_begin = self.view.line(reg.begin()).begin()
            line_end = self.view.line(reg.end()).end()
            if line_begin <= point <= line_end:
                is_top = (point - line_begin) <= (line_end - point) if raw_mode else True
                return (key, is_top)
        return None

    def run(self, edit, scope="auto"):
        session = chatview_sessions.get(self.view.id())
        if not session:
            return
        if scope == "all":
            session.response_phantoms.toggle_all()
            return
        entries = session.response_phantoms.active_entries()
        if not entries:
            return
        sel = self.view.sel()
        point = sel[0].begin() if sel else None
        input_start = (
            input_editable_start(self.view)
            if self.view.settings().has(CHAT_INPUT_START)
            else None
        )
        cursor_visible = session.response_phantoms.is_point_in_viewport(point)
        if cursor_visible is None:
            target = self._resolve_cursor_target(entries, point, input_start)
        else:
            target = (
                self._resolve_visible_cursor_target(entries, point, input_start)
                if cursor_visible
                else None
            )
            if target is None:
                target = session.response_phantoms.viewport_target()
        if target is not None:
            session.response_phantoms.toggle_entry(target[0], is_top=target[1])


class ChatViewListener(sublime_plugin.EventListener):
    def __init__(self):
        super().__init__()
        self._reverting_output = False

    def on_load(self, view):
        window = view.window()
        if not window:
            return

        # reconnect restored chat view
        if view.settings().get(CHAT_VIEW_FLAG, False):
            if view.id() not in chatview_sessions:
                sublime.set_timeout(lambda: _reconnect_chat_view(view), 100)
            return

        # redirect non-chat views away from the primary chat group (split layout only)
        settings = sublime.load_settings(f"{PACKAGE_NAME}.sublime-settings")
        if not settings.get("dedicated_chat_pane", True):
            return

        if window.num_groups() <= 1 or window.id() not in window_primary_chat:
            return

        # Ignore widgets like the console or input panels
        if view.settings().get('is_widget'):
            return

        group, _ = window.get_view_index(view)
        if group == -1:
            return

        # Check if the Primary ChatView occupies this group, then redirect to any other group
        for v in window.views_in_group(group):
            if is_primary_chat_view(v):
                for g in range(window.num_groups()):
                    if g != group:
                        window.set_view_index(view, g, 0)
                        window.focus_view(view)
                        break
                break

    def on_activated(self, view):
        if is_chat_view(view) and view.window():
            window_last_active_chat[view.window().id()] = view.id()
        update_agent_model_status(view.window(), view)
        quick_popup_manager.on_view_activated(view)

    def on_close(self, view):
        """
        Cleanup session when a chat view (primary or task) is closed.
        """
        quick_popup_manager.on_view_closed(view)
        view_id = view.id()
        is_chat = (
            view_id in chatview_sessions
            or view.settings().get(CHAT_VIEW_FLAG, False)
            or view.name() == CHAT_VIEW_NAME
        )
        if not is_chat:
            return

        role = view.settings().get(CHAT_THREAD_LABEL, SessionRole.PRIMARY.value)
        session = chat_threads.unregister(view_id)
        if session is not None:
            try:
                session.stop()
            except Exception as e:
                LOG.error(f"Error stopping session for view {view_id}: {e}")

        window = (session.window if session else None) or view.window() or sublime.active_window()
        if window is not None:
            has_remaining_tasks = any(
                is_task_chat_view(v) and v.id() != view_id
                for v in window.views()
            )
            if not has_remaining_tasks:
                window.settings().set(CHAT_THREAD_COUNTER, 0)
            update_agent_model_status(window)
            chat_threads.update_window_model_phantoms(window)
            LOG.info(f"Exit {role} ChatView CLI for window {window.id()} (view {view_id})")
        LOG.info(f"ChatView closed (role={role}, view={view_id})")

    def on_modified(self, view):
        if (self._reverting_output
                or not is_chat_view(view)
                or not view.settings().has(CHAT_INPUT_START)):
            return

        command, args, _ = view.command_history(0)
        if not command or command.startswith("term_chat"):
            return

        sel = view.sel()
        if not sel:
            return

        editable_start = input_editable_start(view)
        chars = (args or {}).get("characters") if command == "insert" else None

        # Check whether the modification occurred in the output area
        in_output = (
            (sel[0].end() - len(chars) < editable_start)
            if chars and len(sel) == 1
            else any(r.begin() < editable_start for r in sel)
        )
        if not in_output:
            return

        self._reverting_output = True
        try:
            view.run_command("soft_undo")
        finally:
            self._reverting_output = False

        if chars and chars not in ("\n", "\r\n"):
            sublime.set_timeout(
                lambda: self._redirect_cursor(view, "insert", {"characters": chars}), 0
            )
        else:
            self._redirect_cursor(view)

    def _redirect_cursor(self, view, command_name=None, args=None):
        """Helper to move cursor to the end of the view and optionally replay a command."""
        if not view.sel():
            view.sel().add(sublime.Region(view.size()))
        view.run_command("move_to", {"to": "eof", "extend": False})
        view.show(view.size())
        if command_name:
            view.run_command(command_name, args or {})

    def on_text_command(self, view, command_name, args):
        """Intercept text commands to protect content before prompt area."""
        # Double-click in a diff view → open the actual file
        abs_path = view.settings().get(DIFF_VIEW_PATH_KEY)
        if (abs_path and command_name == "drag_select" and args
                and args.get("by") == "words"
                and not args.get("extend", False)
                and not args.get("additive", False)):
            point = args.get("event", {}).get("x"), args.get("event", {}).get("y")
            click_point = (
                view.window_to_text((point[0], point[1]))
                if point[0] is not None and point[1] is not None
                else None
            )
            if click_point is not None:
                if diff_view_click(view, abs_path, click_point):
                    return ("noop", {})

        # Only monitor ChatView chat views
        if not is_chat_view(view):
            return None

        # Double-click on a tool call file line → open the file instead of selecting the word
        # Also handles artifact file name lines → open the recorded diff view or plan
        # Single-click on an artifact [Execute] button → execute immediately
        if (command_name == "drag_select" and args
                and not args.get("extend", False)
                and not args.get("additive", False)):
            is_word_select = (args.get("by") == "words")
            window = view.window()
            session = chatview_sessions.get(view.id())
            if window and session:
                point = args.get("event", {}).get("x"), args.get("event", {}).get("y")
                click_point = (
                    view.window_to_text((point[0], point[1]))
                    if point[0] is not None and point[1] is not None
                    else None
                )
                if click_point is not None:
                    if session.is_artifact_execute_at(click_point):
                        if session.open_artifact_diff_at(click_point):
                            return ("noop", {})
                    elif is_word_select:
                        line_text = view.substr(view.line(click_point))
                        if session.message_processor.open_tool_file(
                                line_text, window, view=view, point=click_point):
                            return ("noop", {})
                        if session.message_processor.open_local_file_link(
                                line_text, window, view, click_point):
                            return ("noop", {})
                        if session.open_artifact_diff_at(click_point):
                            return ("noop", {})

        editable_start = input_editable_start(view)
        return self._guard_buffer_command(view, command_name, args, editable_start)

    def _guard_buffer_command(self, view, command_name, args, editable_start):
        """Intercept buffer editing commands to guard output area and manage input behavior."""
        # Output area protection: cursor/selection is in the transcript / agent output
        if any(sel.begin() < editable_start for sel in view.sel()):
            delete_commands = (
                "left_delete", "right_delete", "delete_word", "delete_word_backward",
                "delete_to_mark", "run_macro_file", "cut",
                "undo", "soft_undo", "redo", "soft_redo",
            )
            if command_name in delete_commands:
                return ("noop", {})

            mod_commands = (
                "insert", "paste", "insert_characters", "insert_snippet",
                "append", "yank", "paste_and_indent", "clipboard_history_paste",
            )
            if command_name in mod_commands:
                cmd_args = dict(args) if args else {}
                if command_name == "insert" and cmd_args.get("characters") in ("\n", "\r\n"):
                    return ("move_to", {"to": "eof", "extend": False})
                # Move cursor synchronously so the command runs once at EOF
                end = view.size()
                view.sel().clear()
                view.sel().add(sublime.Region(end))
                view.show(end)
                return None

            return None

        # Input area constraints: cursor is within the prompt area
        if command_name == "move" and args and args.get("by") == "lines":
            # History navigation on line boundaries (top line Up / bottom line Down)
            # Suppressed in Vintagecommand mode so k/j can navigate
            if (not view.settings().get("command_mode", False)
                    and not view.is_auto_complete_visible()
                    and len(view.sel()) > 0):
                sel = view.sel()[0]
                if sel.empty():
                    is_up = not args.get("forward", True)
                    if is_up:
                        row_sel, _ = view.rowcol(sel.begin())
                        row_start, _ = view.rowcol(editable_start)
                        if row_sel == row_start:
                            return ("term_chat_history_up", {})
                    else:
                        row_sel, _ = view.rowcol(sel.end())
                        row_last, _ = view.rowcol(view.size())
                        if row_sel == row_last:
                            return ("term_chat_history_down", {})

        if command_name in ("left_delete", "delete_word_backward"):
            for sel in view.sel():
                if sel.empty() and sel.begin() == editable_start:
                    return ("noop", {})

        return None

    def _get_editable_start(self, view):
        """Returns editable_start index if view is Chat View or Quick Message input panel, else None."""
        if view.settings().get(CHAT_VIEW_FLAG, False):
            return input_editable_start(view)
        if view.settings().get(CHAT_QUICK_PROMPT_FLAG, False):
            return 0
        return None

    def on_query_completions(self, view, prefix, locations):
        """
        Provide filename and directory completions when typing '@' in the prompt area.
        Delegates to AutoComplete for path-segmented completions.
        """
        editable_start = self._get_editable_start(view)
        if editable_start is None:
            return None

        return AutoComplete.generate_completions(
            view=view,
            locations=locations,
            editable_start=editable_start,
            chat_view_flag=CHAT_VIEW_FLAG,
            chat_workspace_key=CHAT_WORKSPACE
        )

    def on_hover(self, view, point, hover_zone):
        """Show rewind confirm phantom when hovering over a prompt gutter dot."""
        if not view.settings().get(CHAT_VIEW_FLAG, False):
            return
        if hover_zone != sublime.HOVER_GUTTER:
            return
        session = chatview_sessions.get(view.id())
        if not session:
            return

        row, _ = view.rowcol(point)
        for i, (region, uuid, _) in enumerate(session.prompt_regions):
            start_row, _ = view.rowcol(region.begin())
            end_row, _ = view.rowcol(region.end())
            if start_row <= row <= end_row:
                if not uuid:
                    return
                if session.rewind_confirm_panel.visible:
                    return
                session.show_rewind_confirm(region, i)
                return

    def on_modified_async(self, view):
        """
        Trigger autocompletion immediately when '@' or a directory '/' is typed.
        """
        editable_start = self._get_editable_start(view)
        if editable_start is None:
            return

        sel = view.sel()
        if not sel:
            return

        pos = sel[0].begin()
        if pos <= 0:
            return

        if pos < editable_start:
            return

        last_char = view.substr(pos - 1)
        if last_char == '@':
            # Run auto_complete command
            view.run_command("auto_complete", {
                "disable_auto_insert": True,
                "api_completions_only": True,
                "next_completion_if_showing": False
            })
        elif last_char == '/':
            # Check for segmented path directory cascade trigger
            AutoComplete.check_cascade_trigger(view, editable_start)


class TermChatRewindTruncateCommand(sublime_plugin.TextCommand):
    """
    Erase everything from cut_point to end of the view, then set up a
    fresh prompt area. rewind_text, when provided, is placed in the prompt
    area (the original user input at the rewind point); otherwise the current
    in-progress input is preserved.
    """
    def run(self, edit, cut_point, rewind_text=None):
        if rewind_text is None:
            # Preserve whatever the user has typed in the current input area.
            editable_start = input_editable_start(self.view)
            rewind_text = self.view.substr(sublime.Region(editable_start, self.view.size())).strip()

        if cut_point < self.view.size():
            self.view.erase(edit, sublime.Region(cut_point, self.view.size()))

        # Two newlines: input start points at the second one, which precedes
        # the input line. It must exist before set_input_start anchors on it.
        self.view.insert(edit, self.view.size(), "\n\n")
        set_input_start(self.view, self.view.size() - 1)

        session = chatview_sessions.get(self.view.id())
        if session:
            session.model_phantom.update()

        if rewind_text:
            self.view.insert(edit, self.view.size(), rewind_text)
        end = self.view.size()
        self.view.sel().clear()
        self.view.sel().add(sublime.Region(end))
        self.view.show(end)

        if session:
            session.input_marker.update()


def _should_autoscroll(view):
    """Return True when streaming or finalized output should follow the bottom."""
    _, y = view.viewport_position()
    settings = view.settings()
    last_y = settings.get(CHAT_LAST_Y)
    autoscroll = settings.get(CHAT_AUTOSCROLL, True)

    # 1. Upward motion detection: user actively scrolling up disengages follow.
    # A small threshold (~3px) filters layout jitter.
    scroll_up_threshold = 3.0
    if last_y is not None and (y < last_y - scroll_up_threshold):
        settings.set(CHAT_AUTOSCROLL, False)
        return False

    # 2. If detached, re-engage only when user scrolls back to the bottom.
    if not autoscroll and view.visible_region().end() >= view.size():
        settings.set(CHAT_AUTOSCROLL, True)
        return True

    return autoscroll


class TermChatOutputAppendCommand(sublime_plugin.TextCommand):

    def _should_follow(self):
        """Determine if streaming output should auto-scroll the viewport."""
        return _should_autoscroll(self.view)

    def _update_scroll(self, follow):
        """Update viewport position and track y coordinate for direction sensing."""
        if follow:
            self.view.show(self.view.size())
            sublime.set_timeout(
                lambda: self.view.settings().set(
                    CHAT_LAST_Y, self.view.viewport_position()[1]
                ),
                0,
            )
        else:
            _, y = self.view.viewport_position()
            self.view.settings().set(CHAT_LAST_Y, y)

    def run(
        self,
        edit,
        text,
        html_tables=None,
        is_tool=False,
        mark_resp_start=False,
        scroll=True,
    ):
        follow = self._should_follow() if scroll else False

        insert_at = get_input_start(self.view, 0) - 1
        inserted = self.view.insert(edit, insert_at, text)
        # The anchor region shifts with the insert; re-set to keep the
        # settings value in sync (and re-anchor if the anchor was missing).
        set_input_start(self.view, insert_at + inserted + 1)
        session = chatview_sessions.get(self.view.id())
        if mark_resp_start and session:
            sep_idx = text.find(AGENT_SEPARATOR)
            start_pos = (
                insert_at + sep_idx + len(AGENT_SEPARATOR)
                if sep_idx >= 0
                else insert_at
            )
            session.mark_response_start(start_pos)
        if html_tables and session:
            for table in html_tables:
                start = insert_at + table["start"]
                end = insert_at + table["end"]
                session.table_phantoms.add(
                    sublime.Region(start, end), table["html"])

        settings = sublime.load_settings(f"{PACKAGE_NAME}.sublime-settings")
        diff_folds = extract_diff_fold_ranges(
            text,
            settings.get("diff_fold_limit", 200),
            preview_lines=settings.get("diff_preview_lines", 5),
        )
        for start, end in diff_folds:
            if end > start:
                self.view.fold(sublime.Region(insert_at + start, insert_at + end))

        if not is_tool:
            quick_popup_manager.append(self.view.id(), text)
        if scroll:
            self._update_scroll(follow)


class TermChatInputPromptCommand(sublime_plugin.TextCommand):

    def run(self, edit, text):
        # - The first two newlines leave one blank line between the user prompt
        #   and the upcoming response
        # - The last two newlines leave one blank line before the new input prompt,
        #   providing clean spacing and anchor regions for phantoms (loading spinner
        #   at input_start - 1, model panel at input_start).
        # set_input_start anchors on the final newline preceding the input line.
        self.view.insert(edit, self.view.size(), "\n\n\n\n")
        set_input_start(self.view, self.view.size() - 1)

        # Update model phantom at new position
        session = chatview_sessions.get(self.view.id())
        if session:
            session.model_phantom.update()

        # Next input prompt (the ❯ itself is the InputPromptMarker phantom)
        if text:
            self.view.insert(edit, self.view.size(), text + " ")
        end = self.view.size()
        self.view.sel().clear()
        self.view.sel().add(sublime.Region(end))

        # Reset autoscroll tracker so new turn follows from bottom
        self.view.settings().set(CHAT_AUTOSCROLL, True)
        self.view.settings().erase(CHAT_LAST_Y)

        if session:
            session.input_marker.update()

        # Scroll after the input marker have been laid out.
        sublime.set_timeout(lambda: self.view.show(self.view.size()), 0)


class TermChatAddContextCommand(sublime_plugin.WindowCommand):
    """
    Command to add file context to the primary ChatView chat prompt.
    Called from the context menu (current view + selection) or sidebar (files/dirs args).
    Sidebar callers pass files=[...] with no line numbers; context menu uses active view + selection.
    In the chat view itself, the selected history text is quoted into the next prompt.
    """
    def run(self, files=[], dirs=[]):
        paths = files + dirs
        view = self.window.active_view()
        if paths:
            # Sidebar: insert @path for each selected file/dir, no line numbers
            tags = " ".join(f"@{p}" for p in paths)
            insert_text = tags + " "
        elif view and view.settings().get(CHAT_VIEW_FLAG, False):
            # Chat view: quote the selected history text as context for the
            # next prompt (there is no file to @-tag). Capture before the
            # selection gets snapped to the input line below.
            editable_start = input_editable_start(view)
            selected = "\n".join(
                view.substr(s) for s in view.sel()
                if not s.empty() and s.begin() < editable_start
            )
            if not selected.strip():
                return
            tags = "\n".join("> " + line for line in selected.splitlines())
            input_text = view.substr(sublime.Region(editable_start, view.size()))
            # A blank line always precedes and follows the quote block,
            insert_text = tags + "\n\n"
            trailing = len(input_text) - len(input_text.rstrip("\n"))
            needed = 2 if input_text else 1
            insert_text = "\n" * max(0, needed - trailing) + insert_text
        else:
            # Context menu: use active view + selection
            file_path = view.file_name() if view else None
            if file_path:
                sel = view.sel()[0]
                row_start, _ = view.rowcol(sel.begin())
                row_end, _ = view.rowcol(sel.end())
                if row_start == row_end:
                    tags = f"@{file_path}#L{row_start + 1}"
                else:
                    tags = f"@{file_path}#L{row_start + 1}-{row_end + 1}"
                insert_text = tags + " "
            else:
                # No active view, or a non-file view such as Terminus:
                # continue through the command without adding file context.
                tags = ""
                insert_text = ""

        # When quoting/adding context inside a chat view, target that chat view itself
        if view and is_chat_view(view) and not paths:
            chat_view = view
        else:
            chat_view = chat_threads.find_target_chat_view_for_context(self.window)

        if not chat_view:
            target_path = None
            if paths:
                target_path = paths[0]
            elif view and view.file_name():
                target_path = view.file_name()

            top_level_dir = get_top_level_dir(self.window, target_path) if target_path else ""
            kwargs = {"initial_msg": tags}
            if top_level_dir:
                kwargs["cwd"] = top_level_dir
            self.window.run_command("term_chat_cli", kwargs)
        else:
            self.window.focus_view(chat_view)
            if not insert_text:
                return
            # Preserve the current cursor/selection when it is in the input
            # area. A history selection is allowed for copying/quoting, but a
            # programmatic insert there would bypass on_text_command and
            # modify history, so fall back to the end of the input instead.
            editable_start = input_editable_start(chat_view)
            selections = list(chat_view.sel())
            # Multiple selections would insert the same context more than once.
            if not (
                len(selections) == 1
                and selections[0].begin() >= editable_start
            ):
                chat_view.sel().clear()
                chat_view.sel().add(sublime.Region(chat_view.size()))
            chat_view.run_command("insert", {"characters": insert_text})
            chat_view.show(chat_view.sel()[0].end())


class TermChatPromptCommand(sublime_plugin.WindowCommand):
    """Collect a quick prompt outside the command palette and submit it."""

    def run(self, prompt=None):
        # Capture editor context before the input panel takes focus.  A file
        # is attached only when the user has made a non-empty selection.
        source_view = self.window.active_view()
        context_tags = self._selected_context_tags(source_view)

        # Supplying prompt remains supported for callers that invoke the
        # command programmatically.  The command palette path opens a
        # separate input panel so confirming it can submit immediately.
        if prompt is not None:
            self._submit(prompt, context_tags, source_view)
            return

        context_text = " ".join(context_tags)
        initial_text = f"{context_text}\n\n" if context_text else "\n\n"
        panel = self.window.show_input_panel(
            f"Message {PACKAGE_NAME}:",
            initial_text,
            lambda text: self._submit_from_panel(text, context_tags, source_view),
            None,
            None,
        )
        # Blank trailing lines give the panel a multi-line editing area from
        # the moment it opens.  With context, start below its first-line tags;
        # otherwise start on the first line as before.
        panel.settings().set(CHAT_QUICK_PROMPT_FLAG, True)
        panel.settings().set("word_wrap", True)
        panel.settings().set("line_numbers", False)
        panel.settings().set("gutter", False)
        panel.settings().set("scroll_past_end", False)
        caret = len(initial_text) if context_tags else 0
        panel.sel().clear()
        panel.sel().add(sublime.Region(caret))
        panel.show(caret)

    def _selected_context_tags(self, view):
        if not view or view.settings().get(CHAT_VIEW_FLAG, False):
            return []

        file_path = view.file_name()
        if not file_path:
            return []

        tags = []
        for selection in view.sel():
            if selection.empty():
                continue

            start_row, _ = view.rowcol(selection.begin())
            # Use the final selected character rather than Region.end(), so a
            # selection ending at the next line's first column does not attach
            # an extra line.
            end_row, _ = view.rowcol(selection.end() - 1)
            if start_row == end_row:
                tag = f"@{file_path}#L{start_row + 1}"
            else:
                tag = f"@{file_path}#L{start_row + 1}-{end_row + 1}"
            if tag not in tags:
                tags.append(tag)
        return tags

    def _submit_from_panel(self, prompt, context_tags, source_view):
        # Context is visible and editable in the panel, so submit exactly what
        # remains instead of restoring a tag the user deliberately removed.
        content = prompt.strip()
        if not content:
            return

        message = content
        for tag in context_tags:
            message = message.replace(tag, "", 1)
        if not message.strip():
            return

        self._submit(content, source_view=source_view)

    def _submit(self, prompt, context_tags=None, source_view=None):
        prompt = prompt.strip()
        if not prompt:
            return

        missing_tags = [tag for tag in (context_tags or []) if tag not in prompt]
        if missing_tags:
            prompt = " ".join(missing_tags + [prompt])

        # Resolve or create the chat view
        chat_view = chat_threads.find_target_chat_view_for_context(self.window)
        if chat_view and chat_view.id() not in chatview_sessions:
            _reconnect_chat_view(chat_view)
        elif not chat_view:
            self.window.run_command("term_chat_cli", {
                "initial_msg": "",
                "send_immediate": False,
            })
            chat_view = chat_threads.find_primary_chat_view(self.window)

        if not chat_view:
            return

        settings = sublime.load_settings(f"{PACKAGE_NAME}.sublime-settings")
        focus_chatview = settings.get("quick_message_focus_chatview", False)
        use_popup = (
            not focus_chatview
            and quick_popup_manager.is_available
            and source_view is not None
            and source_view.is_valid()
            and not is_chat_view(source_view)
        )

        if use_popup:
            quick_popup_manager.start(
                self.window,
                source_view,
                chat_view.id(),
                prompt,
                chat_title=chat_view.name(),
            )

        # Snap the selection out of the history area before inserting
        chat_view.sel().clear()
        chat_view.sel().add(sublime.Region(chat_view.size()))
        chat_view.run_command("insert", {"characters": prompt})
        chat_view.run_command("term_chat_send_input")

        if use_popup:
            self._apply_post_submit_focus(source_view)
        else:
            self.window.focus_view(chat_view)

    def _apply_post_submit_focus(self, source_view):
        if not source_view:
            return

        # The callback can run while Sublime is still closing the input panel.
        # Focus on the next UI tick so the panel cannot override the target.
        def focus_target():
            target_window = source_view.window()
            if target_window and target_window.id() == self.window.id():
                self.window.focus_view(source_view)

        sublime.set_timeout(focus_target, 20)


class TermChatSetWorkspaceInputHandler(sublime_plugin.TextInputHandler):
    def name(self):
        return "path"

    def placeholder(self):
        return "Enter workspace path..."

    def description(self, text):
        return "Set WorkSpace: " + text if text else "Set WorkSpace Path"

    def validate(self, text):
        return os.path.isdir(os.path.expanduser(text))


class TermChatSetWorkspaceInputCommand(sublime_plugin.WindowCommand):
    """
    Command that asks for input and then calls TermChatSetWorkspaceCommand.
    """
    def run(self, path):
        if path:
            full_path = os.path.expanduser(path)
            # Delegate to the existing command
            self.window.run_command("term_chat_set_workspace", {"dirs": [full_path]})

    def input(self, args):
        return TermChatSetWorkspaceInputHandler()


class TermChatSetWorkspaceCommand(sublime_plugin.WindowCommand):
    """
    Sets the active workspace for ChatView based on the selected folder in sidebar.
    """
    def run(self, files=[], dirs=[]):
        # Handle both files and dirs arguments, though typically called with dirs from sidebar
        paths = files + dirs
        LOG.info(f"set workspace path {paths}")
        if not paths:
            return

        # Find the first valid directory
        target_dir = None
        for path in paths:
            if os.path.isdir(path):
                target_dir = path
                break
            else:
                # If it's a file, use its parent directory
                parent = os.path.dirname(path)
                if os.path.isdir(parent):
                    target_dir = parent
                    break

        if target_dir:
            self.window.settings().set(CHAT_WORKSPACE, target_dir)
            sublime.status_message(f"ChatView Dir set to: {target_dir}")
        else:
            sublime.status_message(f"No valid directory for {PACKAGE_NAME} Workspace")

    def is_visible(self, files=[], dirs=[]):
        # Show only if at least one item is selected
        return bool(files or dirs)


class TermChatClearSessionCommand(sublime_plugin.WindowCommand):
    """
    Clears the current chat session by disconnecting and reconnecting the agent.
    This resets the conversation history similar to Claude Code's reset session.
    """
    def run(self, view_id=None):
        session = chat_threads.get_active_or_primary_session(self.window, view_id=view_id)
        if not session:
            sublime.status_message("No active ChatView session found")
            return

        # Reset the session (disconnect and reconnect agent)
        session.reset_session()
        sublime.status_message("Resetting chat session...")
        LOG.info("Resetting chat session via disconnect/reconnect")

    def is_enabled(self):
        # Only enable if there's an active or primary session
        return chat_threads.get_active_or_primary_session(self.window) is not None


class TermChatResumeSessionCommand(sublime_plugin.WindowCommand):
    """
    Shows a quick-panel listing past sessions for the current workspace and agent.
    Works whether or not a ChatView is already open: when none exists, opening
    the selected session creates one first.
    """

    _PREVIEW_LEN = 80

    def _get_cwd(self, session):
        if session is not None:
            return get_best_dir(session.chat_view)
        custom_cwd = self.window.settings().get(CHAT_WORKSPACE)
        if custom_cwd and os.path.isdir(custom_cwd):
            return custom_cwd
        folders = self.window.folders()
        return folders[0] if folders else ""

    def _get_agent(self, session):
        return chat_threads.get_setting_for_session(self.window, session, CHAT_AGENT, "claude")

    def _load_sessions(self, agent, cwd, settings):
        if agent == "codex":
            raw = list_codex_sessions(
                cwd,
                cli_path=settings.get("codex_command") or None,
                extra_env=settings.get("env", {}),
            )
            return [{"session_id": s["session_id"], "summary": s["summary"],
                     "mtime": s["updated_at"]} for s in raw]
        if agent == "pi":
            return list_pi_sessions(cwd)
        if agent == "opencode":
            return list_opencode_sessions(
                cwd,
                extra_env=settings.get("env", {}),
                cli_path=settings.get("opencode_command") or None,
            )
        if agent == "antigravity":
            return list_antigravity_sessions(cwd)
        return list_sessions_for_cwd(cwd)

    def run(self, view_id=None):
        import datetime
        session = chat_threads.get_active_or_primary_session(self.window, view_id=view_id)
        target_vid = session.chat_view.id() if session else None
        agent = self._get_agent(session)
        cwd = self._get_cwd(session)
        settings = sublime.load_settings(f"{PACKAGE_NAME}.sublime-settings")

        placeholder = f"[{agent}] Resume previous session"
        sessions = self._load_sessions(agent, cwd, settings)

        if not sessions:
            sublime.status_message("No past sessions found for this workspace")
            return

        current_session_id = (
            session.agent_thread.session_id if session and session.agent_thread else None
        )

        items = []
        for s in sessions:
            sid = s["session_id"]
            summary = s["summary"] or "(empty)"
            if len(summary) > self._PREVIEW_LEN:
                summary = summary[:self._PREVIEW_LEN] + "…"
            dt = datetime.datetime.fromtimestamp(s["mtime"]).strftime("%Y-%m-%d %H:%M")
            marker = "  ●" if sid == current_session_id else ""
            items.append([summary, f"{sid[:8]}  {dt}{marker}"])

        def on_select(index):
            if index < 0:
                return
            chosen = sessions[index]
            chosen_id = chosen["session_id"]
            if chosen_id == current_session_id:
                sublime.status_message("Already on that session")
                return

            active_session = chat_threads.get_active_or_primary_session(
                self.window, view_id=target_vid
            )
            if active_session is not None:
                active_session.chat_view.settings().set(CHAT_SESSION_ID, chosen_id)
                active_session.has_sent_message = False
                active_session.reload_agent(session_id_override=chosen_id, quiet=False)
            else:
                self.window.run_command("term_chat_cli")

                def _resume_after_open():
                    new_session = chat_threads.get_primary_session(self.window)
                    if new_session is None:
                        LOG.warning("[resume] chat view not ready after term_chat_cli")
                        return
                    new_session.chat_view.settings().set(CHAT_SESSION_ID, chosen_id)
                    new_session.has_sent_message = False
                    new_session.reload_agent(session_id_override=chosen_id, quiet=False)

                sublime.set_timeout(_resume_after_open, 0)

            sublime.status_message(f"Resuming session {chosen_id[:8]}…")

        self.window.show_quick_panel(items, on_select, placeholder=placeholder)


class TermChatInterruptCommand(sublime_plugin.WindowCommand):
    """
    Interrupts the current chat session (focused task chat or primary chat).
    """
    def run(self, confirm=False, view_id=None):
        session = chat_threads.get_active_or_primary_session(self.window, view_id=view_id)
        if not session:
            sublime.status_message("No active ChatView session found")
            return

        if not session.loading_animation.is_loading:
            sublime.status_message("No active conversation to interrupt")
            return

        if confirm and not sublime.ok_cancel_dialog("Stop the running conversation?", "Stop"):
            return

        if session.agent_thread and session.agent_thread.agent:
            # The agent method is async, but we can't easily await it from run().
            # So we use asyncio.run_coroutine_threadsafe.
            try:
                import asyncio
                asyncio.run_coroutine_threadsafe(
                    session.agent_thread.agent.interrupt(),
                    session.agent_thread.loop
                )
                session.model_phantom.set_stopping(True)

                def _append_interrupt_notice(target=session):
                    target.finalize_response_render()
                    target.chat_view.run_command(
                        "term_chat_output_append",
                        {"text": "\n■ Conversation interrupted\n"},
                    )

                sublime.set_timeout(_append_interrupt_notice, 1000)
                sublime.status_message("Interrupting agent")
                LOG.info(f"Interrupt conversation for view {session.chat_view.id()}")
            except Exception as e:
                session.model_phantom.set_stopping(False)
                LOG.error(f"Failed to interrupt agent: {e}")

    def is_enabled(self):
        # Only enable if there's an active or primary session
        return chat_threads.get_active_or_primary_session(self.window) is not None


class TermChatSetModelListHandler(sublime_plugin.ListInputHandler):
    def __init__(self, current_model=None, think_level=None, window=None, view_id=None):
        self.current_model = current_model
        self.think_level = think_level
        self.window = window or sublime.active_window()
        self.view_id = view_id

    def name(self):
        return "model"

    def next_input(self, args):
        model = args.get("model")
        if not model:
            return None

        window = self.window or sublime.active_window()
        session = (
            chat_threads.get_active_or_primary_session(window, view_id=self.view_id)
            if window else None
        )
        agent_provider = (
            chat_threads.get_setting_for_session(window, session, CHAT_AGENT, "claude")
            if window else "claude"
        )

        active_model = {}
        if session and session.available_models:
            active_model = next(
                (m for m in session.available_models if m.get("value") == model),
                {},
            )

        presets = BaseChatMessageProcessor.for_provider(agent_provider).get_think_presets(
            active_model
        )
        if presets:
            current_level = (
                chat_threads.get_setting_for_session(
                    window, session, f"chatview_think_level_{agent_provider}"
                )
                if window else None
            )
            return TermChatSetThinkLevelListHandler(
                current_level=current_level,
                agent_provider=agent_provider,
                active_model=active_model,
                selected_model=model,
                window=window,
                view_id=self.view_id,
            )
        return None

    def list_items(self):
        # Get the target ChatSession to access available_models
        window = self.window or sublime.active_window()
        if not window:
            return []

        session = chat_threads.get_active_or_primary_session(window, view_id=self.view_id)
        if not session or not session.available_models:
            return []

        agent_provider = chat_threads.get_setting_for_session(window, session, CHAT_AGENT, "claude")
        think_level = self.think_level or chat_threads.get_setting_for_session(
            window, session, f"chatview_think_level_{agent_provider}"
        )

        items = []
        for m in session.available_models:
            desc = m.get("description") or ""
            annotation = m.get("annotation") or ""
            val = m.get("value") or ""
            if val == self.current_model and annotation and think_level:
                annotation = f"{annotation} · {think_level}"

            items.append(sublime.ListInputItem(
                text=m.get("displayName") or val or "",
                value=val,
                details=html.escape(desc) if desc else "",
                annotation=html.escape(annotation) if annotation else "",
            ))

        # Move current model to the front
        if self.current_model:
            for i, item in enumerate(items):
                if item.value == self.current_model:
                    items.insert(0, items.pop(i))
                    break

        return items

    def placeholder(self):
        return "Select a model"

    def description(self, value, text):
        return f"Model: {value}"


class TermChatSetModelTextHandler(sublime_plugin.TextInputHandler):
    def __init__(self, window=None, view_id=None):
        self.window = window or sublime.active_window()
        self.view_id = view_id

    def name(self):
        return "model"

    def next_input(self, args):
        model = args.get("model")
        if not model:
            return None

        window = self.window or sublime.active_window()
        session = (
            chat_threads.get_active_or_primary_session(window, view_id=self.view_id)
            if window else None
        )
        agent_provider = (
            chat_threads.get_setting_for_session(window, session, CHAT_AGENT, "claude")
            if window else "claude"
        )

        presets = BaseChatMessageProcessor.for_provider(agent_provider).get_think_presets(None)
        if presets:
            current_level = (
                chat_threads.get_setting_for_session(
                    window, session, f"chatview_think_level_{agent_provider}"
                )
                if window else None
            )
            return TermChatSetThinkLevelListHandler(
                current_level=current_level,
                agent_provider=agent_provider,
                active_model=None,
                selected_model=model,
                window=window,
                view_id=self.view_id,
            )
        return None

    def placeholder(self):
        return "Enter model name (e.g., sonnet, opus, haiku)"

    def description(self, text):
        return "Model: " + text if text else "Model Name"

    def validate(self, text):
        return bool(text.strip())


class TermChatAgentProviderInputHandler(sublime_plugin.ListInputHandler):
    def __init__(self, current_agent=None, available_agents=None):
        self.current_agent = current_agent
        self.available_agents = available_agents or ["claude", "codex"]

    def name(self):
        return "agent"

    def list_items(self):
        labels = {
            "claude": "claude: (Claude Code CLI by Anthropic)",
            "codex":  "codex: (Codex CLI by OpenAI)",
            "pi":     "pi: (Pi Coding Agent by Earendil)",
            "opencode": "opencode: (OpenCode by Anomaly)",
            "antigravity": "antigravity: (Google Antigravity CLI)",
        }
        settings = sublime.load_settings(f"{PACKAGE_NAME}.sublime-settings")
        items = []
        for agent in ("claude", "codex", "opencode", "pi", "antigravity"):
            if agent not in self.available_agents:
                continue
            path = find_existing_cli(agent, settings) or ""
            items.append(sublime.ListInputItem(labels[agent], agent, annotation=path))

        if not items:
            items.append(sublime.ListInputItem("No agent CLI found", ""))

        if self.current_agent:
            for i, item in enumerate(items):
                if item.value == self.current_agent:
                    items.insert(0, items.pop(i))
                    break

        return items

    def placeholder(self):
        return "Select agent provider"

    def description(self, agent, text):
        return f"Agent: {agent}" if agent else "No agent available"


class TermChatSetAgentCommand(sublime_plugin.WindowCommand):
    """
    Sets the agent provider for the target ChatView session (or window default).
    """
    def run(self, agent, view_id=None):
        if agent:
            session = chat_threads.get_active_or_primary_session(self.window, view_id=view_id)
            current_agent = chat_threads.get_setting_for_session(
                self.window, session, CHAT_AGENT, "claude"
            )
            chat_threads.set_setting_for_session(self.window, session, CHAT_AGENT, agent)
            sublime.status_message(f"ChatView agent provider set to: {agent}")

            if session:
                if agent != current_agent:
                    session.switch_agent(agent)
                session.model_phantom.update()

            update_agent_model_status(self.window)

    def input(self, args):
        view_id = args.get("view_id")
        session = chat_threads.get_active_or_primary_session(self.window, view_id=view_id)
        current_agent = chat_threads.get_setting_for_session(
            self.window, session, CHAT_AGENT, "claude"
        )

        if session:
            # use cached agents if available
            if hasattr(session, "available_agents") and session.available_agents:
                return TermChatAgentProviderInputHandler(current_agent, session.available_agents)

        # fetch from system if no session exists or agents not cached
        settings = sublime.load_settings(f"{PACKAGE_NAME}.sublime-settings")
        available_agents = get_available_agents(settings)

        if session:
            session.available_agents = available_agents

        return TermChatAgentProviderInputHandler(current_agent, available_agents)


class TermChatSetModelCommand(sublime_plugin.WindowCommand):
    """
    Sets the model for the target ChatView session (or window default).
    """
    def run(self, model, level=None, view_id=None):
        if not model:
            return
        model = model.strip()
        level = level.strip() if level else None

        session = chat_threads.get_active_or_primary_session(self.window, view_id=view_id)
        agent_provider = chat_threads.get_setting_for_session(
            self.window, session, CHAT_AGENT, "claude"
        )
        curr_model = chat_threads.get_setting_for_session(
            self.window, session, f"chatview_model_{agent_provider}"
        )
        curr_level = chat_threads.get_setting_for_session(
            self.window, session, f"chatview_think_level_{agent_provider}"
        )

        models = getattr(session, "available_models", None) or [] if session else []
        active_model = next((m for m in models if m.get("value") == model), None)
        presets = BaseChatMessageProcessor.for_provider(agent_provider).get_think_presets(
            active_model
        )
        allowed_levels = {p["value"] for p in presets}
        curr_valid = bool(curr_level and presets and curr_level in allowed_levels)
        next_level = level or (curr_level if curr_valid else None)

        if model == curr_model and next_level == curr_level:
            return

        chat_threads.set_setting_for_session(
            self.window, session, f"chatview_model_{agent_provider}", model
        )
        chat_threads.set_setting_for_session(self.window, session, CHAT_MODEL, model)

        config_updates = {"model": model}

        if level or next_level != curr_level:
            chat_threads.set_setting_for_session(
                self.window, session, f"chatview_think_level_{agent_provider}", next_level
            )
            chat_threads.set_setting_for_session(
                self.window, session, CHAT_THINK_LEVEL, next_level
            )
            config_updates["think_level"] = next_level

        if level:
            term = "thinking" if agent_provider == "claude" else "reasoning"
            sublime.status_message(f"{PACKAGE_NAME} model set to: {model} ({term}: {level})")
        else:
            sublime.status_message(f"{PACKAGE_NAME} model set to: {model}")

        if session:
            session.model_phantom.update()
            if session.agent_thread:
                session.agent_thread.update_config(**config_updates)

        update_agent_model_status(self.window)

    def input(self, args):
        if "model" in args:
            return None

        view_id = args.get("view_id")
        session = chat_threads.get_active_or_primary_session(self.window, view_id=view_id)
        if session and session.available_models:
            # Get current model to highlight it
            agent_provider = chat_threads.get_setting_for_session(
                self.window, session, CHAT_AGENT, "claude"
            )
            current_model = chat_threads.get_setting_for_session(
                self.window, session, f"chatview_model_{agent_provider}"
            )
            think_level = chat_threads.get_setting_for_session(
                self.window, session, f"chatview_think_level_{agent_provider}"
            )
            # Use ListInputHandler for dropdown selection
            return TermChatSetModelListHandler(
                current_model,
                think_level=think_level,
                window=self.window,
                view_id=view_id,
            )

        # Fallback to TextInputHandler for manual input
        return TermChatSetModelTextHandler(window=self.window, view_id=view_id)


class TermChatSetThinkLevelListHandler(sublime_plugin.ListInputHandler):
    def __init__(
        self,
        current_level=None,
        agent_provider="claude",
        active_model=None,
        selected_model=None,
        window=None,
        view_id=None,
    ):
        self.current_level = current_level
        self.agent_provider = agent_provider
        self.active_model = active_model or {}
        self.selected_model = selected_model
        self.window = window or sublime.active_window()
        self.view_id = view_id
        self.confirmed = False

    def name(self):
        return "level"

    def confirm(self, value):
        self.confirmed = True

    def cancel(self):
        if not self.confirmed and self.selected_model and self.window:
            self.window.run_command(
                "term_chat_set_model",
                {"model": self.selected_model, "view_id": self.view_id},
            )

    def list_items(self):
        presets = BaseChatMessageProcessor.for_provider(self.agent_provider).get_think_presets(
            self.active_model
        )
        items = [
            sublime.ListInputItem(
                text=p["text"],
                value=p["value"],
                details=html.escape(p.get("description", "")),
            )
            for p in presets
        ]

        # Move current level (or model default) to the front
        default_effort = (self.active_model or {}).get("defaultReasoningEffort")
        target_front = self.current_level or default_effort
        if target_front:
            for i, item in enumerate(items):
                if item.value == target_front:
                    items.insert(0, items.pop(i))
                    break

        return items

    def placeholder(self):
        term = "thinking level" if self.agent_provider == "claude" else "reasoning effort"
        if self.current_level:
            return f"Select {term} (current: {self.current_level})"
        return f"Select {term}"

    def description(self, value, text):
        term = "Thinking Level" if self.agent_provider == "claude" else "Reasoning Effort"
        return f"{term}: {value}"


class TermChatSetThinkLevelTextHandler(sublime_plugin.TextInputHandler):
    def __init__(self, current_level=None, agent_provider="claude", window=None, view_id=None):
        self.current_level = current_level
        self.agent_provider = agent_provider
        self.window = window or sublime.active_window()
        self.view_id = view_id

    def name(self):
        return "level"

    def placeholder(self):
        term = "thinking level" if self.agent_provider == "claude" else "reasoning effort"
        if self.current_level:
            return f"Enter {term} (current: {self.current_level})"
        return f"Enter {term} (e.g. low, medium, high, auto)"

    def initial_text(self):
        return self.current_level or ""

    def description(self, text):
        term = "Thinking Level" if self.agent_provider == "claude" else "Reasoning Effort"
        return f"{term}: {text}" if text else term

    def validate(self, text):
        return bool(text.strip())


class TermChatSetThinkLevelCommand(sublime_plugin.WindowCommand):
    """
    Sets the thinking / reasoning effort level for the target ChatView session.
    """
    def _get_active_model(self, session, agent_provider):
        if session:
            current_model_val = chat_threads.get_setting_for_session(
                self.window, session, f"chatview_model_{agent_provider}"
            )
            if session.available_models and current_model_val:
                for m in session.available_models:
                    if m.get("value") == current_model_val:
                        return m
        return {}

    def run(self, level=None, view_id=None):
        if not level:
            return
        level = level.strip()
        session = chat_threads.get_active_or_primary_session(self.window, view_id=view_id)
        agent_provider = chat_threads.get_setting_for_session(
            self.window, session, CHAT_AGENT, "claude"
        )
        chat_threads.set_setting_for_session(
            self.window, session, f"chatview_think_level_{agent_provider}", level
        )
        chat_threads.set_setting_for_session(self.window, session, CHAT_THINK_LEVEL, level)
        term = "thinking level" if agent_provider == "claude" else "reasoning effort"
        sublime.status_message(f"{PACKAGE_NAME} {term} set to: {level}")

        if session:
            session.model_phantom.update()
            if session.agent_thread:
                session.agent_thread.update_config(think_level=level)

        update_agent_model_status(self.window)

    def input(self, args):
        if "level" in args:
            return None

        view_id = args.get("view_id")
        session = chat_threads.get_active_or_primary_session(self.window, view_id=view_id)
        agent_provider = chat_threads.get_setting_for_session(
            self.window, session, CHAT_AGENT, "claude"
        )
        active_model = self._get_active_model(session, agent_provider)
        presets = BaseChatMessageProcessor.for_provider(agent_provider).get_think_presets(
            active_model
        )
        current_level = chat_threads.get_setting_for_session(
            self.window, session, f"chatview_think_level_{agent_provider}"
        )
        if presets:
            return TermChatSetThinkLevelListHandler(
                current_level,
                agent_provider,
                active_model,
                window=self.window,
                view_id=view_id,
            )

        return TermChatSetThinkLevelTextHandler(
            current_level,
            agent_provider,
            window=self.window,
            view_id=view_id,
        )


class TermChatPlanModeInputHandler(sublime_plugin.ListInputHandler):
    def __init__(self, current_mode=None):
        self.current_mode = current_mode

    def name(self):
        return "mode"

    def list_items(self):
        items = [
            ("fast: (executing task straightly, complete faster)", PlanMode.FAST.value),
            ("planning: (make plan and todo-list before execute)", PlanMode.PLANNING.value),
        ]

        if self.current_mode:
            for i, item in enumerate(items):
                if item[1] == self.current_mode:
                    items.insert(0, items.pop(i))
                    break

        return items

    def placeholder(self):
        return "Select mode"

    def description(self, mode, text):
        return f"Plan Mode: {mode}"


class TermChatApproveModeInputHandler(sublime_plugin.ListInputHandler):
    def __init__(self, current_mode=None):
        self.current_mode = current_mode

    def name(self):
        return "mode"

    def list_items(self):
        items = [
            ("default: ask for confirmation on tool call", ApproveMode.DEFAULT.value),
            ("allow-edit: auto-approve file edits", ApproveMode.ALLOW_EDIT.value),
            ("accept-all: accept all without asking", ApproveMode.ACCEPT_ALL.value),
        ]

        if self.current_mode:
            # Find the item with the current mode and move it to the front
            for i, item in enumerate(items):
                if item[1] == self.current_mode:
                    items.insert(0, items.pop(i))
                    break

        return items

    def placeholder(self):
        if self.current_mode:
            return f" ( {self.current_mode} ); select approve mode on tool call"
        return "select approve mode on tool call"


class TermChatSetApproveModeCommand(sublime_plugin.WindowCommand):
    """Set permission approve mode for the target ChatView session."""
    def run(self, mode, view_id=None):
        session = chat_threads.get_active_or_primary_session(self.window, view_id=view_id)
        chat_threads.set_setting_for_session(self.window, session, CHAT_APPROVE_MODE, mode)
        sublime.status_message(f"Approve mode set to: {mode}")

        if session:
            agent = chat_threads.get_setting_for_session(self.window, session, CHAT_AGENT)
            if agent == "pi":
                session.sync_pi_approve_mode(mode)
            elif agent == "opencode":
                # Managed OpenCode servers use an "ask" baseline. Permission
                # requests are evaluated against the latest mode in
                # show_permission_phantom(), so no reconnect is needed.
                LOG.info("Updated OpenCode approve mode without reconnecting")
            elif agent == "antigravity":
                LOG.info("Updated Antigravity approve mode without reconnecting")

    def input(self, args):
        if "mode" not in args:
            view_id = args.get("view_id")
            session = chat_threads.get_active_or_primary_session(self.window, view_id=view_id)
            current_mode = chat_threads.get_setting_for_session(
                self.window, session, CHAT_APPROVE_MODE, ApproveMode.ALLOW_EDIT.value
            )
            return TermChatApproveModeInputHandler(current_mode)
        return None


class TermChatTogglePlanModeCommand(sublime_plugin.WindowCommand):
    """
    Toggle plan mode for the target ChatView session.
    """
    def run(self, mode, view_id=None):
        session = chat_threads.get_active_or_primary_session(self.window, view_id=view_id)
        if chat_threads.get_setting_for_session(self.window, session, CHAT_PLAN_MODE) == mode:
            return

        plan_mode = PlanMode.PLANNING if mode == PlanMode.PLANNING.value else PlanMode.FAST
        chat_threads.set_setting_for_session(self.window, session, CHAT_PLAN_MODE, plan_mode.value)

        if session:
            session.model_phantom.update()
            # Update plan mode (reconnects for Claude, dynamic update for Codex)
            session.update_plan_mode(plan_mode=plan_mode)

        sublime.status_message(f"Plan mode set to: {plan_mode.value}")

    def input(self, args):
        if "mode" not in args:
            view_id = args.get("view_id")
            session = chat_threads.get_active_or_primary_session(self.window, view_id=view_id)
            current_mode = chat_threads.get_setting_for_session(
                self.window, session, CHAT_PLAN_MODE, PlanMode.FAST.value
            )
            return TermChatPlanModeInputHandler(current_mode)
        return None


class TermChatPermissionActionCommand(sublime_plugin.WindowCommand):
    """
    Handle permission actions from the phantom UI.
    """
    def run(self, action, request_id, view_id=None):
        session = chat_threads.get_active_or_primary_session(self.window, view_id=view_id)
        if not session or request_id not in session.permission_decisions:
            for candidate in chatview_sessions.values():
                if request_id in candidate.permission_decisions:
                    session = candidate
                    break
        if session:
            session._handle_permission_decision(request_id, action)


class TermChatImplementPlanCommand(sublime_plugin.WindowCommand):
    """
    Trigger the 'Implement the plan.' steering message.
    """
    def run(self, view_id=None):
        session = chat_threads.get_active_or_primary_session(self.window, view_id=view_id)
        if session:
            sublime.status_message("Implementing plan...")
            target_vid = session.chat_view.id()
            session.finalize_response_render()

            # Display implementation prompt in chat history with gutter highlight
            session._replay_prompt("Implement the plan.")
            session.chat_view.run_command("term_chat_output_append", {"text": "\n"})

            # For Codex, we must explicitly exit Plan mode to execute.
            # We use proceed_plan=True to signal CodexAgent to switch mode to 'default' for this turn.
            session.steer("Implement the plan.", proceed_plan=True)

            # Force the UI out of plan mode so subsequent turns don't trigger planning.
            self.window.run_command(
                "term_chat_toggle_plan_mode",
                {"mode": "fast", "view_id": target_vid},
            )


class TermChatInstallAgentCommand(sublime_plugin.WindowCommand):
    def run(self, agent=None):
        if agent is None:
            return

        def _on_success(agent, display_name, write_fn):
            settings = sublime.load_settings(f"{PACKAGE_NAME}.sublime-settings")
            found = find_existing_cli(agent, settings)
            if found:
                write_fn(f"\n{display_name} installed successfully.\n  Installed at: {found}\n")
            else:
                write_fn(f"\n{display_name} installed successfully.\n")
            window_id = self.window.id()
            available = get_available_agents(settings)
            for session in list(chatview_sessions.values()):
                if session.window.id() != window_id:
                    continue
                session.available_agents = available
                # Session was created but aborted early because no CLI was found —
                # start the agent thread now that one is available.
                if session.agent_thread is None and session.available_agents:
                    session.switch_agent(agent)
            sublime.status_message(f"{display_name} installed.")

        run_install(self.window, agent, _on_success)

    def input(self, args):
        return TermChatInstallAgentInputHandler()


class TermChatInstallAgentInputHandler(sublime_plugin.ListInputHandler):
    def name(self):
        return "agent"

    def list_items(self):
        settings = sublime.load_settings(f"{PACKAGE_NAME}.sublime-settings")
        return get_agent_list_items(settings)
