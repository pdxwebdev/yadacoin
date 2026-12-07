"""Fancy terminal console for the YadaCoin node.

Provides the startup banner, a rich-rendered log handler and milestone
panels.  Everything degrades gracefully:

* ``rich`` missing or ``YADA_CONSOLE=plain``  -> plain text output
* stderr not a TTY (pipes, docker logs, tests) -> rich renders without
  ANSI codes, so piped output stays log-parseable and single-line
"""

import logging
import os
import sys
from datetime import datetime

try:
    from rich import box
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text
    from rich.traceback import Traceback

    _RICH = True
except ImportError:  # pragma: no cover - rich is a hard dependency at runtime
    _RICH = False

_ENV_VAR = "YADA_CONSOLE"

_console = None
_console_file = None


def console_enabled() -> bool:
    if os.environ.get(_ENV_VAR, "").strip().lower() in ("plain", "off", "0", "false"):
        return False
    return _RICH


def get_console():
    """Return a Console writing to the *current* sys.stderr.

    Rebuilt when sys.stderr is swapped (tests capture it with
    contextlib.redirect_stderr).
    """
    global _console, _console_file
    f = sys.stderr
    if _console is None or _console_file is not f:
        _console = Console(file=f, highlight=False, soft_wrap=True)
        _console_file = f
    return _console


# ── Log handler ──────────────────────────────────────────────────────────────

_LEVEL_STYLE = {
    "DEBUG": ("DBG", "grey62"),
    "INFO": ("INF", "bold #3fd2c0"),
    "WARNING": ("WRN", "bold #ffb454"),
    "ERROR": ("ERR", "bold #ff6b5e"),
    "CRITICAL": ("CRT", "bold white on #c81e1e"),
}


class NodeConsoleHandler(logging.Handler):
    """Render each log record as a single styled line."""

    def __init__(self):
        super().__init__()
        self.setFormatter(logging.Formatter())

    def emit(self, record):
        try:
            console = get_console()
            console.print(self._render(record), soft_wrap=True, overflow="ignore")
            if record.exc_info:
                tb = Traceback.from_exception(
                    record.exc_info[0],
                    record.exc_info[1],
                    record.exc_info[2],
                    show_locals=False,
                    word_wrap=True,
                )
                console.print(tb)
        except Exception:
            self.handleError(record)

    def _render(self, record):
        text = Text(no_wrap=True, overflow="ignore")
        text.append(datetime.fromtimestamp(record.created).strftime("%H:%M:%S"), style="grey50")
        text.append("  ")
        badge, style = _LEVEL_STYLE.get(
            record.levelname, (record.levelname[:3].upper(), "white")
        )
        text.append(" ")
        text.append(badge, style=style)
        text.append("  ")
        module = (record.module or record.name or "?")[:14]
        text.append(module.ljust(14), style="grey42")
        peer = getattr(record, "peer_label", None)
        if peer:
            text.append(" ")
            text.append("⟨{}⟩".format(peer), style="#8ab4ff")
            text.append(" ")
        else:
            text.append("  ")
        msg_style = "grey85"
        if record.levelno >= logging.ERROR:
            msg_style = "bold #ffd7d0"
        elif record.levelno >= logging.WARNING:
            msg_style = "#ffd9a0"
        text.append(record.getMessage(), style=msg_style)
        return text


# ── Banner ───────────────────────────────────────────────────────────────────

_ART = (
    "██╗   ██╗ █████╗ ██████╗  █████╗  ██████╗ ██████╗ ██╗███╗   ██╗",
    "╚██╗ ██╔╝██╔══██╗██╔══██╗██╔══██╗██╔════╝██╔═══██╗██║████╗  ██║",
    " ╚████╔╝ ███████║██║  ██║███████║██║     ██║   ██║██║██╔██╗ ██║",
    "  ╚██╔╝  ██╔══██║██║  ██║██╔══██║██║     ██║   ██║██║██║╚██╗██║",
    "   ██║   ██║  ██║██████╔╝██║  ██║╚██████╗╚██████╔╝██║██║ ╚████║",
    "   ╚═╝   ╚═╝  ╚═╝╚═════╝ ╚═╝  ╚═╝ ╚═════╝ ╚═════╝ ╚═╝╚═╝  ╚═══╝",
)

