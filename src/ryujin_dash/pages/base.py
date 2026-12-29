"""Abstract base contract for all Ryujin III 240 dashboard pages."""

from __future__ import annotations

from abc import ABC, abstractmethod

from PIL import Image

from ryujin_dash.models import DashboardState, InteractionState


class PageRenderer(ABC):
    """Contract implemented by each animated dashboard page."""

    page_id: str = "base"
    title: str = "BASE"
    accent_color: tuple[int, int, int] = (56, 189, 248)
    sub_view_count: int = 3
    sub_view_names: list[str] = ["MAIN", "DETAIL", "ALT"]

    def __init__(self) -> None:
        self.interaction = InteractionState()

    def on_enter(self) -> None:
        """Called when this page becomes active."""

    def on_interact(self, action: str, now_t: float = 0.0) -> None:
        """Handle keyboard interactions: sub_up, sub_down, pulse, refresh."""
        self.interaction.last_action = action
        self.interaction.last_action_t = now_t
        if action == "sub_up":
            self.interaction.sub_view = (self.interaction.sub_view + 1) % max(1, self.sub_view_count)
            self.interaction.scroll_offset = 1.0
        elif action == "sub_down":
            self.interaction.sub_view = (self.interaction.sub_view - 1) % max(1, self.sub_view_count)
            self.interaction.scroll_offset = -1.0
        elif action in ("pulse", "refresh", "action"):
            self.interaction.pulse_t = now_t

    @abstractmethod
    def render(self, t: float, dt: float, state: DashboardState) -> Image.Image:
        """Render a 320x240 RGB PIL Image in < 20ms. Must never raise on partial data."""
