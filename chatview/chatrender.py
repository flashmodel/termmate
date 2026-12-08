"""
Chat view rendering helpers and quick popup manager for TermMate.
"""

import html
import logging
import sys

import sublime

from .md_render import (
    FOLD_TERMINATOR,
    MarkdownFormatter,
    balance_html_tags,
    preprocess_response_markdown,
    render_ordered_lists_as_html,
    strip_list_separators,
)
from .utils import open_markdown_link

try:
    import mdpopups
    HAS_MDPOPUPS = True
except ImportError:
    mdpopups = None
    HAS_MDPOPUPS = False

LOG = logging.getLogger("TermMate")

SETTINGS_FILE = "TermMate.sublime-settings"
AGENT_SEPARATOR = "⋅⋅⋅"

# Sublime view settings keys
CHAT_LAST_Y = "chatview_last_y"
CHAT_AUTOSCROLL = "chatview_autoscroll"

# Sublime region / PhantomSet keys and prefixes
# Quick popup attaches to arbitrary source views (keep main-compatible names)
ANCHOR_KEY = "termmate_quick_popup_anchor"
SLOT_PHANTOM_KEY = "termmate_quick_popup_slot"

# ChatView table & response keys (aligned with chatview_* convention on main)
TABLE_PHANTOM_KEY = "chatview_tables"
TABLE_REGION_PREFIX = "chatview_table_"
RESPONSE_PHANTOM_KEY = "chatview_responses"
RESPONSE_REGION_PREFIX = "chatview_response_"
RESPONSE_PERSISTENT_REGIONS_KEY = "chatview_response_regions"


def get_view_content_width(view):
    """Return usable column width for wrapping/rendering in view, or None."""
    try:
        wrap_width = view.settings().get("wrap_width", 0)
        if (
            isinstance(wrap_width, int)
            and not isinstance(wrap_width, bool)
            and wrap_width > 0
        ):
            return max(20, wrap_width - 4)

        viewport_width, _ = view.viewport_extent()
        character_width = view.em_width()
        if viewport_width > 0 and character_width > 0:
            return max(20, int(viewport_width / character_width) - 4)
    except Exception:
        pass
    return None


def reset_autoscroll(view):
    """Re-enable bottom auto-scroll and clear tracked viewport position."""
    settings = view.settings()
    settings.set(CHAT_AUTOSCROLL, True)
    settings.erase(CHAT_LAST_Y)


def update_autoscroll(view, follow):
    """Scroll to bottom when following, and record viewport y for direction sensing."""
    if follow:
        view.show(view.size())
        sublime.set_timeout(
            lambda: view.settings().set(
                CHAT_LAST_Y, view.viewport_position()[1]
            ),
            0,
        )
    else:
        _, y = view.viewport_position()
        view.settings().set(CHAT_LAST_Y, y)


def should_autoscroll(view):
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


