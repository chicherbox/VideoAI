from pathlib import Path
import argparse,base64,hashlib,json,re,textwrap,zipfile,io
root=Path(__file__).resolve().parents[1]
parser=argparse.ArgumentParser(description='Build the single-file Windows installer')
parser.add_argument('--version',default='dev')
parser.add_argument('--commit',default='unknown')
parser.add_argument('--output',default='dist/VideoAI_install.cmd')
args=parser.parse_args()
if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}',args.version):
    parser.error('version must contain only letters, numbers, dot, underscore and hyphen (max 64)')
if args.commit!='unknown' and not re.fullmatch(r'[0-9a-fA-F]{40,64}',args.commit):
    parser.error('commit must be a full hexadecimal Git SHA')
release_file=Path(args.output)
if not release_file.is_absolute():release_file=root/release_file
release_file.parent.mkdir(parents=True,exist_ok=True)
release_info=json.dumps({'application':'VideoAI','version':args.version,'commit':args.commit},ensure_ascii=True,sort_keys=True).encode('utf-8')
names=['filter_people.py','videoai_diagnostics.py','videoai_launcher.py','Start_VideoAI.cmd','Build_TensorRT.cmd','build_tensorrt.pyw','cooler_boost_control.ps1','VideoAI_README.txt']
buffer=io.BytesIO()
with zipfile.ZipFile(buffer,'w',zipfile.ZIP_DEFLATED) as archive:
    for name in names:
        info=zipfile.ZipInfo(name,(2026,12,16,0,0,0));info.compress_type=zipfile.ZIP_DEFLATED
        archive.writestr(info,(root/name).read_bytes())
    info=zipfile.ZipInfo('release-info.json',(2026,12,16,0,0,0));info.compress_type=zipfile.ZIP_DEFLATED
    archive.writestr(info,release_info)
