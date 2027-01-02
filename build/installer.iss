; 声落成字 安装脚本（Inno Setup 6）
; 出包源目录：..\dist\WhisperStudio（PyInstaller onedir 产物，含 WhisperStudio.exe）
; 用法：ISCC.exe build\installer.iss        出正式包
;       ISCC.exe /DUIONLY build\installer.iss 只验界面，用小样本负载，秒级编译
; 输出：..\installer\Shengluo_Setup_<版本>.exe
;
; 安装到用户目录而非 Program Files：程序会在自身目录写 data/config/models。
;
; WebView2 链路（2026-12-25）：向导进入后先查注册表。已装则整页跳过；
; 未装则显示说明 + “下载并安装”按钮，下载完自动静默安装，装完复检注册表。
;
; 界面（2026-12-30 二版）：无边框圆角窗口 + 自绘卡片布局，主色统一 #2563EB。
; 顶栏关闭与任务栏“关闭窗口”共用 OnCloseQuery，行为一致。

#define MyAppName "声落成字"
#define MyAppVersion "3.6.17"
#define MyAppExeName "WhisperStudio.exe"

#ifndef OutDir
  ; 成品统一落到项目根的 installer 目录，可用 ISCC 参数 /DOutDir=... 覆盖
  #define OutDir "..\installer"
#endif

#ifdef UIONLY
  #define SourceDir "_uionly_payload"
#else
  #define SourceDir "..\whisperdone\dist\WhisperStudio"
#endif