def extract_diff_fold_ranges(text, limit, preview_lines=0):
    """Return relative offset ranges (start, end) for complete, over-limit fenced diff blocks.

    When preview_lines > 0, the opening fence and up to preview_lines remain
    visible, folding remaining lines on an indented new line. When preview_lines
    is 0, all diff content is folded directly at the end of the diff line.

    Incomplete fences are deliberately ignored because chat output may arrive
    in streaming chunks.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        return []

    if (
        not isinstance(preview_lines, int)
        or isinstance(preview_lines, bool)
        or preview_lines < 0
    ):
        preview_lines = 0

    ranges = []
    opening = None
    diff_lines = 0
    fold_start = None
    offset = 0
    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        stripped = content.strip()
        if opening is None:
            if (len(content) - len(content.lstrip(" ")) <= 3
                    and stripped.startswith("```")
                    and stripped.lstrip("`").strip() == "diff"):
                opening_indent = len(content) - len(content.lstrip(" "))
                fence_len = len(stripped) - len(stripped.lstrip("`"))
                opening = (fence_len, opening_indent)
                diff_lines = 0
                fold_start = offset + len(content) if preview_lines == 0 else None
        elif stripped and set(stripped) == {"`"}:
            fence_length = len(stripped)
            if fence_length >= opening[0]:
                if diff_lines > limit and fold_start is not None:
                    end_pos = offset + len(content)
                    if end_pos > fold_start:
                        ranges.append((fold_start, end_pos))
                opening = None
                fold_start = None
        else:
            diff_lines += 1
            if preview_lines > 0 and diff_lines == preview_lines + 1:
                line_indent = len(content) - len(content.lstrip(" "))
                fold_start = offset + min(opening[1], line_indent)
        offset += len(line)
    return ranges


class TablePhantomManager:
    """Own folded Markdown table regions and their HTML phantoms."""

    REGION_PREFIX = TABLE_REGION_PREFIX

    def __init__(self, view):
        self.view = view
        self.phantom_set = sublime.PhantomSet(view, TABLE_PHANTOM_KEY)
        self.entries = []
        self._hidden = set()
        self.next_id = 0

    def add(self, region, table_html):
        key = self.REGION_PREFIX + str(self.next_id)
        self.next_id += 1
        self.view.add_regions(
            key,
            [region],
            flags=sublime.HIDDEN,
        )
        self.entries.append((key, table_html))
        self.view.fold(region)
        self._update()

    def _update(self):
        phantoms = []
        active_entries = []
        for key, table_html in self.entries:
            regions = self.view.get_regions(key)
            if not regions:
                self._hidden.discard(key)
                continue
            region = regions[0]
            active_entries.append((key, table_html))
            if key in self._hidden:
                continue
            # Anchor at the fold's end boundary so the phantom itself is not
            # swallowed by the folded region.
            anchor = sublime.Region(region.end(), region.end())
            phantoms.append(sublime.Phantom(
                anchor,
                table_html,
                sublime.LAYOUT_BLOCK,
            ))
        self.entries = active_entries
        self.phantom_set.update(phantoms)

    def sync_response_region(self, resp_region, raw_mode):
        """Show/re-fold or hide table phantoms enclosed in a response region."""
        changed = False
        for key, _ in self.entries:
            regions = self.view.get_regions(key)
            if not regions:
                continue
            reg = regions[0]
            if reg.begin() >= resp_region.begin() and reg.end() <= resp_region.end():
                if raw_mode:
                    self.view.fold(reg)
                    if key in self._hidden:
                        self._hidden.discard(key)
                        changed = True
                elif key not in self._hidden:
                    self._hidden.add(key)
                    changed = True
        if changed:
            self._update()

    def has_table_ending_at(self, point):
        """Return True if an active visible HTML table ends at point."""
        for key, _ in self.entries:
            if key in self._hidden:
                continue
            regions = self.view.get_regions(key)
            if regions and regions[0].end() == point:
                return True
        return False

    def refresh(self):
        """Redraw all table phantoms using their cached HTML."""
        self._update()

    def truncate(self, cut_point):
        kept = []
        for key, table_html in self.entries:
            regions = self.view.get_regions(key)
            if regions and regions[0].end() < cut_point:
                kept.append((key, table_html))
            else:
                self._hidden.discard(key)
                self.view.erase_regions(key)
        self.entries = kept
        self._update()

    def clear(self):
        for key, _ in self.entries:
            for reg in self.view.get_regions(key):
                self.view.unfold(reg)
            self.view.erase_regions(key)
        self.entries = []
        self._hidden.clear()
        self.phantom_set.update([])


COMPACT_SLOT_HEIGHT = 72


class QuickOutputPopup:
    """Manages an mdpopups popup attached to a source editor view."""

    def __init__(self, window, source_view, chat_view_id, prompt=None, chat_title=None):
        self.window = window
        self.source_view = source_view
        self.chat_view_id = chat_view_id
        self.chat_title = chat_title

        self.buffer = ""
        self.is_active = True
        self.is_visible = False
        self.is_finished = False
        self.is_expanded = False
        self.user_dismissed = False
        self._is_updating_popup = False
        self._render_timer_scheduled = False
        self._last_viewport_pos = None
        self._scroll_restore_generation = 0
        self.max_w, self.full_height = self._calculate_dimensions()
        self.slot_height = COMPACT_SLOT_HEIGHT
        self.popup_css = self._build_popup_css()
        self._last_slot_state = None
        self._last_rendered_state = None
        self.phantom_set = (
            sublime.PhantomSet(source_view, SLOT_PHANTOM_KEY)
            if hasattr(sublime, "PhantomSet")
            else None
        )

        sel = source_view.sel()[0] if source_view.sel() else sublime.Region(0, 0)
        self.target_point = self._calculate_target_point(source_view, sel)

        source_view.add_regions(
            ANCHOR_KEY,
            [sublime.Region(self.target_point, self.target_point)],
            flags=sublime.HIDDEN | sublime.PERSISTENT,
        )

    @staticmethod
    def _calculate_target_point(source_view, sel):
        """Align to column 0 of cursor line, or 2 lines below top if cursor off-screen."""
        if not source_view or not source_view.is_valid():
            return 0

        cursor_point = sel.b if isinstance(getattr(sel, "b", None), int) else sel.end()
        visible = source_view.visible_region()

        # If cursor is within visible viewport, align to line start (column 0)
        if visible.begin() <= cursor_point <= visible.end():
            cursor_line = source_view.line(cursor_point)
            line_begin = cursor_line.begin()
            return line_begin if isinstance(line_begin, int) else cursor_point

        # If cursor is off-screen, anchor 2 lines below top of visible viewport
        top_row, _ = source_view.rowcol(visible.begin())
        max_row, _ = source_view.rowcol(source_view.size())
        target_row = min(max_row, top_row + 2)
        return source_view.text_point(target_row, 0)

    def _calculate_dimensions(self):
        """Calculate responsive max_width and max_height based on viewport extent."""
        if not self.source_view or not self.source_view.is_valid():
            return 800, 420

        try:
            viewport_w, viewport_h = self.source_view.viewport_extent()
            max_w = min(850, max(400, int(viewport_w - 40)))
            max_h = min(560, max(260, int(viewport_h * 0.50)))
            return max_w, max_h
        except Exception:
            return 800, 420

    def _get_anchor_point(self):
        if self.source_view and self.source_view.is_valid():
            regions = self.source_view.get_regions(ANCHOR_KEY)
            if regions:
                return regions[0].b
        return self.target_point

    def _get_viewport_pos(self):
        if not self.source_view or not self.source_view.is_valid():
            return None
        try:
            pos = self.source_view.viewport_position()
            if isinstance(pos, (tuple, list)) and len(pos) >= 2:
                if isinstance(pos[0], (int, float)) and isinstance(pos[1], (int, float)):
                    return (float(pos[0]), float(pos[1]))
        except Exception:
            pass
        return None

    def _ensure_visible_space(self):
        """Scroll anchor to center if remaining space below is insufficient."""
        if not self.source_view or not self.source_view.is_valid():
            return
        try:
            point = self._get_anchor_point()
            layout_pos = self.source_view.text_to_layout(point)
            if not isinstance(layout_pos, (tuple, list)) or len(layout_pos) < 2:
                return
            point_y = layout_pos[1]
            vp = self.source_view.viewport_position()
            ve = self.source_view.viewport_extent()
            if (
                not isinstance(vp, (tuple, list))
                or len(vp) < 2
                or not isinstance(ve, (tuple, list))
                or len(ve) < 2
            ):
                return
            vy, vh = vp[1], ve[1]
            if (
                not isinstance(point_y, (int, float))
                or not isinstance(vy, (int, float))
                or not isinstance(vh, (int, float))
            ):
                return
            space_below = vh - (point_y - vy)
            if space_below < self.full_height + 40:
                offset_px = 60
                target_vy = max(0.0, point_y - (vh * 0.50 - offset_px))
                self.source_view.set_viewport_position((vp[0], target_vy), False)
        except Exception:
            pass

    def open(self):
        if not HAS_MDPOPUPS or not self.source_view or not self.source_view.is_valid():
            return
        self._ensure_visible_space()
        self._do_render()

    def resume(self):
        """Resume displaying the popup if the view regained focus and wasn't dismissed."""
        if not self.is_active or self.user_dismissed:
            return
        self.is_visible = False
        self._last_rendered_state = None
        self._do_render()

    def _expand_to_full(self):
        if self.is_expanded:
            return
        self.is_expanded = True
        self.slot_height = self.full_height
        self.popup_css = self._build_popup_css()

    def append(self, text):
        if not self.is_active or self.is_finished or self.user_dismissed:
            return
        self.buffer += text
        if not self.is_expanded and self.buffer.strip():
            self._expand_to_full()
        self._schedule_render()

    def finish(self):
        if not self.is_active:
            return
        self.is_finished = True
        self._render_timer_scheduled = False
        if not self.is_expanded and self.buffer.strip():
            self._expand_to_full()
        if not self.user_dismissed:
            self._do_render()

    def close(self):
        self.is_active = False
        self._cleanup_anchors()
        if self.source_view and self.source_view.is_valid() and HAS_MDPOPUPS:
            try:
                mdpopups.hide_popup(self.source_view)
            except Exception:
                pass
        self.is_visible = False
        self._last_rendered_state = None

    def _cleanup_anchors(self):
        if self.source_view and self.source_view.is_valid():
            self.source_view.erase_regions(ANCHOR_KEY)
        self._clear_slot_phantom()

    def _clear_slot_phantom(self):
        if self.phantom_set is not None and self.source_view and self.source_view.is_valid():
            try:
                self.phantom_set.update([])
            except Exception:
                pass
        self._last_slot_state = None

    def _is_source_view_active(self):
        win = self.window or (self.source_view.window() if self.source_view else None)
        active_view = win.active_view() if win else None
        if (
            active_view is not None
            and active_view != self.source_view
            and isinstance(active_view.id(), int)
            and active_view.id() != self.source_view.id()
        ):
            return False
        return True

    def _is_point_visible(self, point=None):
        if not self.source_view or not self.source_view.is_valid():
            return False
        if point is None:
            point = self._get_anchor_point()
        visible = self.source_view.visible_region()
        if not isinstance(visible.begin(), int):
            return True
        return visible.begin() <= point <= visible.end()

    def _update_slot_phantom(self, point):
        if self.phantom_set is None or not self.source_view or not self.source_view.is_valid():
            return
        state = self.slot_height
        if state == self._last_slot_state:
            return
        self._last_slot_state = state
        slot_html = (
            '<body id="termmate-quick-slot">'
            f'<div style="padding-bottom:{self.slot_height}px">&#160;</div>'
            "</body>"
        )
        try:
            self.phantom_set.update([
                sublime.Phantom(sublime.Region(point, point), slot_html, sublime.LAYOUT_BLOCK)
            ])
        except Exception:
            pass

    def _schedule_render(self):
        if self._render_timer_scheduled:
            return
        self._render_timer_scheduled = True

        def _step():
            self._render_timer_scheduled = False
            if self.is_active and not self.user_dismissed:
                self._do_render()

        sublime.set_timeout(_step, 180)

    def _build_content(self):
        title = "TermMate"
        if self.chat_title and self.chat_title != "Chat View":
            title = f"TermMate · {self.chat_title}"

        status = "Done" if self.is_finished else "Generating..."
        title_box = (
            f'<span class="quick-title-box">'
            f"<strong>[{title}]</strong> <em>{status}</em>"
            f"</span>"
        )
        header = (
            f"{title_box}"
            '<a class="quick-btn quick-btn-chat" href="action:chat">Open in Chat</a>'
            '<a class="quick-btn quick-btn-close" href="action:close">Close</a>'
            '<span class="quick-spacer">&nbsp;</span>'
        )

        body = self.buffer.strip()
        if not body:
            body = "*Waiting for response...*"

        return f"{header}\n\n---\n\n{body}"

    def _build_popup_css(self):
        min_h = max(50, self.slot_height - 16)
        return f"""
        .termmate-quick-popup {{ padding: 8px 12px; min-height: {min_h}px; }}
        .termmate-quick-popup a {{ text-decoration: none; }}
        .termmate-quick-popup .quick-title-box {{
            display: inline-block;
            width: 210px;
            white-space: nowrap;
            overflow: hidden;
            vertical-align: middle;
        }}
        .termmate-quick-popup .quick-btn {{
            display: inline-block;
            padding: 1px 5px;
            border-radius: 3px;
            font-size: 0.85em;
            font-weight: bold;
            vertical-align: middle;
        }}
        .termmate-quick-popup .quick-btn-chat {{
            margin-left: 20px;
            background-color: var(--foreground);
            color: var(--background);
            border: 1px solid var(--foreground);
        }}
        .termmate-quick-popup .quick-btn-close {{
            margin-left: 29px;
            background-color: color(var(--background) blend(var(--foreground) 75%));
            color: var(--foreground);
            border: 1px solid color(var(--foreground) alpha(0.2));
        }}
        .termmate-quick-popup .quick-spacer {{
            display: inline-block;
            padding-left: 30px;
        }}
        """

    def _do_render(self):
        if not self.source_view or not self.source_view.is_valid() or not HAS_MDPOPUPS:
            return
        if not self._is_source_view_active():
            return

        point = self._get_anchor_point()
        if not self._is_point_visible(point):
            return

        content = self._build_content()
        self._update_slot_phantom(point)
        flags = (
            sublime.COOPERATE_WITH_AUTO_COMPLETE
            | getattr(sublime, "KEEP_ON_SELECTION_MODIFIED", 0)
        )

        render_state = (content, self.slot_height)
        try:
            self._is_updating_popup = True
            if mdpopups.is_popup_visible(self.source_view):
                if render_state != self._last_rendered_state:
                    mdpopups.update_popup(
                        self.source_view,
                        content,
                        md=True,
                        css=self.popup_css,
                        wrapper_class="termmate-quick-popup",
                    )
                    self._last_rendered_state = render_state
                self.is_visible = True
            else:
                mdpopups.show_popup(
                    self.source_view,
                    content,
                    md=True,
                    css=self.popup_css,
                    flags=flags,
                    location=point,
                    max_width=self.max_w,
                    max_height=self.full_height,
                    on_navigate=self._on_navigate,
                    on_hide=self._on_hide,
                    wrapper_class="termmate-quick-popup",
                )
                self._last_rendered_state = render_state
                self.is_visible = True
            self._last_viewport_pos = self._get_viewport_pos()
            sublime.set_timeout(self._sync_viewport_pos, 0)
        except Exception:
            pass
        finally:
            self._is_updating_popup = False

    def _sync_viewport_pos(self):
        if self.is_active and self.is_visible:
            self._last_viewport_pos = self._get_viewport_pos()

    def _schedule_scroll_restore(self, delay=150):
        """Restore popup after scrolling settles if anchor is still visible."""
        if not self.is_active or self.user_dismissed:
            return
        self._scroll_restore_generation += 1
        gen = self._scroll_restore_generation

        def _restore():
            if gen != self._scroll_restore_generation:
                return
            if not self.is_active or self.user_dismissed or self.is_visible:
                return
            if not self.source_view or not self.source_view.is_valid():
                return
            point = self._get_anchor_point()
            if self._is_source_view_active() and self._is_point_visible(point):
                self._do_render()

        sublime.set_timeout(_restore, delay)

    def _on_navigate(self, href):
        if href == "action:chat":
            self.user_dismissed = True
            self.close()
            if self.window and self.chat_view_id:
                chat_view = next(
                    (v for v in self.window.views() if v.id() == self.chat_view_id),
                    None,
                )
                if chat_view:
                    self.window.focus_view(chat_view)
        elif href == "action:close":
            self.user_dismissed = True
            self.close()

    def _on_hide(self):
        self.is_visible = False
        self._last_rendered_state = None
        if not self.is_active or self.user_dismissed:
            return
        if self._is_updating_popup:
            return

        # Check if popup was hidden due to viewport scrolling
        current_pos = self._get_viewport_pos()
        scrolled = False
        if current_pos is not None and self._last_viewport_pos is not None:
            dx = abs(current_pos[0] - self._last_viewport_pos[0])
            dy = abs(current_pos[1] - self._last_viewport_pos[1])
            if dx > 2.0 or dy > 2.0:
                scrolled = True

        if scrolled:
            point = self._get_anchor_point()
            if self._is_point_visible(point):
                self._schedule_scroll_restore()
            elif self.is_finished:
                self.close()
            return

        # Hide while source view and anchor are visible means user dismissed
        # the popup (e.g. click in editor or Esc).
        if self._is_source_view_active() and self._is_point_visible():
            self.user_dismissed = True
            self.close()


