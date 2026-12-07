<#
  Traegt den GitHub-Schluessel fuer die Zeitschaltuhr der Tagesuebersicht ein (oder erneuert ihn).
  Der Schluessel wird in einem Fenster eingegeben, bei GitHub geprueft und verschluesselt im Supabase-Tresor gespeichert
  (Name 'github_tagesuebersicht'). Er steht nie dauerhaft in einer Datei und erscheint in keinem Protokoll.
  Voraussetzung: db/012_zeitschaltuhr_tagesuebersicht.sql ist eingespielt, Supabase-Programm (CLI) ist angemeldet.
#>
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
$Cli = Join-Path $env:LOCALAPPDATA 'Programs\supabase\supabase.exe'

function Meldung([string]$text, [string]$art = 'Information') {
  [void][Windows.Forms.MessageBox]::Show($text, 'Papist Bau - Zeitschaltuhr', 'OK', $art)
}

$f = New-Object Windows.Forms.Form
$f.Text = 'Papist Bau - GitHub-Schluessel'; $f.Width = 560; $f.Height = 210; $f.StartPosition = 'CenterScreen'; $f.TopMost = $true
$f.FormBorderStyle = 'FixedDialog'; $f.MaximizeBox = $false; $f.MinimizeBox = $false
$l = New-Object Windows.Forms.Label
$l.Text = "Bitte den neuen GitHub-Schluessel einfuegen (beginnt mit github_pat_).`nEr wird geprueft und verschluesselt in der Datenbank gespeichert."
$l.Left = 15; $l.Top = 15; $l.Width = 520; $l.Height = 40
$t = New-Object Windows.Forms.TextBox
$t.Left = 15; $t.Top = 65; $t.Width = 515; $t.UseSystemPasswordChar = $true
$ok = New-Object Windows.Forms.Button
$ok.Text = 'Speichern'; $ok.Left = 340; $ok.Top = 110; $ok.Width = 90; $ok.DialogResult = 'OK'
$ab = New-Object Windows.Forms.Button
$ab.Text = 'Abbrechen'; $ab.Left = 440; $ab.Top = 110; $ab.Width = 90; $ab.DialogResult = 'Cancel'
$f.Controls.AddRange(@($l, $t, $ok, $ab)); $f.AcceptButton = $ok; $f.CancelButton = $ab
if ($f.ShowDialog() -ne 'OK') { exit 1 }
$key = $t.Text.Trim(); $t.Text = ''; $f.Dispose()

$tmp = $null
try {
  if ($key -notmatch '^github_pat_[A-Za-z0-9_]{20,}$') { throw 'Das sieht nicht nach einem GitHub-Schluessel aus (beginnt mit github_pat_).' }

  # Pruefen: Schluessel gilt fuer PapistBau/app und sieht den Ablauf
  $h = @{ Authorization = "Bearer $key"; Accept = 'application/vnd.github+json'; 'X-GitHub-Api-Version' = '2022-11-28' }
  try {
    $w = Invoke-RestMethod -Uri 'https://api.github.com/repos/PapistBau/app/actions/workflows/tagesuebersicht.yml' -Headers $h -UserAgent 'PapistBau-Zeitschaltuhr' -UseBasicParsing
  } catch { throw 'GitHub lehnt den Schluessel ab. Bitte pruefen: nur Repository PapistBau/app, Berechtigung Actions = Read and write.' }
  if ($w.state -ne 'active') { throw 'Der Ablauf Tagesuebersicht ist bei GitHub nicht aktiv.' }

  # In den Tresor schreiben (erneuern, falls schon vorhanden)
  $sql = "do `$`$ begin " +
         "if exists (select 1 from vault.secrets where name = 'github_tagesuebersicht') then " +
         "perform vault.update_secret((select id from vault.secrets where name = 'github_tagesuebersicht'), '$key'); " +
         "else perform vault.create_secret('$key', 'github_tagesuebersicht', 'GitHub-Schluessel Zeitschaltuhr Tagesuebersicht'); end if; end `$`$;"
  $tmp = Join-Path $env:TEMP ('pb_' + [guid]::NewGuid().ToString('N') + '.sql')
  [IO.File]::WriteAllText($tmp, $sql, (New-Object Text.UTF8Encoding($false)))
  $sql = $null
  # ueber cmd starten: das Supabase-Programm schreibt Hinweise wie 'Initialising login role...' in den Fehlerkanal,
  # die PowerShell 5.1 sonst als Fehler wertet
  & cmd.exe /c "`"$Cli`" db query --linked --project-ref bthbicznechsnnowkxjz -f `"$tmp`" >nul 2>&1"
  if ($LASTEXITCODE -ne 0) { throw 'Speichern in der Datenbank hat nicht geklappt (Supabase-Programm angemeldet?).' }
  Meldung 'Schluessel geprueft und gespeichert. Die Zeitschaltuhr verschickt die Uebersicht jetzt jeden Morgen um 5:00 Uhr.'
} catch {
  Meldung $_.Exception.Message 'Warning'
  exit 1
} finally {
  if ($tmp -and (Test-Path $tmp)) { Remove-Item $tmp -Force }
  $key = $null
}
