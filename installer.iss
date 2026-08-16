; AirPlayer installer (Inno Setup 6)
; Installs the app, optional shortcuts/autostart, and offers a guided install
; of the VB-Cable virtual audio driver (downloaded from vb-audio.com - its
; license does not allow bundling it).

#define MyAppName "AirPlayer"
#define MyAppVersion "0.1.0"
#define MyAppPublisher "SabiQG"
#define MyAppURL "https://github.com/SabiQG/AirPlayer"
#define MyAppExeName "AirPlayer.exe"
#define VBCableUrl "https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack45.zip"
#define VBCableUrlFallback "https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack43.zip"

[Setup]
AppId={{8F4D2C6A-7B1E-4E4B-9C3D-5A2E01B7F9D4}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={autopf}\{#MyAppName}
DisableProgramGroupPage=yes
LicenseFile=LICENSE
OutputDir=dist
OutputBaseFilename=AirPlayer-Setup
SetupIconFile=airplayer.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin
MinVersion=10.0
VersionInfoVersion={#MyAppVersion}

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"
Name: "spanish"; MessagesFile: "compiler:Languages\Spanish.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; Flags: unchecked
Name: "autostart"; Description: "Start {#MyAppName} automatically with Windows"
Name: "vbcable"; Description: "Install the VB-Cable virtual audio driver (required for native mode, downloaded from vb-audio.com)"; Check: not IsVBCableInstalled

[Files]
Source: "dist\AirPlayer.exe"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon
Name: "{userstartup}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: autostart

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent

[Code]
var
  DownloadPage: TDownloadWizardPage;
  GDriverInstalled: Boolean;

function IsVBCableInstalled: Boolean;
begin
  Result := RegKeyExists(HKLM, 'SYSTEM\CurrentControlSet\Services\VBAudioVACMME');
end;

procedure InitializeWizard;
begin
  DownloadPage := CreateDownloadPage(SetupMessage(msgWizardPreparing),
    SetupMessage(msgPreparingDesc), nil);
end;

function TryDownload(const Url: String): Boolean;
begin
  DownloadPage.Clear;
  DownloadPage.Add(Url, 'vbcable.zip', '');
  try
    DownloadPage.Download;
    Result := True;
  except
    Log('VB-Cable download failed from ' + Url + ': ' + GetExceptionMessage);
    Result := False;
  end;
end;

function NextButtonClick(CurPageID: Integer): Boolean;
begin
  Result := True;
  if (CurPageID = wpReady) and WizardIsTaskSelected('vbcable') then begin
    DownloadPage.Show;
    try
      if not TryDownload('{#VBCableUrl}') then
        if not TryDownload('{#VBCableUrlFallback}') then
          if MsgBox('The VB-Cable driver could not be downloaded. Install AirPlayer anyway? ' +
                    'You can install the driver later from the tray menu.',
                    mbConfirmation, MB_YESNO) = IDNO then
            Result := False;
    finally
      DownloadPage.Hide;
    end;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  ResultCode: Integer;
  ZipPath, ExtractDir, SetupPath, PSArgs: String;
begin
  if (CurStep = ssPostInstall) and WizardIsTaskSelected('vbcable') then begin
    ZipPath := ExpandConstant('{tmp}\vbcable.zip');
    if not FileExists(ZipPath) then
      Exit;
    ExtractDir := ExpandConstant('{tmp}\vbcable');
    PSArgs := '-NoProfile -ExecutionPolicy Bypass -Command "Expand-Archive -Force -LiteralPath ''' +
              ZipPath + ''' -DestinationPath ''' + ExtractDir + '''"';
    if not Exec('powershell.exe', PSArgs, '', SW_HIDE, ewWaitUntilTerminated, ResultCode) or (ResultCode <> 0) then begin
      MsgBox('Could not unpack the VB-Cable driver package.', mbError, MB_OK);
      Exit;
    end;
    SetupPath := ExtractDir + '\VBCABLE_Setup_x64.exe';
    if not FileExists(SetupPath) then begin
      MsgBox('VBCABLE_Setup_x64.exe was not found in the downloaded package.', mbError, MB_OK);
      Exit;
    end;
    { Already elevated - the driver installs silently with no extra prompts. }
    if Exec(SetupPath, '-i -h', '', SW_SHOW, ewWaitUntilTerminated, ResultCode) then begin
      Log('VB-Cable setup exit code: ' + IntToStr(ResultCode));
      GDriverInstalled := True;
    end else
      MsgBox('The VB-Cable driver installer could not be started.', mbError, MB_OK);
  end;
end;

function NeedRestart(): Boolean;
begin
  { The audio driver is reliably picked up after a reboot. }
  Result := GDriverInstalled;
end;