class QuickOutputPopupManager:
    """Manages mdpopups instances for inline quick prompt output."""

    def __init__(self):
        self._active_popups = {}

    @property
    def is_available(self):
        return HAS_MDPOPUPS

    def start(self, window, source_view, chat_view_id, prompt=None, chat_title=None):
        self.close(chat_view_id)
        popup = QuickOutputPopup(
            window, source_view, chat_view_id, prompt=prompt, chat_title=chat_title
        )
        self._active_popups[chat_view_id] = popup
        popup.open()
        return popup

    def on_view_activated(self, view):
        if not view or not view.is_valid():
            return
        for popup in list(self._active_popups.values()):
            if popup.source_view and popup.source_view.id() == view.id():
                if popup.is_active and not popup.user_dismissed and not popup.is_visible:
                    popup.resume()

    def on_view_closed(self, view):
        if not view:
            return
        for chat_id, popup in list(self._active_popups.items()):
            if popup.source_view and popup.source_view.id() == view.id():
                popup.close()
                self._active_popups.pop(chat_id, None)

    def append(self, chat_view_id, text):
        popup = self._active_popups.get(chat_view_id)
        if popup:
            popup.append(text)

    def finish(self, chat_view_id):
        popup = self._active_popups.get(chat_view_id)
        if popup:
            popup.finish()

    def close(self, chat_view_id):
        popup = self._active_popups.pop(chat_view_id, None)
        if popup:
            popup.close()

    def get(self, chat_view_id):
        return self._active_popups.get(chat_view_id)


quick_popup_manager = QuickOutputPopupManager()


RAW_TOP_TOGGLE_MIN_HEIGHT_PX = 400
PREVIEW_FOLD_MARKER_EM = 3

RAW_SWITCH_CSS = """
.chat-raw-top-bar {
    margin: 0;
    padding: 2px 0 0 0;
    line-height: 1.45;
}
.chat-raw-top-inline,
.chat-raw-bottom-inline,
.chat-preview-top-inline {
    line-height: 1;
}
a.chat-toggle-link {
    text-decoration: none;
}
.switch-pill {
    display: inline-block;
    border: 1px solid color(var(--foreground) alpha(0.32));
    background-color: color(var(--background) blend(var(--foreground) 90%));
    border-radius: 3px;
    padding: 2px;
    font-size: 0.72em;
    font-family: var(--font-mono);
    line-height: 1.35;
}
.switch-active {
    display: inline-block;
    padding: 1px 6px;
    border-radius: 2px;
    font-weight: bold;
    color: var(--accent);
    background-color: color(var(--background) blend(var(--foreground) 76%));
    line-height: 1.35;
}
a.switch-target {
    display: inline-block;
    padding: 1px 6px;
    color: color(var(--foreground) alpha(0.60));
    line-height: 1.35;
}
a.switch-subtle {
    display: inline-block;
    margin: 0;
    padding: 0;
    font-size: 1.05em;
    font-family: var(--font-mono);
    color: color(var(--cyanish) alpha(0.65));
    line-height: 1;
}
.chat-raw-bottom-inline a.switch-subtle {
    padding: 0 0.4em 0 0.8em;
}
"""

RESPONSE_CSS = """
div.mdpopups {
    padding: 0;
    margin: 0;
    background-color: transparent;
}
div.mdpopups .termmate-response-preview {
    display: block;
    border-top: none;
    border-bottom: 1px solid color(var(--foreground) alpha(0.10));
    border-left: none;
    border-right: none;
    background-color: var(--background);
    padding: 0.45rem 0.85rem 0.25rem 0;
    margin: 0.15rem 0 0 0;
    font-family: var(--font-mono);
    line-height: 1.35;
    font-size: 1rem;
}
div.mdpopups .termmate-response-preview a,
div.mdpopups .termmate-response-preview a code {
    color: var(--bluish);
    text-decoration: underline;
}
div.mdpopups .termmate-response-preview ul {
    padding-left: 1.2rem;
}
div.mdpopups .termmate-response-preview .chat-ol {
    display: block;
    margin: 0.6rem 0;
    padding-left: 1.2rem;
}
div.mdpopups .termmate-response-preview .chat-ol-num {
    display: inline-block;
    margin-left: -1.1rem;
}
div.mdpopups .termmate-response-preview .chat-li {
    display: block;
    margin: 0.25rem 0;
    line-height: 1.35;
}
div.mdpopups .termmate-response-preview .chat-li p {
    margin: 0.3rem 0;
}
div.mdpopups .termmate-response-preview code {
    font-size: 0.9em;
    background-color: color(var(--background) blend(var(--foreground) 90%));
    padding: 0 0.25rem;
    border-radius: 3px;
}
div.mdpopups .termmate-response-preview pre {
    font-size: 0.94em;
    line-height: 1.4;
    background-color: color(var(--background) blend(var(--foreground) 92%));
    border: 1px solid color(var(--foreground) alpha(0.18));
    border-radius: 5px;
    padding: 0.65rem 0.85rem;
    margin: 0.75rem 0;
}
div.mdpopups .termmate-response-preview div.highlight,
div.mdpopups .termmate-response-preview pre code {
    background-color: transparent;
    border-style: none;
    border-width: 0;
    border-radius: 0;
    padding: 0;
    margin: 0;
}
div.mdpopups .termmate-response-preview pre code {
    font-size: 1em;
}
div.mdpopups .termmate-response-preview .chat-tool-group,
div.mdpopups .termmate-response-preview .chat-tool-sep {
    display: block;
}
div.mdpopups .termmate-response-preview .chat-tool-group,
div.mdpopups .termmate-response-preview .chat-tool-sep,
div.mdpopups .termmate-response-preview .chat-tool-line {
    margin: 0;
    padding: 0;
}
div.mdpopups .termmate-response-preview .chat-tool-sep {
    font-size: 1rem;
    line-height: 1;
}
div.mdpopups .termmate-response-preview .chat-tool-line {
    font-family: var(--font-mono);
    font-size: 1rem;
    line-height: 1.35;
    color: color(var(--foreground) alpha(0.75));
}
div.mdpopups .termmate-response-preview .chat-tool-bullet,
div.mdpopups .termmate-response-preview .chat-tool-name {
    {{ 'entity.name.function.chatview' | css('color') }}
    {{ 'entity.name.function.chatview' | css('font-weight') }}
}
div.mdpopups .termmate-response-preview .chat-tool-bullet {
    padding-right: 2px;
}
div.mdpopups .termmate-response-preview a.chat-tool-link {
    color: color(var(--bluish) alpha(0.85));
    text-decoration: none;
}
"""

