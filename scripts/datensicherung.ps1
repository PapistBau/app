<#
  Taegliche Datensicherung der App-Datenbank (Supabase) nach OneDrive.
  Liest ALLE Tabellen (nur lesen, aendert nichts) und legt sie als ZIP ab, darin je Tabelle eine JSON-Datei:
    OneDrive\PB\Datensicherung App\JJJJ-MM-TT.zip
  Aufbewahrung: jede Sicherung der letzten 60 Tage + die erste Sicherung jedes Monats dauerhaft.
  Nicht enthalten: PDFs im Supabase-Speicher (Originale liegen im Postfach bzw. in OneDrive und lassen sich neu einlesen).

  Schluessel: derselbe verschluesselte Schluessel wie beim Belege-Hochladen (%LOCALAPPDATA%\PapistBau\belege-schluessel.txt).
  Er steht nie im Klartext auf der Platte oder im Protokoll. Protokoll: %LOCALAPPDATA%\PapistBau\datensicherung.log
  Laeuft als geplante Aufgabe "Papist Bau - Datensicherung" (taeglich 19:00; war der PC aus: beim naechsten Anmelden).

  Aufruf:  datensicherung.ps1             sichern (hoechstens einmal pro Tag)
           datensicherung.ps1 -Erzwingen  heute nochmal sichern (ersetzt die heutige Datei)
#>
param([switch]$Erzwingen, [string]$Ziel = (Join-Path $env:USERPROFILE 'OneDrive\PB\Datensicherung App'), [int]$TageBehalten = 60)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # kein Fortschrittsbalken: blockiert im verdeckten Fenster (conhost --headless)
$SbUrl      = 'https://bthbicznechsnnowkxjz.supabase.co'
$UA         = 'PapistBau-Sicherung/1.0'   # kein Browser-Kennzeichen, sonst lehnt Supabase den Geheimschluessel ab
$Ablage     = Join-Path $env:LOCALAPPDATA 'PapistBau'
$Schluessel = Join-Path $Ablage 'belege-schluessel.txt'
$Protokoll  = Join-Path $Ablage 'datensicherung.log'
$Seite      = 1000
# Diese Tabellen muessen immer dabei sein; neu angelegte Tabellen findet das Skript von selbst
$Pflicht = 'projects','workers','zeiten','rechnungen','todos','kategorien','allgtodos','material','fotos','settings','deleted_ids',
           'eingangsrechnungen','rechnungsordner_mapping','rechnungs_sync_laeufe','ausgangsbelege','ausgangs_gruppen'
$Utf8 = New-Object Text.UTF8Encoding($false)
Add-Type -AssemblyName System.IO.Compression.FileSystem

function Schreibe([string]$text) {
  $zeile = '{0:yyyy-MM-dd HH:mm:ss}  {1}' -f (Get-Date), $text
  Write-Output $zeile
  if (-not (Test-Path $Ablage)) { New-Item -ItemType Directory -Path $Ablage | Out-Null }
  if ((Test-Path $Protokoll) -and (Get-Item $Protokoll).Length -gt 1MB) { Move-Item $Protokoll "$Protokoll.alt" -Force }
  Add-Content -Path $Protokoll -Value $zeile -Encoding UTF8
}

function Lies-Schluessel {
  if (-not (Test-Path $Schluessel)) { throw 'Kein Schluessel hinterlegt - bitte belege_einrichten.ps1 ausfuehren.' }
  $sicher = (Get-Content -LiteralPath $Schluessel -Raw).Trim() | ConvertTo-SecureString
  $p = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sicher)
  try { return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($p) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($p) }
}

function Hole([string]$pfad, [hashtable]$extra = @{}) {
  $h = @{ apikey = $script:Key; Authorization = "Bearer $script:Key" }
  foreach ($k in $extra.Keys) { $h[$k] = $extra[$k] }
  $r = Invoke-WebRequest -Method Get -Uri "$SbUrl$pfad" -Headers $h -UserAgent $UA -UseBasicParsing -TimeoutSec 120
  # Rohdaten selbst als UTF-8 lesen, damit Umlaute exakt so gesichert werden, wie sie in der Datenbank stehen
  [pscustomobject]@{ Text = $Utf8.GetString($r.RawContentStream.ToArray()); Kopf = $r.Headers }
}

# Alle Tabellen samt Hauptschluessel (fuer stabile Reihenfolge beim seitenweisen Lesen) aus der Schnittstellenbeschreibung
function Tabellen-Finden {
  $spec = (Hole '/rest/v1/').Text | ConvertFrom-Json
  $liste = @{}
  foreach ($d in $spec.definitions.PSObject.Properties) {
    $pk = @($d.Value.properties.PSObject.Properties | Where-Object { [string]$_.Value.description -match '<pk/>' } | ForEach-Object { $_.Name })
    $liste[$d.Name] = $pk
  }
  return $liste
}

function Tabelle-Laden([string]$name, [string[]]$pk) {
  $order = if ($pk.Count) { '&order=' + (($pk | ForEach-Object { "$_.asc" }) -join ',') } else { '' }
  $teile = New-Object Collections.Generic.List[string]
  $off = 0; $anzahl = 0; $gesamt = $null
  while ($true) {
    $r = Hole ("/rest/v1/{0}?select=*{1}&offset={2}&limit={3}" -f $name, $order, $off, $Seite) @{ Prefer = 'count=exact' }
    if ($null -eq $gesamt -and ([string]$r.Kopf['Content-Range']) -match '/(\d+)$') { $gesamt = [int]$Matches[1] }
    $text = $r.Text.Trim()
    $zeilen = $text | ConvertFrom-Json          # prueft zugleich, dass die Antwort gueltig ist
    $n = @($zeilen).Count
    if ($text -eq '[]') { $n = 0 }
    if ($n) { $teile.Add($text.Substring(1, $text.Length - 2)) }
    $anzahl += $n
    if ($n -lt $Seite) { break }
    $off += $Seite
  }
  if ($null -ne $gesamt -and $gesamt -ne $anzahl) { throw "Tabelle $name unvollstaendig: $anzahl von $gesamt Zeilen" }
  [pscustomobject]@{ Text = '[' + ($teile -join ',') + ']'; Anzahl = $anzahl }
}

