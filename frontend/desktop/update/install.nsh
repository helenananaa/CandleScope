; electron-builder normally stops a running app (including a forced kill in
; silent mode). An update must instead fail if another instance is still busy.
!include "getProcessInfo.nsh"
Var pid
!macro customCheckAppRunning
  ${if} ${isUpdated}
    ${nsProcess::FindProcess} "${APP_EXECUTABLE_FILENAME}" $R0
    ${nsProcess::Unload}
    ${if} $R0 != 603
      SetErrorLevel 32
      Quit
    ${endif}
  ${else}
    !insertmacro IS_POWERSHELL_AVAILABLE
    !insertmacro _CHECK_APP_RUNNING
  ${endif}
!macroend

; Only the actual per-user NSIS install gets a receipt. A ZIP may share its userData.
!macro customInstall
  ${if} $installMode != "all"
    ClearErrors
    FileOpen $0 "$INSTDIR\resources\windows-install.txt" w
    FileWriteUTF16LE /BOM $0 "${VERSION}$\r$\n$INSTDIR$\r$\n${APP_GUID}$\r$\n$LOCALAPPDATA\${APP_INSTALLER_STORE_FILE}"
    FileClose $0
  ${endif}
!macroend
