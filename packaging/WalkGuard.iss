; WalkGuard installer (Inno Setup 6). Built by packaging/build.py, which passes AppVersion.
; Installs for the current user only, so neither installing nor updating needs admin rights.

#ifndef AppVersion
  #error Build this with packaging/build.py
#endif
; Overridden only by the update test, so it can never touch a real installation.
#ifndef AppName
  #define AppName "WalkGuard"
#endif
#ifndef AppGuid
  #define AppGuid "7E0B6B0C-51C5-4C0E-9D0B-3B0F7A2C9E41"
#endif

[Setup]
AppId={{{#AppGuid}}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=WalkGuard
AppPublisherURL=https://github.com/pranav07V/walk-guard
AppSupportURL=https://github.com/pranav07V/walk-guard/issues
AppUpdatesURL=https://github.com/pranav07V/walk-guard/releases
VersionInfoVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\{#AppName}
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.17763
DisableProgramGroupPage=yes
DisableDirPage=auto
DisableReadyPage=yes
; Same name as MUTEX_NAME in WalkGuard.py: ask to close a running copy first.
AppMutex=Local\WalkGuard_Win11_SingleInstance_v1
CloseApplications=yes
RestartApplications=no
OutputDir=..\dist
OutputBaseFilename=WalkGuard-Setup
SetupIconFile=..\WalkGuard.ico
UninstallDisplayIcon={app}\WalkGuard.exe
WizardStyle=modern
Compression=lzma2/max
SolidCompression=yes

[Tasks]
Name: "desktopicon"; Description: "Add a desktop shortcut"; Flags: unchecked

[Files]
Source: "..\dist\WalkGuard\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[Icons]
; Same ID as set_windows_app_user_model_id(), so the taskbar and notifications match the app.
Name: "{userprograms}\{#AppName}"; Filename: "{app}\WalkGuard.exe"; AppUserModelID: "WalkGuard.Win11.App.1"
Name: "{userdesktop}\{#AppName}"; Filename: "{app}\WalkGuard.exe"; AppUserModelID: "WalkGuard.Win11.App.1"; Tasks: desktopicon

[Run]
Filename: "{app}\WalkGuard.exe"; Flags: nowait; Check: IsUpdate
Filename: "{app}\WalkGuard.exe"; Description: "Start WalkGuard"; Flags: nowait postinstall skipifsilent; Check: not IsUpdate

[Code]
const
  SYNCHRONIZE = $00100000;
  RunKey = 'Software\Microsoft\Windows\CurrentVersion\Run';

var
  Installed, MovedAside: Boolean;
  AppDir: String;

function OpenProcess(Access: DWORD; Inherit: BOOL; Pid: DWORD): THandle; external 'OpenProcess@kernel32.dll stdcall';
function WaitForSingleObject(Handle: THandle; Ms: DWORD): DWORD; external 'WaitForSingleObject@kernel32.dll stdcall';
function CloseHandle(Handle: THandle): BOOL; external 'CloseHandle@kernel32.dll stdcall';

{ True when WalkGuard started this installer itself (see installer_command in walkguard_updater.py). }
function IsUpdate: Boolean;
begin
  Result := ExpandConstant('{param:UPDATE|0}') = '1';
end;

{ The app is saving and closing: its files stay locked until it is really gone. }
function InitializeSetup: Boolean;
var
  Pid: Integer;
  Process: THandle;
begin
  Pid := StrToIntDef(ExpandConstant('{param:WAITPID|0}'), 0);
  if Pid > 0 then
  begin
    Process := OpenProcess(SYNCHRONIZE, False, Pid);
    if Process <> 0 then
    begin
      WaitForSingleObject(Process, 30000);
      CloseHandle(Process);
    end;
  end;
  Result := True;
end;

{ Move the previous version aside instead of overwriting it: old and new library files never
  mix, and a failed update can be undone. Nothing has changed yet if this reports an error. }
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Lib, Exe: String;
begin
  Result := '';
  AppDir := ExpandConstant('{app}');
  Lib := AppDir + '\_internal';
  Exe := AppDir + '\WalkGuard.exe';
  if not (DirExists(Lib) and FileExists(Exe)) then
    Exit;
  DelTree(Lib + '.old', True, True, True);
  DeleteFile(Exe + '.old');
  if not RenameFile(Lib, Lib + '.old') then
    Result := 'WalkGuard''s files are in use. Please quit WalkGuard and try again.'
  else if not RenameFile(Exe, Exe + '.old') then
  begin
    RenameFile(Lib + '.old', Lib);
    Result := 'WalkGuard.exe is in use. Please quit WalkGuard and try again.';
  end
  else
    MovedAside := True;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    Installed := True;
    if MovedAside then
    begin
      DelTree(AppDir + '\_internal.old', True, True, True);
      DeleteFile(AppDir + '\WalkGuard.exe.old');
    end;
  end;
end;

procedure RestorePreviousVersion;
begin
  DelTree(AppDir + '\_internal', True, True, True);
  DeleteFile(AppDir + '\WalkGuard.exe');
  RenameFile(AppDir + '\_internal.old', AppDir + '\_internal');
  RenameFile(AppDir + '\WalkGuard.exe.old', AppDir + '\WalkGuard.exe');
end;

{ An update that couldn't be installed must not leave the user without WalkGuard. }
procedure DeinitializeSetup;
var
  Exe: String;
  Code: Integer;
begin
  if MovedAside and not Installed then
    RestorePreviousVersion;
  Exe := ExpandConstant('{param:RESTARTEXE|}');
  if IsUpdate and not Installed and (Exe <> '') and FileExists(Exe) then
    Exec(Exe, '', ExtractFileDir(Exe), SW_SHOWNORMAL, ewNoWait, Code);
end;

{ "Start with Windows" is switched on inside the app; remove it only if it starts this copy.
  Walk history in %LOCALAPPDATA%\WalkGuard is kept. }
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Command: String;
begin
  if (CurUninstallStep = usUninstall) and RegQueryStringValue(HKCU, RunKey, 'WalkGuard', Command)
    and (Pos(Lowercase(ExpandConstant('{app}\WalkGuard.exe')), Lowercase(Command)) > 0) then
    RegDeleteValue(HKCU, RunKey, 'WalkGuard');
end;
