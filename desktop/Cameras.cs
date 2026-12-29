// Câmeras: the Windows app around the camera system (http://127.0.0.1:8080).
//
// One .exe (WinForms + WebView2) with:
//   - its own window, dark title bar, remembered size and position;
//   - a tray icon that keeps running with the window closed, with Windows
//     notifications for motion and low battery;
//   - floating windows (always on top, 16:9) for any camera lens;
//   - photos and clips saved straight into Imagens\Câmeras and Vídeos\Câmeras;
//   - Docker Desktop and the container started when the system is not up.
//
// Written for the C# 5 compiler that ships with Windows (.NET Framework 4.8),
// so it builds with no SDK installed: see build.ps1.

using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;
using Microsoft.Win32;

[assembly: AssemblyTitle("Câmeras")]
[assembly: AssemblyDescription("Câmeras Baseus de casa: ao vivo, mosaico, holofote e sirene")]
[assembly: AssemblyProduct("Câmeras")]
[assembly: AssemblyVersion("1.0.0.0")]
[assembly: AssemblyFileVersion("1.0.0.0")]

namespace Cameras
{
    // Entry point. It only hooks the loader for the embedded WebView2
    // assemblies: nothing here may touch a WebView2 type.
    static class Boot
    {
        [STAThread]
        static void Main(string[] args)
        {
            AppDomain.CurrentDomain.AssemblyResolve += Resolve;
            Program.Run(args);
        }

        static Assembly Resolve(object sender, ResolveEventArgs e)
        {
            string name = new AssemblyName(e.Name).Name;
            string resource = name == "Microsoft.Web.WebView2.Core" ? "wv2.core"
                : name == "Microsoft.Web.WebView2.WinForms" ? "wv2.winforms" : null;
            if (resource == null) return null;
            using (Stream s = Assembly.GetExecutingAssembly().GetManifestResourceStream(resource))
            {
                byte[] bytes = new byte[s.Length];
                int read = 0;
                while (read < bytes.Length) read += s.Read(bytes, read, bytes.Length - read);
                return Assembly.Load(bytes);
            }
        }
    }

    static class Program
    {
        public const string AppUrl = "http://127.0.0.1:8080/";
        public const string Container = "baseus-p2p-bridge";
        const string LoaderVersion = "1.0.4402.50";

        public static string DataDir;
        public static Settings Settings;
        public static Icon AppIcon;
        public static MainForm Main;
        public static readonly JavaScriptSerializer Json = new JavaScriptSerializer();
        static Task<CoreWebView2Environment> envTask;

        [DllImport("user32.dll")]
        static extern bool AllowSetForegroundWindow(int processId);

        public static void Run(string[] args)
        {
            bool first;
            Mutex mutex = new Mutex(true, "Local\\CamerasBaseus.Instance", out first);
            EventWaitHandle showSignal = new EventWaitHandle(false, EventResetMode.AutoReset, "Local\\CamerasBaseus.Show");
            if (!first)
            {
                // Already running: bring that window up instead.
                AllowSetForegroundWindow(-1);
                showSignal.Set();
                return;
            }

            DataDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "CamerasBaseus");
            Directory.CreateDirectory(DataDir);
            Log.Init(Path.Combine(DataDir, "app.log"));
            Settings = Settings.Load(Path.Combine(DataDir, "settings.ini"));
            AppIcon = LoadIcon(new Size(64, 64));
            ExtractLoader();

            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.SetUnhandledExceptionMode(UnhandledExceptionMode.CatchException);
            Application.ThreadException += (s, e) => Log.Write("erro: " + e.Exception);
            AppDomain.CurrentDomain.UnhandledException += (s, e) => Log.Write("erro fatal: " + e.ExceptionObject);

            Main = new MainForm(Array.IndexOf(args, "--tray") >= 0);
            Thread waiter = new Thread(() =>
            {
                while (showSignal.WaitOne())
                {
                    try { Main.BeginInvoke(new Action(() => Main.ShowFromTray(null))); }
                    catch (Exception) { }
                }
            });
            waiter.IsBackground = true;
            waiter.Start();

            Log.Write("aberto");
            Application.Run(Main);
            GC.KeepAlive(mutex);
        }

        public static Icon LoadIcon(Size size)
        {
            using (Stream s = Assembly.GetExecutingAssembly().GetManifestResourceStream("app.ico"))
                return new Icon(s, size);
        }

        // WebView2Loader.dll travels inside the .exe; it has to be a file on disk.
        static void ExtractLoader()
        {
            string dir = Path.Combine(DataDir, "runtime", LoaderVersion);
            string dll = Path.Combine(dir, "WebView2Loader.dll");
            using (Stream s = Assembly.GetExecutingAssembly().GetManifestResourceStream("wv2.loader"))
            {
                if (!File.Exists(dll) || new FileInfo(dll).Length != s.Length)
                {
                    Directory.CreateDirectory(dir);
                    using (FileStream f = File.Create(dll)) s.CopyTo(f);
                }
            }
            CoreWebView2Environment.SetLoaderDllFolderPath(dir);
        }

        // One browser environment for the main window and every floating window.
        public static Task<CoreWebView2Environment> GetEnvironment()
        {
            if (envTask == null)
            {
                // Sound can start without a click: this is an app, not a web page.
                string args = "--autoplay-policy=no-user-gesture-required";
                string port = Environment.GetEnvironmentVariable("CAMERAS_DEBUG_PORT");
                if (!string.IsNullOrEmpty(port)) args += " --remote-debugging-port=" + port;
                CoreWebView2EnvironmentOptions options = new CoreWebView2EnvironmentOptions(args);
                envTask = CoreWebView2Environment.CreateAsync(null, Path.Combine(DataDir, "WebView2"), options);
            }
            return envTask;
        }