PREVIEW_SWITCH_CSS = """
div.mdpopups .termmate-response-card,
div.mdpopups .termmate-response-top-spacer,
div.mdpopups .termmate-response-switch-bar {
    display: block;
    margin: 0;
    border: none;
    background-color: transparent;
}
div.mdpopups .termmate-response-card {
    padding: 0;
}
div.mdpopups .termmate-response-top-spacer {
    padding: 0.65rem 0 0 0;
}
div.mdpopups .termmate-response-switch-bar {
    padding: 2px 0 6px 0;
    font-size: 1rem;
    line-height: 1.45rem;
}
div.mdpopups .chat-switch-bar-top {
    text-align: left;
    margin: 0;
    padding: 2px 0 4px 0;
    line-height: 1.45rem;
}
div.mdpopups a.chat-toggle-link {
    text-decoration: none;
}
div.mdpopups .switch-pill {
    display: inline-block;
    border: 1px solid color(var(--foreground) alpha(0.32));
    background-color: color(var(--background) blend(var(--foreground) 90%));
    border-radius: 3px;
    padding: 2px 3px;
    font-size: 0.72rem;
    font-family: var(--font-mono);
    line-height: 1.05rem;
}
div.mdpopups .switch-active {
    display: inline-block;
    padding: 1px 6px;
    border-radius: 2px;
    font-weight: bold;
    font-size: 0.72rem;
    color: var(--accent);
    background-color: color(var(--background) blend(var(--foreground) 76%));
    line-height: 0.9rem;
}
div.mdpopups a.switch-target {
    display: inline-block;
    padding: 1px 6px;
    font-size: 0.72rem;
    color: color(var(--foreground) alpha(0.60));
    background-color: transparent;
    line-height: 0.9rem;
}
div.mdpopups .termmate-response-preview .chat-card-footer {
    display: block;
    text-align: left;
    margin: 0;
    padding: 0;
    line-height: 1.0rem;
}
div.mdpopups .termmate-response-preview .chat-card-footer a.switch-subtle {
    display: inline-block;
    margin: 0;
    padding: 0 10px 0 0;
    font-size: 1.05rem;
    font-family: var(--font-mono);
    color: color(var(--cyanish) alpha(0.65));
    background-color: transparent;
    text-decoration: none;
    line-height: 1.05rem;
}
"""

PREVIEW_CARD_CSS = RESPONSE_CSS + PREVIEW_SWITCH_CSS


def _render_switch_html(key, is_raw=True, is_top=True, show_toolbar=False):
    """Build top segmented switch pill or subtle single-target icon link."""
    esc_key = html.escape(key, quote=True)
    suffix = ":top" if is_top else ":bottom"
    target_href = f"toggle:{esc_key}{suffix}"
    if not is_top or not show_toolbar:
        label = "◫&nbsp;&nbsp;" if is_raw else "‹›&nbsp;"
        title = "Switch to Markdown preview" if is_raw else "Switch to raw Markdown"
        return (
            f'<a class="switch-subtle chat-toggle-link" href="{target_href}" '
            f'title="{title}">{label}</a>'
        )
    raw_label = "&nbsp;&nbsp;raw&nbsp;&nbsp;"
    preview_label = "preview"
    if is_raw:
        left = f'<span class="switch-active">{raw_label}</span>'
        right = (
            f'<a class="switch-target chat-toggle-link" href="{target_href}" '
            f'title="Switch to Markdown preview">{preview_label}</a>'
        )
    else:
        left = (
            f'<a class="switch-target chat-toggle-link" href="{target_href}" '
            f'title="Switch to raw Markdown">{raw_label}</a>'
        )
        right = f'<span class="switch-active">{preview_label}</span>'
    return f'<span class="switch-pill">{left}{right}</span>'


def _inline_phantom_html(
    body_id, span_cls, switch_html, css, right_spacer_px=0
):
    """Wrap a switch link for native minihtml LAYOUT_INLINE phantom rendering."""
    spacer_html = (
        f'<span style="display:inline-block;width:{int(right_spacer_px)}px;">'
        "</span>"
        if right_spacer_px > 0
        else ""
    )
    return (
        f'<body id="{body_id}" style="margin:0;padding:0;">'
        f"<style>{css}</style>"
        f'<span class="{span_cls}">{spacer_html}{switch_html}</span>'
        "</body>"
    )


def _raw_toggle_html(
    key, is_top=True, show_toolbar=False, right_spacer_px=0
):
    """Build native minihtml toggle bar for raw mode using position-specific CSS."""
    switch_html = _render_switch_html(
        key, is_raw=True, is_top=is_top, show_toolbar=show_toolbar
    )
    if not is_top:
        return _inline_phantom_html(
            "chatview-raw-toggle-bottom",
            "chat-raw-bottom-inline",
            switch_html,
            RAW_SWITCH_CSS,
        )
    if not show_toolbar:
        return _inline_phantom_html(
            "chatview-raw-toggle-top",
            "chat-raw-top-inline",
            switch_html,
            RAW_SWITCH_CSS,
            right_spacer_px=right_spacer_px,
        )
    return (
        '<body id="chatview-raw-toggle-top" style="margin:0;padding:2px 0 6px 0;">'
        f"<style>{RAW_SWITCH_CSS}</style>"
        f'<div class="chat-raw-top-bar">{switch_html}</div>'
        "</body>"
    )


def _preview_toggle_html(key):
    """Build a top switch toolbar fragment for a combined preview card phantom."""
    pill_html = _render_switch_html(
        key, is_raw=False, is_top=True, show_toolbar=True
    )
    return (
        '<div class="termmate-response-switch-bar">'
        f'<div class="chat-switch-bar-top">{pill_html}</div>'
        "</div>"
    )


def _preview_footer_html(key):
    """Build an inside-card bottom switch footer for a preview card."""
    switch_html = _render_switch_html(
        key, is_raw=False, is_top=False, show_toolbar=False
    )
    return f'<div class="chat-card-footer">{switch_html}</div>'


def _preview_top_inline_html(key, right_spacer_px=0):
    """Build native minihtml inline toggle phantom placed after ⋅⋅⋅⋯ in preview."""
    switch_html = _render_switch_html(
        key, is_raw=False, is_top=True, show_toolbar=False
    )
    return _inline_phantom_html(
        "chatview-preview-toggle-top",
        "chat-preview-top-inline",
        switch_html,
        RAW_SWITCH_CSS,
        right_spacer_px=right_spacer_px,
    )


