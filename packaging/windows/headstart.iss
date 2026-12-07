; Inno Setup 6.3+ script for the Headstart installer. build.ps1 compiles it after PyInstaller:
;   ISCC.exe /DAppVersion=0.3.0 /DSourceDir=<repo>\dist\Headstart [/DAppRepo=owner/name] /O<repo>\dist headstart.iss
;
; Design (docs/windows-app-design.md, "Installer"):
;   * Per-user install into %LOCALAPPDATA%\Programs\Headstart. No administrator rights, no UAC prompt, nothing
;     written outside this Windows user's profile and HKCU.
;   * The person's data lives apart, in %LOCALAPPDATA%\Headstart. Upgrades never touch it; uninstalling asks
;     (default No) and keeps it when run silently.
;   * A running copy is asked to quit (Headstart.exe --quit) before files are replaced, and is started again
;     after a silent upgrade, so an update does not leave the tray empty.
;   * Uninstalling removes phone access's firewall rules if any exist (that one step needs an administrator
;     prompt, and only if phone access was ever turned on).

#ifndef AppVersion
  #error Pass /DAppVersion=MAJOR.MINOR.PATCH (build.ps1 does)
#endif
#ifndef SourceDir
  #error Pass /DSourceDir=<folder holding Headstart.exe> (build.ps1 does)
#endif

#define AppName "Headstart"
#define AppGuid "A3D288C2-5025-45ED-B3DB-C46B844E18F4"
; Built as strings so no brace in the script sits next to an ISPP "{#" (Inno reads a leading "{{" as "{").
#define AppIdSetting "{{" + AppGuid + "}"
#define UninstallKey "Software\Microsoft\Windows\CurrentVersion\Uninstall\{" + AppGuid + "}_is1"
#define AppExe "Headstart.exe"
#define AppUserModelID "Headstart.App"
#define ShellMutex "Local\Headstart.Shell.v1"
#define RunKey "Software\Microsoft\Windows\CurrentVersion\Run"
#define ApprovedKey "Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
#define WebView2Client "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"

