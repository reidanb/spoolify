param(
    [ValidateSet('Discover','Run')][string]$Mode = 'Discover',
    [string]$SessionId = 'Spotify.exe',
    [string]$Plan,
    [string]$Journal,
    [switch]$AllowPlaybackControls,
    [switch]$AllowIsolatedDockerControls
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$managerType = [Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager,Windows.Media.Control,ContentType=WindowsRuntime]
$mediaType = [Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties,Windows.Media.Control,ContentType=WindowsRuntime]
$repeatType = [Windows.Media.MediaPlaybackAutoRepeatMode,Windows.Media,ContentType=WindowsRuntime]
$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.IsGenericMethodDefinition -and $_.GetParameters().Count -eq 1 -and $_.GetGenericArguments().Count -eq 1
} | Select-Object -First 1

function Receive-WinRt($Operation, [type]$ResultType) {
    $task = $asTask.MakeGenericMethod($ResultType).Invoke($null, @($Operation))
    if (-not $task.Wait(3500)) { throw 'GSMTC operation timed out' }
    $task.Result
}
function Get-Controls {
    $cap = $session.GetPlaybackInfo().Controls
    [ordered]@{ play=$cap.IsPlayEnabled; pause=$cap.IsPauseEnabled; next=$cap.IsNextEnabled
        previous=$cap.IsPreviousEnabled; seek=$cap.IsPlaybackPositionEnabled; repeat=$cap.IsRepeatEnabled; shuffle=$cap.IsShuffleEnabled }
}

$ids = @('Spotify.exe', 'SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify')
$manager = Receive-WinRt ($managerType::RequestAsync()) $managerType
$sessions = @($manager.GetSessions() | Where-Object { $_.SourceAppUserModelId -cin $ids })
if ($Mode -eq 'Discover') {
    foreach ($session in $sessions) {
        $info = $session.GetPlaybackInfo()
        $timeline = $session.GetTimelineProperties()
        $media = Receive-WinRt ($session.TryGetMediaPropertiesAsync()) $mediaType
        [ordered]@{
            app=$session.SourceAppUserModelId; status=$info.PlaybackStatus.ToString(); controls=(Get-Controls)
            metadata_available=[bool]$media.Title; timeline_available=$timeline.EndTime.TotalMilliseconds -gt 0
            repeat_readable=$null -ne $info.AutoRepeatMode; shuffle_readable=$null -ne $info.IsShuffleActive
        } | ConvertTo-Json -Compress
    }
    if ($sessions.Count -eq 0) { throw 'No Spotify desktop session in this Windows login.' }
    return
}
$matching = @($sessions | Where-Object { $_.SourceAppUserModelId -ceq $SessionId })
if ($matching.Count -ne 1 -or -not $AllowPlaybackControls) {
    throw 'Select one exact Spotify session and explicitly enable playback controls.'
}
$session = $matching[0]
$scenarios = Get-Content -LiteralPath $Plan -Raw | ConvertFrom-Json
$scenarios = @($scenarios)
$total = ($scenarios | Measure-Object seconds -Sum).Sum
if ($total -le 0 -or $total -gt 900 -or ($scenarios | Where-Object { $_.seconds -lt 1 -or $_.seconds -gt 600 })) {
    throw 'Use positive, bounded scenarios and a maximum of 900 seconds per run.'
}
if (Test-Path -LiteralPath $Journal) { throw 'Choose a new journal file.' }
$writer = [IO.StreamWriter]::new([IO.FileStream]::new($Journal, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::Read))
$writer.AutoFlush = $true
$clock = [Diagnostics.Stopwatch]::StartNew()
$scenarioName = $null
$original = $session.GetPlaybackInfo()
$originalPosition = $session.GetTimelineProperties().Position.TotalSeconds
$changed = @{}
$eventIds = @()
$worker = 'spoolify-playback-validation-sync'
$network = 'spoolify-playback-validation-net'

