# Persistent Windows SMTC JSON-lines worker for zero-overhead media polling and transport control.
# Commands on stdin: poll | play_pause | next | prev | toggle_shuffle | quit
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
[Console]::InputEncoding  = [System.Text.Encoding]::UTF8

Add-Type -AssemblyName System.Runtime.WindowsRuntime
[Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager, Windows.Media.Control, ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties, Windows.Media.Control, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.Streams.IRandomAccessStreamWithContentType, Windows.Storage.Streams, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.Streams.IInputStream, Windows.Storage.Streams, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.Streams.DataReader, Windows.Storage.Streams, ContentType=WindowsRuntime] | Out-Null

$script:uiaReady = $false
try {
    Add-Type -AssemblyName UIAutomationClient -ErrorAction Stop
    Add-Type -AssemblyName UIAutomationTypes -ErrorAction Stop
    $script:uiaReady = $true
} catch {
    $script:uiaReady = $false
}

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
$asStreamForReadMethod = [System.IO.WindowsRuntimeStreamExtensions].GetMethod(
    'AsStreamForRead',
    [type[]]@([Windows.Storage.Streams.IInputStream])
)

function Await-WinRt($Op, $ResultType) {
    if ($null -eq $Op) { return $null }
    $m = $asTaskGeneric.MakeGenericMethod($ResultType)
    $t = $m.Invoke($null, @($Op))
    $t.Wait(4000) | Out-Null
    if ($t.IsCompleted -and -not $t.IsFaulted) { return $t.Result }
    return $null
}

$mgr = Await-WinRt ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]::RequestAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager])
$lastArtKey = ""
$lastArtLoaded = $false
$artRetryCount = 0
$script:stickySession = $null
$script:stickyAppId = ""
$script:nextScan = [DateTime]::MinValue
$script:spotifyState = @{}
$clipSeconds = [double]$env:RYUJIN_SHORT_CLIP_SECONDS

function ConvertTo-AppList([string]$Value) {
    foreach ($item in ($Value -split ',')) {
        if ($item.Trim()) { $item.Trim().ToLowerInvariant() }
    }
}

$ignoreApps = @(ConvertTo-AppList $env:RYUJIN_MEDIA_IGNORE_APPS)

function Get-SessionLastUpdated($Session) {
    try {
        $tl = $Session.GetTimelineProperties()
        if ($tl -and $tl.LastUpdatedTime) { return [DateTimeOffset]$tl.LastUpdatedTime }
    } catch { }
    return [DateTimeOffset]::MinValue
}