[Setup]
; The AppId identifies Headstart to Windows for upgrades and uninstall. Never change it.
AppId={#AppIdSetting}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppName}
#ifdef AppRepo
AppPublisherURL=https://github.com/{#AppRepo}
AppSupportURL=https://github.com/{#AppRepo}/issues
AppUpdatesURL=https://github.com/{#AppRepo}/releases
#endif
VersionInfoVersion={#AppVersion}
VersionInfoProductName={#AppName}
VersionInfoDescription={#AppName} installer

; Per-user, never elevated. PrivilegesRequiredOverridesAllowed is left at its default (none), so neither a
; dialog nor a command-line switch can turn this into an all-users install.
PrivilegesRequired=lowest
DefaultDirName={localappdata}\Programs\{#AppName}
DisableDirPage=yes
DisableProgramGroupPage=yes
UsePreviousAppDir=yes

ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; Windows 10 version 1809 or later (WebView2 and the firewall cmdlets are there).
MinVersion=10.0.17763

SetupMutex=HeadstartSetup,Global\HeadstartSetup
CloseApplications=yes
RestartApplications=no
ChangesEnvironment=no
ChangesAssociations=no

WizardStyle=modern
SetupIconFile=..\..\headstart\desktop\assets\headstart.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}
OutputBaseFilename=Headstart-Setup-{#AppVersion}
Compression=lzma2/max
SolidCompression=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "startup"; Description: "Start Headstart when I sign in to Windows (it waits quietly in the tray)"
Name: "desktopicon"; Description: "Put a Headstart icon on the desktop"; Flags: unchecked

[InstallDelete]
; Program files from the previous version go first, so no stale module lingers after an upgrade.
; This is the program folder only; the person's data is elsewhere.
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; The MIT notice travels with every copy of the program. A relative Source is read from this script's folder.
Source: "..\..\LICENSE"; DestDir: "{app}"; DestName: "LICENSE.txt"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"; AppUserModelID: "{#AppUserModelID}"; Comment: "Your job search agent"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; AppUserModelID: "{#AppUserModelID}"; Tasks: desktopicon

[Registry]
; The same value the tray menu's "Start when I sign in" writes, byte for byte. Written on a fresh install only:
; on an upgrade the person's own choice from the tray menu (or Task Manager) stands.
Root: HKCU; Subkey: "{#RunKey}"; ValueType: string; ValueName: "{#AppName}"; ValueData: """{app}\{#AppExe}"" --background"; Tasks: startup; Check: IsFreshInstall; Flags: uninsdeletevalue

[Run]
Filename: "{app}\{#AppExe}"; Description: "Open Headstart now"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{app}\{#AppExe}"; Parameters: "--quit"; Flags: runhidden waituntilterminated; RunOnceId: "QuitHeadstart"
Filename: "{app}\{#AppExe}"; Parameters: "--remove-firewall-rules"; Flags: runhidden waituntilterminated; RunOnceId: "RemoveFirewallRules"

[Code]
var
  Upgrading: Boolean;
  WasRunning: Boolean;

function PreviouslyInstalled(): Boolean;
var
  Dir: String;
begin
  Result := RegQueryStringValue(HKCU, '{#UninstallKey}', 'InstallLocation', Dir) and (Dir <> '');
end;

function InitializeSetup(): Boolean;
begin
  Upgrading := PreviouslyInstalled();
  Result := True;
end;

function IsFreshInstall(): Boolean;
begin
  Result := not Upgrading;
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  // On an upgrade the start-at-sign-in and desktop-icon choices were made already (and may have been
  // changed since from the tray menu), so the tasks page is not shown again.
  Result := (PageID = wpSelectTasks) and Upgrading;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Exe: String;
  Code: Integer;
begin
  Result := '';
  WasRunning := CheckForMutexes('{#ShellMutex}');
  Exe := ExpandConstant('{app}\{#AppExe}');
  if WasRunning and FileExists(Exe) then
  begin
    // The installed copy quits its tray icon, window and engine, and waits until they are gone.
    if not Exec(Exe, '--quit', '', SW_HIDE, ewWaitUntilTerminated, Code) or (Code <> 0) then
      Result := 'Headstart is still running. Right-click its icon in the tray, choose Quit Headstart, ' +
                'then run this installer again.';
  end;
end;

function WebView2Present(): Boolean;
var
  Version: String;
begin
  Result :=
    (RegQueryStringValue(HKLM32, 'SOFTWARE\Microsoft\EdgeUpdate\Clients\{#WebView2Client}', 'pv', Version)
       and (Version <> '') and (Version <> '0.0.0.0'))
    or
    (RegQueryStringValue(HKCU, 'Software\Microsoft\EdgeUpdate\Clients\{#WebView2Client}', 'pv', Version)
       and (Version <> '') and (Version <> '0.0.0.0'));
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Code: Integer;
begin
  if CurStep <> ssPostInstall then
    exit;
  if not WebView2Present() then
    SuppressibleMsgBox(
      'Headstart''s window uses the Microsoft Edge WebView2 Runtime, which this PC does not seem to have. ' +
      'Headstart still works: it opens in your web browser instead.' + #13#10#13#10 +
      'To get its own window, install "WebView2 Runtime" from Microsoft''s website ' +
      '(developer.microsoft.com/microsoft-edge/webview2), then restart Headstart.',
      mbInformation, MB_OK, IDOK);
  // A silent upgrade (no "Open Headstart now" box to tick) puts back a copy that was running.
  if WizardSilent() and WasRunning then
    Exec(ExpandConstant('{app}\{#AppExe}'), '--background', '', SW_SHOWNORMAL, ewNoWait, Code);
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Data: String;
begin
  if CurUninstallStep = usUninstall then
  begin
    // The tray menu can turn start-at-sign-in on after installing, so these are removed whoever wrote them.
    RegDeleteValue(HKCU, '{#RunKey}', '{#AppName}');
    RegDeleteValue(HKCU, '{#ApprovedKey}', '{#AppName}');
  end;
  if CurUninstallStep = usPostUninstall then
  begin
    Data := ExpandConstant('{localappdata}\{#AppName}');
    if DirExists(Data) and not UninstallSilent() then
      if MsgBox('Also delete your Headstart data?' + #13#10#13#10 +
                'This is your profile, settings, saved jobs, tailored resumes and history, in:' + #13#10 +
                Data + #13#10#13#10 +
                'Choose No to keep it (reinstalling Headstart picks up where you left off).',
                mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DelTree(Data, True, True, True);
  end;
end;
