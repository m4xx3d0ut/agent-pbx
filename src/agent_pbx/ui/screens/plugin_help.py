"""Read-only display of reviewed plugin help."""

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Static


class PluginHelpScreen(ModalScreen[bool]):
    DEFAULT_CSS = """
    PluginHelpScreen { align: center middle; }
    PluginHelpScreen > Vertical { width: 85%; max-width: 108; height: 82%; padding: 1 2; border: solid $primary; background: $surface; }
    PluginHelpScreen VerticalScroll { height: 1fr; }
    PluginHelpScreen Static { height: auto; margin-bottom: 1; }
    PluginHelpScreen Horizontal { height: 3; }
    """
    BINDINGS = [("escape", "dismiss", "Close")]

    def __init__(self, name, guide, commands=(), *, welcome=False, acknowledge=None, offer_codex=False):
        super().__init__()
        self.plugin_name = name
        self.guide = guide
        self.commands = commands
        self.welcome = welcome
        self.acknowledge = acknowledge
        self.offer_codex = offer_codex

    def compose(self) -> ComposeResult:
        with Vertical():
            title = f"Welcome to {self.plugin_name}" if self.welcome else f"{self.plugin_name} help"
            yield Static(Text(title, style="bold"))
            with VerticalScroll():
                yield Static(Text(self.guide["summary"]))
                if self.guide["examples"]:
                    yield Static(Text("Try in chat", style="bold"))
                    for row in self.guide["examples"]:
                        yield Static(Text.assemble((row["prompt"], "bold"), "\n", row["description"]))
                if self.commands:
                    yield Static(Text("Agent PBX chat and palette commands", style="bold"))
                    for command in self.commands:
                        yield Static(Text.assemble((command.title, "bold"), "\n", command.help))
            with Horizontal():
                if self.offer_codex:
                    yield Button("Show in Codex", id="plugin-help-codex", variant="primary")
                yield Button("Close", id="plugin-help-close")

    async def on_mount(self) -> None:
        if self.acknowledge is not None:
            await self.acknowledge()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "plugin-help-codex":
            self.dismiss(True)
        elif event.button.id == "plugin-help-close":
            self.dismiss()
