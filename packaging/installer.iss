; Inno Setup 6 installer script for RB4DX PKGDX (per-user, no UAC prompt).
; Preserves user inputs\ and dist\ across upgrades and uninstalls.
; Never bundles orbis-pub-cmd.exe or CyB1K PS4-Fake-PKG-Tools-3.87.

#ifndef AppVersion
  #define AppVersion "0.4.1"
#endif
#ifndef ReleaseVersion
  #define ReleaseVersion AppVersion
#endif
#ifndef SourceDir
  #define SourceDir "..\release-stage\RB4DX-PKGDX"
#endif
#ifndef OutputDir
  #define OutputDir "..\release-artifacts"
#endif

[Setup]
AppId={{8F54A3E9-4B1C-4E1C-9C8A-3D2B6A71F204}
AppName=RB4DX PKGDX
AppVersion={#AppVersion}
AppVerName=RB4DX PKGDX {#AppVersion}
AppPublisher=RB4DX PKGDX Contributors
AppPublisherURL=https://github.com/GRIshKNACK/RB4DX-Builder
AppSupportURL=https://github.com/GRIshKNACK/RB4DX-Builder/issues
DefaultDirName={localappdata}\Programs\RB4DX-PKGDX
DefaultGroupName=RB4DX PKGDX
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutputDir}
OutputBaseFilename=RB4DX-PKGDX-{#ReleaseVersion}-Setup
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
WizardImageFile=..\docs\images\installer-sidebar.bmp
WizardSmallImageFile=..\docs\images\installer-small.bmp
SetupIconFile=..\docs\images\app-icon.ico
UninstallDisplayIcon={app}\RB4DX-PKGDX.exe
LicenseFile=..\LICENSE

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Dirs]
; Preserve user-supplied game dumps, BYO packager tools, and built PKG outputs
Name: "{app}\inputs"; Flags: uninsneveruninstall
Name: "{app}\inputs\tools"; Flags: uninsneveruninstall
Name: "{app}\dist"; Flags: uninsneveruninstall

[Files]
; Standalone PyInstaller onedir bundle (excludes inputs/, dist/, and .portable so installed copies share %LocalAppData%\RB4DX-PKGDX\cache)
Source: "{#SourceDir}\*"; DestDir: "{app}"; Excludes: "inputs\*,dist\*,.portable"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\inputs\README.md"; DestDir: "{app}\inputs"; Flags: onlyifdoesntexist uninsneveruninstall

[Icons]
Name: "{autoprograms}\RB4DX PKGDX"; Filename: "{app}\RB4DX-PKGDX.exe"; WorkingDir: "{app}"
Name: "{autodesktop}\RB4DX PKGDX"; Filename: "{app}\RB4DX-PKGDX.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\RB4DX-PKGDX.exe"; Description: "Launch RB4DX PKGDX"; Flags: nowait postinstall skipifsilent