# cyan -> teal -> green vertical gradient
_GRADIENT = ("#38e1ff", "#2fd6e8", "#26cbc4", "#20c2a5", "#2ecf8f", "#41e07b")


def print_banner(version_str: str, network: str) -> None:
    if not console_enabled():
        _print_banner_plain(version_str, network)
        return
    console = get_console()
    console.print()
    for color, line in zip(_GRADIENT, _ART):
        console.print(Text(line, style="bold " + color), soft_wrap=True)
    tagline = Text()
    tagline.append("  Y A D A C O I N   N O D E", style="bold #9be8d8")
    console.print(tagline)
    meta = Text()
    meta.append("  v{}".format(version_str), style="bold #ffd166")
    meta.append("   •   network ", style="grey50")
    meta.append(network or "mainnet", style="bold #ffb454")
    meta.append("   •   python {}.{}".format(*sys.version_info[:2]), style="grey50")
    console.print(meta)
    console.print(
        Text("  " + "─" * 66, style="#1f6f6b"), soft_wrap=True
    )
    console.print()


def _print_banner_plain(version_str: str, network: str) -> None:
    reset = "\033[0m"
    bold = "\033[1m"
    lines = _ART
    colors = (
        "\033[38;5;39m",
        "\033[38;5;45m",
        "\033[38;5;51m",
        "\033[38;5;50m",
        "\033[38;5;48m",
        "\033[38;5;46m",
    )
    out = ["", ""]
    for color, line in zip(colors, lines):
        out.append("{}{}{}{}".format(bold, color, line, reset))
    out.append("")
    out.append(
        "  YADACOIN NODE  v{}  •  network {}".format(version_str, network or "mainnet")
    )
    out.append("")
    sys.stderr.write("\n".join(out) + "\n")
    sys.stderr.flush()


def operator_setup(url, install_hint) -> None:
    """Render the operator-setup call-to-action after the banner."""
    if console_enabled():
        console = get_console()
        if url:
            body = Text()
            body.append("VISIT ", style="bold #ffd166")
            body.append(url, style="bold underline #7dd3fc")
            body.append("\nTO CONFIGURE YOUR NODE", style="bold #ffd166")
            console.print(
                Panel(
                    body,
                    border_style="#ffd166",
                    title="[bold #ffd166]OPERATOR SETUP[/]",
                    title_align="left",
                    padding=(0, 2),
                )
            )
        else:
            body = Text()
            body.append("OPERATOR SETUP UNAVAILABLE\n", style="bold #ff6b5e")
            body.append(
                "Install it in {} and restart the node.".format(install_hint),
                style="grey70",
            )
            console.print(
                Panel(
                    body,
                    border_style="#ff6b5e",
                    title="[bold #ff6b5e]ACTION REQUIRED[/]",
                    title_align="left",
                    padding=(0, 2),
                )
            )
        console.print()
        return
    if url:
        sys.stderr.write(
            "\033[1m\033[38;5;226m  VISIT \033[1;97m{}\033[38;5;226m "
            "TO CONFIGURE YOUR NODE\033[0m\n\n".format(url)
        )
    else:
        sys.stderr.write(
            "\033[1m\033[38;5;196m  OPERATOR SETUP UNAVAILABLE\033[0m\n"
            "  Install it in {} and restart the node.\n\n".format(install_hint)
        )
    sys.stderr.flush()


def milestone(title, fields) -> None:
    """Render a compact 'stage complete' panel, e.g. NODE ONLINE."""
    if not console_enabled():
        pairs = ", ".join("{}={}".format(k, v) for k, v in fields)
        sys.stderr.write("== {} ({}) ==\n".format(title, pairs))
        sys.stderr.flush()
        return
    table = Table.grid(padding=(0, 2))
    table.add_column(style="grey50", justify="right")
    table.add_column(style="bold #e6fffa")
    for key, value in fields:
        table.add_row(str(key), str(value))
    get_console().print(
        Panel(
            table,
            title="[bold #41e07b]✓ {}[/]".format(title),
            title_align="left",
            border_style="#2ecf8f",
            padding=(0, 2),
        )
    )
