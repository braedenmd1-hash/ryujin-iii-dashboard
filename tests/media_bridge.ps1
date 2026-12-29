# Run with Windows PowerShell. Load only the bridge functions, without opening SMTC.
$ErrorActionPreference = 'Stop'
$source = Get-Content "$PSScriptRoot\..\src\ryujin_dash\providers\smtc_bridge.ps1" -Raw
$start = $source.IndexOf('function Get-SessionLastUpdated')
. ([scriptblock]::Create($source.Substring($start, $source.IndexOf('function Read-ThumbnailBase64') - $start)))
function Assert-Equal($actual, $expected) {
    if ($actual -ne $expected) { throw "Expected $expected, got $actual at $($MyInvocation.ScriptLineNumber)" }
}
function New-Session($id, $kind, $status, $seconds) {
    $session = [pscustomobject]@{SourceAppUserModelId=$id; PlaybackType=$kind; PlaybackStatus=$status; Seconds=$seconds}
    $session | Add-Member ScriptMethod GetPlaybackInfo { return $this }
    $session | Add-Member ScriptMethod GetTimelineProperties {
        return @{StartTime=[timespan]::Zero; EndTime=[timespan]::FromSeconds($this.Seconds)}
    }
    return $session
}
$clipSeconds = 45
$ignoreApps = @()
$song = New-Session Spotify Music Playing 211
$show = New-Session Chrome Music Playing 2700
$manager = [pscustomobject]@{Current=$song; Sessions=@($song, $show)}
$manager | Add-Member ScriptMethod GetCurrentSession { return $this.Current }
$manager | Add-Member ScriptMethod GetSessions { return $this.Sessions }
Assert-Equal (Select-BestSession $manager) $show
$show.PlaybackStatus = 'Paused'
Assert-Equal (Select-BestSession $manager) $show
$second = New-Session Player Video Playing 500
$manager.Sessions += $second
Assert-Equal (Select-BestSession $manager) $second
$second.PlaybackStatus = 'Stopped'
Assert-Equal (Select-BestSession $manager) $show
$ignoreApps = @('chrome')
Assert-Equal (Select-BestSession $manager) $song
$ignoreApps = @()
$show.Seconds = 10
Assert-Equal (Select-BestSession $manager) $song
$manager.Sessions = @($song)
Assert-Equal (Select-BestSession $manager) $song
$state = @{}
Read-SpotifyButton $state 'Add to playlist' $null 'encore-internal-color-text-bright-accent'
Assert-Equal $state.liked $true
Read-SpotifyButton $state 'Add to playlist' $null 'button-tertiary'
Assert-Equal $state.liked $false
Read-SpotifyButton $state 'Added to Liked Songs' $null
Read-SpotifyButton $state 'Enable Smart Shuffle' $null
Assert-Equal $state.liked $true
Assert-Equal $state.shuffle $true
Read-SpotifyButton $state 'Add to Liked Songs' $null
Read-SpotifyButton $state 'Enable shuffle' $null
Assert-Equal $state.liked $false
Assert-Equal $state.shuffle $false
Read-SpotifyButton $state 'Shuffle' $true
Read-SpotifyButton $state 'Remove from Your Library' $null
Assert-Equal $state.liked $true
Assert-Equal $state.shuffle $true
$script:spotifyState = $state
Assert-Equal (Get-SpotifyState $true).Count 0
Write-Output 'Media selection and Spotify state checks passed.'
