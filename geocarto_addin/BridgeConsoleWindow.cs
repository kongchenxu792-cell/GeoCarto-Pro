using System;
using System.Collections.Generic;
using System.Collections.ObjectModel;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Threading;
using Ellipse = System.Windows.Shapes.Ellipse;

namespace GeoCartoBridge
{
    /// <summary>
    /// Non-modal console of the bridge: two live status cards (the plug-in service and the connected
    /// agent), the step that is executing right now with a progress animation, a red/orange
    /// troubleshooting banner for the last failure or warning, and the Chinese step log.  Built
    /// entirely in C# (no XAML) so it cannot break the Add-In build, and it stays open while the user
    /// keeps editing the map in ArcGIS Pro.
    ///
    /// One window instance exists per Pro session: clicking the ribbon button again brings it to the
    /// front instead of opening a second one.
    /// </summary>
    public sealed class BridgeConsoleWindow : Window
    {
        private static BridgeConsoleWindow? _current;

        private readonly HttpBridgeServer? _server;
        private readonly string? _startError;
        private readonly string _proVersion;
        private readonly Func<string?> _projectPath;
        private readonly DispatcherTimer _timer;
        private readonly ObservableCollection<LogEntry> _entries = new();
        private long _lastLogTotal = -1;
        private int _lastLogCount = -1;

        private readonly Ellipse _serviceLight = new() { Width = 12, Height = 12, Margin = new Thickness(0, 0, 6, 0) };
        private readonly TextBlock _serviceText = new() { FontWeight = FontWeights.SemiBold, VerticalAlignment = VerticalAlignment.Center };
        private readonly TextBlock _addressText = new() { Foreground = new SolidColorBrush(Color.FromRgb(90, 90, 90)) };
        private readonly TextBlock _tokenText = new() { Foreground = new SolidColorBrush(Color.FromRgb(90, 90, 90)) };
        private readonly TextBlock _versionText = new() { Foreground = new SolidColorBrush(Color.FromRgb(90, 90, 90)) };
        private readonly TextBlock _projectText = new() { Foreground = new SolidColorBrush(Color.FromRgb(90, 90, 90)), TextTrimming = TextTrimming.CharacterEllipsis };

        private readonly Ellipse _agentLight = new() { Width = 12, Height = 12, Margin = new Thickness(0, 0, 6, 0) };
        private readonly TextBlock _agentText = new() { FontWeight = FontWeights.SemiBold, VerticalAlignment = VerticalAlignment.Center, TextWrapping = TextWrapping.Wrap };
        private readonly TextBlock _agentSeenText = new() { Foreground = new SolidColorBrush(Color.FromRgb(90, 90, 90)), TextWrapping = TextWrapping.Wrap };
        private readonly TextBlock _countersText = new() { Foreground = new SolidColorBrush(Color.FromRgb(90, 90, 90)) };

        private readonly TextBlock _taskText = new() { Margin = new Thickness(0, 8, 0, 4), TextWrapping = TextWrapping.Wrap, FontWeight = FontWeights.SemiBold };
        private readonly ProgressBar _progress = new() { IsIndeterminate = true, Height = 6, Margin = new Thickness(0, 0, 0, 8) };

        private readonly Border _banner = new()
        {
            Background = new SolidColorBrush(Color.FromRgb(255, 244, 229)),
            BorderBrush = new SolidColorBrush(Color.FromRgb(214, 120, 20)),
            BorderThickness = new Thickness(1),
            CornerRadius = new CornerRadius(6),
            Padding = new Thickness(12, 8, 12, 8),
            Margin = new Thickness(2, 0, 2, 10),
            Visibility = Visibility.Collapsed,
        };
        private readonly TextBlock _bannerText = new() { TextWrapping = TextWrapping.Wrap, Foreground = new SolidColorBrush(Color.FromRgb(120, 60, 0)) };

        private readonly ListView _logView = new() { BorderThickness = new Thickness(0) };
        private readonly TextBlock _hint = new() { Margin = new Thickness(12, 0, 12, 0), Foreground = new SolidColorBrush(Color.FromRgb(120, 120, 120)), VerticalAlignment = VerticalAlignment.Center };
        private readonly CheckBox _topmost = new() { Content = "置顶窗口", VerticalAlignment = VerticalAlignment.Center, Margin = new Thickness(6, 0, 6, 0) };

