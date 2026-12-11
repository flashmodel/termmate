import os
import sys
import unittest
from unittest.mock import MagicMock, patch

repo_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if repo_dir not in sys.path:
    sys.path.insert(0, repo_dir)

from chatview.tests.test_chatview_settings import (  # noqa: E402
    _FakeViewSettings,
    _make_fake_view,
    chat_threads,
    chatview_mod,
)


SESSIONS = [
    {"session_id": "aaaaaaaa-1111", "summary": "Fix login bug\nmore details", "mtime": 0},
    {"session_id": "bbbbbbbb-2222", "summary": "x" * 100, "mtime": 0},
]


class TestResumeSession(unittest.TestCase):
    """TermChatResumeSessionCommand: resume in place vs. in a new thread tab."""

    def setUp(self):
        chat_threads.clear()
        self.window = MagicMock()
        self.window.id.return_value = 1
        self.window.settings.return_value = _FakeViewSettings({chatview_mod.CHAT_AGENT: "claude"})

        self.current_view, self.current_settings = _make_fake_view(
            view_id=10,
            window=self.window,
            initial_settings={
                chatview_mod.CHAT_VIEW_FLAG: True,
                chatview_mod.CHAT_AGENT: "codex",
                chatview_mod.CHAT_SESSION_ID: "current-session",
            },
        )
        self.current_session = MagicMock()
        self.current_session.chat_view = self.current_view
        self.current_session.agent_thread.session_id = "current-session"
        chat_threads.sessions[10] = self.current_session

        self.new_view, self.new_settings = _make_fake_view(
            view_id=11,
            window=self.window,
            initial_settings={chatview_mod.CHAT_VIEW_FLAG: True},
        )
        self.new_session = MagicMock()
        self.new_session.chat_view = self.new_view

        self.window.views.return_value = [self.current_view]
        self.window.active_view.return_value = self.current_view

        def run_command(name, args=None):
            if name == "term_chat_new_thread":
                chat_threads.sessions[11] = self.new_session
                self.window.views.return_value = [self.current_view, self.new_view]
                self.window.active_view.return_value = self.new_view

        self.window.run_command.side_effect = run_command

        self.cmd = chatview_mod.TermChatResumeSessionCommand(self.window)
        self.cmd.window = self.window

    def tearDown(self):
        chat_threads.clear()

    def _run_and_select(self, index, **kwargs):
        with patch.object(chatview_mod.TermChatResumeSessionCommand, "_load_sessions",
                          return_value=SESSIONS), \
             patch.object(chatview_mod, "get_best_dir", return_value="/work"), \
             patch.object(chatview_mod.sublime, "set_timeout", side_effect=lambda fn, _d=0: fn()), \
             patch.object(chatview_mod.sublime, "load_settings", return_value=_FakeViewSettings()):
            self.cmd.run(**kwargs)
            items, on_select = self.window.show_quick_panel.call_args[0][:2]
            on_select(index)
        return self.window.show_quick_panel.call_args

    def test_default_resume_replaces_current_conversation(self):
        self._run_and_select(0)

        self.current_session.reload_agent.assert_called_once_with(
            session_id_override="aaaaaaaa-1111", quiet=False
        )
        self.assertEqual(self.current_settings.get(chatview_mod.CHAT_SESSION_ID), "aaaaaaaa-1111")
        self.window.run_command.assert_not_called()

    def test_new_thread_resume_keeps_current_conversation(self):
        call = self._run_and_select(0, new_thread=True)

        self.assertIn("in a new thread", call[1]["placeholder"])
        self.window.run_command.assert_called_once_with(
            "term_chat_new_thread", {"title": "Fix login bug", "cwd": "/work"}
        )
        self.current_session.reload_agent.assert_not_called()
        self.assertEqual(self.current_settings.get(chatview_mod.CHAT_SESSION_ID), "current-session")

        # New thread keeps the listed agent (codex), not the window default (claude).
        self.assertEqual(self.new_settings.get(chatview_mod.CHAT_AGENT), "codex")
        self.assertEqual(self.new_settings.get(chatview_mod.CHAT_SESSION_ID), "aaaaaaaa-1111")
        self.new_session.reload_agent.assert_called_once_with(
            session_id_override="aaaaaaaa-1111", quiet=False
        )

    def test_new_thread_title_is_truncated(self):
        self._run_and_select(1, new_thread=True)

        title = self.window.run_command.call_args[0][1]["title"]
        self.assertEqual(title, "x" * 40)

    def test_new_thread_focuses_tab_already_showing_session(self):
        open_view, _ = _make_fake_view(
            view_id=12,
            window=self.window,
            initial_settings={
                chatview_mod.CHAT_VIEW_FLAG: True,
                chatview_mod.CHAT_SESSION_ID: "aaaaaaaa-1111",
            },
        )
        self.window.views.return_value = [self.current_view, open_view]

        self._run_and_select(0, new_thread=True)

        self.window.focus_view.assert_called_once_with(open_view)
        self.window.run_command.assert_not_called()
        self.current_session.reload_agent.assert_not_called()


if __name__ == "__main__":
    unittest.main()
