import logging
import difflib
import os
import re
import urllib.parse
import sublime

_WINDOWS_DRIVE_PATH_RE = re.compile(r'^[a-zA-Z]:[\\/]')


LOG = logging.getLogger("TermMate")

def get_log_level(level_name):
    """Maps log level names to logging constants."""
    return getattr(logging, level_name.upper(), logging.ERROR)


def update_log_level(settings):
    """
    Reads the log_level from settings and reconfigures the logger.
    """
    level_name = settings.get("log_level", "ERROR")
    level = get_log_level(level_name)
    LOG.setLevel(level)
    LOG.propagate = False
    if not LOG.handlers:
        handler = logging.StreamHandler()
        formatter = logging.Formatter('%(message)s')
        handler.setFormatter(formatter)
        LOG.addHandler(handler)


def show_diff(window, old_text, new_text, name):
    """
    Generate and show a git-style unified diff between old and new text.

    Args:
        window: Sublime Text window to create the view in
        old_text: Original text content
        new_text: Modified text content
        name: Name for the diff view tab
    """
    a = old_text.splitlines(keepends=True)
    b = new_text.splitlines(keepends=True)

    # Generate unified diff with context
    diff_lines = list(difflib.unified_diff(
        a, b,
        fromfile="a/" + name,
        tofile="b/" + name,
        lineterm='',
        n=5  # lines of context
    ))

    if not diff_lines:
        sublime.status_message("No changes")
        return

    # Build git-style diff output
    output_parts = []

    # Add git diff header
    output_parts.append(f"diff a/{name} b/{name}\n")
    output_parts.append(f"--- a/{name}\n")
    output_parts.append(f"+++ b/{name}\n")

    # Add the actual diff content (skip the default --- +++ lines from unified_diff)
    for line in diff_lines[2:]:
        if not line.endswith('\n'):
            line += '\n'
        output_parts.append(line)

    difftxt = "".join(output_parts)

    # Create and configure the diff view
    v = window.new_file()
    v.set_name(name)
    v.set_scratch(True)
    v.settings().set("line_numbers", False)
    v.assign_syntax('Packages/TermMate/chatview/ChatDiff.sublime-syntax')
    v.run_command('append', {'characters': difftxt, 'disable_tab_translation': True})
    v.set_read_only(True)


def show_diff_text(window, diff_text, name):
    """
    Show pre-built unified diff text in a new read-only scratch view.

    Returns the created view.
    """
    v = window.new_file()
    v.set_name(name)
    v.set_scratch(True)
    v.settings().set("line_numbers", False)
    v.assign_syntax('Packages/TermMate/chatview/ChatDiff.sublime-syntax')
    v.run_command('append', {'characters': diff_text, 'disable_tab_translation': True})
    v.set_read_only(True)
    return v


def format_token_count(count):
    """Format token counts into human-readable strings (e.g., 217, 34.8k, 1.2M)."""
    if count is None:
        return "0"
    try:
        n = float(count)
    except (ValueError, TypeError):
        return str(count)
    if n < 1000:
        return str(int(n))
    if n < 999_950:
        val = n / 1000.0
        if val < 100:
            formatted = f"{val:.1f}"
            return f"{formatted[:-2] if formatted.endswith('.0') else formatted}k"
        r = round(val)
        return "1M" if r >= 1000 else f"{r}k"
    val = n / 1_000_000.0
    formatted = f"{val:.1f}"
    return f"{formatted[:-2] if formatted.endswith('.0') else formatted}M"


def _is_windows_abs_path(path):
    return bool(_WINDOWS_DRIVE_PATH_RE.match(path)) or path.startswith(
        ("\\\\", "//")
    )


def _resolve_path(path_part, cwd):
    return (
        path_part
        if os.path.isabs(path_part) or _is_windows_abs_path(path_part)
        else os.path.normpath(os.path.join(cwd, path_part))
    )


def _parse_markdown_file_target(target, cwd):
    """Resolve a Markdown link target to (absolute path, line, column)."""
    target = urllib.parse.unquote(target.strip())
    if target.lower().startswith("file://"):
        parsed = urllib.parse.urlparse(target)
        path = parsed.path
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            path = f"//{parsed.netloc}{path}"
        elif re.match(r'^/[a-zA-Z]:[\\/]', path):
            path = path[1:]
        target = path
        if parsed.fragment:
            target += f"#{parsed.fragment}"
    elif (
        not _is_windows_abs_path(target)
        and re.match(r'^[a-z][a-z0-9+.-]*:', target, re.IGNORECASE)
    ):
        return None

    line = None
    column = None
    fragment = re.search(r'#L(\d+)(?:C(\d+)|-L\d+)?$', target)
    if fragment:
        line = int(fragment.group(1))
        column = int(fragment.group(2)) if fragment.group(2) else None
        target = target[:fragment.start()]
    else:
        encoded_position = re.match(r'^(.*?):(\d+)(?::(\d+))?$', target)
        if encoded_position:
            target = encoded_position.group(1)
            line = int(encoded_position.group(2))
            column = (
                int(encoded_position.group(3))
                if encoded_position.group(3)
                else None
            )

    path = _resolve_path(target, cwd)
    if not os.path.isfile(path):
        return None
    return path, line, column


def open_file_target(window, abs_path, line=None, column=None):
    """Open a resolved file target in the given Sublime window."""
    if not window:
        return False
    if line is not None:
        encoded = f"{abs_path}:{line}:{column or 0}"
        window.open_file(encoded, sublime.ENCODED_POSITION)
    else:
        window.open_file(abs_path)
    return True


def open_markdown_link(href, cwd, window):
    """Resolve and open a Markdown or toolfile: link in window."""
    if not href or not window:
        return False
    target = href[len("toolfile:"):] if href.startswith("toolfile:") else href
    result = _parse_markdown_file_target(target, cwd)
    if result is None:
        return False
    abs_path, line, column = result
    return open_file_target(window, abs_path, line, column)

