$ErrorActionPreference = 'Stop'
$src = Join-Path $env:USERPROFILE '.codex'
$dest = 'E:\CodexHome'
if (Get-Process -Name Codex,codex-cli -ErrorAction SilentlyContinue) { throw '请完全退出 Codex 后再运行，避免会话数据库写入冲突。' }
if ($env:CODEX_HOME -and $env:CODEX_HOME -ne $src) { throw '已配置其他 CODEX_HOME，已停止。' }
if (!(Test-Path -LiteralPath $src) -or (Test-Path -LiteralPath $dest)) { throw '源目录不存在或目标已存在，未覆盖。' }
$acl = New-Object System.Security.AccessControl.DirectorySecurity
$acl.SetAccessRuleProtection($true,$false)
foreach ($sid in [Security.Principal.WindowsIdentity]::GetCurrent().User, [Security.Principal.SecurityIdentifier]::new('S-1-5-18')) {
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($sid,'FullControl','ContainerInherit,ObjectInherit','None','Allow'))
}
[IO.Directory]::CreateDirectory($dest,$acl) | Out-Null
& robocopy.exe $src $dest /E /COPY:DAT /DCOPY:DAT /XJ /R:1 /W:1 /NP /NFL /NDL
if ($LASTEXITCODE -ge 8) { throw '复制失败，原目录和用户环境变量保留。' }
& robocopy.exe $src $dest /E /COPY:DAT /DCOPY:DAT /XJ /L /NJH /NJS /NP /NFL /NDL
if ($LASTEXITCODE -ne 0) { throw '目录复核失败，未切换。' }
[Environment]::SetEnvironmentVariable('CODEX_HOME',$dest,'User')
Write-Host '已切换用户环境变量。请重新登录系统后启动 Codex，原目录保留。'
