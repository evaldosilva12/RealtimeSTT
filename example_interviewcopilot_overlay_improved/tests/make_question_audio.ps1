# Speaks each test question with the Windows voices and saves it as a 16 kHz mono WAV.
# For tests/audio_interview.py. Usage (from the app folder):
#   powershell -File tests\make_question_audio.ps1 -Cases tests\bank_cases_new.json -Out tmp\bank_audio
param(
    [Parameter(Mandatory = $true)][string]$Cases,
    [Parameter(Mandatory = $true)][string]$Out
)
Add-Type -AssemblyName System.Speech
New-Item -ItemType Directory -Force $Out | Out-Null
$items = Get-Content -Raw -Encoding UTF8 $Cases | ConvertFrom-Json
$voices = @("Microsoft David Desktop", "Microsoft Zira Desktop")
$format = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
$speaker = New-Object System.Speech.Synthesis.SpeechSynthesizer
for ($i = 0; $i -lt $items.Count; $i++) {
    $speaker.SelectVoice($voices[$i % $voices.Count])
    $speaker.Rate = @(0, 1, 2)[$i % 3]   # normal to a little fast
    $path = Join-Path (Resolve-Path $Out) ("{0:D3}.wav" -f $i)
    $speaker.SetOutputToWaveFile($path, $format)
    $speaker.Speak([string]$items[$i].text)
    $speaker.SetOutputToNull()
}
$speaker.Dispose()
Write-Output "$($items.Count) files written to $Out"