        private static readonly Brush OnlineBrush = new SolidColorBrush(Color.FromRgb(46, 160, 67));
        private static readonly Brush OfflineBrush = new SolidColorBrush(Color.FromRgb(200, 60, 50));
        private static readonly Brush WaitingBrush = new SolidColorBrush(Color.FromRgb(150, 150, 150));
        private static readonly Brush InkBrush = new SolidColorBrush(Color.FromRgb(40, 40, 40));
        private static readonly Brush FailureBrush = new SolidColorBrush(Color.FromRgb(180, 40, 30));

        private BridgeConsoleWindow(HttpBridgeServer? server, string? startError, string proVersion, Func<string?> projectPath)
        {
            _server = server;
            _startError = startError;
            _proVersion = string.IsNullOrWhiteSpace(proVersion) ? "unknown" : proVersion;
            _projectPath = projectPath;

            Title = "GeoCarto HTTP Bridge – 实时状态与日志";
            Width = 1080;
            Height = 720;
            MinWidth = 860;
            MinHeight = 520;
            WindowStartupLocation = WindowStartupLocation.CenterScreen;
            Background = new SolidColorBrush(Color.FromRgb(246, 247, 249));
            Content = BuildUi();

            if (_server != null)
            {
                _server.Telemetry.Updated += OnTelemetryUpdated;
            }
            _timer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(1) };
            _timer.Tick += (_, _) => RefreshAll();
            _timer.Start();
            Closed += OnClosed;
            RefreshAll();
        }

        /// <summary>Show the singleton console, or bring the open one to the front.</summary>
        public static void ShowFor(HttpBridgeServer? server, string? startError, string proVersion,
                                   Func<string?> projectPath, Window? owner)
        {
            if (_current != null)
            {
                if (_current.WindowState == WindowState.Minimized)
                {
                    _current.WindowState = WindowState.Normal;
                }
                _current.Activate();
                return;
            }
            var window = new BridgeConsoleWindow(server, startError, proVersion, projectPath);
            try
            {
                if (owner != null && !ReferenceEquals(owner, window))
                {
                    window.Owner = owner;
                    window.WindowStartupLocation = WindowStartupLocation.CenterOwner;
                }
            }
            catch (InvalidOperationException)
            {
                // The owner is not ready: the window still opens centred on the screen.
            }
            _current = window;
            window.Show();
        }

