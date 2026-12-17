<#
  BabbleAlarm.ps1 - rings a loud alarm on this PC when your Babble watcher sends an alert.

  It checks your private ntfy topic every 30 seconds. Install-BabbleAlarm.ps1 sets it up to
  start by itself every time you sign in to Windows.

  - Max-priority alert (the real "it's on sale" alarm): turns the volume up, plays a looping
    alarm sound and shows a big red window until you click it.
  - High-priority alert (page changed): one chime and a popup window.
  - Lower priority: ignored here (you still get it on your phone and in Gmail).

  If the PC was off when the alarm went out, it rings when you next turn the PC on
  (ntfy keeps messages for about 12 hours).

  Try it:  powershell -ExecutionPolicy Bypass -File BabbleAlarm.ps1 -Test
#>
param(
    [switch]$Test,     # ring the alarm right now so you know what it looks and sounds like
    [switch]$Once,     # check one time and exit (troubleshooting)
    [switch]$DryRun,   # print alerts instead of ringing (troubleshooting)
    [string]$ConfigPath = (Join-Path $env:LOCALAPPDATA 'BabbleAlarm\config.json')
)

$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$AppDir    = Split-Path -Parent $ConfigPath
$StatePath = Join-Path $AppDir 'last-message.txt'
$LogPath   = Join-Path $AppDir 'alarm.log'
$StoreUrl  = 'https://babble.diy/store/babble-tracker-pro/'
$AlarmMaxMinutes = 10   # stop the sound after this long (the window stays open)

function Write-Log([string]$Message) {
    $line = '{0:yyyy-MM-dd HH:mm:ss}  {1}' -f (Get-Date), $Message
    Write-Host $line
    try {
        if (-not (Test-Path $AppDir)) { New-Item -ItemType Directory -Force $AppDir | Out-Null }
        if ((Test-Path $LogPath) -and (Get-Item $LogPath).Length -gt 1MB) { Remove-Item $LogPath -Force }
        Add-Content -Path $LogPath -Value $line -Encoding UTF8
    } catch { }
}

Write-Log "Starting (pid $PID)."

# Windows may not be fully ready right after sign-in: keep trying instead of quitting.
for ($try = 1; ; $try++) {
    try { Add-Type -AssemblyName System.Windows.Forms, System.Drawing; break }
    catch {
        Write-Log "Windows forms not ready yet (try $try): $($_.Exception.Message)"
        if ($try -ge 20) { exit 1 }
        Start-Sleep -Seconds 15
    }
}