        public static void Configure(CoreWebView2 core)
        {
            CoreWebView2Settings s = core.Settings;
            s.AreDevToolsEnabled = !string.IsNullOrEmpty(Environment.GetEnvironmentVariable("CAMERAS_DEBUG_PORT"));
            s.AreDefaultContextMenusEnabled = false;
            s.AreBrowserAcceleratorKeysEnabled = false;
            s.IsStatusBarEnabled = false;
            s.IsZoomControlEnabled = false;
            s.IsGeneralAutofillEnabled = false;
            s.IsPasswordAutosaveEnabled = false;
            core.PermissionRequested += (sender, e) =>
            {
                if (!e.Uri.StartsWith(AppUrl, StringComparison.OrdinalIgnoreCase)) return;
                if (e.PermissionKind == CoreWebView2PermissionKind.Microphone
                    || e.PermissionKind == CoreWebView2PermissionKind.ClipboardRead
                    || e.PermissionKind == CoreWebView2PermissionKind.Notifications)
                    e.State = CoreWebView2PermissionState.Allow;
            };
            core.NavigationStarting += (sender, e) =>
            {
                // Only the camera system opens inside the app; anything else goes to the browser.
                string uri = e.Uri ?? "";
                bool web = uri.StartsWith("http://", StringComparison.OrdinalIgnoreCase) || uri.StartsWith("https://", StringComparison.OrdinalIgnoreCase);
                if (web && !uri.StartsWith(AppUrl, StringComparison.OrdinalIgnoreCase))
                {
                    e.Cancel = true;
                    OpenExternal(uri);
                }
            };
        }

        public static void OpenExternal(string uri)
        {
            try { Process.Start(uri); }
            catch (Exception ex) { Log.Write("abrir " + uri + ": " + ex.Message); }
        }

        public static string Str(Dictionary<string, object> d, string key)
        {
            object o;
            return d != null && d.TryGetValue(key, out o) && o != null ? Convert.ToString(o) : null;
        }

        [DllImport("dwmapi.dll")]
        static extern int DwmSetWindowAttribute(IntPtr hwnd, int attribute, ref int value, int size);

        // Title bar in the page's own colors, light or dark as Windows is set
        // (Windows 11; ignored elsewhere).
        public static void DarkTitleBar(IntPtr hwnd)
        {
            int on = IsDark ? 1 : 0;
            DwmSetWindowAttribute(hwnd, 20, ref on, 4);          // DWMWA_USE_IMMERSIVE_DARK_MODE
            int caption = ColorRef(Iron);
            DwmSetWindowAttribute(hwnd, 35, ref caption, 4);      // DWMWA_CAPTION_COLOR
            int text = ColorRef(Ink);
            DwmSetWindowAttribute(hwnd, 36, ref text, 4);         // DWMWA_TEXT_COLOR
        }

        static int ColorRef(Color c) { return c.R | (c.G << 8) | (c.B << 16); }

        // Windows' "app mode" (AppsUseLightTheme = 0 means dark) until the page
        // says which it shows (Conta, Aparência; live pages are always dark).
        public static bool IsDark = ReadDark();
        static bool ReadDark()
        {
            try
            {
                object v = Microsoft.Win32.Registry.GetValue(
                    @"HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
                    "AppsUseLightTheme", 1);
                return v is int && (int)v == 0;
            }
            catch (Exception) { return false; }
        }

