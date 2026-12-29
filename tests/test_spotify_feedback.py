"""Exercise press feedback without sending media commands or modifying Spotify."""
import sys
import time
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ryujin_dash.app import RyujinAudioPlayerApp
from ryujin_dash.models import DashboardState, MediaData
from ryujin_dash.providers.media import MediaProvider


def test_feedback():
    with patch.object(MediaProvider, "_query_default_device_name", return_value="This PC"):
        app = RyujinAudioPlayerApp({"media": {"player_only": False}}, no_device=True)
    provider = app.media_provider
    provider._bridge_cmd = Mock()
    page = app.now_playing_page
    state = DashboardState(media=MediaData(active=True, title="A", source_app="Spotify",
                                          duration_s=240, position_s=70, is_playing=True))
    page.render(1, .05, state)
    controls = {"like": [343, 867, 368, 915], "previous": [528, 848, 576, 897],
                "center": [600, 848, 648, 897], "next": [672, 848, 720, 897],
                "shuffle": [468, 848, 516, 897]}
    provider._button_press(controls, 1, 1)
    assert app.event_queue.empty()
    for key, (x, y, right, bottom) in controls.items():
        provider._button_press(controls, (x + right) // 2, (y + bottom) // 2)
        app._handle_action(app.event_queue.get_nowait(), time.monotonic())
        if key == "previous":
            state.media.title = "B"
            state.media.position_s = 0
        page.render(1, .05, state)
        assert page._btn_flash_name == key
    provider._bridge_cmd.assert_not_called()
    for action, view in [("sub_down", 1), ("sub_down", 2), ("sub_down", 0), ("sub_up", 2)]:
        app._handle_action(action, time.monotonic())
        page.render(1, .05, state)
        assert page._last_view == view
        assert page._slide_direction == (1 if action == "sub_down" else -1)


if __name__ == "__main__":
    test_feedback()
    print("Playback press feedback and vertical navigation passed.")