payload=buffer.getvalue();sha=hashlib.sha256(payload).hexdigest()
ps=r'''
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.IO.Compression.FileSystem
$target='D:\VideoAI'
$installLog=$null
$transcriptStarted=$false
$stage=$null
$changed=New-Object System.Collections.Generic.List[string]
$backup=$null
$form=New-Object Windows.Forms.Form
$form.Text='VideoAI — установка релиза'
$form.Size=New-Object Drawing.Size(600,185)
$form.StartPosition='CenterScreen'
$form.FormBorderStyle='FixedDialog'
$form.MaximizeBox=$false
$form.ControlBox=$false
$label=New-Object Windows.Forms.Label
$label.Location=New-Object Drawing.Point(15,20)
$label.Size=New-Object Drawing.Size(560,65)
$label.Text='Подготовка установки VideoAI...'
$form.Controls.Add($label)
$bar=New-Object Windows.Forms.ProgressBar
$bar.Location=New-Object Drawing.Point(15,95)
$bar.Size=New-Object Drawing.Size(555,22)
$form.Controls.Add($bar)
$form.Show()
function Status([string]$message,[int]$percent) {
    if ($installLog) {Add-Content -LiteralPath $installLog -Encoding UTF8 -Value ((Get-Date -Format o)+" STATUS $percent $message")}
    $label.Text=$message
    $bar.Value=$percent
    [Windows.Forms.Application]::DoEvents()
}
try {
    if (!(Test-Path 'D:\')) {throw 'Диск D: не найден. Требуется папка D:\VideoAI.'}
    New-Item -ItemType Directory -Force -Path $target | Out-Null
    $logFolder=Join-Path $target 'logs\installer'
    New-Item -ItemType Directory -Force -Path $logFolder | Out-Null
    $installLog=Join-Path $logFolder ('install_'+(Get-Date -Format 'yyyyMMdd_HHmmss')+'_'+$PID+'.log')
    Add-Content -LiteralPath $installLog -Encoding UTF8 -Value ((Get-Date -Format o)+" START installer=$env:VIDEOAI_INSTALLER target=$target pid=$PID")
    try {Start-Transcript -Path ($installLog+'.txt') -Force | Out-Null;$transcriptStarted=$true} catch {}
    Status 'Проверка запущенного приложения...' 5
    $running=@(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction Stop |
        Where-Object {$_.CommandLine -and $_.CommandLine -match '(?i)(filter_people\.py|build_tensorrt\.pyw)'})
    if ($running.Count -gt 0) {throw 'Закрой VideoAI и сборщик TensorRT, затем повтори запуск этого CMD. Текущий анализ не остановлен.'}
    $text=[IO.File]::ReadAllText($env:VIDEOAI_INSTALLER,[Text.Encoding]::UTF8)
    $match=[regex]::Match($text,'(?ms)^#<VIDEOAI_PAYLOAD>\r?\n(.*?)^#</VIDEOAI_PAYLOAD>')
    if (!$match.Success) {throw 'В установщике не найден архив релиза.'}
    $bytes=[Convert]::FromBase64String($match.Groups[1].Value)
    $hasher=[Security.Cryptography.SHA256]::Create()
    try {$hash=([BitConverter]::ToString($hasher.ComputeHash($bytes))).Replace('-','').ToLowerInvariant()}
    finally {$hasher.Dispose()}
    if ($hash -ne '__SHA256__') {throw 'Файл релиза повреждён: контрольная сумма не совпала.'}
    $stage=Join-Path $target ('.install_'+[Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $stage | Out-Null
    $zip=Join-Path $stage 'release.zip'
    [IO.File]::WriteAllBytes($zip,$bytes)
    $allowed=@('filter_people.py','videoai_diagnostics.py','videoai_launcher.py','Start_VideoAI.cmd','Build_TensorRT.cmd','build_tensorrt.pyw','cooler_boost_control.ps1','VideoAI_README.txt','release-info.json')
    $archive=[IO.Compression.ZipFile]::OpenRead($zip)
    try {
        if ($archive.Entries.Count -ne $allowed.Count) {throw 'Неверный состав архива.'}
        $seen=@{}
        foreach ($entry in $archive.Entries) {
            if ($allowed -cnotcontains $entry.FullName -or $seen.ContainsKey($entry.FullName)) {throw 'Недопустимое имя в архиве.'}
            $seen[$entry.FullName]=$true
        }
    } finally {$archive.Dispose()}
    Status 'Проверка завершена. Распаковка файлов...' 25
    $unpacked=Join-Path $stage 'unpacked'
    [IO.Compression.ZipFile]::ExtractToDirectory($zip,$unpacked)
    $backup=Join-Path $target ('backups\release_'+(Get-Date -Format 'yyyyMMdd_HHmmss')+'_'+[Guid]::NewGuid().ToString('N').Substring(0,8))
    New-Item -ItemType Directory -Path $backup -Force | Out-Null
    $i=0
    foreach ($name in $allowed) {
        Status ('Обновляется '+$name+'...') (35+[int](45*$i/$allowed.Count))
        $dest=Join-Path $target $name
        if (Test-Path -LiteralPath $dest) {Copy-Item -LiteralPath $dest -Destination (Join-Path $backup $name)}
        $changed.Add($name)
        $temp=Join-Path $target ('.new_'+[Guid]::NewGuid().ToString('N'))
        try {
            Copy-Item -LiteralPath (Join-Path $unpacked $name) -Destination $temp
            Move-Item -LiteralPath $temp -Destination $dest -Force
        } finally {if (Test-Path -LiteralPath $temp) {Remove-Item -LiteralPath $temp -Force}}
        $i++
    }
    $manifest=@{installed_at=(Get-Date).ToString('o');release='__RELEASE_VERSION__';commit='__RELEASE_COMMIT__';sha256=$hash;files=$allowed;backup=$backup}
    $manifest | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $target 'installed_release.json') -Encoding UTF8
} catch {
    $reason=$_.Exception.Message
    if ($installLog) {Add-Content -LiteralPath $installLog -Encoding UTF8 -Value ($_ | Out-String)}
    foreach ($name in $changed) {
        try {
            $old=Join-Path $backup $name
            $dest=Join-Path $target $name
            if (Test-Path -LiteralPath $old) {Copy-Item -LiteralPath $old -Destination $dest -Force}
            elseif (Test-Path -LiteralPath $dest) {Remove-Item -LiteralPath $dest -Force}
        } catch {$reason+="`r`nНе удалось восстановить: $name"}
    }
    $form.Close()
    [Windows.Forms.MessageBox]::Show($reason,'VideoAI: установка не завершена',[Windows.Forms.MessageBoxButtons]::OK,[Windows.Forms.MessageBoxIcon]::Error) | Out-Null
    exit 1
} finally {
    if ($stage -and (Test-Path -LiteralPath $stage)) {Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue}
}
try {
    Status 'Файлы установлены. Запуск приложения...' 95
    $python=Join-Path $target '.venv\Scripts\pythonw.exe'
    if (!(Test-Path -LiteralPath $python)) {
        $command=Get-Command pythonw.exe -ErrorAction SilentlyContinue
        if ($command) {$python=$command.Source} else {$python=$null}
    }
    if (!$python) {throw 'Релиз установлен в D:\VideoAI. Python не найден. Нужен установленный Python с зависимостями или прежняя папка .venv.'}
    Start-Process -FilePath $python -ArgumentList '"D:\VideoAI\videoai_launcher.py"' -WorkingDirectory $target | Out-Null
    Status 'Готово.' 100
    if ($transcriptStarted) {Stop-Transcript | Out-Null;$transcriptStarted=$false}
    $form.Close()
} catch {
    $form.Close()
    if ($installLog) {Add-Content -LiteralPath $installLog -Encoding UTF8 -Value ($_ | Out-String)}
    if ($transcriptStarted) {Stop-Transcript | Out-Null;$transcriptStarted=$false}
    [Windows.Forms.MessageBox]::Show(('Файлы установлены, но запуск не выполнен: '+$_.Exception.Message),'VideoAI') | Out-Null
    exit 1
}
'''.strip().replace('__SHA256__',sha).replace('__RELEASE_VERSION__',args.version).replace('__RELEASE_COMMIT__',args.commit)
header=r'''@echo off
setlocal
set "VIDEOAI_INSTALLER=%~f0"
start "" "%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -STA -ExecutionPolicy Bypass -WindowStyle Hidden -Command "$t=[IO.File]::ReadAllText($env:VIDEOAI_INSTALLER,[Text.Encoding]::UTF8);$m=[regex]::Match($t,'(?ms)^#<VIDEOAI_PS>\r?\n(.*?)^#</VIDEOAI_PS>');if(!$m.Success){exit 1};& ([scriptblock]::Create($m.Groups[1].Value))"
exit /b
'''.strip()
body=header+'\n#<VIDEOAI_PS>\n'+ps+'\n#</VIDEOAI_PS>\n#<VIDEOAI_PAYLOAD>\n'+'\n'.join(textwrap.wrap(base64.b64encode(payload).decode(),100))+'\n#</VIDEOAI_PAYLOAD>\n'
release_file.write_bytes(body.replace('\n','\r\n').encode('utf-8'))
# Verify exact payload bytes and fixed destination manifest.
import re
raw=release_file.read_text(encoding='utf-8')
embedded=base64.b64decode(re.search(r'(?ms)^#<VIDEOAI_PAYLOAD>\n(.*?)^#</VIDEOAI_PAYLOAD>',raw).group(1))
assert embedded==payload and hashlib.sha256(embedded).hexdigest()==sha
assert len(re.findall(r'(?m)^#<VIDEOAI_PS>$',raw))==1
assert len(re.findall(r'(?m)^#</VIDEOAI_PS>$',raw))==1
with zipfile.ZipFile(io.BytesIO(embedded)) as z:
 assert z.testzip() is None
 assert set(z.namelist())=={'filter_people.py','videoai_diagnostics.py','videoai_launcher.py','Start_VideoAI.cmd','Build_TensorRT.cmd','build_tensorrt.pyw','cooler_boost_control.ps1','VideoAI_README.txt','release-info.json'}
 for name in ['filter_people.py','videoai_diagnostics.py','videoai_launcher.py','build_tensorrt.pyw']:compile(z.read(name).decode('utf-8'),name,'exec')
print('Self-extracting CMD verified:',release_file.stat().st_size,'bytes')

print('Release version:',args.version,'commit:',args.commit)
print('Installer SHA256:',hashlib.sha256(release_file.read_bytes()).hexdigest())