        // ------------------------------------------------------------------ layout -----------
        private UIElement BuildUi()
        {
            var root = new Grid { Margin = new Thickness(16) };
            root.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
            root.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
            root.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
            root.RowDefinitions.Add(new RowDefinition { Height = new GridLength(1, GridUnitType.Star) });
            root.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
            root.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });

            root.Children.Add(BuildCards());

            var progressPanel = new StackPanel { Margin = new Thickness(2, 14, 2, 10) };
            progressPanel.Children.Add(new TextBlock
            {
                Text = "制图实时进度",
                FontSize = 11,
                FontWeight = FontWeights.SemiBold,
                Foreground = new SolidColorBrush(Color.FromRgb(110, 110, 110)),
            });
            progressPanel.Children.Add(_taskText);
            progressPanel.Children.Add(_progress);
            Grid.SetRow(progressPanel, 1);
            root.Children.Add(progressPanel);

            _banner.Child = _bannerText;
            Grid.SetRow(_banner, 2);
            root.Children.Add(_banner);

            var logBorder = new Border
            {
                Background = Brushes.White,
                BorderBrush = new SolidColorBrush(Color.FromRgb(220, 223, 228)),
                BorderThickness = new Thickness(1),
                CornerRadius = new CornerRadius(8),
                Padding = new Thickness(4),
            };
            var gridView = new GridView();
            gridView.Columns.Add(Column("时间", 145, "Timestamp"));
            gridView.Columns.Add(Column("Agent", 120, "Agent"));
            gridView.Columns.Add(Column("步骤说明", 230, "Step"));
            gridView.Columns.Add(Column("状态", 55, "Status"));
            gridView.Columns.Add(Column("耗时(ms)", 75, "Elapsed"));
            gridView.Columns.Add(Column("诊断/详情", 420, "Detail"));
            _logView.View = gridView;
            _logView.ItemsSource = _entries;
            _logView.FontFamily = new FontFamily("Consolas");
            _logView.FontSize = 12;
            logBorder.Child = _logView;
            Grid.SetRow(logBorder, 3);
            root.Children.Add(logBorder);

            var buttons = new Grid { Margin = new Thickness(0, 12, 0, 0) };
            buttons.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            buttons.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            buttons.Children.Add(_hint);
            var bar = new StackPanel { Orientation = Orientation.Horizontal, HorizontalAlignment = HorizontalAlignment.Right };
            bar.Children.Add(Button("刷新状态", (_, _) => RefreshAll()));
            bar.Children.Add(Button("打开日志目录", (_, _) => OpenLogFolder()));
            bar.Children.Add(Button("复制连接地址", (_, _) => CopyAddress()));
            bar.Children.Add(Button("复制 MCP 配置", (_, _) => CopyMcpConfig()));
            bar.Children.Add(Button("清空列表", (_, _) => ClearEntries()));
            bar.Children.Add(_topmost);
            bar.Children.Add(Button("关闭", (_, _) => Close()));
            Grid.SetColumn(bar, 1);
            buttons.Children.Add(bar);
            Grid.SetRow(buttons, 4);
            root.Children.Add(buttons);

            var footer = BuildFooter();
            Grid.SetRow(footer, 5);
            root.Children.Add(footer);

            _topmost.Checked += (_, _) => Topmost = true;
            _topmost.Unchecked += (_, _) => Topmost = false;
            return root;
        }

        private UIElement BuildFooter()
        {
            var text = new TextBlock
            {
                FontSize = 11,
                Foreground = new SolidColorBrush(Color.FromRgb(115, 115, 115)),
                Margin = new Thickness(2, 8, 2, 0),
                TextWrapping = TextWrapping.Wrap,
            };
            text.Inlines.Add(new System.Windows.Documents.Run(
                "GeoCarto-Pro v" + BridgeContract.AddInVersion + " (MIT) · 作者："
                + BridgeContract.AuthorHandle + " (" + BridgeContract.AuthorEmail + ") · "));
            var link = new System.Windows.Documents.Hyperlink(
                new System.Windows.Documents.Run("觉得好用？欢迎给 GitHub 点个 Star ★"))
            {
                NavigateUri = new Uri(BridgeContract.RepositoryUrl),
                Foreground = new SolidColorBrush(Color.FromRgb(9, 105, 218)),
            };
            link.RequestNavigate += (_, e) =>
            {
                OpenExternalUrl(e.Uri.AbsoluteUri);
                e.Handled = true;
            };
            text.Inlines.Add(link);
            return text;
        }

        private void OpenExternalUrl(string url)
        {
            try
            {
                Process.Start(new ProcessStartInfo { FileName = url, UseShellExecute = true });
            }
            catch (Exception ex)
            {
                _hint.Text = "无法打开链接：" + ex.Message;
            }
        }

        private UIElement BuildCards()
        {
            var grid = new Grid();
            grid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            grid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(12) });
            grid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });

            var service = new StackPanel();
            var headline = new StackPanel { Orientation = Orientation.Horizontal };
            headline.Children.Add(_serviceLight);
            headline.Children.Add(_serviceText);
            service.Children.Add(headline);
            service.Children.Add(Caption("监听地址"));
            service.Children.Add(_addressText);
            service.Children.Add(_tokenText);
            service.Children.Add(_versionText);
            service.Children.Add(Caption("当前工程"));
            service.Children.Add(_projectText);
            service.Children.Add(Caption("请求统计"));
            service.Children.Add(_countersText);

            var agent = new StackPanel();
            var agentHeadline = new StackPanel { Orientation = Orientation.Horizontal };
            agentHeadline.Children.Add(_agentLight);
            agentHeadline.Children.Add(_agentText);
            agent.Children.Add(agentHeadline);
            agent.Children.Add(Caption("最近通信"));
            agent.Children.Add(_agentSeenText);

            grid.Children.Add(Card(service));
            var agentCard = Card(agent);
            Grid.SetColumn(agentCard, 2);
            grid.Children.Add(agentCard);
            return grid;
        }

        private static TextBlock Caption(string text)
        {
            return new TextBlock
            {
                Text = text,
                FontSize = 11,
                Foreground = new SolidColorBrush(Color.FromRgb(130, 130, 130)),
                Margin = new Thickness(0, 8, 0, 2),
            };
        }

        private static Border Card(UIElement content)
        {
            return new Border
            {
                Background = Brushes.White,
                BorderBrush = new SolidColorBrush(Color.FromRgb(220, 223, 228)),
                BorderThickness = new Thickness(1),
                CornerRadius = new CornerRadius(8),
                Padding = new Thickness(14, 12, 14, 12),
                Child = content,
            };
        }

        private static GridViewColumn Column(string header, double width, string path)
        {
            return new GridViewColumn
            {
                Header = header,
                Width = width,
                DisplayMemberBinding = new System.Windows.Data.Binding(path),
            };
        }

        private static Button Button(string text, RoutedEventHandler click)
        {
            var button = new Button
            {
                Content = text,
                Padding = new Thickness(12, 5, 12, 5),
                Margin = new Thickness(6, 0, 0, 0),
                MinWidth = 96,
            };
            button.Click += click;
            return button;
        }

        // ------------------------------------------------------------------ refresh ----------
        private void RefreshAll()
        {
            RefreshServiceCard();
            RefreshAgentCard();
            RefreshActivity();
            RefreshLogs();
            RefreshBanner();
        }

        private void RefreshServiceCard()
        {
            var listening = _server is { IsListening: true };
            _serviceLight.Fill = listening ? OnlineBrush : OfflineBrush;
            _serviceText.Text = listening ? "桥接服务在线" : "桥接服务未运行";
            _serviceText.Foreground = InkBrush;
            _addressText.Text = _server != null ? _server.BaseUrl : "—";
            _tokenText.Text = _server == null ? "Token：未知" : (_server.TokenRequired ? "Token：已启用（X-Bridge-Token）" : "Token：未启用");
            _versionText.Text = "ArcGIS Pro " + _proVersion;
            string? path = null;
            try
            {
                path = _projectPath();
            }
            catch (Exception)
            {
                path = null;
            }
            _projectText.Text = string.IsNullOrWhiteSpace(path) ? "（未打开工程）" : path;
            if (_server != null)
            {
                var telemetry = _server.Telemetry;
                var total = telemetry.Total;
                var failed = telemetry.Failed;
                _countersText.Text = string.Format(CultureInfo.InvariantCulture, "总计 {0} · 成功 {1} · 失败 {2}",
                                                   total, total - failed, failed);
            }
            else
            {
                _countersText.Text = "总计 0 · 成功 0 · 失败 0";
            }
            _hint.Text = string.IsNullOrWhiteSpace(_startError)
                ? @"日志同时写入 %LOCALAPPDATA%\GeoCartoBridge\bridge.log"
                : _startError;
        }

        private void RefreshAgentCard()
        {
            var connected = _server != null && _server.Telemetry.AgentConnected;
            _agentLight.Fill = connected ? OnlineBrush : WaitingBrush;
            if (connected)
            {
                var name = _server!.Telemetry.AgentName;
                _agentText.Text = "已连接 Agent：" + (string.IsNullOrWhiteSpace(name) ? "未知客户端" : name);
                _agentText.Foreground = InkBrush;
                var seen = _server.Telemetry.LastAgentSeen;
                _agentSeenText.Text = string.IsNullOrWhiteSpace(seen) ? "最近通信：—" : "最近通信：" + seen;
            }
            else
            {
                _agentText.Text = "等待 Agent 接入…";
                _agentText.Foreground = new SolidColorBrush(Color.FromRgb(110, 110, 110));
                var seen = _server?.Telemetry.LastAgentSeen;
                _agentSeenText.Text = string.IsNullOrWhiteSpace(seen)
                    ? "把 MCP / HTTP 客户端指向左侧监听地址即可接入"
                    : "上次通信：" + seen;
            }
        }

        private void RefreshActivity()
        {
            var activity = _server?.Telemetry.CurrentActivity;
            if (activity != null)
            {
                _progress.Visibility = Visibility.Visible;
                _progress.IsIndeterminate = true;
                var agent = string.IsNullOrWhiteSpace(activity.AgentName) ? "未知客户端" : activity.AgentName;
                _taskText.Foreground = new SolidColorBrush(Color.FromRgb(20, 90, 170));
                _taskText.Text = string.Format(CultureInfo.InvariantCulture, "⏳ 正在执行：{0}\n{1} {2} · Agent：{3} · 开始于 {4}",
                                               activity.StepDesc, activity.Method, activity.Path, agent, activity.StartedAt);
                return;
            }
            _progress.IsIndeterminate = false;
            var recent = _server != null ? _server.Telemetry.Recent(1) : Array.Empty<BridgeTelemetry.RequestRecord>();
            if (recent.Count == 0)
            {
                _progress.Visibility = Visibility.Collapsed;
                _taskText.Foreground = InkBrush;
                _taskText.Text = "空闲中，等待下一条请求…";
                return;
            }
            var last = recent[0];
            _progress.Visibility = Visibility.Visible;
            _progress.Value = last.Ok ? 100.0 : 0.0;
            _taskText.Foreground = last.Ok ? InkBrush : FailureBrush;
            _taskText.Text = string.Format(CultureInfo.InvariantCulture, "最近一步：{0} · {1} {2} · {3} · {4} ms",
                                           last.StepDesc, last.Method, last.Path,
                                           last.Ok ? "成功" : (last.ErrorCode ?? "失败"),
                                           Math.Round(last.ElapsedMs, 1));
        }

        private void RefreshLogs()
        {
            if (_server == null)
            {
                return;
            }
            var records = _server.Telemetry.Recent(BridgeTelemetry.Capacity);
            var total = _server.Telemetry.Total;
            if (total == _lastLogTotal && records.Count == _lastLogCount)
            {
                return;
            }
            _lastLogTotal = total;
            _lastLogCount = records.Count;
            _entries.Clear();
            foreach (var record in records)
            {
                _entries.Add(new LogEntry(record));
            }
            if (_entries.Count > 0)
            {
                _logView.ScrollIntoView(_entries[_entries.Count - 1]);
            }
        }

        private void RefreshBanner()
        {
            var recent = _server != null ? _server.Telemetry.Recent(1) : Array.Empty<BridgeTelemetry.RequestRecord>();
            if (recent.Count == 0)
            {
                _banner.Visibility = Visibility.Collapsed;
                return;
            }
            var last = recent[0];
            var failed = !last.Ok;
            if (!failed && string.IsNullOrWhiteSpace(last.Diagnostic))
            {
                _banner.Visibility = Visibility.Collapsed;
                return;
            }
            _banner.Background = new SolidColorBrush(failed ? Color.FromRgb(253, 235, 234) : Color.FromRgb(255, 244, 229));
            _banner.BorderBrush = new SolidColorBrush(failed ? Color.FromRgb(200, 60, 50) : Color.FromRgb(214, 120, 20));
            var title = failed ? "⚠ 故障诊断（最近一次请求失败）" : "⚠ 装配告警（最近一次请求有 warnings）";
            var reason = string.IsNullOrWhiteSpace(last.Diagnostic) ? last.Summary : last.Diagnostic;
            var tag = failed ? (last.ErrorCode ?? "错误") : "告警";
            _bannerText.Text = string.Format(CultureInfo.InvariantCulture,
                "{0}\n出错步骤：{1}（{2} {3} → {4} {5}）\n具体原因与排查建议：{6}",
                title, last.StepDesc, last.Method, last.Path, last.Status,
                tag, reason);
            _bannerText.Foreground = new SolidColorBrush(failed ? Color.FromRgb(120, 20, 20) : Color.FromRgb(120, 60, 0));
            _banner.Visibility = Visibility.Visible;
        }

        private void OnTelemetryUpdated(object? sender, EventArgs e)
        {
            if (!Dispatcher.CheckAccess())
            {
                Dispatcher.BeginInvoke(new Action(RefreshAll), DispatcherPriority.Background);
                return;
            }
            RefreshAll();
        }

        // ------------------------------------------------------------------ buttons ----------
        private void OpenLogFolder()
        {
            var folder = _server != null
                ? Path.GetDirectoryName(_server.TelemetryLogPath)
                : Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                               BridgeOptions.SessionFolderName);
            try
            {
                Directory.CreateDirectory(folder!);
                Process.Start(new ProcessStartInfo { FileName = folder!, UseShellExecute = true });
            }
            catch (Exception ex)
            {
                _hint.Text = "日志目录无法打开：" + ex.Message;
            }
        }

        private void CopyAddress()
        {
            if (_server == null)
            {
                _hint.Text = "桥接服务未运行，没有可复制的地址。";
                return;
            }
            try
            {
                Clipboard.SetText(_server.BaseUrl);
                _hint.Text = "已复制 " + _server.BaseUrl;
            }
            catch (Exception ex)
            {
                _hint.Text = "复制失败：" + ex.Message;
            }
        }

        /// <summary>
        /// Copy a ready-to-paste MCP client configuration.  The Python path is derived from the Pro
        /// installation running this Add-In; a configured token is only ever written as a placeholder.
        /// </summary>
        private void CopyMcpConfig()
        {
            if (_server == null)
            {
                _hint.Text = "桥接服务未运行，无法生成 MCP 配置。";
                return;
            }
            try
            {
                Clipboard.SetText(BuildMcpConfigJson(_server.Port, _server.TokenRequired));
                _hint.Text = "已复制 MCP 配置：可直接粘贴到 Cursor / Claude Code / Codex / Trae / Cherry Studio "
                             + "的 mcpServers（如含 <REPO_PATH> 请替换为本机仓库路径）。";
            }
            catch (Exception ex)
            {
                _hint.Text = "复制 MCP 配置失败：" + ex.Message;
            }
        }

        /// <summary>The standard mcpServers JSON for this bridge; never embeds the real token.</summary>
        internal static string BuildMcpConfigJson(int port, bool tokenRequired)
        {
            var environment = new Dictionary<string, string?>
            {
                [BridgeContract.PortVariable] = port.ToString(CultureInfo.InvariantCulture),
            };
            if (tokenRequired)
            {
                environment[BridgeContract.TokenVariable] = "<YOUR_GEOCARTO_BRIDGE_TOKEN>";
            }
            var config = new Dictionary<string, object?>
            {
                ["mcpServers"] = new Dictionary<string, object?>
                {
                    ["geocarto-pro"] = new Dictionary<string, object?>
                    {
                        ["command"] = PythonExecutablePath(),
                        ["args"] = new[] { Path.Combine(RepositoryRoot(), "scripts", "mcp_server.py") },
                        ["env"] = environment,
                    },
                },
            };
            return JsonSerializer.Serialize(config, new JsonSerializerOptions
            {
                WriteIndented = true,
                Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping,
            });
        }

        /// <summary>bin\Python\envs\arcgispro-py3\python.exe of the Pro instance hosting this Add-In.</summary>
        internal static string PythonExecutablePath()
        {
            var executable = Process.GetCurrentProcess().MainModule?.FileName;
            if (!string.IsNullOrEmpty(executable))
            {
                var bin = Path.GetDirectoryName(executable);
                var pro = string.IsNullOrEmpty(bin) ? null : Path.GetDirectoryName(bin);
                if (!string.IsNullOrEmpty(pro))
                {
                    var candidate = Path.Combine(pro!, "bin", "Python", "envs", "arcgispro-py3", "python.exe");
                    if (File.Exists(candidate))
                    {
                        return candidate;
                    }
                }
            }
            return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles),
                                "ArcGIS", "Pro", "bin", "Python", "envs", "arcgispro-py3", "python.exe");
        }

        /// <summary>Repository root when discoverable, else the documented &lt;REPO_PATH&gt; placeholder.</summary>
        internal static string RepositoryRoot()
        {
            var configured = Environment.GetEnvironmentVariable("GEOCARTO_REPO_ROOT");
            if (!string.IsNullOrWhiteSpace(configured)
                && File.Exists(Path.Combine(configured!.Trim(), "scripts", "mcp_server.py")))
            {
                return configured!.Trim();
            }
            var current = Environment.CurrentDirectory;
            if (File.Exists(Path.Combine(current, "scripts", "mcp_server.py")))
            {
                return current;
            }
            return "<REPO_PATH>";
        }

        private void ClearEntries()
        {
            _server?.Telemetry.ClearEntries();
            _entries.Clear();
            RefreshAll();
        }

        private void OnClosed(object? sender, EventArgs e)
        {
            _timer.Stop();
            if (_server != null)
            {
                _server.Telemetry.Updated -= OnTelemetryUpdated;
            }
            _current = null;
        }

        /// <summary>One row of the log table (plain strings, bound by the GridView).</summary>
        public sealed class LogEntry
        {
            public LogEntry(BridgeTelemetry.RequestRecord record)
            {
                Timestamp = record.Timestamp;
                Agent = string.IsNullOrWhiteSpace(record.AgentName) ? "—" : record.AgentName!;
                Step = record.StepDesc;
                Status = record.Status.ToString(CultureInfo.InvariantCulture);
                Elapsed = Math.Round(record.ElapsedMs, 1).ToString(CultureInfo.InvariantCulture);
                Detail = !string.IsNullOrWhiteSpace(record.Diagnostic)
                    ? record.Diagnostic!
                    : (string.IsNullOrWhiteSpace(record.Summary)
                        ? (record.Ok ? "ok" : record.ErrorCode ?? "error")
                        : record.Summary);
                Failed = !record.Ok;
            }

            public string Timestamp { get; }
            public string Agent { get; }
            public string Step { get; }
            public string Status { get; }
            public string Elapsed { get; }
            public string Detail { get; }

            /// <summary>true for a request that returned an error envelope.</summary>
            public bool Failed { get; }
        }
    }
}