function Select-BestSession {
    param($Manager)
    if ($null -eq $Manager) { return $null }
    $cur = $Manager.GetCurrentSession()
    $curId = if ($cur) { "$($cur.SourceAppUserModelId)".ToLowerInvariant() } else { "" }
    $sessions = @($Manager.GetSessions())
    if ($sessions.Count -eq 0 -and $cur) { $sessions = @($cur) }

    $playingList = @()
    $pausedList = @()
    $fallback = $null

    :session foreach ($s in $sessions) {
        if ($null -eq $s) { continue }
        $appId = "$($s.SourceAppUserModelId)".ToLowerInvariant()
        foreach ($ignored in $ignoreApps) {
            if ($appId.Contains($ignored)) { continue session }
        }
        $exactCur = ($null -ne $cur -and [object]::ReferenceEquals($s, $cur))
        $sameCurId = (-not $exactCur -and $curId -and $appId -eq $curId)
        $exactSticky = ($null -ne $script:stickySession -and [object]::ReferenceEquals($s, $script:stickySession))
        $sameStickyId = (-not $exactSticky -and $script:stickyAppId -and $appId -eq $script:stickyAppId)

        $curScore = if ($exactCur) { 2 } elseif ($sameCurId) { 1 } else { 0 }
        $stickyScore = if ($exactSticky) { 2 } elseif ($sameStickyId) { 1 } else { 0 }
        $updated = Get-SessionLastUpdated $s

        $pbInfo = $s.GetPlaybackInfo()
        $status = if ($pbInfo) { [string]$pbInfo.PlaybackStatus } else { "" }
        # Browsers often report a show as Music or omit PlaybackType.
        $browser = $appId -match 'chrome|msedge|firefox|mozilla|brave|opera'
        $duration = 0
        if ($browser) { $timeline = $s.GetTimelineProperties() }
        if ($browser -and $timeline) {
            $duration = ($timeline.EndTime - $timeline.StartTime).TotalSeconds
            if ($duration -gt 0 -and $duration -lt $clipSeconds) { continue }
        }
        $video = $pbInfo.PlaybackType -eq 'Video' -or
            $appId -match 'netflix|plex|vlc|mpv|mpc[.-]|twitch|primevideo|disneyplus|hulu' -or
            ($appId -match 'youtube' -and $appId -notmatch 'youtube\s*music') -or
            ($browser -and ($duration -ge 600 -or $pbInfo.PlaybackType -ne 'Music'))
        if ($null -eq $fallback -or $curScore -gt 0) { $fallback = $s }
        $entry = [PSCustomObject]@{
            Video       = $video
            Session     = $s
            AppId       = $appId
            CurScore    = $curScore
            StickyScore = $stickyScore
            Updated     = $updated
        }
        if ($status -eq 'Playing') {
            $playingList += $entry
        } elseif ($status -eq 'Paused') {
            $pausedList += $entry
        }
    }

    # A paused show retains the display and the transport controls until
    # it stops, closes, or another video starts. Ordinary songs can hand off.
    $videos = @($playingList | Where-Object Video)
    $pausedVideos = @($pausedList | Where-Object Video)
    if ($videos.Count) {
        $playingList = $videos
    } elseif ($pausedVideos.Count) {
        $playingList = @()
        $pausedList = $pausedVideos
    }

    if ($playingList.Count -gt 0) {
        $chosen = $playingList |
            Sort-Object -Property @{ Expression = { $_.CurScore }; Descending = $true },
                                  @{ Expression = { $_.StickyScore }; Descending = $true },
                                  @{ Expression = { $_.Updated }; Descending = $true } |
            Select-Object -First 1
        $script:stickySession = $chosen.Session
        $script:stickyAppId = $chosen.AppId
        return $chosen.Session
    }

    if ($pausedList.Count -gt 0) {
        # Keep the previously active/playing session (e.g. a paused show) sticky on screen.
        $chosen = $pausedList |
            Sort-Object -Property @{ Expression = { $_.StickyScore }; Descending = $true },
                                  @{ Expression = { $_.CurScore }; Descending = $true },
                                  @{ Expression = { $_.Updated }; Descending = $true } |
            Select-Object -First 1
        $script:stickySession = $chosen.Session
        $script:stickyAppId = $chosen.AppId
        return $chosen.Session
    }

    $script:stickySession = $null
    $script:stickyAppId = ""
    return $fallback
}

function Read-SpotifyButton($State, [string]$Label, $Toggle, [string]$ClassName) {
    # Labels describe the next action. Smart Shuffle follows ordinary shuffle.
    $name = ($Label.Trim() -replace '\s+', ' ')
    if ($name -eq 'Add to playlist' -and $null -eq $Toggle) {
        # Recent Spotify builds use a green playlist check with no TogglePattern.
        # This represents a save to any playlist, not necessarily Liked Songs.
        $State.liked = $ClassName -match 'color-text-bright-accent|color-text-positive'
        return
    }
    switch -Regex ($name) {
        '^(disable|turn off) (smart )?shuffle\b|^enable smart shuffle\b|^(smart )?shuffle[:, ]+on\b' {
            $State.shuffle = $true
        }
        '^(enable|turn on) shuffle\b|^shuffle[:, ]+off\b' {
            $State.shuffle = $false
        }
        '^(smart )?shuffle$' {
            if ($null -ne $Toggle) { $State.shuffle = $Toggle }
        }
        '^(remove .+ from|remove from|added to|saved to) (your )?(liked songs|library|favorites)\b|^(unlike|liked|saved)$' {
            $State.liked = $true
        }
        '^(add .+ to|add to|save .+ to|save to) (your )?(liked songs|library|favorites)\b|^like$' {
            $State.liked = $false
        }
        '^(like|save|favorite|liked songs|add to playlist|your library)$' {
            if ($null -ne $Toggle) { $State.liked = $Toggle }
        }
    }
}