# Taskbar flashing (optional extra).
try {
    if (-not ('BabbleFlash' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class BabbleFlash {
    [StructLayout(LayoutKind.Sequential)]
    struct FLASHWINFO { public uint cbSize; public IntPtr hwnd; public uint dwFlags; public uint uCount; public uint dwTimeout; }
    [DllImport("user32.dll")] static extern bool FlashWindowEx(ref FLASHWINFO pwfi);
    public static void Start(IntPtr h) {
        FLASHWINFO f = new FLASHWINFO();
        f.cbSize = (uint)Marshal.SizeOf(f); f.hwnd = h; f.dwFlags = 3 | 4; f.uCount = uint.MaxValue; f.dwTimeout = 0;
        FlashWindowEx(ref f);
    }
}
'@
    }
} catch { Write-Log "Taskbar flashing unavailable: $($_.Exception.Message)" }

# --- Master volume control (Windows Core Audio, optional) ------------------------------------
try {
if (-not ('BabbleAudio' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

[Guid("5CDF2C82-841E-4546-9722-0CF74078229A"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IBabbleAudioEndpointVolume {
    int f1(); int f2(); int f3(); int f4();
    int SetMasterVolumeLevelScalar(float fLevel, Guid pguidEventContext);
    int f6();
    int GetMasterVolumeLevelScalar(out float pfLevel);
    int f8(); int f9(); int f10(); int f11();
    int SetMute([MarshalAs(UnmanagedType.Bool)] bool bMute, Guid pguidEventContext);
    int GetMute(out bool pbMute);
}
[Guid("D666063F-1587-4E43-81F1-B948E807363F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IBabbleMMDevice {
    int Activate(ref Guid id, int clsCtx, int activationParams, out IBabbleAudioEndpointVolume aev);
}
[Guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IBabbleMMDeviceEnumerator {
    int f1();
    int GetDefaultAudioEndpoint(int dataFlow, int role, out IBabbleMMDevice endpoint);
}
[ComImport, Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")] class BabbleMMDeviceEnumerator { }

public class BabbleAudio {
    static IBabbleAudioEndpointVolume Endpoint() {
        var enumerator = new BabbleMMDeviceEnumerator() as IBabbleMMDeviceEnumerator;
        IBabbleMMDevice dev = null;
        Marshal.ThrowExceptionForHR(enumerator.GetDefaultAudioEndpoint(0, 1, out dev));
        IBabbleAudioEndpointVolume epv = null;
        var iid = typeof(IBabbleAudioEndpointVolume).GUID;
        Marshal.ThrowExceptionForHR(dev.Activate(ref iid, 23, 0, out epv));
        return epv;
    }
    public static float Volume {
        get { float v = -1; Marshal.ThrowExceptionForHR(Endpoint().GetMasterVolumeLevelScalar(out v)); return v; }
        set { Marshal.ThrowExceptionForHR(Endpoint().SetMasterVolumeLevelScalar(value, Guid.Empty)); }
    }
    public static bool Mute {
        get { bool m; Marshal.ThrowExceptionForHR(Endpoint().GetMute(out m)); return m; }
        set { Marshal.ThrowExceptionForHR(Endpoint().SetMute(value, Guid.Empty)); }
    }
}
'@
}
} catch { Write-Log "Volume control unavailable (alarm still rings): $($_.Exception.Message)" }

# --- The alarm window ------------------------------------------------------------------------
function Show-Alarm([string]$Title, [string]$Message, [string]$Url, [bool]$Loud, [string]$SentAt) {
    $player = $null
    $savedVolume = $null
    $savedMute = $null
    try {
        if ($Loud) {
            try {
                $savedVolume = [BabbleAudio]::Volume
                $savedMute = [BabbleAudio]::Mute
                [BabbleAudio]::Mute = $false
                if ($savedVolume -lt 0.8) { [BabbleAudio]::Volume = 0.8 }
            } catch { Write-Log "Could not change the volume: $($_.Exception.Message)" }
            $wav = Join-Path $env:WINDIR 'Media\Alarm01.wav'
            if (-not (Test-Path $wav)) { $wav = Join-Path $env:WINDIR 'Media\Windows Critical Stop.wav' }
            try {
                $player = New-Object System.Media.SoundPlayer $wav
                $player.PlayLooping()
            } catch { Write-Log "Could not play the alarm sound: $($_.Exception.Message)" }
        } else {
            [System.Media.SystemSounds]::Exclamation.Play()
        }

        $form = New-Object System.Windows.Forms.Form
        $form.Text = 'Babble watcher'
        $form.TopMost = $true
        $form.StartPosition = 'CenterScreen'
        $form.Size = New-Object System.Drawing.Size(680, 400)
        $form.FormBorderStyle = 'FixedDialog'
        $form.MaximizeBox = $false
        $form.MinimizeBox = $false
        $form.ShowInTaskbar = $true
        $form.BackColor = if ($Loud) { [System.Drawing.Color]::FromArgb(190, 25, 35) } else { [System.Drawing.Color]::FromArgb(35, 38, 48) }
        $form.ForeColor = [System.Drawing.Color]::White

        $titleLabel = New-Object System.Windows.Forms.Label
        $titleLabel.Text = $Title
        $titleLabel.Font = New-Object System.Drawing.Font('Segoe UI', 17, [System.Drawing.FontStyle]::Bold)
        $titleLabel.Dock = 'Top'
        $titleLabel.Height = 92
        $titleLabel.Padding = New-Object System.Windows.Forms.Padding(16, 14, 16, 0)

        $body = New-Object System.Windows.Forms.TextBox
        $body.Multiline = $true
        $body.ReadOnly = $true
        $body.ScrollBars = 'Vertical'
        $body.BorderStyle = 'None'
        $body.Font = New-Object System.Drawing.Font('Segoe UI', 11)
        $body.BackColor = $form.BackColor
        $body.ForeColor = [System.Drawing.Color]::White
        $text = $Message
        if ($SentAt) { $text = "$text`r`n`r`n(sent $SentAt)" }
        $body.Text = ($text -replace "`r?`n", "`r`n")
        $body.Dock = 'Fill'

        $bodyHolder = New-Object System.Windows.Forms.Panel
        $bodyHolder.Dock = 'Fill'
        $bodyHolder.Padding = New-Object System.Windows.Forms.Padding(18, 4, 18, 4)
        $bodyHolder.Controls.Add($body)

        $buttons = New-Object System.Windows.Forms.FlowLayoutPanel
        $buttons.Dock = 'Bottom'
        $buttons.Height = 64
        $buttons.FlowDirection = 'RightToLeft'
        $buttons.Padding = New-Object System.Windows.Forms.Padding(12, 10, 12, 10)

        $stop = New-Object System.Windows.Forms.Button
        $stop.Text = if ($Loud) { 'Stop alarm' } else { 'OK' }
        $stop.Font = New-Object System.Drawing.Font('Segoe UI', 11, [System.Drawing.FontStyle]::Bold)
        $stop.AutoSize = $true
        $stop.BackColor = [System.Drawing.Color]::White
        $stop.ForeColor = [System.Drawing.Color]::Black
        $stop.Add_Click({ $form.Close() })
        $buttons.Controls.Add($stop)

        if (-not $Url) { $Url = $StoreUrl }
        $open = New-Object System.Windows.Forms.Button
        $open.Text = 'Open store page'
        $open.Font = New-Object System.Drawing.Font('Segoe UI', 11, [System.Drawing.FontStyle]::Bold)
        $open.AutoSize = $true
        $open.BackColor = [System.Drawing.Color]::White
        $open.ForeColor = [System.Drawing.Color]::Black
        $open.Add_Click({ Start-Process $Url; $form.Close() })
        $buttons.Controls.Add($open)

        $form.Controls.Add($bodyHolder)
        $form.Controls.Add($titleLabel)
        $form.Controls.Add($buttons)
        $bodyHolder.BringToFront()   # fill the space between title and buttons
        $form.AcceptButton = $open
        $form.CancelButton = $stop

        if ($player) {
            $timer = New-Object System.Windows.Forms.Timer
            $timer.Interval = $AlarmMaxMinutes * 60 * 1000
            $timer.Add_Tick({ $player.Stop(); $timer.Stop() })
            $timer.Start()
        }
        if ($Loud) {
            # Full screen, blinking red / yellow until clicked.
            $form.FormBorderStyle = 'None'
            $form.WindowState = 'Maximized'
            $titleLabel.Font = New-Object System.Drawing.Font('Segoe UI', 36, [System.Drawing.FontStyle]::Bold)
            $titleLabel.Height = 220
            $titleLabel.Padding = New-Object System.Windows.Forms.Padding(40, 40, 40, 0)
            $body.Font = New-Object System.Drawing.Font('Segoe UI', 18)
            $bodyHolder.Padding = New-Object System.Windows.Forms.Padding(44, 10, 44, 10)
            $buttons.Height = 110
            foreach ($b in @($stop, $open)) { $b.Font = New-Object System.Drawing.Font('Segoe UI', 20, [System.Drawing.FontStyle]::Bold) }
            $script:blinkOn = $false
            $blink = New-Object System.Windows.Forms.Timer
            $blink.Interval = 450
            $blink.Add_Tick({
                $script:blinkOn = -not $script:blinkOn
                $bg = if ($script:blinkOn) { [System.Drawing.Color]::FromArgb(255, 214, 0) } else { [System.Drawing.Color]::FromArgb(200, 20, 30) }
                $fg = if ($script:blinkOn) { [System.Drawing.Color]::Black } else { [System.Drawing.Color]::White }
                $form.BackColor = $bg; $body.BackColor = $bg
                $form.ForeColor = $fg; $body.ForeColor = $fg
            })
            $blink.Start()
        }
        $form.Add_Shown({
            $form.Activate(); $open.Focus()
            try { if ('BabbleFlash' -as [type]) { [BabbleFlash]::Start($form.Handle) } } catch { }
        })
        [void]$form.ShowDialog()
    } finally {
        if ($player) { $player.Stop(); $player.Dispose() }
        if ($null -ne $savedVolume) {
            try { [BabbleAudio]::Volume = $savedVolume; [BabbleAudio]::Mute = $savedMute } catch { }
        }
    }
}

if ($Test) {
    Show-Alarm 'TEST: Babble Steam Frame tracker alarm' `
        "This is what the real alarm looks and sounds like.`nWhen orders open you'll get this window, a loud phone alarm and a Gmail email." `
        $StoreUrl $true (Get-Date -Format 'HH:mm')
    return
}

# --- Listen for alerts ----------------------------------------------------------------------
if (-not (Test-Path $ConfigPath)) {
    Write-Log "No settings found at $ConfigPath. Run Install-BabbleAlarm.ps1 first."
    exit 1
}
$config = Get-Content $ConfigPath -Raw | ConvertFrom-Json
$server = if ($config.server) { ([string]$config.server).TrimEnd('/') } else { 'https://ntfy.sh' }
$topic  = [string]$config.topic
if ($topic -notmatch '^[-_A-Za-z0-9]{1,64}$') { Write-Log "The topic in $ConfigPath looks wrong: '$topic'"; exit 1 }

# Only one listener per Windows user.
$mutex = New-Object System.Threading.Mutex($false, 'Local\BabbleAlarmListener')
if (-not $Once -and -not $mutex.WaitOne(0)) { Write-Log 'Already running, exiting.'; exit 0 }

if (Test-Path $StatePath) {
    $since = (Get-Content $StatePath -Raw).Trim()
} else {
    $since = [string][DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
}
if (-not $since) { $since = [string][DateTimeOffset]::UtcNow.ToUnixTimeSeconds() }

Write-Log "Listening for Babble alerts on $server (topic hidden)."

# Google backup checker: its status address is read every minute. If Google says the
# Pro is on sale, this PC sends the alarm to ntfy (Google itself can't), so the phone,
# iPad and this PC all ring. Only ntfy and Google are contacted, never Babble's site.
$GoogleStatusUrl = if ($config.googleStatus) { [string]$config.googleStatus } else {
    'https://script.google.com/macros/s/AKfycbyyXUuPcUpP_wy-AUlCgoz2ELiYV8sW8CakV3NkIogx7Xfa5Hkxnw65UtkzlHWOzQV3/exec' }
$RelayPath = Join-Path $AppDir 'google-relayed.txt'
$loopCount = 0
function Invoke-GoogleRelay {
    $wc = New-Object System.Net.WebClient
    $wc.Encoding = [System.Text.Encoding]::UTF8
    $wc.Headers['User-Agent'] = 'babble-alarm-pc/1.0'
    $status = $wc.DownloadString($GoogleStatusUrl) | ConvertFrom-Json
    $wc.Dispose()
    $key = $null; $isTest = $false
    if ($status.test) { $key = 'test:' + $status.test; $isTest = $true }
    elseif ($status.released -and $status.releasedAt) {
        $age = [DateTimeOffset]::UtcNow - [DateTimeOffset]::Parse([string]$status.releasedAt)
        if ($age.TotalHours -lt 6) { $key = 'release:' + $status.releasedAt }
    }
    if (-not $key) { return }
    $done = if (Test-Path $RelayPath) { (Get-Content $RelayPath -Raw).Trim() } else { '' }
    if ($done -eq $key) { return }
    Set-Content -Path $RelayPath -Value $key -Encoding ASCII
    $title = if ($isTest) { 'TEST: Google backup alarm (relayed by PC)' } else { 'Babble Steam Frame tracker looks AVAILABLE - go order! [Google backup]' }
    $msg = if ($isTest) { 'Test of the Google backup checker. Relayed by your PC.' } else { "The Google backup checker says the Pro can be ordered now:`n- " + (@($status.reasons) -join "`n- ") }
    $body = @{ topic = $topic; title = $title; message = $msg; priority = 5; tags = @('rotating_light'); click = $StoreUrl } | ConvertTo-Json -Compress
    $pc = New-Object System.Net.WebClient
    $pc.Headers['Content-Type'] = 'application/json'
    $pc.Encoding = [System.Text.Encoding]::UTF8
    [void]$pc.UploadString("$server/", 'POST', $body)
    $pc.Dispose()
    Write-Log "Relayed Google backup alarm to ntfy ($key)."
}
while ($true) {
    try {
        $client = New-Object System.Net.WebClient
        $client.Encoding = [System.Text.Encoding]::UTF8
        $client.Headers['User-Agent'] = 'babble-alarm-pc/1.0'
        if ($config.token) { $client.Headers['Authorization'] = "Bearer $($config.token)" }
        $raw = $client.DownloadString("$server/$topic/json?poll=1&since=$since")
        $client.Dispose()

        foreach ($line in ($raw -split "`n")) {
            if (-not $line.Trim()) { continue }
            $msg = $line | ConvertFrom-Json
            if ($msg.event -ne 'message') { continue }

            $since = [string]$msg.id
            Set-Content -Path $StatePath -Value $since -Encoding ASCII

            $priority = if ($msg.priority) { [int]$msg.priority } else { 3 }
            $title = if ($msg.title) { [string]$msg.title } else { 'Babble watcher' }
            if ($priority -lt 4) { Write-Log "Skipped low-priority message: $title"; continue }

            $sentAt = ([DateTimeOffset]::FromUnixTimeSeconds([long]$msg.time)).LocalDateTime.ToString('ddd HH:mm')
            Write-Log "ALERT (priority $priority): $title"
            if ($DryRun) {
                Write-Host "[dry-run] would show $(if ($priority -ge 5) {'LOUD ALARM'} else {'popup'}): $title | $($msg.message) | sent $sentAt"
                continue
            }
            Show-Alarm $title ([string]$msg.message) ([string]$msg.click) ($priority -ge 5) $sentAt
        }
    } catch {
        Write-Log "Check failed (will retry): $($_.Exception.Message)"
    }
    if ($loopCount % 2 -eq 0 -and -not $DryRun) {
        try { Invoke-GoogleRelay } catch { Write-Log "Google status check failed (will retry): $($_.Exception.Message)" }
    }
    $loopCount++
    if ($Once) { break }
    Start-Sleep -Seconds 30
}