[Setup]
AppId={{8C4E2A71-3D9B-4F26-A0E5-7B1C6D8F2A93}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName}
AppPublisher=声落成字
#ifdef UIONLY
DefaultDirName={%TEMP}\shengluo_uionly
#else
DefaultDirName={localappdata}\Shengluo
#endif
; 每次都用 DefaultDirName，不沿用上一次的安装目录
UsePreviousAppDir=no
DefaultGroupName={#MyAppName}
DisableDirPage=no
DisableProgramGroupPage=yes
DisableReadyPage=yes
DisableWelcomePage=yes
OutputDir={#OutDir}
OutputBaseFilename=Shengluo_Setup_{#MyAppVersion}
SetupIconFile=..\assets\app_icon.ico
UninstallDisplayIcon={app}\app_icon.ico
#ifdef SPAN
; 分包模式：setup.exe 只含引导，载荷落在 setup-*.bin。
; 单文件 270 MB 每次冷启都要被 Defender 全量解压扫描，约 40 s；分包后 exe 仅数百 KB，可秒开。
DiskSpanning=yes
DiskSliceSize=2000000000
#endif
Compression=lzma2/fast
SolidCompression=no
WizardStyle=modern
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ShowLanguageDialog=no
RestartIfNeededByRun=no
; 安装前先认出正在运行的实例。没有 AppMutex 时安装器不认识运行中的客户端，
; 直接进「正在释放文件」，被占用的 exe / dll 让进度停在 0% 不动。
; 客户端在「立即更新」后也会先自己退出，这里只是双保险。
AppMutex=Local\ShengluoDesktop
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
AppDescription=本地离线语音转写与字幕处理工具
LaunchNow=立即启动 声落成字
DesktopIcon=创建桌面快捷方式
AdditionalTasks=附加任务
WebView2PageCaption=运行环境检查
WebView2PageDesc=界面渲染依赖 Microsoft Edge WebView2 运行时
WebView2Idle=未检测到 Microsoft Edge WebView2 运行时。点下面的“下载并安装”，装好后继续。
WebView2Downloading=正在下载 WebView2 安装包，请稍候...
WebView2Installing=正在安装 WebView2 运行时，请勿关闭窗口。若弹出用户账户控制，请点“是”。
WebView2ManualInstall=静默安装没成功，正在改用带界面的安装，请按提示点完安装流程。
WebView2Done=WebView2 运行时已就绪，可以继续安装。
WebView2Failed=操作失败：%1
WebView2Manual=也可以手动下载后点“重新检测”：
WebView2DlBtn=下载并安装 WebView2
WebView2ReBtn=重新检测
WebView2ExitAsk=WebView2 运行时还没装好。此时继续，程序界面可能白屏。仍要继续吗？

[Tasks]
Name: "desktopicon"; Description: "{cm:DesktopIcon}"; GroupDescription: "{cm:AdditionalTasks}"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\assets\app_icon.ico"; DestDir: "{app}"; DestName: "app_icon.ico"; Flags: ignoreversion
Source: "ui\logo_big.bmp"; Flags: dontcopy
Source: "ui\logo_small.bmp"; Flags: dontcopy
Source: "ui\title_home.bmp"; Flags: dontcopy
Source: "ui\title_done.bmp"; Flags: dontcopy
Source: "ui\btn_primary.bmp"; Flags: dontcopy
Source: "ui\btn_install.bmp"; Flags: dontcopy
Source: "ui\btn_experience.bmp"; Flags: dontcopy
Source: "ui\btn_back.bmp"; Flags: dontcopy
Source: "ui\btn_close.bmp"; Flags: dontcopy
Source: "ui\btn_wv2_dl.bmp"; Flags: dontcopy
Source: "ui\btn_wv2_re.bmp"; Flags: dontcopy

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Parameters: "--desktop"; WorkingDir: "{app}"; IconFilename: "{app}\app_icon.ico"; Comment: "{cm:AppDescription}"
Name: "{group}\卸载 {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Parameters: "--desktop"; WorkingDir: "{app}"; Tasks: desktopicon; IconFilename: "{app}\app_icon.ico"; Comment: "{cm:AppDescription}"

[Run]
Filename: "{app}\{#MyAppExeName}"; Parameters: "--desktop"; WorkingDir: "{app}"; Description: "{cm:LaunchNow}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}\data"
Type: filesandordirs; Name: "{app}\config"
Type: filesandordirs; Name: "{app}\models"
Type: filesandordirs; Name: "{app}\logs"
Type: filesandordirs; Name: "{app}\runtimes"
Type: filesandordirs; Name: "{app}\cache"
Type: filesandordirs; Name: "{app}\__pycache__"
Type: files; Name: "{app}\*.log"
Type: files; Name: "{app}\*.tmp"

[Code]
const
  WV2Url = 'https://go.microsoft.com/fwlink/p/?LinkId=2124703';
  WV2RegKey = 'SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';
  WV2RegKeyWow = 'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';

  VW = 640;
  VH = 430;
  PADX = 48;

procedure T(const S: String);
begin
  // 正式版不写调试日志
#ifdef UIONLY
  SaveStringToFile(ExpandConstant('{%TEMP}\sl_trace.log'),
    GetDateTimeString('hh:nn:ss', '-', ':') + ' ' + S + #13#10, True);
#endif
end;

function DwmSetWindowAttribute(hwnd: Cardinal; dwAttribute: Cardinal; var pvAttribute: Integer;
  cbAttribute: Cardinal): Longint;
  external 'DwmSetWindowAttribute@dwmapi.dll stdcall';
function SendMessage(hWnd: Cardinal; Msg: Cardinal; wParam: Integer; lParam: Integer): Integer;
  external 'SendMessageW@user32.dll stdcall';

var
  WV2Page: TWizardPage;
  WV2Status: TNewStaticText;
  WV2DlBtn: TBitmapImage;
  WV2ReBtn: TBitmapImage;
  DLPage: TDownloadWizardPage;
  StepN: Integer;

  CustomDir: Boolean;

  TopBar: TPanel;
  TopLogo: TBitmapImage;
  TopTitle: TNewStaticText;
  CloseZone: TPanel;
  BtnClose: TBitmapImage;

  HeroTitle: TNewStaticText;
  HeroSub: TNewStaticText;
  BigLogo: TBitmapImage;
  BtnPrimary: TBitmapImage;
  LnkCust: TNewStaticText;
  HomeHint: TNewStaticText;
  CloseConfirmed: Boolean;

  DirTitle: TNewStaticText;
  DirSub: TNewStaticText;
  DirEdit: TNewEdit;
  BtnBrowse: TNewButton;
  BtnBack: TBitmapImage;
  BtnInstall: TBitmapImage;
  DirHint: TNewStaticText;
  DirFull: TNewStaticText;

  InstTitle: TNewStaticText;
  InstSub: TNewStaticText;
  InstStatus: TNewStaticText;
  ProgFill: TNewProgressBar;
  ProgPct: TNewStaticText;

  DoneText: TBitmapImage;
  BtnFinish: TBitmapImage;
  DoneHint: TNewStaticText;

// pv 存在且非 0.0.0.0 才算装了；只查存在性会把空键当成已装。
function ZX(V: Integer): Integer;
begin
  Result := ScaleX(V);
end;

function ZY(V: Integer): Integer;
begin
  Result := ScaleY(V);
end;

function KeyHasPv(RootKey: Integer; const SubKey: String): Boolean;
var
  V: String;
begin
  Result := False;
  if RegQueryStringValue(RootKey, SubKey, 'pv', V) then
    if (V <> '') and (V <> '0.0.0.0') then
      Result := True;
end;

function IsWebView2Installed(): Boolean;
begin
  Result := KeyHasPv(HKLM32, WV2RegKey) or KeyHasPv(HKCU, WV2RegKey) or KeyHasPv(HKLM64, WV2RegKeyWow);
end;

function NeedWebView2(): Boolean;
begin
  Result := not IsWebView2Installed();
end;

procedure RefreshWV2();
begin
  if IsWebView2Installed() then
  begin
    WV2Status.Caption := ExpandConstant('{cm:WebView2Done}');
    WV2DlBtn.Visible := False;
  end
  else begin
    WV2Status.Caption := ExpandConstant('{cm:WebView2Idle}');
    WV2DlBtn.Visible := True;
  end;
  WV2ReBtn.Visible := True;
end;

procedure RecheckWV2(Sender: TObject);
begin
  RefreshWV2();
  if not IsWebView2Installed() then
    MsgBox(ExpandConstant('{cm:WebView2Idle}'), mbInformation, MB_OK);
end;

// 下载 -> 自动安装 -> 复检，全程只在这个按钮里跑
procedure InstallWV2(Sender: TObject);
var
  Local, ErrText, Tail: String;
  RC, I: Integer;
begin
  if IsWebView2Installed() then
  begin
    RefreshWV2();
    exit;
  end;

  Local := ExpandConstant('{tmp}\MicrosoftEdgeWebview2Setup.exe');
  WV2DlBtn.Visible := False;
  WV2ReBtn.Visible := False;
  WV2Status.Caption := ExpandConstant('{cm:WebView2Downloading}');

  ErrText := '';
  DLPage.Clear;
  DLPage.Add(WV2Url, Local, '');
  DLPage.Show;
  try
    try
      DLPage.Download;
    except
      ErrText := GetExceptionMessage;
    end;
  finally
    DLPage.Hide;
  end;

  if (ErrText = '') and (not FileExists(Local)) then
    ErrText := '下载后的安装包不存在';

  if ErrText <> '' then
  begin
    WV2Status.Caption := FmtMessage(ExpandConstant('{cm:WebView2Failed}'), [ErrText]);
    MsgBox(FmtMessage(ExpandConstant('{cm:WebView2Failed}'), [ErrText]) + #13#10#13#10 +
      ExpandConstant('{cm:WebView2Manual}') + #13#10 + WV2Url, mbError, MB_OK);
    RefreshWV2();
    exit;
  end;

  WV2Status.Caption := ExpandConstant('{cm:WebView2Installing}');
  if not Exec(Local, '/silent /install', '', SW_SHOW, ewWaitUntilTerminated, RC) then
  begin
    MsgBox('无法启动 WebView2 安装程序。' + #13#10#13#10 +
      ExpandConstant('{cm:WebView2Manual}') + #13#10 + WV2Url, mbError, MB_OK);
    RefreshWV2();
    exit;
  end;

  // bootstrapper 同步装完，注册表可能晚几百毫秒落，最多等 10 秒
  for I := 1 to 10 do
  begin
    if IsWebView2Installed() then
      break;
    Sleep(1000);
  end;

  // 静默装不进（低权限、组策略拦截、UAC 拒绝）就转带界面的安装
  if not IsWebView2Installed() then
  begin
    WV2Status.Caption := ExpandConstant('{cm:WebView2ManualInstall}');
    if Exec(Local, '/install', '', SW_SHOW, ewWaitUntilTerminated, RC) then
      for I := 1 to 10 do
      begin
        if IsWebView2Installed() then
          break;
        Sleep(1000);
      end;
  end;

  if IsWebView2Installed() then
  begin
    RefreshWV2();
    if RC = 3010 then
      MsgBox(ExpandConstant('{cm:WebView2Done}') + #13#13 + '系统提示需要重启才能完全生效。', mbInformation, MB_OK)
    else
      MsgBox(ExpandConstant('{cm:WebView2Done}'), mbInformation, MB_OK);
  end
  else begin
    Tail := '安装程序返回码 ' + IntToStr(RC);
    WV2Status.Caption := FmtMessage(ExpandConstant('{cm:WebView2Failed}'), [Tail]);
    MsgBox(FmtMessage(ExpandConstant('{cm:WebView2Failed}'), [Tail]) + #13#10#13#10 +
      ExpandConstant('{cm:WebView2Manual}') + #13#10 + WV2Url, mbError, MB_OK);
    RefreshWV2();
  end;
end;

// ---------- 自绘界面 ----------

procedure LoadBmp(Img: TBitmapImage; const FileName: String);
begin
  ExtractTemporaryFile(FileName);
  Img.Bitmap.LoadFromFile(ExpandConstant('{tmp}\' + FileName));
  // 窗口按 640x430 逻辑像素设计，位图像素需拉伸到同一逻辑尺寸，
  // 否则在高 DPI 下（物理尺寸小于逻辑尺寸）位图右侧与底部会被裁掉。
  Img.AutoSize := False;
  Img.Stretch := True;
  Img.Width := Img.Bitmap.Width;
  Img.Height := Img.Bitmap.Height;
end;

procedure Bmp(Img: TBitmapImage; const N: String; W, H: Integer);
begin
  LoadBmp(Img, N);
  Img.Stretch := True;
  Img.Width := ZX(W);
  Img.Height := ZY(H);
end;

function NewText(Parent: TWinControl; const Caption: String; SizePt: Integer): TNewStaticText;
begin
  Result := TNewStaticText.Create(Parent);
  Result.Parent := Parent;
  Result.Caption := Caption;
  Result.AutoSize := False;
  Result.WordWrap := True;
  Result.Font.Name := 'Microsoft YaHei UI';
  Result.Font.Size := SizePt;
  Result.Font.Color := $001A1A1C;
end;

function NewTextGray(Parent: TWinControl; const Caption: String; SizePt: Integer): TNewStaticText;
begin
  Result := NewText(Parent, Caption, SizePt);
  Result.Font.Color := $00808089;
end;

procedure ExitProcess(uExitCode: Cardinal); external 'ExitProcess@kernel32.dll stdcall';

function IsTargetDirSafe(const S: String): Boolean; forward;

// 顶栏 × 与任务栏“关闭窗口”都走这里，只提示一次
procedure WizCloseQuery(Sender: TObject; var CanClose: Boolean);
begin
  if CloseConfirmed then
  begin
    CanClose := True;
    exit;
  end;
  if WizardForm.CurPageID = wpInstalling then
  begin
    CanClose := False;
    MsgBox('正在安装，此时关闭会留下不完整的程序文件。请等安装结束后再关闭。', mbInformation, MB_OK);
    exit;
  end;
  CanClose := False;
  if MsgBox('确定要退出安装吗？', mbConfirmation, MB_YESNO) = IDYES then
  begin
    CloseConfirmed := True;
    WizardForm.Close;
    // 二次 Close 走 CloseConfirmed 分支；万一被向导吞掉，400ms 后强制结束进程
    WizardForm.Close;
    Sleep(400);
    ExitProcess(0);
  end;
end;

procedure CloseAsk(Sender: TObject);
begin
  T('close.ask');
  WizardForm.Close;
end;

// 路径过长时中间省略，保证一行内首尾都看得见。
function EllipsisPath(const S: String; MaxLen: Integer): String;
var
  Keep: Integer;
begin
  if Length(S) <= MaxLen then
    Result := S
  else
  begin
    Keep := (MaxLen - 3) div 2;
    Result := Copy(S, 1, Keep) + '...' + Copy(S, Length(S) - Keep + 1, Keep);
  end;
end;

procedure RefreshDirFull();
begin
  if DirFull <> nil then
    DirFull.Caption := EllipsisPath(DirEdit.Text, 58);
end;

procedure DirEditChanged(Sender: TObject);
begin
  RefreshDirFull();
end;

procedure HideAll();
begin
  HeroTitle.Visible := False;
  HeroSub.Visible := False;
  BigLogo.Visible := False;
  BtnPrimary.Visible := False;
  LnkCust.Visible := False;

  DirTitle.Visible := False;
  DirSub.Visible := False;
  DirEdit.Visible := False;
  BtnBrowse.Visible := False;
  BtnBack.Visible := False;
  BtnInstall.Visible := False;
  DirFull.Visible := False;

  InstTitle.Visible := False;
  InstSub.Visible := False;
  InstStatus.Visible := False;
  ProgFill.Visible := False;
  ProgPct.Visible := False;

  if WV2Status <> nil then WV2Status.Visible := False;
  if WV2DlBtn <> nil then WV2DlBtn.Visible := False;
  if WV2ReBtn <> nil then WV2ReBtn.Visible := False;

  DoneText.Visible := False;
  BtnFinish.Visible := False;
  if DoneHint <> nil then
    DoneHint.Visible := False;
end;

procedure LayoutHomeRow();
begin
  LnkCust.Left := (ZX(VW) - LnkCust.Width) div 2;
end;

procedure ShowHome();
begin
  HideAll;
  BigLogo.Visible := True;
  HeroTitle.Visible := True;
  HeroSub.Visible := True;
  BtnPrimary.Visible := True;
  LnkCust.Visible := True;
  LayoutHomeRow;
end;

procedure ShowDir();
begin
  HideAll;
  DirTitle.Caption := '选择安装位置';
  DirTitle.Visible := True;
  DirSub.Caption := '程序会装进这个文件夹，装完约占 400 MB。';
  DirSub.Visible := True;
  DirEdit.Visible := True;
  BtnBrowse.Visible := True;
  BtnBack.Visible := True;
  BtnInstall.Visible := True;
  DirFull.Visible := True;
  DirEdit.Text := WizardForm.DirEdit.Text;
  RefreshDirFull();
  // 长路径时把光标放到末尾，让用户先看到真正的安装目录名。
  DirEdit.SelStart := Length(DirEdit.Text);
end;

procedure ShowWV2();
begin
  HideAll;
  DirTitle.Caption := '运行环境检查';
  DirTitle.Visible := True;
  WV2Status.Visible := True;
  WV2DlBtn.Visible := True;
  WV2ReBtn.Visible := True;
  RefreshWV2;
end;

procedure ShowInstall();
begin
  HideAll;
  // 内置进度控件全隐藏，进度条与百分比只留自绘的一套，避免出现两处百分比
  WizardForm.ProgressGauge.Visible := False;
  WizardForm.StatusLabel.Visible := False;
  WizardForm.FilenameLabel.Visible := False;
  InstTitle.Visible := True;
  InstSub.Visible := True;
  InstStatus.Visible := True;
  ProgFill.Visible := True;
  ProgPct.Visible := True;
  InstStatus.Caption := '正在释放文件，请稍候...';
  ProgFill.Position := 0;
  ProgPct.Caption := '0%';
end;

procedure ShowDone();
begin
  HideAll;
  DoneText.Visible := True;
  BtnFinish.Visible := True;
  DoneHint.Caption := '点「立即体验」后程序需要几秒加载引擎，窗口出现前请不要重复点击。';
  DoneHint.Visible := True;
end;

// 自绘按钮不接管翻页逻辑，统一把点击转给 Inno 的隐藏原生按钮
procedure GoNext(Sender: TObject);
begin
  T('gonext');
  if WizardForm.NextButton.OnClick <> nil then
    WizardForm.NextButton.OnClick(WizardForm.NextButton)
  else
    T('next.click.nil');
end;

// 点「立即体验」：先给可见反馈，再交给 Inno 启动程序并关闭向导
procedure GoFinish(Sender: TObject);
begin
  T('gofinish');
  DoneHint.Caption := '正在启动 声落成字，请稍候…（首次启动要加载转写引擎）';
  DoneHint.Visible := True;
  BtnFinish.Cursor := crHourGlass;
  WizardForm.Cursor := crHourGlass;
  DoneHint.Update;
  WizardForm.Update;
  SendMessage(WizardForm.Handle, $000F, 0, 0);
  Sleep(260);
  GoNext(Sender);
end;

procedure GoBack(Sender: TObject);
begin
  T('goback');
  CustomDir := False;
  StepN := 0;
  if WizardForm.BackButton.OnClick <> nil then
    WizardForm.BackButton.OnClick(WizardForm.BackButton)
  else
    T('back.click.nil');
  ShowHome;
end;

procedure OneKeyInstall(Sender: TObject);
begin
  T('onekey');
  CustomDir := False;
  GoNext(Sender);
end;

procedure OpenCustomDir(Sender: TObject);
begin
  T('customdir');
  CustomDir := True;
  GoNext(Sender);
end;

procedure BrowseDir(Sender: TObject);
begin
  WizardForm.DirEdit.Text := DirEdit.Text;
  if WizardForm.DirBrowseButton.OnClick <> nil then
    WizardForm.DirBrowseButton.OnClick(WizardForm.DirBrowseButton)
  else
    SendMessage(WizardForm.DirBrowseButton.Handle, $00F5, 0, 0);
  DirEdit.Text := WizardForm.DirEdit.Text;
  RefreshDirFull();
end;

var
  Resizing: Boolean;

procedure WizardResized(Sender: TObject);
begin
  if Resizing then exit;
  if (WizardForm.ClientWidth <> VW) or (WizardForm.ClientHeight <> VH) then
  begin
    Resizing := True;
    WizardForm.ClientWidth := ZX(VW);
    WizardForm.ClientHeight := ZY(VH);
    Resizing := False;
  end;
  if LnkCust <> nil then LayoutHomeRow;
end;

procedure ApplySurface(); forward;

procedure BuildUI();
begin
  T('b.enter');
  T('b.surface');
  WizardForm.Position := poScreenCenter;
  ApplySurface;

  T('b.topbar');
  // 顶部条
  TopBar := TPanel.Create(WizardForm);
  TopBar.Parent := WizardForm;
  TopBar.Left := ZX(0);
  TopBar.Top := ZY(0);
  TopBar.Width := ZX(VW);
  TopBar.Height := ZY(56);
  TopBar.BevelOuter := bvNone;
  TopBar.Color := clWhite;

  TopLogo := TBitmapImage.Create(WizardForm);
  TopLogo.Parent := WizardForm;
  TopLogo.Left := ZX(24);
  TopLogo.Top := ZY(14);
  Bmp(TopLogo, 'logo_small.bmp', 28, 28);

  TopTitle := NewText(WizardForm, '{#MyAppName}', 11);
  TopTitle.Left := ZX(60);
  TopTitle.Top := ZY(16);
  TopTitle.Width := ZX(220);
  TopTitle.Height := ZY(26);
  TopTitle.Font.Style := [fsBold];
  TopTitle.WordWrap := False;

  // 关闭热区：位图之外再留一圈，点边缘也算命中
  CloseZone := TPanel.Create(WizardForm);
  CloseZone.Parent := WizardForm;
  CloseZone.Left := ZX(VW - 58);
  CloseZone.Top := ZY(6);
  CloseZone.Width := ZX(44);
  CloseZone.Height := ZY(44);
  CloseZone.BevelOuter := bvNone;
  CloseZone.Color := clWhite;
  CloseZone.Cursor := crHand;
  CloseZone.OnClick := @CloseAsk;

  BtnClose := TBitmapImage.Create(WizardForm);
  BtnClose.Parent := CloseZone;
  BtnClose.Left := ZX(4);
  BtnClose.Top := ZY(4);
  BtnClose.Cursor := crHand;
  BtnClose.OnClick := @CloseAsk;
  Bmp(BtnClose, 'btn_close.bmp', 36, 36);

  T('b.home');
  // 首页
  BigLogo := TBitmapImage.Create(WizardForm);
  BigLogo.Parent := WizardForm;
  BigLogo.Left := ZX((VW - 160) div 2);
  BigLogo.Top := ZY(70);
  Bmp(BigLogo, 'logo_big.bmp', 160, 160);

  // 标题与副标题用文本渲染：版本号取自 #define MyAppVersion，
  // 不再烧进 title_home.bmp，否则改版本后界面仍显示旧号。
  HeroTitle := NewText(WizardForm, '{#MyAppName}  {#MyAppVersion}', 18);
  HeroTitle.Parent := WizardForm;
  HeroTitle.AutoSize := False;
  HeroTitle.WordWrap := False;
  HeroTitle.Alignment := taCenter;
  HeroTitle.Font.Style := [fsBold];
  HeroTitle.Left := ZX((VW - 460) div 2);
  HeroTitle.Top := ZY(238);
  HeroTitle.Width := ZX(460);
  HeroTitle.Height := ZY(40);

  HeroSub := NewTextGray(WizardForm, '语音高精度转写 数据不出域 安全有保障', 9);
  HeroSub.Parent := WizardForm;
  HeroSub.AutoSize := False;
  HeroSub.WordWrap := False;
  HeroSub.Alignment := taCenter;
  HeroSub.Left := ZX((VW - 460) div 2);
  HeroSub.Top := ZY(278);
  HeroSub.Width := ZX(460);
  HeroSub.Height := ZY(22);

  BtnPrimary := TBitmapImage.Create(WizardForm);
  BtnPrimary.Parent := WizardForm;
  BtnPrimary.Left := ZX((VW - 232) div 2);
  BtnPrimary.Top := ZY(332);
  BtnPrimary.Cursor := crHand;
  BtnPrimary.OnClick := @OneKeyInstall;
  Bmp(BtnPrimary, 'btn_primary.bmp', 232, 48);

  T('b.lnk');
  LnkCust := NewTextGray(WizardForm, '自定义安装位置', 9);
  LnkCust.AutoSize := True;
  LnkCust.WordWrap := False;
  LnkCust.Top := ZY(396);
  LnkCust.Cursor := crHand;
  LnkCust.OnClick := @OpenCustomDir;

  HomeHint := nil;

  T('b.dirpage');
  // 自定义位置页
  DirTitle := NewText(WizardForm, '选择安装位置', 18);
  DirTitle.Left := ZX(PADX);
  DirTitle.Top := ZY(96);
  DirTitle.Width := ZX(520);
  DirTitle.Height := ZY(46);
  DirTitle.Font.Style := [fsBold];
  DirTitle.WordWrap := False;

  DirSub := NewTextGray(WizardForm, '程序会装进这个文件夹，装完约占 400 MB。', 9);
  DirSub.Left := ZX(PADX);
  DirSub.Top := ZY(148);
  DirSub.Width := ZX(520);
  DirSub.Height := ZY(24);
  DirSub.WordWrap := False;

  T('b.diredit');
  DirEdit := TNewEdit.Create(WizardForm);
  DirEdit.Parent := WizardForm;
  DirEdit.Left := ZX(PADX);
  DirEdit.Top := ZY(186);
  DirEdit.Width := ZX(490);
  DirEdit.Height := ZY(40);
  DirEdit.Font.Name := 'Microsoft YaHei UI';
  DirEdit.Font.Size := 9;
  DirEdit.Text := '';
  DirEdit.OnChange := @DirEditChanged;

  BtnBrowse := TNewButton.Create(WizardForm);
  BtnBrowse.Parent := WizardForm;
  BtnBrowse.Left := ZX(PADX + 498);
  BtnBrowse.Top := ZY(186);
  BtnBrowse.Width := ZX(46);
  BtnBrowse.Height := ZY(40);
  BtnBrowse.Caption := '浏览';
  BtnBrowse.Font.Name := 'Microsoft YaHei UI';
  BtnBrowse.Font.Size := 9;
  BtnBrowse.OnClick := @BrowseDir;

  DirFull := NewTextGray(WizardForm, '', 8);
  DirFull.Left := ZX(PADX);
  DirFull.Top := ZY(236);
  DirFull.Width := ZX(VW - PADX * 2);
  DirFull.Height := ZY(22);
  DirFull.WordWrap := False;

  DirHint := nil;

  T('b.btninstall');
  BtnInstall := TBitmapImage.Create(WizardForm);
  BtnInstall.Parent := WizardForm;
  BtnInstall.Left := ZX((VW - 300) div 2);
  BtnInstall.Top := ZY(330);
  BtnInstall.Cursor := crHand;
  BtnInstall.OnClick := @GoNext;
  Bmp(BtnInstall, 'btn_install.bmp', 300, 50);

  T('b.btnback');
  BtnBack := TBitmapImage.Create(WizardForm);
  BtnBack.Parent := WizardForm;
  BtnBack.Left := ZX((VW - 300) div 2 - 128);
  BtnBack.Top := ZY(330);
  BtnBack.Cursor := crHand;
  BtnBack.OnClick := @GoBack;
  Bmp(BtnBack, 'btn_back.bmp', 112, 50);

  T('b.instpage');
  // 安装中
  InstTitle := NewText(WizardForm, '正在安装 声落成字', 18);
  InstTitle.Left := ZX(PADX);
  InstTitle.Top := ZY(96);
  InstTitle.Width := ZX(520);
  InstTitle.Height := ZY(46);
  InstTitle.Font.Style := [fsBold];
  InstTitle.WordWrap := False;

  T('b.instsub');
  InstSub := NewTextGray(WizardForm, '文件正在写入，请不要关闭窗口。', 9);
  InstSub.Left := ZX(PADX);
  InstSub.Top := ZY(148);
  InstSub.Width := ZX(520);
  InstSub.Height := ZY(24);
  InstSub.WordWrap := False;

  InstStatus := NewText(WizardForm, '正在释放文件，请稍候...', 9);
  InstStatus.Left := ZX(PADX);
  InstStatus.Top := ZY(200);
  InstStatus.Width := ZX(520);
  InstStatus.Height := ZY(24);
  InstStatus.WordWrap := False;

  // 原生进度条：自绘 TPanel 在 Win11 主题下会被父背景吞掉颜色，整条看不见，
  // 换成 TNewProgressBar 就交给系统画，位置尺寸仍按设计稿摆。
  T('b.progbar');
  ProgFill := TNewProgressBar.Create(WizardForm);
  ProgFill.Parent := WizardForm;
  ProgFill.Left := ZX(PADX);
  ProgFill.Top := ZY(242);
  ProgFill.Width := ZX(VW - PADX * 2);
  ProgFill.Height := ZY(12);
  ProgFill.Min := 0;
  ProgFill.Max := 100;
  ProgFill.Position := 0;

  T('b.progpct');
  ProgPct := NewTextGray(WizardForm, '0%', 9);
  ProgPct.Left := ZX(PADX);
  ProgPct.Top := ZY(264);
  ProgPct.Width := ZX(200);
  ProgPct.Height := ZY(22);
  ProgPct.WordWrap := False;

  T('b.donepage');
  // 完成页
  DoneText := TBitmapImage.Create(WizardForm);
  DoneText.Parent := WizardForm;
  DoneText.Left := ZX((VW - 460) div 2);
  DoneText.Top := ZY(110);
  Bmp(DoneText, 'title_done.bmp', 460, 70);

  T('b.btnfinish');
  BtnFinish := TBitmapImage.Create(WizardForm);
  BtnFinish.Parent := WizardForm;
  BtnFinish.Left := ZX((VW - 232) div 2);
  BtnFinish.Top := ZY(210);
  BtnFinish.Cursor := crHand;
  BtnFinish.OnClick := @GoFinish;
  Bmp(BtnFinish, 'btn_experience.bmp', 232, 48);

  // 点「立即体验」后向导马上就关了，程序冷启动这几秒屏幕上什么都没有，
  // 先给一行字，别让人以为点了没反应。
  DoneHint := NewTextGray(WizardForm, '', 8);
  DoneHint.AutoSize := False;
  DoneHint.Width := ZX(VW - PADX * 2);
  DoneHint.Left := ZX(PADX);
  DoneHint.Top := ZY(272);
  DoneHint.Alignment := taCenter;
  DoneHint.Visible := False;

  T('b.hideall');
  HideAll;
end;

procedure ApplySurface();
begin
  WizardForm.BorderStyle := bsNone;
  WizardForm.Color := clWhite;
  WizardForm.OuterNotebook.Visible := False;
  WizardForm.InnerNotebook.Visible := False;
  WizardForm.NextButton.Visible := False;
  WizardForm.BackButton.Visible := False;
  WizardForm.CancelButton.Visible := False;
  WizardForm.PageNameLabel.Visible := False;
  WizardForm.PageDescriptionLabel.Visible := False;
  WizardForm.WizardSmallBitmapImage.Visible := False;
  WizardForm.WizardBitmapImage.Visible := False;
  WizardForm.ClientWidth := ZX(VW);
  WizardForm.ClientHeight := ZY(VH);
end;

procedure RoundCorners();
var
  P: Integer;
begin
  P := 2;
  DwmSetWindowAttribute(WizardForm.Handle, 33, P, SizeOf(P));
end;

procedure InitializeWizard();
begin
  T('init.enter');
  // 静默安装不建自绘界面，直接走原生向导流程
  if WizardSilent then
    exit;
  // 6.3 起 CreateDownloadPage 第三个参数是进度回调，旧版是按钮文本与备注
#if VER >= EncodeVer(6,3,0)
  DLPage := CreateDownloadPage(ExpandConstant('{cm:WebView2PageCaption}'), ExpandConstant('{cm:WebView2Downloading}'), nil);
#else
  DLPage := CreateDownloadPage(ExpandConstant('{cm:WebView2PageCaption}'), ExpandConstant('{cm:WebView2Downloading}'), '', '');
#endif
  T('init.dlpage');

  WV2Page := CreateCustomPage(wpSelectTasks, ExpandConstant('{cm:WebView2PageCaption}'), ExpandConstant('{cm:WebView2PageDesc}'));
  T('init.page');

  BuildUI;
  T('init.buildui');
  WizardForm.OnResize := @WizardResized;
  // 顶栏关闭、任务栏“关闭窗口”、Alt+F4 都走同一处判断
  WizardForm.OnCloseQuery := @WizCloseQuery;

  // WebView2 页用自绘控件，Surface 被隐藏后原生控件不显示，这里全部挂到 WizardForm
  WV2Status := NewText(WizardForm, ExpandConstant('{cm:WebView2Idle}'), 9);
  WV2Status.Font.Color := $00404048;
  WV2Status.Left := ZX(PADX);
  WV2Status.Top := ZY(158);
  WV2Status.Width := ZX(VW - PADX * 2);
  WV2Status.Height := ZY(96);

  WV2DlBtn := TBitmapImage.Create(WizardForm);
  WV2DlBtn.Parent := WizardForm;
  WV2DlBtn.Left := ZX(PADX);
  WV2DlBtn.Top := ZY(300);
  WV2DlBtn.Cursor := crHand;
  WV2DlBtn.OnClick := @InstallWV2;
  Bmp(WV2DlBtn, 'btn_wv2_dl.bmp', 220, 44);

  WV2ReBtn := TBitmapImage.Create(WizardForm);
  WV2ReBtn.Parent := WizardForm;
  WV2ReBtn.Left := ZX(PADX + 236);
  WV2ReBtn.Top := ZY(300);
  WV2ReBtn.Cursor := crHand;
  WV2ReBtn.OnClick := @RecheckWV2;
  Bmp(WV2ReBtn, 'btn_wv2_re.bmp', 132, 44);

  T('init.wv2ui');
  RefreshWV2;
  T('init.refresh');
  ShowHome;
  T('init.showhome');
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  if WizardSilent then
    exit;
  ApplySurface;
  T('page.' + IntToStr(CurPageID) + ' cw=' + IntToStr(WizardForm.ClientWidth) + ' ch=' + IntToStr(WizardForm.ClientHeight));
  if CurPageID = wpWelcome then
  begin
    RoundCorners;
    ShowHome;
  end
  else if CurPageID = wpSelectDir then
    ShowDir
  else if CurPageID = WV2Page.ID then
    ShowWV2
  else if (CurPageID = wpPreparing) or (CurPageID = wpInstalling) then
    ShowInstall
  else if CurPageID = wpFinished then
    ShowDone;
end;

procedure CurInstallProgressChanged(CurProgress, MaxProgress: Integer);
var
  Pct: Integer;
begin
  if WizardSilent then
    exit;
  if MaxProgress <= 0 then
    exit;
  Pct := (CurProgress * 100) div MaxProgress;
  WizardForm.ProgressGauge.Visible := False;
  ProgFill.Position := Pct;
  ProgPct.Caption := IntToStr(Pct) + '%';
  // 百分比只在进度条下方显示一处，状态行不再重复数字
  InstStatus.Caption := '正在释放文件，请稍候...';
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  Result := False;
  // 静默安装不走自绘步进，按默认页面顺序走，否则会跳过真正的安装页
  if WizardSilent then
    exit;
  if StepN = 1 then
  begin
    if PageID = wpWelcome then Result := True;
    if PageID = wpInstalling then Result := True;
    exit;
  end;
  if StepN = 2 then
  begin
    if (PageID = wpWelcome) or (PageID = wpSelectDir) or (PageID = wpSelectTasks) then Result := True;
    exit;
  end;
  if PageID = wpSelectTasks then
    Result := True
  else if PageID = wpSelectDir then
    Result := not CustomDir
  else if PageID = WV2Page.ID then
    Result := IsWebView2Installed();
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  S: String;
begin
  Result := True;
  if WizardSilent then
    exit;
  if CurPageID = wpSelectDir then
  begin
    S := DirEdit.Text;
    if S = '' then
    begin
      MsgBox('安装位置不能为空。', mbError, MB_OK);
      Result := False;
    end
    else if not IsTargetDirSafe(S) then
    begin
      MsgBox('安装位置不能是磁盘根目录、系统目录或用户数据根目录。' + #13#10 + S, mbError, MB_OK);
      Result := False;
    end
    else
      WizardForm.DirEdit.Text := S;
  end
  else if CurPageID = WV2Page.ID then
  begin
    if not IsWebView2Installed() then
      Result := MsgBox(ExpandConstant('{cm:WebView2ExitAsk}'), mbConfirmation, MB_YESNO) = IDYES;
  end;
end;

// 安装目录过于危险时不许装：盘根、系统目录、Program Files 根、用户数据根。
function IsTargetDirSafe(const S: String): Boolean;
var
  W, Y, P, L: String;
begin
  Result := True;
  if Length(S) <= 3 then
  begin
    Result := False;
    exit;
  end;
  W := ExpandConstant('{win}');
  Y := ExpandConstant('{sys}');
  P := ExpandConstant('{pf}');
  L := ExpandConstant('{localappdata}');
  if CompareText(W, Copy(S, 1, Length(W))) = 0 then
    Result := False
  else if CompareText(Y, Copy(S, 1, Length(Y))) = 0 then
    Result := False
  else if CompareText(P, S) = 0 then
    Result := False
  else if CompareText(L, S) = 0 then
    Result := False;
end;

function InitializeSetup(): Boolean;
begin
  CustomDir := False;
  Result := True;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  S: String;
begin
  // 卸载最后把安装目录整个清掉，避免留下空壳文件夹
  if CurUninstallStep = usPostUninstall then
  begin
    S := ExpandConstant('{app}');
    if DirExists(S) and IsTargetDirSafe(S) then
      DelTree(S, True, True, True);
  end;
end;
