@echo off
chcp 65001 >nul
setlocal
set "APP_DIR=C:\Users\Public\LinakMasaKontrol"
set "APP_EXE=%APP_DIR%\LinakMasaKontrol.exe"

if not exist "%APP_EXE%" (
    set "APP_EXE=%~dp0LinakMasaKontrol.exe"
)

echo Linak Masa Kontrolü kuruluyor...

:: Masaüstü kısayolu oluştur
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ws = New-Object -ComObject WScript.Shell; " ^
  "$desk = [Environment]::GetFolderPath('Desktop'); " ^
  "$sc = $ws.CreateShortcut((Join-Path $desk 'Linak Masa Kontrolü.lnk')); " ^
  "$sc.TargetPath = '%APP_EXE%'; " ^
  "$sc.WorkingDirectory = (Split-Path '%APP_EXE%'); " ^
  "$sc.IconLocation = '%APP_EXE%,0'; " ^
  "$sc.Description = 'Linak Masa Kontrolü'; " ^
  "$sc.Save()"

:: Windows başlangıcına ekle
reg add "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v "LinakMasaKontrol" /t REG_SZ /d "\"%APP_EXE%\" --minimized" /f >nul

echo Kurulum tamamlandı! Masaüstüne kısayol eklendi ve otomatik başlatma açıldı.
start "" "%APP_EXE%"
timeout /t 2 >nul