class _BasePhantomView:
    """Shared PhantomSet lifecycle and line helpers for raw and preview views."""

    def __init__(self, view, on_navigate):
        self.view = view
        self.on_navigate = on_navigate

    def _first_line_is_separator(self, region):
        """Return (is_separator_or_blank, first_line_region) for region.begin()."""
        line_reg = self.view.line(region.begin())
        line_text = self.view.substr(line_reg).strip()
        return (not line_text or line_text == AGENT_SEPARATOR), line_reg

    def _right_alignment_spacer(self, line_reg, lead_em=0):
        """Return inline spacer width that keeps a top switch icon near viewport right."""
        vx, _ = self.view.viewport_position()
        vw, _ = self.view.viewport_extent()
        # Measure from line start rather than line end: an already-mounted
        # LAYOUT_INLINE phantom at line_reg.end() shifts text_to_layout(end)
        # to the right edge and would collapse the spacer to 0.
        ax, _ = self.view.text_to_layout(line_reg.begin())
        em = self.view.em_width()
        if vw <= 0 or em <= 0:
            return 0
        line_chars = len(self.view.substr(line_reg))
        # Reserve icon width (~3em at 1.05x) plus 2em margin so minihtml
        # font metric differences cannot wrap the icon onto the next line.
        reserved = em * (3 * 1.05 + 2 + line_chars + lead_em)
        return max(0, int(vx + vw - ax - reserved))

    def _set_phantoms(self, store, cls, suffix, key, phantoms):
        ps = store.get(key)
        if ps is None:
            ps = cls(self.view, f"{RESPONSE_PHANTOM_KEY}:{suffix}:{key}")
            store[key] = ps
        ps.update(phantoms)

    @staticmethod
    def _clear_phantom_set(store, key):
        ps = store.pop(key, None)
        if ps is not None:
            ps.update([])


class RawPhantomView(_BasePhantomView):
    """Manage raw-mode top and bottom toggle phantoms for response entries."""

    def __init__(self, view, on_navigate):
        super().__init__(view, on_navigate)
        self.phantom_sets = {}

    def show(self, key, region, show_toolbar=False, include_bottom=True):
        """Render and mount raw toggle phantoms for key."""
        phantoms = []
        if self._enable_top_toggle(region, show_toolbar):
            phantoms.append(self._build_top_phantom(key, region, show_toolbar))
        if include_bottom:
            phantoms.append(
                sublime.Phantom(
                    self._bottom_anchor(region),
                    _raw_toggle_html(key, is_top=False),
                    sublime.LAYOUT_INLINE,
                    on_navigate=self.on_navigate,
                )
            )
        if phantoms:
            self._set_phantoms(
                self.phantom_sets, sublime.PhantomSet, "raw", key, phantoms
            )
        else:
            self.clear(key)

    def show_top_only(self, key, region, show_toolbar=False):
        """Keep only the top raw toggle phantom during deferred fold."""
        if key in self.phantom_sets:
            self.show(
                key, region, show_toolbar=show_toolbar, include_bottom=False
            )

    def clear(self, key):
        """Clear all raw phantoms associated with key."""
        self._clear_phantom_set(self.phantom_sets, key)

    def _enable_top_toggle(self, region, show_toolbar=False):
        """Return True when the raw top toggle should be shown."""
        if show_toolbar:
            return True
        is_sep, _ = self._first_line_is_separator(region)
        if not is_sep:
            return False
        start_y = self.view.text_to_layout(region.begin())[1]
        end_y = self.view.text_to_layout(region.end())[1]
        return (
            max(0, end_y - start_y) + self.view.line_height()
            >= RAW_TOP_TOGGLE_MIN_HEIGHT_PX
        )

    def _build_top_phantom(self, key, region, show_toolbar):
        top_anchor, top_layout = self._top_layout(
            region, show_toolbar=show_toolbar
        )
        spacer_px = (
            0
            if show_toolbar
            else self._right_alignment_spacer(self.view.line(top_anchor.begin()))
        )
        return sublime.Phantom(
            top_anchor,
            _raw_toggle_html(
                key,
                is_top=True,
                show_toolbar=show_toolbar,
                right_spacer_px=spacer_px,
            ),
            top_layout,
            on_navigate=self.on_navigate,
        )

    def _top_layout(self, region, show_toolbar=False):
        """Place raw top icon inline after ⋅⋅⋅, or as a block when toolbar is on."""
        is_sep, line_reg = self._first_line_is_separator(region)
        if not is_sep:
            anchor_pt = max(0, line_reg.begin() - 1)
            return sublime.Region(anchor_pt, anchor_pt), sublime.LAYOUT_BLOCK
        top_pt = line_reg.end()
        layout = sublime.LAYOUT_BLOCK if show_toolbar else sublime.LAYOUT_INLINE
        return sublime.Region(top_pt, top_pt), layout

    def _bottom_anchor(self, region):
        """Return zero-width region at the end of the last non-blank line."""
        end = region.end()
        if end > region.begin():
            # Keep bottom toggle on the blank/NBSP line below a trailing HTML table
            line_reg = self.view.line(end)
            if (
                line_reg.begin() > region.begin()
                and not self.view.substr(line_reg).strip()
            ):
                pt = line_reg.begin()
                return sublime.Region(pt, pt)
        pt = end
        probe = self.view.substr(pt - 1) if pt > region.begin() else ""
        if probe:
            while pt > region.begin():
                ch = self.view.substr(pt - 1)
                if not ch or not ch.isspace():
                    break
                pt -= 1
            last_pt = (
                max(region.begin(), pt - 1)
                if pt > region.begin()
                else region.begin()
            )
            line_end = self.view.line(last_pt).end()
            return sublime.Region(line_end, line_end)
        return sublime.Region(end, end)


class PreviewPhantomView(_BasePhantomView):
    """Manage Markdown preview card and top inline toggle phantoms."""

    def __init__(self, view, on_navigate, max_width_getter=None):
        super().__init__(view, on_navigate)
        self.max_width_getter = max_width_getter
        self.phantom_sets = {}
        self.top_phantom_sets = {}
        self._card_css = (
            self._build_card_css() if view is not None else PREVIEW_CARD_CSS
        )

    def show(self, key, region, md_text, show_toolbar=False):
        """Render and mount preview card and optional top inline toggle."""
        # Sync inline top ‹› before mounting block card at region.end() so
        # Sublime lays out LAYOUT_INLINE ahead of LAYOUT_BLOCK at that point.
        include_top = self._sync_top_phantom(
            key, region, show_toolbar=show_toolbar
        )
        anchor = sublime.Region(region.end(), region.end())
        card_phantom = mdpopups.Phantom(
            anchor,
            self._build_card_html(key, md_text, include_top=include_top),
            sublime.LAYOUT_BLOCK,
            md=False,
            css=self._card_css,
            on_navigate=self.on_navigate,
            wrapper_class="termmate-response-card",
        )
        self._set_phantoms(
            self.phantom_sets,
            mdpopups.PhantomSet,
            "preview",
            key,
            [card_phantom],
        )

    def clear(self, key):
        """Clear preview card and top inline toggle phantoms for key."""
        self._clear_phantom_set(self.phantom_sets, key)
        self._clear_phantom_set(self.top_phantom_sets, key)

    _DEFAULT_MONO_FONTS = {"darwin": "Menlo", "win32": "Consolas"}

    def _editor_font_family(self):
        """Return CSS font-family stack matching editor font_face or OS default."""
        raw = self.view.settings().get("font_face", "")
        font_face = (
            "".join(c for c in raw.strip() if c not in '"\';{}')
            if isinstance(raw, str)
            else ""
        )
        if not font_face:
            font_face = self._DEFAULT_MONO_FONTS.get(sys.platform, "")
        prefix = f'"{font_face}", ' if font_face else ""
        return f"{prefix}var(--mdpopups-font-mono), monospace"

    def _build_card_css(self):
        """Append editor-matched font-family override to PREVIEW_CARD_CSS."""
        font_family = self._editor_font_family()
        return (
            f"{PREVIEW_CARD_CSS}\n"
            "div.mdpopups .termmate-response-preview,\n"
            "div.mdpopups .termmate-response-preview code,\n"
            "div.mdpopups .termmate-response-preview pre,\n"
            "div.mdpopups .termmate-response-preview .chat-tool-line {\n"
            f"    font-family: {font_family};\n"
            "}"
        )

    def _get_max_width(self):
        if self.max_width_getter is not None:
            try:
                value = (
                    self.max_width_getter()
                    if callable(self.max_width_getter)
                    else self.max_width_getter
                )
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    return value
            except Exception:
                pass
        return 100

    def _prepare_markdown(self, md_text):
        return preprocess_response_markdown(
            md_text,
            max_width=self._get_max_width(),
        ).strip()

    def _render_body_html(self, md_text):
        """Convert Markdown body HTML via public mdpopups.md2html."""
        processed_md = self._prepare_markdown(md_text)
        body_html = None
        if HAS_MDPOPUPS and mdpopups is not None and hasattr(mdpopups, "md2html"):
            try:
                candidate = mdpopups.md2html(self.view, processed_md)
                if isinstance(candidate, str):
                    body_html = balance_html_tags(
                        render_ordered_lists_as_html(candidate)
                    )
            except Exception as e:
                LOG.error(f"Error rendering preview via mdpopups.md2html: {e}")
        if body_html is None:
            body_html = f"<pre>{html.escape(strip_list_separators(processed_md))}</pre>"
        return body_html

    def _build_card_html(self, key, md_text, include_top=True):
        body_html = self._render_body_html(md_text)
        footer_html = _preview_footer_html(key)
        preview_block = (
            f'<div class="termmate-response-preview">{body_html}{footer_html}</div>'
        )
        if include_top:
            top_bar = _preview_toggle_html(key)
            return f"{top_bar}{preview_block}"
        return f'<div class="termmate-response-top-spacer">{preview_block}</div>'

    def _top_inline_anchor(self, region, show_toolbar=False):
        """Return region.end() for inline ‹› after ⋅⋅⋅⋯, or None for card bar."""
        if show_toolbar:
            return None
        is_sep, _ = self._first_line_is_separator(region)
        if not is_sep:
            return None
        end_pt = region.end()
        return sublime.Region(end_pt, end_pt)

    def _sync_top_phantom(self, key, region, show_toolbar):
        top_anchor = self._top_inline_anchor(
            region, show_toolbar=show_toolbar
        )
        if top_anchor is None:
            self._clear_phantom_set(self.top_phantom_sets, key)
            return show_toolbar
        top_ph = sublime.Phantom(
            top_anchor,
            _preview_top_inline_html(
                key,
                right_spacer_px=self._right_alignment_spacer(
                    self.view.line(region.begin()),
                    lead_em=PREVIEW_FOLD_MARKER_EM,
                ),
            ),
            sublime.LAYOUT_INLINE,
            on_navigate=self.on_navigate,
        )
        self._set_phantoms(
            self.top_phantom_sets,
            sublime.PhantomSet,
            "preview_top",
            key,
            [top_ph],
        )
        return False


