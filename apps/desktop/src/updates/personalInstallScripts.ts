/**
 * Detached helpers that swap a staged personal build into place after the app quits. Paths and the
 * PID arrive in `T3_UPD_*` variables, never interpolated into the script.
 */

export const PERSONAL_INSTALL_ENV = {
  pid: "T3_UPD_PID",
  install: "T3_UPD_INSTALL",
  staged: "T3_UPD_STAGED",
  /** Windows only: the executable file name inside the install folder. */
  exe: "T3_UPD_EXE",
  /**
   * The staging folder. macOS keeps the previous bundle in it; Windows removes it once the staged
   * folder (which can be its child) has moved into place.
   */
  hold: "T3_UPD_HOLD",
  log: "T3_UPD_LOG",
} as const;

/**
 * Run with `powershell.exe -NoProfile -NonInteractive -Command <script>`. A command, not a script
 * file, so no execution policy applies and none is changed.
 */
export const WINDOWS_SWAP_SCRIPT = String.raw`
$ErrorActionPreference = 'Stop'
$install = $env:T3_UPD_INSTALL
$staged = $env:T3_UPD_STAGED
$exe = $env:T3_UPD_EXE
$log = $env:T3_UPD_LOG
$previous = $install + '.previous'
function Log([string]$message) {
  try { Add-Content -LiteralPath $log -Value ((Get-Date -Format o) + ' ' + $message) } catch {}
}
$swapped = $false
try {
  $app = Get-Process -Id ([int]$env:T3_UPD_PID) -ErrorAction SilentlyContinue
  if ($app -and -not $app.WaitForExit(120000)) { throw 'The app did not exit; leaving the install untouched.' }
  if (-not (Test-Path -LiteralPath $staged)) { throw 'The staged update is missing.' }
  if (Test-Path -LiteralPath $previous) { Remove-Item -LiteralPath $previous -Recurse -Force }
  $moved = $false
  for ($attempt = 0; $attempt -lt 60 -and -not $moved; $attempt++) {
    try { [System.IO.Directory]::Move($install, $previous); $moved = $true }
    catch { Start-Sleep -Milliseconds 500 }
  }
  if (-not $moved) { throw 'Could not move the current install aside (files are still in use).' }
  try { [System.IO.Directory]::Move($staged, $install); $swapped = $true }
  catch {
    [System.IO.Directory]::Move($previous, $install)
    throw
  }
  Log 'updated'
} catch {
  Log ('failed: ' + $_)
}
if ($swapped -and $env:T3_UPD_HOLD -and (Test-Path -LiteralPath $env:T3_UPD_HOLD)) {
  try { Remove-Item -LiteralPath $env:T3_UPD_HOLD -Recurse -Force } catch {}
}
foreach ($name in 'T3_UPD_PID','T3_UPD_INSTALL','T3_UPD_STAGED','T3_UPD_EXE','T3_UPD_HOLD','T3_UPD_LOG') {
  Remove-Item -LiteralPath ('Env:' + $name) -ErrorAction SilentlyContinue
}
Start-Process -FilePath (Join-Path $install $exe) -WorkingDirectory $install
`;

/** Run with `/bin/sh -c <script>`. */
export const MAC_SWAP_SCRIPT = String.raw`
log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" >> "$T3_UPD_LOG"; }
waited=0
while kill -0 "$T3_UPD_PID" 2>/dev/null; do
  waited=$((waited + 1))
  if [ "$waited" -gt 240 ]; then log "failed: the app did not exit; leaving the install untouched"; exit 1; fi
  sleep 0.5
done
if [ ! -d "$T3_UPD_STAGED" ]; then log "failed: the staged update is missing"; exit 1; fi
rm -rf "$T3_UPD_HOLD/previous.app"
mkdir -p "$T3_UPD_HOLD"
if mv "$T3_UPD_INSTALL" "$T3_UPD_HOLD/previous.app"; then
  if mv "$T3_UPD_STAGED" "$T3_UPD_INSTALL"; then
    log "updated"
  else
    mv "$T3_UPD_HOLD/previous.app" "$T3_UPD_INSTALL"
    log "failed: could not move the new app into place; restored the previous one"
  fi
else
  log "failed: could not move the current app aside"
fi
open "$T3_UPD_INSTALL"
`;