function Write-Record($Type, $Value) {
    $entry = [ordered]@{
        type=$Type; scenario=$scenarioName; utc=[DateTimeOffset]::UtcNow.ToString('o')
        elapsed_ms=$clock.Elapsed.TotalMilliseconds; value=$Value
    }
    $writer.WriteLine(($entry | ConvertTo-Json -Compress -Depth 8))
}
function Write-Sample($Cause) {
    $before = $clock.Elapsed.TotalMilliseconds
    try {
        $media = Receive-WinRt ($session.TryGetMediaPropertiesAsync()) $mediaType
        $timeline = $session.GetTimelineProperties()
        $info = $session.GetPlaybackInfo()
        $script:nativeTrackKey = if ($media.Title) { "$($media.Title)|$($media.Artist)|$($media.AlbumTitle)" } else { $null }
        Write-Record sample ([ordered]@{
            cause=$Cause; title=$media.Title; artist=$media.Artist; album=$media.AlbumTitle
            status=$info.PlaybackStatus.ToString(); position_ms=$timeline.Position.TotalMilliseconds
            end_ms=$timeline.EndTime.TotalMilliseconds; timeline_updated=$timeline.LastUpdatedTime.ToString('o')
            repeat=[string]$info.AutoRepeatMode; shuffle=$info.IsShuffleActive
            before_ms=$before; after_ms=$clock.Elapsed.TotalMilliseconds
        })
    } catch {
        Write-Record unobservable @{cause=$Cause; error=$_.Exception.GetType().Name}
    }
}
function Invoke-Control([string]$Action, [double]$Value = 0) {
    if ($Action -eq 'seek-near-end') {
        $end = $session.GetTimelineProperties().EndTime.TotalSeconds
        if ($end -le $Value) {
            Write-Record command_requested @{action=$Action; value=$Value; supported=$false}
            Write-Record command_response @{action=$Action; accepted=$false; reason='duration_unavailable'}
            return
        }
        $Action = 'seek'
        $Value = $end - $Value
    }
    $controls = Get-Controls
    $dockerAction = $Action -in @('sidecar_restart','sidecar_disconnect','sidecar_reconnect')
    $available = if ($dockerAction) { $AllowIsolatedDockerControls.IsPresent } else { [bool]$controls[$Action] }
    Write-Record command_requested @{action=$Action; value=$Value; supported=$available}
    if (-not $available) {
        Write-Record command_response @{action=$Action; accepted=$false; reason='unsupported'}
        return
    }
    try {
        if ($dockerAction) {
            $dockerArgs = switch ($Action) {
                sidecar_restart { @('restart','--timeout','2',$worker) }
                sidecar_disconnect { @('network','disconnect',$network,$worker) }
                sidecar_reconnect { @('network','connect',$network,$worker) }
            }
            & docker @dockerArgs | Out-Null
            $ok = $LASTEXITCODE -eq 0
        } else {
            $op = switch ($Action) {
                play { $session.TryPlayAsync() }
                pause { $session.TryPauseAsync() }
                next { $session.TrySkipNextAsync() }
                previous { $session.TrySkipPreviousAsync() }
                seek { $session.TryChangePlaybackPositionAsync([TimeSpan]::FromSeconds($Value).Ticks) }
                repeat { $session.TryChangeAutoRepeatModeAsync([Enum]::ToObject($repeatType, [int]$Value)) }
                shuffle { $session.TryChangeShuffleActiveAsync([bool]$Value) }
            }
            $ok = Receive-WinRt $op ([bool])
        }
        Write-Record command_response @{action=$Action; accepted=[bool]$ok}
        if ($ok) {
            $changed[$Action] = $true
            if ($Action -eq 'sidecar_disconnect') { $changed.Remove('sidecar_reconnect') }
        }
    } catch {
        Write-Record command_response @{action=$Action; accepted=$false; reason=$_.Exception.GetType().Name}
    }
}