        // The page's background and text (style.css: --bg and --ink).
        public static Color Iron { get { return IsDark ? Color.FromArgb(0x12, 0x13, 0x16) : Color.FromArgb(0xF2, 0xF3, 0xF5); } }
        public static Color Ink { get { return IsDark ? Color.FromArgb(0xEC, 0xEE, 0xF1) : Color.FromArgb(0x1A, 0x1C, 0x1F); } }
    }

    // ---------------------------------------------------------------- main window

    class MainForm : Form
    {
        readonly WebView2 web;
        readonly NotifyIcon tray;
        readonly ContextMenuStrip menu;
        readonly ToolStripMenuItem camerasAnchor;
        readonly List<ToolStripItem> cameraItems = new List<ToolStripItem>();
        readonly System.Threading.Timer pollTimer;
        readonly HashSet<string> seenEvents = new HashSet<string>();
        readonly Dictionary<string, FloatForm> floats = new Dictionary<string, FloatForm>();
        readonly Dictionary<string, DateTime> batteryWarned = new Dictionary<string, DateTime>();
        List<CameraInfo> cameras = new List<CameraInfo>();

        bool startHidden;
        bool reallyClose;
        bool webStarted;
        bool appReady;
        bool backendStarting;
        bool firstPoll = true;
        string pendingHash;
        string balloonHash;
        bool fullscreen;
        FormBorderStyle savedBorder;
        FormWindowState savedState;
        Rectangle savedBounds;
        FormWindowState lastVisibleState = FormWindowState.Normal;

        public MainForm(bool startHidden)
        {
            this.startHidden = startHidden;
            Text = "Câmeras";
            Icon = Program.AppIcon;
            BackColor = Program.Iron;
            MinimumSize = new Size(560, 380);
            StartPosition = FormStartPosition.Manual;
            TopMost = Program.Settings.GetBool("topMost", false);
            RestoreWindow();

            web = new WebView2();
            web.Dock = DockStyle.Fill;
            web.DefaultBackgroundColor = Program.Iron;
            Controls.Add(web);

            menu = new ContextMenuStrip();
            menu.Renderer = new ToolStripProfessionalRenderer(new DarkColors());
            menu.ForeColor = Color.FromArgb(0xE9, 0xEE, 0xF0);   // the tray menu stays dark (DarkColors)
            menu.BackColor = Color.FromArgb(0x1C, 0x22, 0x26);
            ToolStripMenuItem open = Item("Abrir câmeras", () => ShowFromTray(null));
            open.Font = new Font(open.Font, FontStyle.Bold);
            menu.Items.Add(open);
            camerasAnchor = Item("Todas ao vivo", () => ShowFromTray("#/mosaico"));
            menu.Items.Add(camerasAnchor);
            menu.Items.Add(new ToolStripSeparator());
            menu.Items.Add(Toggle("Sempre visível", "topMost", false, on => { TopMost = on; }));
            menu.Items.Add(Toggle("Avisar movimento", "notify", true, null));
            menu.Items.Add(Toggle("Fechar para a bandeja", "closeToTray", true, null));
            ToolStripMenuItem autostart = Item("Iniciar com o Windows", null);
            autostart.Checked = Autostart.IsOn();
            autostart.Click += (s, e) => { Autostart.Set(!autostart.Checked); autostart.Checked = Autostart.IsOn(); };
            menu.Items.Add(autostart);
            menu.Items.Add(new ToolStripSeparator());
            menu.Items.Add(Item("Sair", ExitApp));

            tray = new NotifyIcon();
            tray.Icon = Program.LoadIcon(SystemInformation.SmallIconSize);
            tray.Text = "Câmeras";
            tray.ContextMenuStrip = menu;
            tray.Visible = true;
            tray.MouseClick += (s, e) => { if (e.Button == MouseButtons.Left) ShowFromTray(null); };
            tray.BalloonTipClicked += (s, e) => { if (balloonHash != null) ShowFromTray(balloonHash); };

            pollTimer = new System.Threading.Timer(_ => PollCameras(), null, 1500, 15000);
        }

        // ---- window ----

        protected override void SetVisibleCore(bool value)
        {
            if (startHidden)
            {
                // Started with Windows: live in the tray until opened.
                startHidden = false;
                if (!IsHandleCreated) CreateHandle();
                value = false;
            }
            base.SetVisibleCore(value);
        }

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            Program.DarkTitleBar(Handle);
        }

        protected override void OnLoad(EventArgs e)
        {
            base.OnLoad(e);
            StartWeb();
        }

        protected override void OnResize(EventArgs e)
        {
            base.OnResize(e);
            if (WindowState != FormWindowState.Minimized) lastVisibleState = WindowState;
            SyncPageVisibility();
        }

        protected override void OnVisibleChanged(EventArgs e)
        {
            base.OnVisibleChanged(e);
            SyncPageVisibility();
        }

        // A minimized window or one closed to the tray hides the page, so after
        // its grace period the cameras can go back to sleep and save battery.
        void SyncPageVisibility()
        {
            // The constructor sets the size before the page exists. And once the
            // form is hidden, WinForms reports every child as hidden and no longer
            // passes changes on, so HideToTray hides the page before the form.
            if (web == null || !Visible) return;
            bool shown = WindowState != FormWindowState.Minimized;
            if (web.Visible != shown) web.Visible = shown;
        }

        void HideToTray()
        {
            web.Visible = false;
            Hide();
        }

        protected override void OnFormClosing(FormClosingEventArgs e)
        {
            SaveWindow();
            if (!reallyClose && e.CloseReason == CloseReason.UserClosing && Program.Settings.GetBool("closeToTray", true))
            {
                e.Cancel = true;
                HideToTray();
                if (!Program.Settings.GetBool("trayHintShown", false))
                {
                    Program.Settings.Set("trayHintShown", "1");
                    balloonHash = null;
                    tray.ShowBalloonTip(8000, "Câmeras continua aberto",
                        "Ele fica aqui na bandeja e avisa quando houver movimento. Para fechar de vez, clique com o botão direito no ícone e escolha Sair.",
                        ToolTipIcon.Info);
                }
                return;
            }
            base.OnFormClosing(e);
        }

        protected override void OnFormClosed(FormClosedEventArgs e)
        {
            pollTimer.Dispose();
            tray.Visible = false;
            tray.Dispose();
            base.OnFormClosed(e);
        }

        void ExitApp()
        {
            reallyClose = true;
            foreach (FloatForm f in new List<FloatForm>(floats.Values)) f.Close();
            Close();
            Application.Exit();
        }

        public void ShowFromTray(string hash)
        {
            if (!Visible) Show();
            if (WindowState == FormWindowState.Minimized) WindowState = lastVisibleState;
            Activate();
            BringToFront();
            if (!string.IsNullOrEmpty(hash)) NavigateHash(hash);
        }

        void NavigateHash(string hash)
        {
            if (appReady) PostJson(new { type = "navigate", hash = hash });
            else pendingHash = hash;
        }

        void RestoreWindow()
        {
            Rectangle area = Screen.PrimaryScreen.WorkingArea;
            Rectangle wanted = new Rectangle(area.Left + area.Width / 10, area.Top + area.Height / 12, area.Width * 4 / 5, area.Height * 5 / 6);
            Rectangle saved;
            if (Settings.TryParseRect(Program.Settings.Get("bounds"), out saved) && OnSomeScreen(saved)) wanted = saved;
            Bounds = wanted;
            if (Program.Settings.GetBool("maximized", false)) WindowState = FormWindowState.Maximized;
        }

        void SaveWindow()
        {
            if (fullscreen) return;
            Rectangle b = WindowState == FormWindowState.Normal ? Bounds : RestoreBounds;
            Program.Settings.Set("bounds", Settings.FormatRect(b));
            Program.Settings.Set("maximized", WindowState == FormWindowState.Maximized ? "1" : "0");
        }

        public static bool OnSomeScreen(Rectangle r)
        {
            foreach (Screen s in Screen.AllScreens)
            {
                Rectangle hit = Rectangle.Intersect(s.WorkingArea, r);
                if (hit.Width >= 160 && hit.Height >= 120) return true;
            }
            return false;
        }

        void SetFullscreen(bool on)
        {
            if (on == fullscreen) return;
            fullscreen = on;
            if (on)
            {
                savedBorder = FormBorderStyle;
                savedState = WindowState;
                if (WindowState == FormWindowState.Maximized) WindowState = FormWindowState.Normal;
                savedBounds = Bounds;
                FormBorderStyle = FormBorderStyle.None;
                Bounds = Screen.FromControl(this).Bounds;
            }
            else
            {
                FormBorderStyle = savedBorder;
                Bounds = savedBounds;
                WindowState = savedState;
            }
        }

        // ---- web content ----

        async void StartWeb()
        {
            if (webStarted) return;
            webStarted = true;
            try
            {
                CoreWebView2Environment env = await Program.GetEnvironment();
                await web.EnsureCoreWebView2Async(env);
            }
            catch (WebView2RuntimeNotFoundException)
            {
                MessageBox.Show(this, "Este app precisa do Microsoft Edge WebView2 Runtime, que vem com o Windows 11. Instale pelo site da Microsoft e abra o app de novo.", "Câmeras", MessageBoxButtons.OK, MessageBoxIcon.Error);
                ExitApp();
                return;
            }
            catch (Exception ex)
            {
                Log.Write("webview: " + ex);
                MessageBox.Show(this, "Não deu para abrir a janela das câmeras: " + ex.Message, "Câmeras", MessageBoxButtons.OK, MessageBoxIcon.Error);
                return;
            }

            CoreWebView2 core = web.CoreWebView2;
            Program.Configure(core);
            core.WebMessageReceived += (s, e) => HandleMessage(e.WebMessageAsJson);
            core.NewWindowRequested += OnNewWindow;
            core.NavigationStarting += (s, e) => { appReady = false; };
            core.NavigationCompleted += OnNavigated;
            core.DownloadStarting += OnDownload;
            core.ContainsFullScreenElementChanged += (s, e) => SetFullscreen(core.ContainsFullScreenElement);
            core.DocumentTitleChanged += (s, e) => { if (!string.IsNullOrEmpty(core.DocumentTitle)) Text = core.DocumentTitle; };
            core.ProcessFailed += (s, e) =>
            {
                Log.Write("webview caiu: " + e.ProcessFailedKind);
                BeginInvoke(new Action(() => { try { web.Reload(); } catch (Exception) { } }));
            };
            StartBackend();
        }

        async void StartBackend()
        {
            if (backendStarting || web.CoreWebView2 == null) return;
            backendStarting = true;
            bool up = await Task.Run(() => Backend.Ping());
            if (!up)
            {
                web.CoreWebView2.NavigateToString(Pages.Loading);
                up = await Task.Run(() => Backend.Ensure(text => BeginInvoke(new Action(() => SetLoading("setStatus", text))), 240));
            }
            backendStarting = false;
            if (up)
            {
                string hash = pendingHash ?? "";
                pendingHash = null;
                web.CoreWebView2.Navigate(Program.AppUrl + hash);
            }
            else
            {
                SetLoading("setError", "O sistema das câmeras não ligou. Veja se o Docker Desktop abriu e se o container " + Program.Container + " existe, e tente de novo.");
            }
        }

        void SetLoading(string fn, string text)
        {
            if (web.CoreWebView2 == null) return;
            web.CoreWebView2.ExecuteScriptAsync("window." + fn + " && " + fn + "(" + Program.Json.Serialize(text) + ")");
        }

        void OnNavigated(object sender, CoreWebView2NavigationCompletedEventArgs e)
        {
            string uri = web.Source != null ? web.Source.ToString() : "";
            if (!e.IsSuccess && uri.StartsWith(Program.AppUrl, StringComparison.OrdinalIgnoreCase))
            {
                Log.Write("pagina nao abriu: " + e.WebErrorStatus);
                StartBackend();
            }
        }

        // The page went light or dark: the title bar and the window follow it.
        void ApplyTheme(bool dark)
        {
            if (Program.IsDark == dark) return;
            Program.IsDark = dark;
            BackColor = Program.Iron;
            web.DefaultBackgroundColor = Program.Iron;
            Program.DarkTitleBar(Handle);
        }

        public void HandleMessage(string json)
        {
            Dictionary<string, object> msg;
            try { msg = Program.Json.Deserialize<Dictionary<string, object>>(json); }
            catch (Exception) { return; }
            switch (Program.Str(msg, "type"))
            {
                case "ready":
                    appReady = true;
                    if (pendingHash != null) { PostJson(new { type = "navigate", hash = pendingHash }); pendingHash = null; }
                    break;
                case "float":
                    OpenFloat(Program.Str(msg, "path"), Program.Str(msg, "title"));
                    break;
                case "open":
                    ShowFromTray(Program.Str(msg, "hash"));
                    break;
                case "reveal":
                    Reveal(Program.Str(msg, "path"));
                    break;
                case "retry":
                    StartBackend();
                    break;
                case "theme":
                    object dark;
                    if (msg.TryGetValue("dark", out dark) && dark is bool) ApplyTheme((bool)dark);
                    break;
            }
        }

        void PostJson(object payload)
        {
            if (web.CoreWebView2 != null) web.CoreWebView2.PostWebMessageAsJson(Program.Json.Serialize(payload));
        }

        void OnNewWindow(object sender, CoreWebView2NewWindowRequestedEventArgs e)
        {
            e.Handled = true;
            string uri = e.Uri ?? "";
            int mini = uri.IndexOf("#/mini/", StringComparison.Ordinal);
            if (mini >= 0) OpenFloat(Uri.UnescapeDataString(uri.Substring(mini + 7)), null);
            else Program.OpenExternal(uri);
        }

        // Photos and clips go straight to Imagens\Câmeras and Vídeos\Câmeras.
        void OnDownload(object sender, CoreWebView2DownloadStartingEventArgs e)
        {
            string name = Path.GetFileName(e.ResultFilePath);
            string ext = Path.GetExtension(name).ToLowerInvariant();
            bool clip = ext == ".mp4" || ext == ".webm";
            string root = Environment.GetFolderPath(clip ? Environment.SpecialFolder.MyVideos : Environment.SpecialFolder.MyPictures);
            string dir = Path.Combine(root, "Câmeras");
            Directory.CreateDirectory(dir);
            string target = UniquePath(Path.Combine(dir, name));
            e.ResultFilePath = target;
            e.Handled = true;
            CoreWebView2DownloadOperation op = e.DownloadOperation;
            op.StateChanged += (s, a) =>
            {
                if (op.State == CoreWebView2DownloadState.Completed)
                {
                    Log.Write("salvo: " + target);
                    PostJson(new { type = "saved", kind = clip ? "clip" : "photo", path = target, folder = clip ? "Vídeos\\Câmeras" : "Imagens\\Câmeras" });
                }
                else if (op.State == CoreWebView2DownloadState.Interrupted)
                {
                    Log.Write("nao salvou " + target + ": " + op.InterruptReason);
                }
            };
        }

        static string UniquePath(string path)
        {
            if (!File.Exists(path)) return path;
            string dir = Path.GetDirectoryName(path), stem = Path.GetFileNameWithoutExtension(path), ext = Path.GetExtension(path);
            for (int i = 2; ; i++)
            {
                string p = Path.Combine(dir, stem + " (" + i + ")" + ext);
                if (!File.Exists(p)) return p;
            }
        }

        static void Reveal(string path)
        {
            if (string.IsNullOrEmpty(path)) return;
            // Only files this app saved.
            string pics = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.MyPictures), "Câmeras");
            string vids = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.MyVideos), "Câmeras");
            string full = Path.GetFullPath(path);
            if (!(full.StartsWith(pics + "\\", StringComparison.OrdinalIgnoreCase) || full.StartsWith(vids + "\\", StringComparison.OrdinalIgnoreCase))) return;
            if (File.Exists(full)) Process.Start("explorer.exe", "/select,\"" + full + "\"");
        }

        // ---- floating windows ----

        public void OpenFloat(string path, string title)
        {
            if (string.IsNullOrEmpty(path)) return;
            FloatForm existing;
            if (floats.TryGetValue(path, out existing) && !existing.IsDisposed)
            {
                if (existing.WindowState == FormWindowState.Minimized) existing.WindowState = FormWindowState.Normal;
                existing.Activate();
                return;
            }
            if (string.IsNullOrEmpty(title))
            {
                title = path;
                foreach (CameraInfo c in cameras)
                    foreach (string[] lens in c.Lenses)
                        if (lens[0] == path) title = lens[1];
            }
            FloatForm f = new FloatForm(path, title);
            f.FormClosed += (s, e) => floats.Remove(path);
            floats[path] = f;
            f.Show();
        }

        // ---- tray: cameras, motion, battery ----

        void PollCameras()
        {
            string json;
            try { json = Backend.Get("api/cameras"); }
            catch (Exception) { return; }
            List<CameraInfo> list = new List<CameraInfo>();
            List<KeyValuePair<CameraInfo, double>> motion = new List<KeyValuePair<CameraInfo, double>>();
            try
            {
                Dictionary<string, object> root = Program.Json.Deserialize<Dictionary<string, object>>(json);
                foreach (object o in (ArrayList)root["cameras"])
                {
                    Dictionary<string, object> c = (Dictionary<string, object>)o;
                    CameraInfo info = new CameraInfo();
                    info.Slug = Program.Str(c, "slug");
                    info.Name = Program.Str(c, "name");
                    Dictionary<string, object> tel = c.ContainsKey("telemetry") ? c["telemetry"] as Dictionary<string, object> : null;
                    string battery = Program.Str(tel, "battery");
                    int b;
                    if (battery != null && int.TryParse(battery, out b)) info.Battery = b;
                    info.Charging = Program.Str(tel, "charging") == "True";
                    foreach (object lo in (ArrayList)c["lenses"])
                    {
                        Dictionary<string, object> l = (Dictionary<string, object>)lo;
                        string lensNo = Program.Str(l, "lens");
                        info.Lenses.Add(new string[] { Program.Str(l, "path"), lensNo == "0" ? info.Name : info.Name + " zoom" });
                    }
                    foreach (object eo in (ArrayList)c["events"])
                    {
                        Dictionary<string, object> ev = (Dictionary<string, object>)eo;
                        string id = Program.Str(ev, "id");
                        if (id == null || !seenEvents.Add(id) || firstPoll) continue;
                        motion.Add(new KeyValuePair<CameraInfo, double>(info, Convert.ToDouble(ev["at"])));
                    }
                    list.Add(info);
                }
            }
            catch (Exception ex)
            {
                Log.Write("lista de cameras: " + ex.Message);
                return;
            }
            bool wasFirst = firstPoll;
            firstPoll = false;
            if (!IsHandleCreated) return;
            BeginInvoke(new Action(() =>
            {
                UpdateCameras(list, wasFirst);
                if (motion.Count > 0 && Program.Settings.GetBool("notify", true))
                {
                    KeyValuePair<CameraInfo, double> last = motion[motion.Count - 1];
                    DateTime at = new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc).AddSeconds(last.Value).ToLocalTime();
                    balloonHash = "#/cam/" + Uri.EscapeDataString(last.Key.Slug);
                    tray.ShowBalloonTip(6000, "Movimento em " + last.Key.Name, "Às " + at.ToString("HH:mm") + ". Clique para ver ao vivo.", ToolTipIcon.None);
                }
            }));
        }

        void UpdateCameras(List<CameraInfo> list, bool first)
        {
            cameras = list;
            if (first) Log.Write("cameras: " + list.Count);

            // Tray menu: one submenu per camera, right after "Todas ao vivo".
            foreach (ToolStripItem it in cameraItems) { menu.Items.Remove(it); it.Dispose(); }
            cameraItems.Clear();
            int index = menu.Items.IndexOf(camerasAnchor) + 1;
            foreach (CameraInfo c in list)
            {
                CameraInfo cam = c;
                string label = cam.Name + (cam.Battery.HasValue ? "  (" + cam.Battery.Value + "%)" : "");
                ToolStripMenuItem sub = new ToolStripMenuItem(label);
                sub.DropDown.BackColor = Color.FromArgb(0x1C, 0x22, 0x26);
                sub.DropDown.ForeColor = menu.ForeColor;
                sub.DropDownItems.Add(Item("Ver ao vivo", () => ShowFromTray("#/cam/" + Uri.EscapeDataString(cam.Slug))));
                foreach (string[] lens in cam.Lenses)
                {
                    string[] l = lens;
                    sub.DropDownItems.Add(Item("Janela flutuante: " + l[1], () => OpenFloat(l[0], l[1])));
                }
                menu.Items.Insert(index++, sub);
                cameraItems.Add(sub);
            }

            // Tooltip: battery at a glance (Windows allows 63 characters).
            StringBuilder tip = new StringBuilder("Câmeras");
            foreach (CameraInfo c in list)
                if (c.Battery.HasValue) tip.Append("\n" + c.Name + ": " + c.Battery.Value + "%");
            string text = tip.ToString();
            tray.Text = text.Length > 63 ? text.Substring(0, 63) : text;

            // Low battery: once a day per camera.
            foreach (CameraInfo c in list)
            {
                if (!c.Battery.HasValue || c.Battery.Value > 15 || c.Charging) continue;
                DateTime last;
                if (batteryWarned.TryGetValue(c.Slug, out last) && DateTime.Now - last < TimeSpan.FromHours(24)) continue;
                batteryWarned[c.Slug] = DateTime.Now;
                balloonHash = "#/cam/" + Uri.EscapeDataString(c.Slug);
                tray.ShowBalloonTip(8000, "Bateria fraca na " + c.Name, "Está em " + c.Battery.Value + "%. Carregue a câmera para ela continuar funcionando.", ToolTipIcon.Warning);
            }
        }

        // ---- menu helpers ----

        ToolStripMenuItem Item(string text, Action action)
        {
            ToolStripMenuItem item = new ToolStripMenuItem(text);
            item.ForeColor = Color.FromArgb(0xE9, 0xEE, 0xF0);
            if (action != null) item.Click += (s, e) => action();
            return item;
        }

        ToolStripMenuItem Toggle(string text, string key, bool fallback, Action<bool> apply)
        {
            ToolStripMenuItem item = Item(text, null);
            item.Checked = Program.Settings.GetBool(key, fallback);
            item.Click += (s, e) =>
            {
                item.Checked = !item.Checked;
                Program.Settings.Set(key, item.Checked ? "1" : "0");
                if (apply != null) apply(item.Checked);
            };
            return item;
        }
    }

    // ---------------------------------------------------------------- floating window

    class FloatForm : Form
    {
        readonly WebView2 web;
        readonly string path;

        [StructLayout(LayoutKind.Sequential)]
        struct RECT { public int Left, Top, Right, Bottom; }

        public FloatForm(string path, string title)
        {
            this.path = path;
            Text = title;
            Icon = Program.AppIcon;
            BackColor = Color.Black;
            TopMost = true;
            MinimumSize = new Size(260, 180);
            StartPosition = FormStartPosition.Manual;

            Rectangle saved;
            if (Settings.TryParseRect(Program.Settings.Get("float." + path), out saved) && MainForm.OnSomeScreen(saved))
            {
                Bounds = saved;
            }
            else
            {
                ClientSize = new Size(560, 315);
                Rectangle area = Screen.PrimaryScreen.WorkingArea;
                Location = new Point(area.Right - Width - 24, area.Bottom - Height - 24);
            }

            web = new WebView2();
            web.Dock = DockStyle.Fill;
            web.DefaultBackgroundColor = Color.Black;
            Controls.Add(web);
        }

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            Program.DarkTitleBar(Handle);
        }

        protected override async void OnLoad(EventArgs e)
        {
            base.OnLoad(e);
            try
            {
                await web.EnsureCoreWebView2Async(await Program.GetEnvironment());
            }
            catch (Exception ex)
            {
                Log.Write("janela flutuante: " + ex.Message);
                Close();
                return;
            }
            CoreWebView2 core = web.CoreWebView2;
            Program.Configure(core);
            core.WebMessageReceived += (s, a) => Program.Main.HandleMessage(a.WebMessageAsJson);
            core.NewWindowRequested += (s, a) => { a.Handled = true; };
            core.WindowCloseRequested += (s, a) => BeginInvoke(new Action(Close));  // Esc in the page
            core.Navigate(Program.AppUrl + "#/mini/" + Uri.EscapeDataString(path));
        }

        protected override void OnFormClosed(FormClosedEventArgs e)
        {
            if (WindowState == FormWindowState.Normal) Program.Settings.Set("float." + path, Settings.FormatRect(Bounds));
            web.Dispose();  // closes the page, which ends its video session
            base.OnFormClosed(e);
        }

        // Keep the picture 16:9 while the window is resized.
        protected override void WndProc(ref Message m)
        {
            const int WM_SIZING = 0x0214;
            if (m.Msg == WM_SIZING)
            {
                RECT r = (RECT)Marshal.PtrToStructure(m.LParam, typeof(RECT));
                int edge = m.WParam.ToInt32();
                int extraW = Width - ClientSize.Width, extraH = Height - ClientSize.Height;
                int w = r.Right - r.Left - extraW, h = r.Bottom - r.Top - extraH;
                if (edge == 3 || edge == 6) w = h * 16 / 9;   // top or bottom edge: height leads
                else h = w * 9 / 16;                          // sides and corners: width leads
                if (edge == 3 || edge == 4 || edge == 5) r.Top = r.Bottom - h - extraH; else r.Bottom = r.Top + h + extraH;
                if (edge == 1 || edge == 4 || edge == 7) r.Left = r.Right - w - extraW; else r.Right = r.Left + w + extraW;
                Marshal.StructureToPtr(r, m.LParam, false);
                m.Result = (IntPtr)1;
                return;
            }
            base.WndProc(ref m);
        }
    }

    // ---------------------------------------------------------------- backend

    static class Backend
    {
        public static string Get(string path)
        {
            HttpWebRequest req = (HttpWebRequest)WebRequest.Create(Program.AppUrl + path);
            req.Timeout = 5000;
            req.Proxy = null;
            using (HttpWebResponse r = (HttpWebResponse)req.GetResponse())
            using (StreamReader reader = new StreamReader(r.GetResponseStream(), Encoding.UTF8))
                return reader.ReadToEnd();
        }

        public static bool Ping()
        {
            try { Get("api/cameras"); return true; }
            catch (Exception) { return false; }
        }

        static string DockerCli()
        {
            string p = @"C:\Program Files\Docker\Docker\resources\bin\docker.exe";
            return File.Exists(p) ? p : "docker";
        }

        static int Docker(string args, int timeoutMs, out string output)
        {
            output = "";
            try
            {
                ProcessStartInfo psi = new ProcessStartInfo(DockerCli(), args);
                psi.UseShellExecute = false;
                psi.CreateNoWindow = true;
                psi.RedirectStandardOutput = true;
                psi.RedirectStandardError = true;
                using (Process p = Process.Start(psi))
                {
                    Task<string> stdout = p.StandardOutput.ReadToEndAsync();
                    Task<string> stderr = p.StandardError.ReadToEndAsync();
                    if (!p.WaitForExit(timeoutMs)) { try { p.Kill(); } catch (Exception) { } return -1; }
                    output = (stdout.Result + stderr.Result).Trim();
                    return p.ExitCode;
                }
            }
            catch (Exception ex)
            {
                output = ex.Message;
                return -1;
            }
        }

        // Brings the system up: Docker Desktop, then the container. Returns
        // when the app answers, or false after `seconds`.
        public static bool Ensure(Action<string> status, int seconds)
        {
            DateTime until = DateTime.Now.AddSeconds(seconds);
            bool launched = false;
            while (DateTime.Now < until)
            {
                if (Ping()) return true;
                if (Process.GetProcessesByName("Docker Desktop").Length == 0)
                {
                    if (!launched)
                    {
                        status("Abrindo o Docker Desktop. Na primeira vez do dia isso leva até um minuto.");
                        string exe = @"C:\Program Files\Docker\Docker\Docker Desktop.exe";
                        if (File.Exists(exe)) { try { Process.Start(exe); } catch (Exception ex) { Log.Write("docker desktop: " + ex.Message); } }
                        launched = true;
                    }
                }
                else
                {
                    string output;
                    if (Docker("info --format {{.ServerVersion}}", 15000, out output) != 0)
                    {
                        status("Esperando o Docker ligar.");
                    }
                    else
                    {
                        Docker("inspect -f {{.State.Running}} " + Program.Container, 10000, out output);
                        if (output == "false")
                        {
                            status("Ligando o sistema das câmeras.");
                            Docker("start " + Program.Container, 60000, out output);
                        }
                        else if (output == "true")
                        {
                            status("Esperando o sistema das câmeras responder.");
                        }
                        else
                        {
                            status("O container " + Program.Container + " não existe. Rode docker compose up -d na pasta do projeto.");
                        }
                    }
                }
                Thread.Sleep(3000);
            }
            return Ping();
        }
    }

    static class Pages
    {
        public const string Loading = @"<!DOCTYPE html><html lang='pt-BR'><head><meta charset='utf-8'><style>
html,body{margin:0;height:100%;background:#1C2226;color:#E9EEF0;font-family:Bahnschrift,'Segoe UI',sans-serif}
body{display:grid;place-content:center;justify-items:center;gap:14px;text-align:center;padding:24px}
h1{margin:0;font-stretch:75%;font-size:34px}
p{margin:0;color:#9AA8B0;max-width:36ch;line-height:1.45}
.bar{width:40px;height:2px;background:#F2C14E;animation:s 1.4s ease-in-out infinite alternate}
@keyframes s{from{transform:translateX(-24px)}to{transform:translateX(24px)}}
button{display:none;margin-top:6px;font:inherit;color:inherit;background:transparent;border:1px solid #9AA8B0;border-radius:6px;padding:7px 16px;cursor:pointer}
.err .bar{display:none}.err button{display:inline-block}.err p{color:#E9EEF0}
</style></head><body><h1>Câmeras</h1><p id='s'>Abrindo o sistema das câmeras.</p><div class='bar'></div><button id='r'>Tentar de novo</button>
<script>
function setStatus(t){document.body.className='';document.getElementById('s').textContent=t}
function setError(t){document.body.className='err';document.getElementById('s').textContent=t}
document.getElementById('r').onclick=function(){setStatus('Tentando de novo.');chrome.webview.postMessage({type:'retry'})};
</script></body></html>";
    }

    // ---------------------------------------------------------------- small pieces

    class CameraInfo
    {
        public string Slug;
        public string Name;
        public int? Battery;
        public bool Charging;
        public readonly List<string[]> Lenses = new List<string[]>();  // { path, title }
    }

    static class Autostart
    {
        const string Key = @"Software\Microsoft\Windows\CurrentVersion\Run";
        const string Name = "Câmeras";

        public static bool IsOn()
        {
            using (RegistryKey k = Registry.CurrentUser.OpenSubKey(Key))
                return k != null && k.GetValue(Name) != null;
        }

        public static void Set(bool on)
        {
            using (RegistryKey k = Registry.CurrentUser.CreateSubKey(Key))
            {
                if (on) k.SetValue(Name, "\"" + Application.ExecutablePath + "\" --tray");
                else k.DeleteValue(Name, false);
            }
        }
    }

    class Settings
    {
        readonly string file;
        readonly Dictionary<string, string> values = new Dictionary<string, string>();

        Settings(string file) { this.file = file; }

        public static Settings Load(string file)
        {
            Settings s = new Settings(file);
            try
            {
                if (File.Exists(file))
                    foreach (string line in File.ReadAllLines(file, Encoding.UTF8))
                    {
                        int eq = line.IndexOf('=');
                        if (eq > 0) s.values[line.Substring(0, eq)] = line.Substring(eq + 1);
                    }
            }
            catch (Exception ex) { Log.Write("config: " + ex.Message); }
            return s;
        }

        public string Get(string key)
        {
            string v;
            return values.TryGetValue(key, out v) ? v : null;
        }

        public bool GetBool(string key, bool fallback)
        {
            string v = Get(key);
            return v == null ? fallback : v == "1";
        }

        public void Set(string key, string value)
        {
            values[key] = value;
            try
            {
                List<string> lines = new List<string>();
                foreach (KeyValuePair<string, string> kv in values) lines.Add(kv.Key + "=" + kv.Value);
                File.WriteAllLines(file, lines, Encoding.UTF8);
            }
            catch (Exception ex) { Log.Write("config: " + ex.Message); }
        }

        public static string FormatRect(Rectangle r)
        {
            return r.X + "," + r.Y + "," + r.Width + "," + r.Height;
        }

        public static bool TryParseRect(string s, out Rectangle r)
        {
            r = Rectangle.Empty;
            if (string.IsNullOrEmpty(s)) return false;
            string[] p = s.Split(',');
            int x, y, w, h;
            if (p.Length != 4 || !int.TryParse(p[0], out x) || !int.TryParse(p[1], out y)
                || !int.TryParse(p[2], out w) || !int.TryParse(p[3], out h) || w < 100 || h < 80) return false;
            r = new Rectangle(x, y, w, h);
            return true;
        }
    }

    static class Log
    {
        static string file;
        static readonly object gate = new object();

        public static void Init(string path)
        {
            file = path;
            try { if (File.Exists(file) && new FileInfo(file).Length > 512 * 1024) File.Delete(file); }
            catch (Exception) { }
        }

        public static void Write(string text)
        {
            if (file == null) return;
            lock (gate)
            {
                try { File.AppendAllText(file, DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss") + " " + text + Environment.NewLine, Encoding.UTF8); }
                catch (Exception) { }
            }
        }
    }

    // Dark tray menu in the app's colors.
    class DarkColors : ProfessionalColorTable
    {
        static readonly Color Iron = Color.FromArgb(0x1C, 0x22, 0x26);
        static readonly Color Iron2 = Color.FromArgb(0x26, 0x2E, 0x33);
        static readonly Color Iron3 = Color.FromArgb(0x36, 0x42, 0x4A);
        public override Color ToolStripDropDownBackground { get { return Iron; } }
        public override Color ImageMarginGradientBegin { get { return Iron; } }
        public override Color ImageMarginGradientMiddle { get { return Iron; } }
        public override Color ImageMarginGradientEnd { get { return Iron; } }
        public override Color MenuBorder { get { return Iron3; } }
        public override Color MenuItemBorder { get { return Iron3; } }
        public override Color MenuItemSelected { get { return Iron2; } }
        public override Color MenuItemSelectedGradientBegin { get { return Iron2; } }
        public override Color MenuItemSelectedGradientEnd { get { return Iron2; } }
        public override Color SeparatorDark { get { return Iron3; } }
        public override Color SeparatorLight { get { return Iron; } }
        public override Color CheckBackground { get { return Iron3; } }
        public override Color CheckSelectedBackground { get { return Iron3; } }
        public override Color CheckPressedBackground { get { return Iron3; } }
    }
}
