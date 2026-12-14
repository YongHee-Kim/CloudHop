"""Shared TUI widgets."""

from __future__ import annotations

from rich.text import Text
from textual.widgets import Static

STEPS = ("Connect", "Scan", "Plan", "Transfer", "Duplicates", "Cleanup")


class StepBar(Static):
    """Six-step progress indicator shown at the top of every wizard screen."""

    DEFAULT_CSS = """
    StepBar {
        height: 1;
        padding: 0 1;
        background: $boost;
    }
    """

    def __init__(self, current: int, **kwargs) -> None:
        super().__init__(**kwargs)
        self.current = current

    def on_mount(self) -> None:
        self.update(self.render_steps())

    def render_steps(self) -> Text:
        text = Text()
        for idx, name in enumerate(STEPS, start=1):
            if idx > 1:
                text.append("  ›  ", style="dim")
            if idx < self.current:
                text.append(f"✓ {idx} {name}", style="green")
            elif idx == self.current:
                text.append(f"● {idx} {name}", style="bold reverse")
            else:
                text.append(f"{idx} {name}", style="dim")
        return text