function Get-SpotifyState([bool]$TrackChanged) {
    $now = [DateTime]::UtcNow
    if ($TrackChanged) {
        $script:spotifyState = @{}
        $script:nextScan = $now
    }
    if (-not $script:uiaReady -or $now -lt $script:nextScan) { return $script:spotifyState }
    $script:nextScan = $now.AddSeconds(1)
    try {
        $scope = [System.Windows.Automation.TreeScope]::Descendants
        $buttonCond = [System.Windows.Automation.PropertyCondition]::new(
            [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
            [System.Windows.Automation.ControlType]::Button)
        if (!$script:spotifyBar -or $now -ge $script:refreshBar) {
            $proc = Get-Process Spotify -ErrorAction Ignore |
                Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
            if (!$proc) { return $script:spotifyState }
            $win = [System.Windows.Automation.AutomationElement]::FromHandle($proc.MainWindowHandle)
            $nameProp = [System.Windows.Automation.AutomationElement]::NameProperty
            $bar = $null
            foreach ($label in 'Now playing bar','Playback bar','Player bar') {
                $cond = [System.Windows.Automation.PropertyCondition]::new(
                    $nameProp, $label, [System.Windows.Automation.PropertyConditionFlags]::IgnoreCase)
                $bar = $win.FindFirst($scope, $cond)
                if ($bar) { break }
            }
            if (!$bar) {
                # Some desktop builds omit the bar landmark. Locate the transport
                # group via Previous and Next, without reading playlist-row likes.
                $walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
                $prev = $win.FindFirst($scope, [System.Windows.Automation.PropertyCondition]::new($nameProp, 'Previous'))
                for ($i = 0; $prev -and $i -lt 5; $i++) {
                    $prev = $walker.GetParent($prev)
                    if (!$prev -or $prev.Current.ControlType -eq [System.Windows.Automation.ControlType]::Document) { break }
                    if ($prev.FindFirst($scope, [System.Windows.Automation.PropertyCondition]::new($nameProp, 'Next'))) {
                        $bar = $prev
                        $parent = $walker.GetParent($prev)
                        if ($parent -and $parent.FindAll($scope, $buttonCond).Count -le 32) { $bar = $parent }
                        break
                    }
                }
            }
            if (!$bar) { return $script:spotifyState }
            $script:spotifyBar = $bar
            $script:spotifyHwnd = $proc.MainWindowHandle.ToInt64()
            $script:refreshBar = $now.AddSeconds(5)
        }
        $buttons = $script:spotifyBar.FindAll($scope, $buttonCond)
        if (!$buttons.Count) { throw 'Playback bar was replaced' }
        $bounds = @{}
        foreach ($button in $buttons) {
            $name = $button.Current.Name
            $key = switch -Regex ($name) {
                '^Previous( track)?$|^Rewind\b' { 'previous'; break }
                '^Next( track)?$|^Fast forward\b' { 'next'; break }
                '^(Play|Pause)$' { 'center'; break }
                'shuffle' { 'shuffle'; break }
                'like|library|favorite|save|^add to playlist$' { 'like'; break }
            }
            if (!$key) { continue }
            $rect = $button.Current.BoundingRectangle
            if (!$rect.IsEmpty -and $button.Current.IsEnabled -and !$button.Current.IsOffscreen) {
                $bounds[$key] = @($rect.Left, $rect.Top, $rect.Right, $rect.Bottom)
            }
            if ($key -notin 'like','shuffle') { continue }
            $toggle = $null
            $pattern = $null
            if ($button.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$pattern)) {
                $value = [string]$pattern.Current.ToggleState
                if ($value -in 'On','Off') { $toggle = $value -eq 'On' }
            }
            Read-SpotifyButton $script:spotifyState $name $toggle $button.Current.ClassName
        }
        $script:spotifyState.buttons = $bounds
        $script:spotifyState.hwnd = $script:spotifyHwnd
        $script:nextScan = $now.AddMilliseconds(95)
    } catch {
        # Spotify can rebuild the tree mid-scan. Retry without blocking SMTC.
        $script:spotifyBar = $null
        $script:spotifyState.buttons = @{}
        $script:nextScan = $now.AddMilliseconds(150)
    }
    return $script:spotifyState
}