class _ViewportScrollAnchor:
    """Capture and restore viewport scroll offsets across response fold/resize."""

    def __init__(self, view):
        self.view = view

    def can_defer_fold(self, region):
        """Return True when the viewport is laid out for deferred fold anchoring."""
        _, _, _, vh = self._viewport_geometry()
        return vh > 0

    def capture(self, region, is_top):
        """Return viewport-relative Y of the top or bottom anchor before toggling."""
        _, vy, _, vh = self._viewport_geometry()
        if vh <= 0:
            return None
        if is_top:
            anchor_y = self._layout_y(self.view.line(region.begin()).begin())
        else:
            anchor_y = self._entry_layout_bounds(region)[1]
        return anchor_y - vy

    def restore(self, region, is_top, pre_screen_y):
        """Restore viewport scroll position around the toggled response anchor."""
        if is_top:
            self._scroll_top(region, pre_screen_y)
        else:
            self._scroll_bottom(region, pre_screen_y)

    def _layout_y(self, point):
        return float(self.view.text_to_layout(point)[1])

    def _viewport_geometry(self):
        vx, vy = self.view.viewport_position()
        vw, vh = self.view.viewport_extent()
        return (float(vx), float(vy), float(vw), float(vh))

    def _line_height(self):
        val = self.view.line_height()
        return float(val) if val > 0 else 20.0

    def _entry_bottom_y(self, region, top_y):
        """Resolve Y below any LAYOUT_BLOCK phantoms anchored at region.end()."""
        bot_line_end = self.view.line(region.end()).end()
        view_size = self.view.size()
        if bot_line_end < view_size:
            after_y = self._layout_y(min(view_size, bot_line_end + 1))
            if after_y >= top_y:
                return after_y
        return max(top_y, float(self.view.layout_extent()[1]))

    def _entry_layout_bounds(self, region):
        top_y = self._layout_y(self.view.line(region.begin()).begin())
        return (top_y, self._entry_bottom_y(region, top_y))

    def _clamp_scroll_past_end(self, target_vy, vh):
        if self.view.settings().get("scroll_past_end", True) is False:
            layout_h = float(self.view.layout_extent()[1])
            return min(target_vy, max(0.0, layout_h - vh))
        return target_vy

    def _scroll_top(self, reg, pre_screen_y):
        top_pt = self.view.line(reg.begin()).begin()
        top_y = self._layout_y(top_pt)
        vx, _, _, vh = self._viewport_geometry()
        if vh <= 0:
            self.view.show(top_pt, False)
            return

        line_h = self._line_height()
        if pre_screen_y is not None:
            desired = max(0.0, min(max(0.0, vh - line_h), pre_screen_y))
        else:
            desired = min(line_h, vh * 0.1)

        target_vy = max(0.0, top_y - desired)
        target_vy = self._clamp_scroll_past_end(target_vy, vh)
        self.view.set_viewport_position((vx, target_vy), False)

    def _scroll_bottom(self, reg, pre_screen_y):
        _, bot_y = self._entry_layout_bounds(reg)
        vx, _, _, vh = self._viewport_geometry()
        if vh <= 0:
            self.view.show(reg.end(), False)
            return

        line_h = self._line_height()
        bottom_pad = min(line_h * 1.5, vh * 0.15)
        max_offset = max(line_h, vh - bottom_pad)
        if pre_screen_y is not None and line_h <= pre_screen_y <= vh + line_h:
            desired = pre_screen_y
        else:
            desired = max_offset

        target_vy = max(0.0, bot_y - desired)
        target_vy = self._clamp_scroll_past_end(target_vy, vh)
        self.view.set_viewport_position((vx, target_vy), False)


