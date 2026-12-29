from pathlib import Path
import sys
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from ryujin_dash.providers.media import MediaProvider
from ryujin_dash.models import DashboardState
from ryujin_dash.pages.now_playing_page import NowPlayingPage

def test_media_states():
    with patch.object(MediaProvider, '_query_default_device_name', return_value='This PC'):
        provider = MediaProvider()
    provider._lyrics = Mock()
    provider._lyrics.request.return_value = ('none', [])
    provider._lyrics.peek.return_value = ('none', [])
    track = dict(active=True, title='Midnight City', artist='M83', app_id='Spotify',
                 duration_s=244, playback_status='Paused', art_key='one')
    provider._bridge_cmd = Mock(side_effect=[
        {'active':False}, track, dict(track, is_liked=True, is_shuffle=True),
        dict(track, is_liked=False, is_shuffle=False), {'active':False}])
    page = NowPlayingPage()
    page.on_enter()
    frames = []
    for index, active in enumerate([False,True,True,True,False]):
        provider.poll_smtc_once()
        media = provider.get()
        assert media.active == active
        assert media.is_shuffle == media.is_liked == (index == 2)
        if active:
            frame = page.render(1.0 + index, 0.05, DashboardState(media=media))
            frames.append(frame.copy())
    for x in [46,276]:
        region = (x-14,177,x+14,211)
        assert frames[0].crop(region).tobytes() != frames[1].crop(region).tobytes()

if __name__ == '__main__':
    test_media_states()
    print('Idle recovery, state propagation and icon rendering passed.')