function Read-ThumbnailBase64($ThumbRef) {
    if ($null -eq $ThumbRef) { return "" }
    $stream = $null
    $netStream = $null
    $ms = $null
    try {
        $stream = Await-WinRt ($ThumbRef.OpenReadAsync()) ([Windows.Storage.Streams.IRandomAccessStreamWithContentType])
        if ($null -eq $stream) { return "" }
        $maxBytes = 4194304
        $netStream = $asStreamForReadMethod.Invoke($null, @($stream))
        $ms = New-Object System.IO.MemoryStream
        $buf = New-Object byte[] 16384
        $total = 0
        while ($total -lt $maxBytes) {
            $toRead = [Math]::Min($buf.Length, $maxBytes - $total)
            $read = $netStream.Read($buf, 0, $toRead)
            if ($read -le 0) { break }
            $ms.Write($buf, 0, $read)
            $total += $read
        }
        if ($ms.Length -eq 0) { return "" }
        return [Convert]::ToBase64String($ms.ToArray())
    } catch {
        return ""
    } finally {
        if ($null -ne $ms) { $ms.Dispose() }
        if ($null -ne $netStream) { $netStream.Dispose() }
        if ($null -ne $stream -and [System.Runtime.InteropServices.Marshal]::IsComObject($stream)) {
            [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($stream)
        }
    }
}

function Emit-Json($Obj) {
    $line = $Obj | ConvertTo-Json -Compress -Depth 4
    [Console]::Out.WriteLine($line)
    [Console]::Out.Flush()
}

while ($true) {
    $cmd = [Console]::In.ReadLine()
    if ($null -eq $cmd) { break }
    $cmd = $cmd.Trim().ToLowerInvariant()
    if ($cmd -eq 'quit') { break }

    if ($null -eq $mgr) {
        $mgr = Await-WinRt ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]::RequestAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager])
    }

    if ($cmd -in @('play_pause', 'next', 'prev', 'toggle_shuffle')) {
        $s = Select-BestSession $mgr
        $ok = $false
        if ($null -ne $s) {
            if ($cmd -eq 'play_pause')     { $ok = [bool](Await-WinRt ($s.TryTogglePlayPauseAsync()) ([bool])) }
            elseif ($cmd -eq 'next')       { $ok = [bool](Await-WinRt ($s.TrySkipNextAsync()) ([bool])) }
            elseif ($cmd -eq 'prev')       { $ok = [bool](Await-WinRt ($s.TrySkipPreviousAsync()) ([bool])) }
            elseif ($cmd -eq 'toggle_shuffle') {
                $curInfo = $s.GetPlaybackInfo()
                $canShuf = ($null -ne $curInfo -and $null -ne $curInfo.Controls -and $curInfo.Controls.IsShuffleEnabled -eq $true)
                if ($canShuf) {
                    $curShuf = ($curInfo.IsShuffleActive -eq $true)
                    if ($s.SourceAppUserModelId -match 'spotify' -and $script:spotifyState.ContainsKey('shuffle')) {
                        $curShuf = $script:spotifyState.shuffle
                        $script:nextScan = [DateTime]::MinValue
                    }
                    $ok = [bool](Await-WinRt ($s.TryChangeShuffleActiveAsync((-not $curShuf))) ([bool]))
                }
            }
        }
        Emit-Json @{ cmd = $cmd; ok = $ok }
        continue
    }

    if ($cmd -eq 'poll') {
        $s = Select-BestSession $mgr
        if ($null -eq $s) {
            $lastArtKey = ""
            $lastArtLoaded = $false
            $artRetryCount = 0
            $script:spotifyState = @{}
            Emit-Json @{ active = $false; status = 'idle'; is_shuffle = $false; shuffle_enabled = $false; is_liked = $false }
            continue
        }
        $info = $s.GetPlaybackInfo()
        $tl   = $s.GetTimelineProperties()
        $props = Await-WinRt ($s.TryGetMediaPropertiesAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties])

        $appId    = "$($s.SourceAppUserModelId)"
        $pbStatus = if ($info) { "$($info.PlaybackStatus)" } else { "Closed" }
        $pbType   = if ($info -and $info.PlaybackType) { "$($info.PlaybackType)" } else { "" }
        $rate     = if ($info -and $info.PlaybackRate -and $info.PlaybackRate -gt 0) { [double]$info.PlaybackRate } else { 1.0 }
        $isShuffle = ($null -ne $info -and $info.IsShuffleActive -eq $true)
        $shuffleEnabled = ($null -ne $info -and $null -ne $info.Controls -and $info.Controls.IsShuffleEnabled -eq $true)

        $title    = if ($props) { "$($props.Title)" } else { "" }
        $artist   = if ($props) { "$($props.Artist)" } else { "" }
        $album    = if ($props) { "$($props.AlbumTitle)" } else { "" }
        $albumArt = if ($props) { "$($props.AlbumArtist)" } else { "" }
        $subtitle = if ($props) { "$($props.Subtitle)" } else { "" }
        $genres   = @()
        if ($props -and $props.Genres) {
            foreach ($g in $props.Genres) { $genres += "$g" }
        }

        $startS = if ($tl) { [double]$tl.StartTime.TotalSeconds } else { 0.0 }
        $endS   = if ($tl) { [double]$tl.EndTime.TotalSeconds } else { 0.0 }
        $posS   = if ($tl) { [double]$tl.Position.TotalSeconds } else { 0.0 }
        $durS   = [Math]::Max(0.0, $endS - $startS)
        $adjPos = [Math]::Max(0.0, $posS - $startS)
        $lastUp = 0.0
        if ($tl -and $tl.LastUpdatedTime.Year -gt 2000) {
            $lastUp = [double]([DateTimeOffset]$tl.LastUpdatedTime).ToUnixTimeMilliseconds() / 1000.0
        }

        $hasThumb = ($null -ne $props -and $null -ne $props.Thumbnail)
        $artKey = "$appId|$title|$artist|$album"
        $artChanged = $false
        $artB64 = $null
        $trackChanged = ($artKey -ne $lastArtKey)
        if ($trackChanged) {
            $lastArtKey = $artKey
            $lastArtLoaded = $false
            $artRetryCount = 0
            $artChanged = $true
            if ($hasThumb) {
                $artB64 = Read-ThumbnailBase64 $props.Thumbnail
                $lastArtLoaded = ($artB64.Length -gt 0)
            } else {
                $artB64 = ""
            }
        } elseif (-not $lastArtLoaded -and $artRetryCount -lt 16 -and $hasThumb) {
            $artRetryCount++
            $artB64 = Read-ThumbnailBase64 $props.Thumbnail
            if ($artB64.Length -gt 0) {
                $lastArtLoaded = $true
                $artChanged = $true
            }
        }

        $isLiked = $false
        $spotify = $null
        if ($appId -match 'spotify') {
            $spotify = Get-SpotifyState $trackChanged
            $isLiked = [bool]$spotify.liked
            if ($spotify.ContainsKey('shuffle')) { $isShuffle = $spotify.shuffle }
        }

        Emit-Json @{
            active          = $true
            status          = 'ok'
            app_id          = $appId
            playback_status = $pbStatus
            playback_type   = $pbType
            playback_rate   = $rate
            is_shuffle      = $isShuffle
            shuffle_enabled = $shuffleEnabled
            is_liked        = $isLiked
            spotify_hwnd    = $spotify.hwnd
            spotify_buttons = $spotify.buttons
            title           = $title
            artist          = $artist
            album           = $album
            album_artist    = $albumArt
            subtitle        = $subtitle
            genres          = $genres
            position_s      = $adjPos
            duration_s      = $durS
            timeline_ts     = $lastUp
            art_key         = $artKey
            art_changed     = $artChanged
            art_b64         = $artB64
            has_thumbnail   = $hasThumb
        }
    }
}
