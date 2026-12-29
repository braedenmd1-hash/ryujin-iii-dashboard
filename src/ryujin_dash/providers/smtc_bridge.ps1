# Persistent Windows SMTC JSON-lines worker for zero-overhead media polling and transport control.
# Commands on stdin: poll | play_pause | next | prev | quit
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

function ConvertTo-AppList([string]$Value) {
    foreach ($item in ($Value -split ',')) {
        if ($item.Trim()) { $item.Trim().ToLowerInvariant() }
    }
}

$priorityApps = @(ConvertTo-AppList $env:RYUJIN_MEDIA_PRIORITY_APPS)
$ignoreApps = @(ConvertTo-AppList $env:RYUJIN_MEDIA_IGNORE_APPS)

function Select-BestSession {
    param($Manager)
    if ($null -eq $Manager) { return $null }
    $cur = $Manager.GetCurrentSession()
    $sessions = @($Manager.GetSessions())
    if ($sessions.Count -eq 0 -and $cur) { $sessions = @($cur) }

    $playing = $paused = $fallback = $null
    $playingRank = $pausedRank = 10000
    $playingAffinity = 0
    $pausedTime = [DateTimeOffset]::MinValue
    :session foreach ($s in $sessions) {
        if ($null -eq $s) { continue }
        $appId = "$($s.SourceAppUserModelId)".ToLowerInvariant()
        foreach ($ignored in $ignoreApps) {
            if ($appId.Contains($ignored)) { continue session }
        }
        if ($null -eq $fallback -or $s -eq $cur) { $fallback = $s }
        $rank = 9999
        for ($i = 0; $i -lt $priorityApps.Count; $i++) {
            if ($appId.Contains($priorityApps[$i])) { $rank = $i; break }
        }
        $status = [string]$s.GetPlaybackInfo().PlaybackStatus
        if ($status -eq 'Playing') {
            # WinRT can project the current session through a different wrapper.
            $affinity = 0
            if ($s -eq $cur) { $affinity = 2 }
            elseif ($cur -and $appId -eq $cur.SourceAppUserModelId) { $affinity = 1 }
            if ($rank -lt $playingRank -or ($rank -eq $playingRank -and $affinity -gt $playingAffinity)) {
                $playing = $s
                $playingRank = $rank
                $playingAffinity = $affinity
            }
        } elseif ($status -eq 'Paused' -and $rank -le $pausedRank) {
            $updated = $s.GetTimelineProperties().LastUpdatedTime
            if ($null -eq $updated) { $updated = [DateTimeOffset]::MinValue }
            if ($rank -lt $pausedRank -or $updated -gt $pausedTime) {
                $paused = $s
                $pausedRank = $rank
                $pausedTime = $updated
            }
        }
    }
    if ($playing) { return $playing }
    if ($paused) { return $paused }
    return $fallback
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

    if ($cmd -in @('play_pause', 'next', 'prev')) {
        $s = Select-BestSession $mgr
        $ok = $false
        if ($null -ne $s) {
            if ($cmd -eq 'play_pause') { $ok = [bool](Await-WinRt ($s.TryTogglePlayPauseAsync()) ([bool])) }
            elseif ($cmd -eq 'next')   { $ok = [bool](Await-WinRt ($s.TrySkipNextAsync()) ([bool])) }
            elseif ($cmd -eq 'prev')   { $ok = [bool](Await-WinRt ($s.TrySkipPreviousAsync()) ([bool])) }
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
            Emit-Json @{ active = $false; status = 'idle' }
            continue
        }
        $info = $s.GetPlaybackInfo()
        $tl   = $s.GetTimelineProperties()
        $props = Await-WinRt ($s.TryGetMediaPropertiesAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties])

        $appId    = "$($s.SourceAppUserModelId)"
        $pbStatus = if ($info) { "$($info.PlaybackStatus)" } else { "Closed" }
        $pbType   = if ($info -and $info.PlaybackType) { "$($info.PlaybackType)" } else { "" }
        $rate     = if ($info -and $info.PlaybackRate -and $info.PlaybackRate -gt 0) { [double]$info.PlaybackRate } else { 1.0 }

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
        if ($artKey -ne $lastArtKey) {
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

        Emit-Json @{
            active        = $true
            status        = 'ok'
            app_id        = $appId
            playback_status = $pbStatus
            playback_type = $pbType
            playback_rate = $rate
            title         = $title
            artist        = $artist
            album         = $album
            album_artist  = $albumArt
            subtitle      = $subtitle
            genres        = $genres
            position_s    = $adjPos
            duration_s    = $durS
            timeline_ts   = $lastUp
            art_key       = $artKey
            art_changed   = $artChanged
            art_b64       = $artB64
            has_thumbnail = $hasThumb
        }
    }
}