try {
    foreach ($name in @('MediaPropertiesChanged','PlaybackInfoChanged','TimelinePropertiesChanged')) {
        $eventId = "Spoolify-$PID-$name"
        try {
            Register-ObjectEvent -InputObject $session -EventName $name -SourceIdentifier $eventId | Out-Null
            $eventIds += $eventId
        } catch {
            Write-Record event_subscription_unavailable @{event=$name; fallback='250 ms samples'}
        }
    }
    Write-Record run_start @{app=$session.SourceAppUserModelId; controls=(Get-Controls); events=$eventIds.Count}
    Write-Sample initial
    foreach ($scenario in $scenarios) {
        $scenarioName = $scenario.name
        $duration = [double]$scenario.seconds
        $steps = @($scenario.steps | Sort-Object at)
        if ($steps | Where-Object { $_.at -lt 0 -or $_.at -ge $duration }) { throw 'Scenario step is outside its time window.' }
        Write-Record scenario_start @{seconds=$duration; expected=$scenario.expected}
        $start = $clock.Elapsed.TotalSeconds
        $next = 0
        $transitionAnchor = $null
        $script:nativeTrackKey = $null
        $stopAtTransition = $null -ne $scenario.PSObject.Properties['until_transition'] -and $scenario.until_transition
        $detectedTransition = $false
        while (($clock.Elapsed.TotalSeconds - $start) -lt $duration) {
            if ($next -lt $steps.Count -and ($clock.Elapsed.TotalSeconds - $start) -ge $steps[$next].at) {
                $step = $steps[$next]
                $value = if ($step.PSObject.Properties['value']) { [double]$step.value } else { 0 }
                Invoke-Control $step.action $value
                $next++
            }
            $cause = 'periodic'
            foreach ($id in $eventIds) {
                $events = @(Get-Event -SourceIdentifier $id -ErrorAction SilentlyContinue)
                foreach ($event in $events) {
                    Write-Record native_event @{event=$id; enqueued_utc=$event.TimeGenerated.ToUniversalTime().ToString('o')}
                    Remove-Event -EventIdentifier $event.EventIdentifier
                    $cause = 'native_event'
                }
            }
            Write-Sample $cause
            if ($stopAtTransition -and $script:nativeTrackKey -and $clock.Elapsed.TotalSeconds - $start -ge 5) {
                if ($transitionAnchor -and $transitionAnchor -ne $script:nativeTrackKey) {
                    $detectedTransition = $true
                    break
                }
                $transitionAnchor = $script:nativeTrackKey
            }
            Start-Sleep -Milliseconds 250
        }
        Write-Sample scenario_end
        Write-Record scenario_end @{unissued_steps=$steps.Count - $next; transition_observed=$detectedTransition}
    }
} finally {
    $scenarioName = $null
    foreach ($id in $eventIds) {
        Unregister-Event -SourceIdentifier $id -ErrorAction SilentlyContinue
        Get-Event -SourceIdentifier $id -ErrorAction SilentlyContinue | Remove-Event -ErrorAction SilentlyContinue
    }
    if ($changed.ContainsKey('sidecar_disconnect') -and -not $changed.ContainsKey('sidecar_reconnect')) { Invoke-Control sidecar_reconnect }
    if ($changed.ContainsKey('repeat') -and $null -ne $original.AutoRepeatMode) { Invoke-Control repeat ([int]$original.AutoRepeatMode) }
    if ($changed.ContainsKey('shuffle') -and $null -ne $original.IsShuffleActive) { Invoke-Control shuffle ([int]$original.IsShuffleActive) }
    if ($changed.ContainsKey('play') -or $changed.ContainsKey('pause')) {
        if ($original.PlaybackStatus.ToString() -eq 'Playing') { Invoke-Control play }
        if ($original.PlaybackStatus.ToString() -eq 'Paused') { Invoke-Control pause }
    }
    Write-Record run_end @{initial_position_seconds=$originalPosition}
    $writer.Dispose()
}
