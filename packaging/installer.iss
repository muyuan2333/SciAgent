; ============================================================
; SciAgent 桌面版安装包（Inno Setup 6）
; ============================================================
; 设计要点：
; 1. **不需要管理员**：默认装到 {localappdata}\Programs\SciAgent，
;    普通用户双击就能装（学校/单位电脑常常没有管理员权限）。
;    想装到 Program Files 的用户可以在向导里切换（此时会要求提权）。
; 2. **不碰用户数据**：运行数据在 %LOCALAPPDATA%\SciAgent（数据库/模型配置/产物），
;    卸载**不删**它——升级重装不会丢项目；要清理由用户自己删。
; 3. 卸载项写进 HKCU，出现在「设置 → 应用 → 已安装的应用」，可正常卸载。
;
; 编译：ISCC.exe packaging\installer.iss
; ------------------------------------------------------------

#define MyAppName "SciAgent"
#define MyAppFullName "SciAgent 科研多智能体协同平台"
#define MyAppVersion "1.2.2"
#define MyAppPublisher "SciAgent"
#define MyAppExeName "SciAgent.exe"

[Setup]
; AppId 一旦发布就不要再改，否则升级会变成「装了第二份」
AppId={{8F3C1A24-5B7E-4C9D-9A61-2E7B4C0D5F18}
AppName={#MyAppFullName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppFullName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
; 目录页保留：有人确实想装到 D 盘
DisableDirPage=no
LicenseFile=
OutputDir=..\dist
OutputBaseFilename=SciAgent-Setup-{#MyAppVersion}
SetupIconFile=sciagent.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppFullName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
; 默认按用户安装，无需管理员；允许用户在向导里选择「为所有用户安装」
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; 安装/卸载时如果程序还开着，提示关闭而不是静默失败
CloseApplications=yes
RestartApplications=no
MinVersion=10.0
; 版本号写进卸载项的 DisplayVersion，方便用户核对
VersionInfoVersion={#MyAppVersion}
VersionInfoDescription={#MyAppFullName} 安装程序
VersionInfoProductName={#MyAppName}

[Languages]
Name: "en"; MessagesFile: "compiler:Default.isl"

[Messages]
; Inno Setup 不自带简体中文语言包（官方只到日/韩/俄这一档），
; 这里覆盖向导里用户真正会读到的那些文案；没覆盖到的（罕见错误框）显示英文。
LanguageName=简体中文
SetupAppTitle=安装 - %1
SetupWindowTitle=安装 - %1
WelcomeLabel1=欢迎安装 [name]
WelcomeLabel2=即将在你的电脑上安装 [name/ver]。%n%n安装不需要管理员权限，会装到当前用户的目录下；你的研究数据保存在 %n%LOCALAPPDATA%\SciAgent，卸载时不会被删除。
WizardSelectDir=选择安装位置
SelectDirDesc=将 [name] 安装到哪里？
SelectDirLabel3=安装程序会把 [name] 安装到下面的文件夹。
SelectDirBrowseLabel=点击「下一步」继续；想换位置就点「浏览」。
DiskSpaceMBLabel=至少需要 [mb] MB 的磁盘空间。
WizardReady=准备安装
ReadyLabel1=安装程序已准备好，点击「安装」开始。
ReadyLabel2a=点击「安装」开始安装，或点「上一步」检查设置。
WizardInstalling=正在安装
InstallingLabel=正在安装 [name]，请稍候……
FinishedHeadingLabel=[name] 安装完成
FinishedLabelNoIcons=[name] 已安装完成。
FinishedLabel=[name] 已安装完成。你可以在开始菜单或桌面上找到它。
ClickFinish=点击「完成」退出安装程序。
RunAppLabel=启动 [name]
ButtonNext=下一步(&N) >
ButtonBack=< 上一步(&B)
ButtonInstall=安装(&I)
ButtonCancel=取消(&C)
ButtonFinish=完成(&F)
ButtonBrowse=浏览(&R)…
ButtonYes=是(&Y)
ButtonNo=否(&N)
ExitSetupTitle=退出安装
ExitSetupMessage=安装还没完成，确定要退出吗？
ExitSetupMsg=安装尚未完成。确定要退出吗？
ConfirmUninstall=确定要卸载 %1 吗？
UninstalledAll=%1 已从你的电脑上卸载。
StatusCreateIcons=正在创建快捷方式……
StatusUninstalling=正在卸载 %1……

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："; Flags: checkedonce

[Files]
; 整个目录版一股脑装进去；excludes 防止把调试残留带进用户机器
Source: "..\dist\SciAgent\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppFullName}"; Filename: "{app}\{#MyAppExeName}"; Comment: "启动科研多智能体协同平台"
Name: "{group}\卸载 {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppFullName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "启动 {#MyAppFullName}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; 只清理安装目录里由安装程序放进去的内容；**不删** %LOCALAPPDATA%\SciAgent
Type: filesandordirs; Name: "{app}\_internal"
Type: files; Name: "{app}\{#MyAppExeName}"
