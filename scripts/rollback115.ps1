$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$archive = Join-Path $root 'dist\MaaAethric_v1.1.5_win64.zip'
$target = Join-Path $root 'dist\rollback\MaaAethric_v1.1.5_win64'
Add-Type -AssemblyName System.Windows.Forms
try {
    if ((Get-FileHash -LiteralPath $archive).Hash -ne '4D4D3CEA075ADBB99668E460C46160C48D14F0D0372FACD9818ECA8A8CE3755E') {
        throw '保底包校验失败，已停止启动。'
    }
    if (Test-Path -LiteralPath (Join-Path $root 'state\gui.lock')) {
        throw '请先停止当前挂机并关闭新版窗口，等待服务退出后再打开保底版。'
    }
    if (!(Test-Path -LiteralPath $target)) {
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [IO.Compression.ZipFile]::ExtractToDirectory($archive,(Split-Path $target -Parent))
        foreach ($file in 'config\user.json','state\monument_timers.json','state\round_state.json') {
            $from = Join-Path $root $file
            if (Test-Path -LiteralPath $from) {
                $to = Join-Path $target $file
                [IO.Directory]::CreateDirectory((Split-Path $to -Parent)) | Out-Null
                [IO.File]::Copy($from, "$to.tmp")
                [IO.File]::Move("$to.tmp", $to)
            }
        }
    }
    Start-Process -FilePath wscript.exe -ArgumentList ('"' + (Join-Path $target 'MaaAethric.vbs') + '"') -WindowStyle Hidden -WorkingDirectory $target
} catch {
    [Windows.Forms.MessageBox]::Show($_.Exception.Message,'启动保底版失败') | Out-Null
    exit 1
}
