; Установщик TWAP Radar (NSIS 3). Собирается скриптом installer/build.sh.
; Ставит программу в %LOCALAPPDATA%\TWAP Radar — права администратора не нужны.
; Внутри — собственный Python со всеми библиотеками: на компьютере ничего доустанавливать не нужно.

Unicode true
!include "MUI2.nsh"
!include "FileFunc.nsh"

!ifndef VERSION
  !define VERSION "1.0.0"
!endif
!define APPNAME "TWAP Radar"
!define UNKEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\TWAPRadar"

Name "${APPNAME}"
OutFile "${OUTFILE}"
InstallDir "$LOCALAPPDATA\${APPNAME}"
InstallDirRegKey HKCU "Software\TWAPRadar" "InstallDir"
RequestExecutionLevel user
SetCompressor /SOLID lzma
BrandingText "${APPNAME} ${VERSION}"

!define MUI_ICON "twap_radar.ico"
!define MUI_UNICON "twap_radar.ico"
!define MUI_ABORTWARNING
!define MUI_WELCOMEPAGE_TITLE "Установка ${APPNAME} ${VERSION}"
!define MUI_WELCOMEPAGE_TEXT "Скринер TWAP-заявок Hyperliquid с прогнозом цены.$\r$\n$\r$\nПрограмма ставится в вашу папку пользователя, права администратора не нужны. Python и библиотеки уже внутри — дополнительно ничего устанавливать не надо.$\r$\n$\r$\nЕсли TWAP Radar сейчас запущен, установщик его закроет. Ваши настройки и история сохранятся."
!define MUI_FINISHPAGE_RUN
!define MUI_FINISHPAGE_RUN_TEXT "Запустить ${APPNAME}"
!define MUI_FINISHPAGE_RUN_FUNCTION LaunchApp

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "Russian"

VIProductVersion "${VERSION}.0"
VIAddVersionKey /LANG=${LANG_RUSSIAN} "ProductName" "${APPNAME}"
VIAddVersionKey /LANG=${LANG_RUSSIAN} "FileDescription" "Установщик ${APPNAME}"
VIAddVersionKey /LANG=${LANG_RUSSIAN} "FileVersion" "${VERSION}"
VIAddVersionKey /LANG=${LANG_RUSSIAN} "ProductVersion" "${VERSION}"
VIAddVersionKey /LANG=${LANG_RUSSIAN} "LegalCopyright" ""

Function LaunchApp
  ExecShell "" "$INSTDIR\TWAP Radar.cmd" "" SW_SHOWMINIMIZED
FunctionEnd

Function StopRunning
  ; закрыть запущенную копию (окно консоли с заголовком «TWAP Radar»), иначе файлы заняты
  nsExec::Exec 'taskkill /F /T /FI "WINDOWTITLE eq TWAP Radar"'
  Pop $0
  nsExec::Exec 'taskkill /F /T /FI "WINDOWTITLE eq Администратор:  TWAP Radar"'
  Pop $0
  Sleep 800
FunctionEnd

Section "Программа" SecMain
  SectionIn RO
  Call StopRunning
  SetOutPath "$INSTDIR"
  ; старый код и встроенный Python заменяем целиком; data\, config.json и .env не трогаем
  RMDir /r "$INSTDIR\python"
  RMDir /r "$INSTDIR\twapscan"
  RMDir /r "$INSTDIR\web"
  File /r "${STAGE}\*.*"

  CreateDirectory "$SMPROGRAMS\${APPNAME}"
  CreateShortcut "$SMPROGRAMS\${APPNAME}\${APPNAME}.lnk" "$INSTDIR\TWAP Radar.cmd" "" "$INSTDIR\twap_radar.ico" 0 SW_SHOWMINIMIZED
  CreateShortcut "$SMPROGRAMS\${APPNAME}\Удалить ${APPNAME}.lnk" "$INSTDIR\uninstall.exe"
  CreateShortcut "$DESKTOP\${APPNAME}.lnk" "$INSTDIR\TWAP Radar.cmd" "" "$INSTDIR\twap_radar.ico" 0 SW_SHOWMINIMIZED

  WriteUninstaller "$INSTDIR\uninstall.exe"
  WriteRegStr HKCU "Software\TWAPRadar" "InstallDir" "$INSTDIR"
  WriteRegStr HKCU "${UNKEY}" "DisplayName" "${APPNAME}"
  WriteRegStr HKCU "${UNKEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${UNKEY}" "Publisher" "TWAP Radar"
  WriteRegStr HKCU "${UNKEY}" "DisplayIcon" "$INSTDIR\twap_radar.ico"
  WriteRegStr HKCU "${UNKEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNKEY}" "UninstallString" '"$INSTDIR\uninstall.exe"'
  WriteRegDWORD HKCU "${UNKEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNKEY}" "NoRepair" 1
  ${GetSize} "$INSTDIR" "/S=0K" $0 $1 $2
  IntFmt $0 "0x%08X" $0
  WriteRegDWORD HKCU "${UNKEY}" "EstimatedSize" "$0"
SectionEnd

Section "Uninstall"
  nsExec::Exec 'taskkill /F /T /FI "WINDOWTITLE eq TWAP Radar"'
  Pop $0
  Sleep 800
  Delete "$DESKTOP\${APPNAME}.lnk"
  RMDir /r "$SMPROGRAMS\${APPNAME}"
  RMDir /r "$INSTDIR\python"
  RMDir /r "$INSTDIR\twapscan"
  RMDir /r "$INSTDIR\web"
  Delete "$INSTDIR\*.py"
  Delete "$INSTDIR\*.cmd"
  Delete "$INSTDIR\*.txt"
  Delete "$INSTDIR\*.md"
  Delete "$INSTDIR\*.ico"
  Delete "$INSTDIR\.env.example"
  MessageBox MB_YESNO|MB_ICONQUESTION "Удалить также историю, настройки и файл .env (папка data, config.json)?" /SD IDNO IDNO keep
    RMDir /r "$INSTDIR\data"
    Delete "$INSTDIR\config.json"
    Delete "$INSTDIR\config.json.tmp"
    Delete "$INSTDIR\.env"
  keep:
  Delete "$INSTDIR\uninstall.exe"
  RMDir "$INSTDIR"
  DeleteRegKey HKCU "${UNKEY}"
  DeleteRegKey HKCU "Software\TWAPRadar"
SectionEnd