# ── Ablauf ──
$mutex = New-Object Threading.Mutex($false, 'Global\PapistBauDatensicherung')
if (-not $mutex.WaitOne(0)) { exit 0 }   # laeuft schon
$tmp = $null
try {
  $heute = Get-Date -Format 'yyyy-MM-dd'
  $zip = Join-Path $Ziel "$heute.zip"
  if ((Test-Path $zip) -and -not $Erzwingen) { exit 0 }   # heute schon gesichert
  if (-not (Test-Path (Split-Path $Ziel -Parent))) { throw "OneDrive-Ordner nicht gefunden: $(Split-Path $Ziel -Parent)" }
  if (-not (Test-Path $Ziel)) { New-Item -ItemType Directory -Path $Ziel | Out-Null }

  $script:Key = Lies-Schluessel
  $tab = Tabellen-Finden
  $fehlt = @($Pflicht | Where-Object { -not $tab.ContainsKey($_) })
  if ($fehlt.Count) { throw ('Tabellen nicht gefunden: ' + ($fehlt -join ', ')) }

  $tmp = Join-Path $env:TEMP ("pb_sicherung_{0}_{1}" -f $heute, $PID)
  if (Test-Path $tmp) { Remove-Item $tmp -Recurse -Force }
  New-Item -ItemType Directory -Path $tmp | Out-Null

  $info = [ordered]@{ erstellt = (Get-Date).ToString('o'); projekt = 'bthbicznechsnnowkxjz'; zeilen_je_tabelle = [ordered]@{} }
  $summe = 0
  foreach ($name in ($tab.Keys | Sort-Object)) {
    $t = Tabelle-Laden $name $tab[$name]
    [IO.File]::WriteAllText((Join-Path $tmp "$name.json"), $t.Text, $Utf8)
    $info.zeilen_je_tabelle[$name] = $t.Anzahl
    $summe += $t.Anzahl
  }
  [IO.File]::WriteAllText((Join-Path $tmp '_info.json'), ($info | ConvertTo-Json -Depth 4), $Utf8)

  # Erst als .neu schreiben und pruefen, dann die fertige Datei an ihren Platz
  $neu = "$zip.neu"
  if (Test-Path $neu) { Remove-Item $neu -Force }
  [IO.Compression.ZipFile]::CreateFromDirectory($tmp, $neu)
  $z = [IO.Compression.ZipFile]::OpenRead($neu)
  try { $eintraege = $z.Entries.Count } finally { $z.Dispose() }
  if ($eintraege -ne $tab.Count + 1) { throw "ZIP unvollstaendig: $eintraege Dateien statt $($tab.Count + 1)" }
  Move-Item $neu $zip -Force

  $liesmich = Join-Path $Ziel 'LIESMICH.txt'
  if (-not (Test-Path $liesmich)) {
    [IO.File]::WriteAllText($liesmich, ("Taegliche Sicherung der Papist-Bau-App (alle Tabellen der Datenbank).`r`n" +
      "Je Tag eine ZIP-Datei, darin je Tabelle eine JSON-Datei und _info.json (Zeitpunkt, Zeilen je Tabelle).`r`n" +
      "Aufbewahrung: alle Sicherungen der letzten $TageBehalten Tage + die erste jedes Monats.`r`n" +
      "Nicht enthalten: Rechnungs-PDFs (Originale liegen im Postfach bzw. in OneDrive).`r`n" +
      "Wiederherstellen: nicht selbst einspielen - Claude Code fragen.`r`n" +
      "Erstellt von scripts\datensicherung.ps1 (geplante Aufgabe 'Papist Bau - Datensicherung').`r`n"), $Utf8)
  }

  # Alte Sicherungen aufraeumen: aelter als $TageBehalten Tage und nicht die erste des Monats
  $grenze = (Get-Date).Date.AddDays(-$TageBehalten)
  $alle = @(Get-ChildItem -LiteralPath $Ziel -File -Filter '*.zip' | Where-Object { $_.BaseName -match '^\d{4}-\d{2}-\d{2}$' } | Sort-Object Name)
  $monatsErste = @($alle | Group-Object { $_.BaseName.Substring(0, 7) } | ForEach-Object { $_.Group[0].Name })
  $geloescht = 0
  foreach ($f in $alle) {
    $datum = [datetime]::ParseExact($f.BaseName, 'yyyy-MM-dd', $null)
    if ($datum -lt $grenze -and $monatsErste -notcontains $f.Name) { Remove-Item -LiteralPath $f.FullName -Force; $geloescht++ }
  }

  Schreibe ("Sicherung {0}: {1} Tabellen, {2} Zeilen, {3:N0} KB, {4} alte entfernt" -f $heute, $tab.Count, $summe, ((Get-Item $zip).Length / 1KB), $geloescht)
} catch {
  Schreibe ("FEHLER: {0}" -f $_.Exception.Message)
  exit 1
} finally {
  if ($tmp -and (Test-Path $tmp)) { Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue }
  $script:Key = $null
  $mutex.ReleaseMutex()
}