class ResponsePhantomManager:
    """Own agent response regions and coordinate raw/preview toggle transitions."""

    REGION_PREFIX = RESPONSE_REGION_PREFIX
    PERSISTENT_REGIONS_KEY = RESPONSE_PERSISTENT_REGIONS_KEY
    _PREVIEW_SETTLE_DELAY_MS = 30

    def __init__(
        self,
        view,
        table_manager=None,
        max_width_getter=None,
        input_start_fn=None,
        cwd_getter=None,
    ):
        self.view = view
        self.max_width_getter = (
            max_width_getter
            if max_width_getter is not None
            else lambda: get_view_content_width(view)
        )
        if table_manager is not None:
            self.table_manager = table_manager
        elif view is not None:
            self.table_manager = TablePhantomManager(view)
        else:
            self.table_manager = None
        self.input_start_fn = input_start_fn
        self._formatter = MarkdownFormatter(
            max_width_getter=self.max_width_getter
        )
        self.cwd_getter = cwd_getter
        self._current_resp_start = None
        self._entries = {}
        self.next_id = 0
        self.raw_view = RawPhantomView(view, self._on_navigate)
        self.preview_view = PreviewPhantomView(
            view,
            self._on_navigate,
            max_width_getter=self.max_width_getter,
        )
        self._scroll_anchor = _ViewportScrollAnchor(view)

    @property
    def is_available(self):
        return bool(HAS_MDPOPUPS and mdpopups is not None and self.view is not None)

    @staticmethod
    def _load_settings():
        return sublime.load_settings(SETTINGS_FILE)

    @property
    def is_enabled(self):
        """Return True if full-response Markdown preview rendering is active."""
        if not self.is_available:
            return False
        return bool(self._load_settings().get("enable_markdown_preview", True))

    def is_default_raw_mode(self):
        """Return True when completed responses start in raw mode."""
        return not bool(
            self._load_settings().get("auto_preview_agent_message", False)
        )

    def is_toolbar_enabled(self):
        """Return True when top response toggles use the full switch toolbar."""
        return bool(self._load_settings().get("show_preview_toolbar", False))

    def should_format_tables(self):
        """Format tables unless preview is enabled with destructive 'bordered' style."""
        if not self.is_enabled:
            return True
        return self._formatter._get_table_style() != "bordered"

    def format_markdown(self, text, flush=False):
        """Format markdown text, preserving raw tables when preview is active."""
        format_tables = self.should_format_tables()
        formatted = self._formatter.format(
            text or "", flush=flush, format_tables=format_tables
        )
        return formatted, self._formatter.take_html_tables()

    @property
    def has_active_response(self):
        """Return True when an in-flight response start offset is recorded."""
        return self._current_resp_start is not None

    def flush_markdown(self):
        """Flush any buffered markdown/table tail without mutating the view."""
        if not (self._formatter.remaining_text or self._formatter.table_buffer):
            return "", []
        return self.format_markdown("", flush=True)

    def mark_start(self, pos):
        """Record the start offset of the active agent response body."""
        if self._current_resp_start is None and self.is_enabled:
            self._current_resp_start = pos

    def on_output_appended(
        self, insert_at, text, html_tables=None, mark_resp_start=False
    ):
        """Handle post-insert response start marking and HTML table phantoms."""
        if mark_resp_start:
            stripped = text.lstrip("\r\n")
            if stripped.startswith(AGENT_SEPARATOR):
                leading = len(text) - len(stripped)
                start_pos = insert_at + leading + len(AGENT_SEPARATOR)
            else:
                start_pos = insert_at
            self.mark_start(start_pos)
        if html_tables and self.table_manager is not None:
            for table in html_tables:
                start = insert_at + table["start"]
                end = insert_at + table["end"]
                self.table_manager.add(
                    sublime.Region(start, end), table["html"]
                )

    def reset_formatter(self):
        """Recreate the owned MarkdownFormatter for a new turn."""
        self._formatter = MarkdownFormatter(
            max_width_getter=self.max_width_getter
        )

    def _output_end(self):
        if self.input_start_fn is not None:
            return self.input_start_fn(self.view, 0) - 1
        return self.view.size()

    def _resolve_region_text(self, resp_start):
        region = self.resolve_region(resp_start, self._output_end())
        if region is None:
            return None, None
        md_text = self.view.substr(region)
        if not md_text or not md_text.strip():
            return None, None
        return region, md_text

    def finalize(self, raw_mode=None):
        """Register the active agent response region from the current buffer."""
        resp_start = self._current_resp_start
        self._current_resp_start = None
        if resp_start is None or not self.is_enabled or not self._is_view_valid():
            return None
        region, md_text = self._resolve_region_text(resp_start)
        if region is None:
            return None
        follow = should_autoscroll(self.view)
        key = self.add(region, md_text, raw_mode=raw_mode)
        if key is not None and follow and not self._resolve_raw_mode(raw_mode):
            self._schedule_autoscroll_bottom()
        return key

    def _schedule_autoscroll_bottom(self):
        # Fold clamps y upward; clear CHAT_LAST_Y so follow-up appends stay
        # attached, then scroll once after async phantom layout finishes.
        self.view.settings().erase(CHAT_LAST_Y)

        def _scroll_bottom(v=self.view):
            if v and v.is_valid() and v.settings().get(CHAT_AUTOSCROLL, True):
                v.show(v.size())
                v.settings().set(CHAT_LAST_Y, v.viewport_position()[1])

        sublime.set_timeout(_scroll_bottom, 50)

    def _sync_persistent_regions(self):
        """Persist all active response bounds on the view for restart recovery."""
        if not self._is_view_valid():
            return
        regions = []
        for key in self._entries:
            reg = self._entry_region(key)
            if reg is not None and not reg.empty():
                regions.append(reg)
        if regions:
            flags = getattr(sublime, "HIDDEN", 0) | getattr(sublime, "PERSISTENT", 0)
            self.view.add_regions(
                self.PERSISTENT_REGIONS_KEY, regions, flags=flags
            )
        else:
            self.view.erase_regions(self.PERSISTENT_REGIONS_KEY)

    def resolve_region(self, resp_start, limit):
        """Return normalized response region, keeping terminator after HTML tables."""
        if not self._is_view_valid():
            return None
        content_end = limit
        while (
            content_end > resp_start
            and self.view.substr(content_end - 1) in ("\n", FOLD_TERMINATOR)
        ):
            content_end -= 1
        if content_end <= resp_start:
            return None
        resp_end = content_end
        if (
            self.table_manager is not None
            and self.table_manager.has_table_ending_at(content_end)
            and limit - content_end >= 2
        ):
            # Include the blank/NBSP line for preview folding while leaving >= 1 trailing
            # newline before limit so later appends (e.g. artifact.show) don't shift phantoms
            resp_end = (
                content_end + 2
                if self.view.substr(content_end + 1) == FOLD_TERMINATOR
                and limit - content_end >= 3
                else content_end + 1
            )
        return sublime.Region(resp_start, resp_end)

    def add(self, region, md_text, raw_mode=None, _sync_persistent=True, _reset_fold=False):
        """Register the agent response region and render its toggle/preview phantoms."""
        if (
            not self.is_available
            or not self._is_view_valid()
            or not md_text
            or not md_text.strip()
            or region.empty()
        ):
            return None

        use_raw = self._resolve_raw_mode(raw_mode)
        key = f"{self.REGION_PREFIX}{self.next_id}"
        self.next_id += 1
        self.view.add_regions(key, [region], flags=sublime.HIDDEN)
        entry = {
            "key": key,
            "md_text": md_text,
            "raw_mode": use_raw,
            "generation": 0,
            "pending_fold": False,
        }
        self._entries[key] = entry
        if _sync_persistent:
            self._sync_persistent_regions()
        # Preserve existing raw-mode diff/table folds on newly finalized output;
        # only reset folds when entering preview or restoring persisted regions.
        if not use_raw or _reset_fold:
            self._apply_fold_state(region, use_raw)
        self._render_entry(entry, region)
        return key

    def restore(self):
        """Rebuild response entries in raw mode from persisted view regions."""
        if not self.is_enabled or not self._is_view_valid():
            return 0
        persisted = list(self.view.get_regions(self.PERSISTENT_REGIONS_KEY))
        if not persisted:
            return 0
        existing = {
            (reg.begin(), reg.end())
            for _, _, reg in self._active_entries()
        }
        restored = 0
        for reg in persisted:
            if reg.empty() or (reg.begin(), reg.end()) in existing:
                continue
            md_text = self.view.substr(reg)
            if not md_text or not md_text.strip():
                self.view.unfold(reg)
                continue
            key = self.add(reg, md_text, raw_mode=True, _sync_persistent=False, _reset_fold=True)
            if key is not None:
                existing.add((reg.begin(), reg.end()))
                restored += 1
        self._sync_persistent_regions()
        return restored

    def refresh(self):
        """Re-render active table and response phantoms after theme/width changes."""
        if self.table_manager is not None:
            self.table_manager.refresh()
        if not self.is_available or not self._is_view_valid():
            return
        for entry in list(self._entries.values()):
            region = self._resolve_active_region(entry)
            if region is not None:
                self._render_entry(entry, region)

    def truncate(self, cut_point):
        """Unfold and drop response entries at or after cut_point (rewind)."""
        self._current_resp_start = None
        kept = {}
        for key, entry in self._entries.items():
            reg = self._entry_region(key)
            if reg is not None and reg.end() < cut_point:
                kept[key] = entry
            else:
                self._dispose_entry(entry, reg)
        self._entries = kept
        self._sync_persistent_regions()
        if self.table_manager is not None:
            self.table_manager.truncate(cut_point)

    def clear(self):
        """Unfold and remove all response regions and phantoms."""
        self._current_resp_start = None
        for entry in self._entries.values():
            self._dispose_entry(entry)
        self._entries = {}
        self._sync_persistent_regions()
        if self.table_manager is not None:
            self.table_manager.clear()

    def _active_entries(self):
        """Return active (key, entry, region) tuples in insertion order."""
        active = []
        for key, entry in list(self._entries.items()):
            reg = self._resolve_active_region(entry)
            if reg is not None:
                active.append((key, entry, reg))
        return active

    @staticmethod
    def _anchor_is_top(bounds, vy, vy_end):
        """Return True to anchor the top of a response, False to anchor the bottom."""
        top_y, bot_y = bounds
        return top_y >= vy or (bot_y > vy_end and (vy - top_y) <= (bot_y - vy_end))

    def is_point_in_viewport(self, point):
        """Return True if point is visible in the current viewport."""
        _, vy, _, vh = self._scroll_anchor._viewport_geometry()
        if vh <= 0 or point is None:
            return False
        cursor_y = self._scroll_anchor._layout_y(point)
        line_h = self._scroll_anchor._line_height()
        return (cursor_y + line_h > vy) and (cursor_y < vy + vh)

    def viewport_target(self):
        """Return (key, is_top) for the active entry with largest viewport overlap."""
        active = self._active_entries()
        if not active:
            return None
        _, vy, _, vh = self._scroll_anchor._viewport_geometry()
        if vh <= 0:
            return None

        vy_end = vy + vh
        best_key = None
        best_is_top = True
        best_overlap = 0.0
        for key, _, reg in active:
            bounds = self._scroll_anchor._entry_layout_bounds(reg)
            top_y, bot_y = bounds
            overlap = min(bot_y, vy_end) - max(top_y, vy)
            if overlap > 0 and overlap >= best_overlap:
                best_overlap = overlap
                best_key = key
                best_is_top = self._anchor_is_top(bounds, vy, vy_end)

        return (best_key, best_is_top) if best_key is not None else None

    def _resolve_visible_cursor_target(self, active, point, input_start=None):
        """Resolve target when the cursor is visible in the viewport."""
        if point is None:
            return None
        if input_start is not None and point >= input_start:
            return (active[-1][0], False)
        for key, entry, reg in active:
            line_begin = self.view.line(reg.begin()).begin()
            line_end = self.view.line(reg.end()).end()
            if line_begin <= point <= line_end:
                is_top = (
                    (point - line_begin) <= (line_end - point)
                    if entry["raw_mode"]
                    else True
                )
                return (key, is_top)
        return None

    def _input_editable_start(self):
        if self.input_start_fn is None:
            return None
        pos = self.input_start_fn(self.view, -1)
        return pos + 1 if isinstance(pos, int) and pos >= 0 else None

    def _resolve_target(self, active, point=None, input_start=None):
        """Return (key, is_top) for visible cursor target or viewport overlap."""
        target = (
            self._resolve_visible_cursor_target(active, point, input_start)
            if self.is_point_in_viewport(point)
            else None
        )
        return target if target is not None else self.viewport_target()

    def toggle(self, scope="auto"):
        """Toggle all responses or the response at cursor/viewport."""
        sel = self.view.sel() if self._is_view_valid() else None
        point = sel[0].begin() if sel else None
        input_start = self._input_editable_start()
        if scope == "all":
            return self.toggle_all(point, input_start)
        return self.toggle_auto(point, input_start)

    def toggle_auto(self, point=None, input_start=None):
        """Toggle the response at cursor (if visible) or with largest viewport overlap."""
        active = self._active_entries()
        if not active:
            return False
        target = self._resolve_target(active, point, input_start)
        if target is None:
            return False
        self.toggle_entry(target[0], is_top=target[1])
        return True

    def toggle_all(self, point=None, input_start=None):
        """Toggle all active response entries between raw and preview mode."""
        if not self.is_available or not self._is_view_valid():
            return 0
        active = self._active_entries()
        if not active:
            return 0
        anchor = self._resolve_target(active, point, input_start)
        pre_screen_y = None
        if anchor is not None:
            anchor_reg = self._entry_region(anchor[0])
            if anchor_reg is not None:
                pre_screen_y = self._scroll_anchor.capture(anchor_reg, anchor[1])
        target_raw = not any(entry["raw_mode"] for _, entry, _ in active)
        toggled = 0
        for _, entry, reg in active:
            if entry["raw_mode"] == target_raw:
                continue
            entry["generation"] += 1
            entry["pending_fold"] = False
            entry["raw_mode"] = target_raw
            self._apply_fold_state(reg, target_raw)
            self._render_entry(entry, reg)
            toggled += 1
        if toggled and anchor is not None:
            anchor_key, is_top = anchor
            anchor_entry = self._entries.get(anchor_key)
            if anchor_entry is not None:
                anchor_entry["generation"] += 1
                gen = anchor_entry["generation"]
                delay = 0 if target_raw else self._PREVIEW_SETTLE_DELAY_MS
                sublime.set_timeout(
                    lambda: self._restore_scroll_anchor(
                        anchor_key, gen, is_top, pre_screen_y
                    ),
                    delay,
                )
        return toggled

    def toggle_entry(self, key, is_top=True):
        """Toggle a single response entry between rendered preview and raw text."""
        if not self.is_available or not self._is_view_valid():
            return
        entry = self._entries.get(key)
        if entry is None:
            return
        reg = self._resolve_active_region(entry)
        if reg is None:
            return
        entry["generation"] += 1
        gen = entry["generation"]
        pre_screen_y = self._scroll_anchor.capture(reg, is_top)

        entry["raw_mode"] = not entry["raw_mode"]
        defer_fold = not entry["raw_mode"] and self._scroll_anchor.can_defer_fold(reg)
        if defer_fold:
            entry["pending_fold"] = True
            self._render_entry(entry, reg)
            sublime.set_timeout(
                lambda: self._apply_deferred_fold(key, gen, is_top, pre_screen_y),
                self._PREVIEW_SETTLE_DELAY_MS,
            )
            return

        entry["pending_fold"] = False
        self._apply_fold_state(reg, entry["raw_mode"])
        self._render_entry(entry, reg)
        delay = 0 if entry["raw_mode"] else self._PREVIEW_SETTLE_DELAY_MS
        sublime.set_timeout(
            lambda: self._restore_scroll_anchor(key, gen, is_top, pre_screen_y),
            delay,
        )

    def _resolve_toggle_region(self, key, gen):
        """Return (entry, region) if view, entry, and generation are still current."""
        if not self._is_view_valid():
            return None, None
        entry = self._entries.get(key)
        if entry is None or entry["generation"] != gen:
            return None, None
        reg = self._entry_region(key)
        if reg is None:
            return None, None
        return entry, reg

    def _apply_deferred_fold(self, key, gen, is_top, pre_screen_y):
        """Complete deferred fold for raw->preview, then restore scroll next tick."""
        entry, reg = self._resolve_toggle_region(key, gen)
        if entry is None or not entry["pending_fold"]:
            return
        entry["pending_fold"] = False
        self.raw_view.clear(key)
        self._apply_fold_state(reg, False)
        sublime.set_timeout(
            lambda: self._restore_scroll_anchor(key, gen, is_top, pre_screen_y),
            0,
        )

    def _restore_scroll_anchor(self, key, gen, is_top, pre_screen_y):
        """Lock viewport scroll position around the toggled response anchor."""
        _, reg = self._resolve_toggle_region(key, gen)
        if reg is not None:
            self._scroll_anchor.restore(reg, is_top, pre_screen_y)

    def _on_navigate(self, href):
        if not href:
            return
        if href.startswith("toggle:"):
            parts = href.split(":", 2)
            key = parts[1]
            is_top = (parts[2] == "top") if len(parts) > 2 else True
            self.toggle_entry(key, is_top=is_top)
        else:
            self._open_link(href)

    def _open_link(self, href):
        if not self._is_view_valid():
            return
        window = self.view.window()
        if not window:
            return
        cwd = self.cwd_getter() if callable(self.cwd_getter) else self.cwd_getter
        open_markdown_link(href, cwd, window)

    def _is_view_valid(self):
        return bool(self.view and self.view.is_valid())

    def _resolve_raw_mode(self, raw_mode=None):
        if raw_mode is not None:
            return bool(raw_mode)
        return self.is_default_raw_mode()

    def _entry_region(self, key):
        regions = self.view.get_regions(key)
        return regions[0] if regions else None

    def _refold_diffs(self, region):
        """Re-apply settings-driven diff folds after unfolding a response region."""
        settings = self._load_settings()
        ranges = extract_diff_fold_ranges(
            self.view.substr(region),
            settings.get("diff_fold_limit", 30),
            preview_lines=settings.get("diff_preview_lines", 10),
        )
        for start, end in ranges:
            if end > start:
                self.view.fold(
                    sublime.Region(region.begin() + start, region.begin() + end)
                )

    def _apply_fold_state(self, region, raw_mode):
        self.view.unfold(region)
        if raw_mode:
            self._refold_diffs(region)
        else:
            self.view.fold(region)
        if self.table_manager is not None:
            self.table_manager.sync_response_region(region, raw_mode)

    def _dispose_entry(self, entry, region=None):
        key = entry["key"]
        entry["pending_fold"] = False
        entry["generation"] += 1
        self.raw_view.clear(key)
        self.preview_view.clear(key)
        if region is None:
            region = self._entry_region(key)
        if region is not None:
            self.view.unfold(region)
        self.view.erase_regions(key)

    def _resolve_active_region(self, entry):
        """Return the active buffer region for entry, disposing stale entries."""
        reg = self._entry_region(entry["key"])
        if reg is None:
            self._dispose_entry(entry)
            self._entries.pop(entry["key"], None)
            self._sync_persistent_regions()
            return None
        return reg

    def _render_entry(self, entry, region):
        """Sync raw or preview phantoms for entry at its resolved region."""
        key = entry["key"]
        show_toolbar = self.is_toolbar_enabled()
        if entry["raw_mode"]:
            self.preview_view.clear(key)
            self.raw_view.show(key, region, show_toolbar=show_toolbar)
            return
        self.preview_view.show(
            key, region, entry["md_text"], show_toolbar=show_toolbar
        )
        if entry["pending_fold"]:
            self.raw_view.show_top_only(key, region, show_toolbar=show_toolbar)
        else:
            self.raw_view.clear(key)
