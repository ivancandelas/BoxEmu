; Instalador de BoxEmu para Windows, con Inno Setup. Lo usa build_windows.py:
;   ISCC /DVersion=1.2.3 packaging\boxemu.iss
; Se instala solo para la persona, sin pedir permisos de administrador. Al desinstalar quedan sus conexiones y ajustes.
#define Tongue(str Name, str File) FileExists(CompilerPath + "Languages\" + File) ? \
  "Name: """ + Name + """; MessagesFile: ""compiler:Languages\" + File + """" : ""

[Setup]
; El AppId no se cambia nunca: así cada versión reemplaza a la anterior.
AppId={{6E0B1B0C-6C0B-4E0B-9C7C-2A6D7B3E51F4}
AppName=BoxEmu
AppVersion={#Version}
AppVerName=BoxEmu {#Version}
AppPublisher=Ivan Candelas
AppPublisherURL=https://github.com/ivancandelas/BoxEmu
AppSupportURL=https://github.com/ivancandelas/BoxEmu/issues
VersionInfoVersion={#Version}
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.17763
DefaultDirName={localappdata}\Programs\BoxEmu
DisableProgramGroupPage=yes
DisableDirPage=auto
SourceDir=..
OutputDir=dist
OutputBaseFilename=BoxEmu-{#Version}-windows-x64-setup
SetupIconFile=build\boxemu.ico
UninstallDisplayIcon={app}\BoxEmu.exe
UninstallDisplayName=BoxEmu
WizardStyle=modern
Compression=lzma2/max
SolidCompression=yes
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "en"; MessagesFile: "compiler:Default.isl"
{#Tongue("es", "Spanish.isl")}
{#Tongue("de", "German.isl")}
{#Tongue("fr", "French.isl")}
{#Tongue("it", "Italian.isl")}
{#Tongue("ja", "Japanese.isl")}
{#Tongue("ko", "Korean.isl")}
{#Tongue("pl", "Polish.isl")}
{#Tongue("pt", "BrazilianPortuguese.isl")}
{#Tongue("ru", "Russian.isl")}

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; Flags: unchecked

[InstallDelete]
; Las bibliotecas de la versión anterior: mezcladas con las nuevas, podría no abrir.
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "dist\BoxEmu\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\BoxEmu"; Filename: "{app}\BoxEmu.exe"
Name: "{autodesktop}\BoxEmu"; Filename: "{app}\BoxEmu.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\BoxEmu.exe"; Description: "{cm:LaunchProgram,BoxEmu}"; Flags: nowait postinstall skipifsilent
; Cuando lo abre BoxEmu para actualizarse.
Filename: "{app}\BoxEmu.exe"; Flags: nowait; Check: Reopen

[Code]
function Reopen: Boolean;
begin
  Result := ExpandConstant('{param:reopen|0}') = '1';
end;
