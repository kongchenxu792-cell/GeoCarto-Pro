using System;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using System.Text;

namespace GeoCartoBridge
{
    /// <summary>
    /// Thread-safe request telemetry of the bridge: the last <see cref="Capacity"/> requests in a ring
    /// buffer, the running totals, the request that is executing right now (for the live console), the
    /// agent identity seen on the wire, an append-only line in the bridge log and an
    /// <see cref="Updated"/> event the console window subscribes to.
    ///
    /// Every free-text field (summary, step, agent name, diagnostic) is redacted: the authentication
    /// token and the raw request headers are never part of a record.
    /// </summary>
    public sealed class BridgeTelemetry
    {
        public const int Capacity = 200;
        public const int RecentLogCount = 20;
        public const int AgentConnectedSeconds = 300;
        public const int AgentNameLength = 80;
        public const int StepDescLength = 160;
        private const int SummaryLength = 180;
        private const int DiagnosticLength = 320;
        private const string TimeFormat = "yyyy-MM-dd HH:mm:ss.fff";

        private readonly Queue<RequestRecord> _records = new(Capacity + 1);
        private readonly object _gate = new();
        private readonly string? _logFilePath;
        private readonly byte[]? _token;
        private long _total;
        private long _failed;
        private ActivityRecord? _activity;
        private DateTime? _lastSeenUtc;
        private string? _agentName;

        public BridgeTelemetry(string? logFilePath = null, byte[]? token = null)
        {
            _logFilePath = string.IsNullOrWhiteSpace(logFilePath) ? null : logFilePath;
            _token = token is { Length: > 0 } ? token : null;
        }

        /// <summary>One finished request; immutable and JSON-ready.</summary>
        public sealed class RequestRecord
        {
            public RequestRecord(string timestamp, string method, string path, int status, double elapsedMs,
                                 bool ok, string? errorCode, string summary, string stepDesc,
                                 string? agentName, string? diagnostic)
            {
                Timestamp = timestamp;
                Method = method;
                Path = path;
                Status = status;
                ElapsedMs = elapsedMs;
                Ok = ok;
                ErrorCode = errorCode;
                Summary = summary;
                StepDesc = stepDesc;
                AgentName = agentName;
                Diagnostic = diagnostic;
            }

            public string Timestamp { get; }
            public string Method { get; }
            public string Path { get; }
            public int Status { get; }
            public double ElapsedMs { get; }
            public bool Ok { get; }
            public string? ErrorCode { get; }
            public string Summary { get; }
            public string StepDesc { get; }
            public string? AgentName { get; }
            public string? Diagnostic { get; }

            public Dictionary<string, object?> ToDictionary()
            {
                return new Dictionary<string, object?>
                {
                    ["timestamp"] = Timestamp,
                    ["method"] = Method,
                    ["path"] = Path,
                    ["status"] = Status,
                    ["elapsed_ms"] = Math.Round(ElapsedMs, 3),
                    ["ok"] = Ok,
                    ["error_code"] = ErrorCode,
                    ["summary"] = Summary,
                    ["step_desc"] = StepDesc,
                    ["agent_name"] = AgentName,
                    ["diagnostic"] = Diagnostic,
                };
            }
        }

        /// <summary>The request executing right now, as shown by the live console.</summary>
        public sealed class ActivityRecord
        {
            public ActivityRecord(string method, string path, string stepDesc, string? agentName,
                                  string startedAt, DateTime startedUtc)
            {
                Method = method;
                Path = path;
                StepDesc = stepDesc;
                AgentName = agentName;
                StartedAt = startedAt;
                StartedUtc = startedUtc;
            }

            public string Method { get; }
            public string Path { get; }
            public string StepDesc { get; }
            public string? AgentName { get; }
            public string StartedAt { get; }
            public DateTime StartedUtc { get; }

            public Dictionary<string, object?> ToDictionary()
            {
                return new Dictionary<string, object?>
                {
                    ["method"] = Method,
                    ["path"] = Path,
                    ["step_desc"] = StepDesc,
                    ["agent_name"] = AgentName,
                    ["started_at"] = StartedAt,
                };
            }
        }

        /// <summary>Raised after every recorded request and every activity change (request thread).</summary>
        public event EventHandler? Updated;

        public long Total
        {
            get { lock (_gate) { return _total; } }
        }

        public long Failed
        {
            get { lock (_gate) { return _failed; } }
        }

        /// <summary>true when any client talked to the bridge within the last five minutes.</summary>
        public bool AgentConnected
        {
            get { lock (_gate) { return Connected(DateTime.UtcNow); } }
        }

        /// <summary>Name last announced through X-Agent-Name, or null.</summary>
        public string? AgentName
        {
            get { lock (_gate) { return _agentName; } }
        }

        /// <summary>ISO-like local time of the last request of any client, or null.</summary>
        public string? LastAgentSeen
        {
            get { lock (_gate) { return _lastSeenUtc.HasValue ? _lastSeenUtc.Value.ToLocalTime().ToString(TimeFormat) : null; } }
        }

        /// <summary>The executing request, or null while the bridge is idle.</summary>
        public ActivityRecord? CurrentActivity
        {
            get { lock (_gate) { return _activity; } }
        }

        /// <summary>
        /// Mark a request as executing before it is routed: refreshes the console immediately.  The step
        /// description falls back to the built-in Chinese name of the endpoint.
        ///
        /// The monitoring endpoints (<c>/status</c>, <c>/health</c>) still refresh the agent identity and
        /// the last-seen time but do not become the "current activity": otherwise a status poll would
        /// always report itself as the running job.  Returns true when this request owns the activity
        /// slot (and must therefore clear it in <see cref="EndActivity"/>).
        /// </summary>
        public bool BeginActivity(string method, string path, string? stepDesc, string? agentName)
        {
            try
            {
                var now = DateTime.UtcNow;
                var normalizedPath = NormalizePath(path);
                var cleanAgent = Clean(agentName, AgentNameLength);
                var step = Clean(stepDesc, StepDescLength) ?? DefaultStepDesc(normalizedPath);
                var monitoring = normalizedPath == "/status" || normalizedPath == "/health";
                var owns = false;
                lock (_gate)
                {
                    _lastSeenUtc = now;
                    if (cleanAgent != null)
                    {
                        _agentName = cleanAgent;
                    }
                    if (!monitoring)
                    {
                        _activity = new ActivityRecord(
                            string.IsNullOrWhiteSpace(method) ? "GET" : method.Trim().ToUpperInvariant(),
                            normalizedPath, step, cleanAgent, now.ToLocalTime().ToString(TimeFormat), now);
                        owns = true;
                    }
                }
                RaiseUpdated();
                return owns;
            }
            catch (Exception)
            {
                // Telemetry must never break the request pipeline.
                return false;
            }
        }

        /// <summary>Clear the executing request (called in the request's finally block).</summary>
        public void EndActivity(bool ownsActivity = true)
        {
            if (!ownsActivity)
            {
                return;
            }
            lock (_gate)
            {
                _activity = null;
            }
            RaiseUpdated();
        }

        /// <summary>The step description of a request: the caller's text, else the endpoint's Chinese name.</summary>
        public static string ResolveStep(string? stepDesc, string path)
        {
            return Clean(stepDesc, StepDescLength) ?? DefaultStepDesc(NormalizePath(path));
        }

        /// <summary>The built-in Chinese step name of every bridge endpoint.</summary>
        public static string DefaultStepDesc(string path)
        {
            switch (NormalizePath(path))
            {
                case "/health": return "检查桥接服务健康状态";
                case "/status": return "读取 Pro 工程与实时遥测状态";
                case "/project/ensure": return "准备或打开 ArcGIS Pro 工程";
                case "/map/create": return "创建地图并在 Pro 中打开视图";
                case "/map/add_layer": return "向地图添加数据图层";
                case "/layout/create": return "创建学术布局";
                case "/layout/export": return "导出出版级地图（PNG/PDF）";
                case "/project/save": return "保存 ArcGIS Pro 工程";
                case "/arcpy/run": return "执行白名单地理处理工具";
                case "/layer/style": return "渲染图层学术符号";
                case "/layout/assemble_academic": return "装配学术版面（图廓/经纬网/图例/比例尺）";
                case "/layout/save_template": return "保存 .pagx 学术布局模板";
                case "/layout/assemble_multipanel": return "装配多图框学术组合版面（三联/双联/多期网格）";
                case "/layout/tweak_element": return "微调布局元素（平移/尺寸/文本/显隐/原地样式）";
                case "/layout/inspect": return "透视已有布局元素与样式";
                case "/layout/batch_tweak": return "单事务批量微调布局元素";
                case "/layout/add_picture": return "插入布局图片（剖面图/统计图嵌板）";
                case "/": return "处理桥接请求";
                default: return "处理请求 " + NormalizePath(path);
            }
        }

        /// <summary>Chinese troubleshooting hint for a protocol error code (null for success).</summary>
        public static string? Diagnose(string? errorCode, string? message)
        {
            if (string.IsNullOrWhiteSpace(errorCode))
            {
                return null;
            }
            string hint;
            switch (errorCode!.Trim().ToUpperInvariant())
            {
                case BridgeContract.Codes.NoOpenProject:
                    hint = "ArcGIS Pro 当前没有打开的工程。请先在 Pro 中新建/打开 .aprx，或调用 /project/ensure 传入 aprx_path 或 create_if_missing=true。";
                    break;
                case BridgeContract.Codes.MapNotFound:
                    hint = "找不到指定地图。请先调用 /map/create 创建地图，并核对 map_name 与 Pro 工程中的地图名称完全一致。";
                    break;
                case BridgeContract.Codes.LayerNotFound:
                    hint = "找不到指定图层。请先调用 /map/add_layer 添加数据，并核对 layer_name 是否为该地图图层列表中的名称（区分大小写）。";
                    break;
                case BridgeContract.Codes.LayoutNotFound:
                    hint = "找不到指定布局。请先调用 /layout/create 创建布局，并核对 layout_name。";
                    break;
                case BridgeContract.Codes.ElementNotFound:
                    hint = "找不到指定布局元素。请先调用 /layout/assemble_academic 或 /layout/assemble_multipanel 装配版面，并核对 element_name（如 title / legend / scalebar / north_arrow / locator_frame）；错误信息会列出布局中的可用元素。";
                    break;
                case BridgeContract.Codes.AuthFailed:
                    hint = "鉴权失败。请求头 X-Bridge-Token 与服务端环境变量 GEOCARTO_BRIDGE_TOKEN 不一致或缺失，请同步后重试。";
                    break;
                case BridgeContract.Codes.StyleFailed:
                    hint = "图层学术符号渲染失败。请确认图层类型与 style_kind 匹配（栅格用 raster_*，要素用 polygon_outline），并检查断点、颜色与透明度参数。";
                    break;
                case BridgeContract.Codes.ExportFailed:
                    hint = "布局导出失败。请确认输出目录可写、layout_name 存在且 dpi > 0，并检查同名文件是否被占用。";
                    break;
                case BridgeContract.Codes.LayoutAssembleFailed:
                    hint = "学术版面装配失败。请确认布局与地图都存在，frame_rect 尺寸合法，并检查 ArcGIS 2D 样式库是否可用。";
                    break;
                case BridgeContract.Codes.PictureFailed:
                    hint = "布局图片插入失败。请确认 image_path 为本机存在的 PNG/JPG/BMP/TIFF，rect 宽高为正，且目标布局已创建。";
                    break;
                case BridgeContract.Codes.InvalidRequest:
                    hint = "请求参数不合法。请核对必填字段、取值范围与数据类型（如 frame_rect 的宽高必须为正）。";
                    break;
                case BridgeContract.Codes.InvalidJson:
                    hint = "请求体不是合法 JSON。请确认以 application/json 提交，并检查括号与引号是否闭合。";
                    break;
                case BridgeContract.Codes.MethodNotAllowed:
                    hint = "HTTP 方法不被该端点支持。GET 端点请用 GET，POST 端点请用 POST。";
                    break;
                case BridgeContract.Codes.NotFound:
                    hint = "端点不存在。请核对路径与版本（当前 Add-In 提供 12 个端点）。";
                    break;
                case BridgeContract.Codes.UnsupportedAction:
                    hint = "地理处理动作不在白名单中。可用动作：clip、project、build_pyramids、calculate_statistics。";
                    break;
                case BridgeContract.Codes.LayerCreateFailed:
                    hint = "图层创建失败。请确认数据路径存在、格式受 ArcGIS Pro 支持，且坐标系可识别。";
                    break;
                case BridgeContract.Codes.GpFailed:
                    hint = "地理处理工具执行失败。请检查输入数据路径、字段名与工具参数。";
                    break;
                case BridgeContract.Codes.ProjectFailed:
                    hint = "工程操作失败。请确认 .aprx 路径可访问、未被其他进程占用。";
                    break;
                default:
                    hint = "桥接服务内部错误。请查看 %LOCALAPPDATA%\\GeoCartoBridge\\bridge.log 的完整堆栈，并重启 Pro 后重试。";
                    break;
            }
            var detail = Clean(message, 200);
            return "排查建议：" + hint + (detail == null ? string.Empty : "（服务端信息：" + detail + "）");
        }

        /// <summary>Diagnostic for a response that carries non-empty warnings.</summary>
        public static string? DiagnoseWarnings(IEnumerable<string>? warnings)
        {
            var items = warnings?.Where(w => !string.IsNullOrWhiteSpace(w)).ToList();
            if (items == null || items.Count == 0)
            {
                return null;
            }
            var shown = string.Join("；", items.Take(2));
            if (items.Count > 2)
            {
                shown += "；等共 " + items.Count + " 项";
            }
            return Clean("装配完成但有 " + items.Count + " 项告警：" + shown
                         + "。请检查 ArcGIS 2D 样式库是否可用、中英文样式关键词是否匹配、模板元素是否齐全。",
                         DiagnosticLength);
        }

        /// <summary>
        /// Record one finished request, append its log line and notify the UI.  Never throws: telemetry
        /// must not be able to break the HTTP handler.
        /// </summary>
        public void Record(string method, string path, int status, double elapsedMs, bool ok,
                           string? errorCode, string? summary, string? stepDesc = null,
                           string? agentName = null, string? diagnostic = null)
        {
            RequestRecord record;
            try
            {
                var normalizedPath = NormalizePath(path);
                var cleanAgent = Clean(agentName, AgentNameLength);
                var cleanDiagnostic = Clean(diagnostic, DiagnosticLength);
                record = new RequestRecord(
                    DateTime.Now.ToString(TimeFormat),
                    string.IsNullOrWhiteSpace(method) ? "GET" : method.Trim().ToUpperInvariant(),
                    normalizedPath,
                    status,
                    Math.Max(0.0, elapsedMs),
                    ok,
                    ok ? null : Redact(errorCode, _token),
                    Redact(Summarise(summary), _token),
                    Redact(Clean(stepDesc, StepDescLength) ?? DefaultStepDesc(normalizedPath), _token) ?? string.Empty,
                    cleanAgent == null ? null : Redact(cleanAgent, _token),
                    cleanDiagnostic == null ? null : Redact(cleanDiagnostic, _token));
            }
            catch (Exception)
            {
                return;
            }
            lock (_gate)
            {
                _total++;
                if (!ok)
                {
                    _failed++;
                }
                _records.Enqueue(record);
                while (_records.Count > Capacity)
                {
                    _records.Dequeue();
                }
            }
            WriteLine(record);
            RaiseUpdated();
        }

        /// <summary>The newest records first, at most ``limit`` of them.</summary>
        public IReadOnlyList<RequestRecord> Recent(int limit)
        {
            if (limit <= 0)
            {
                return Array.Empty<RequestRecord>();
            }
            lock (_gate)
            {
                var count = Math.Min(limit, _records.Count);
                var all = new RequestRecord[_records.Count];
                _records.CopyTo(all, 0);
                var result = new RequestRecord[count];
                for (var index = 0; index < count; index++)
                {
                    result[index] = all[all.Length - 1 - index];           // newest first
                }
                return result;
            }
        }

        /// <summary>The telemetry block of ``GET /status`` (seven keys, original ones unchanged).</summary>
        public Dictionary<string, object?> Snapshot(int recent = RecentLogCount)
        {
            var logs = new List<Dictionary<string, object?>>();
            foreach (var record in Recent(recent))
            {
                logs.Add(record.ToDictionary());
            }
            long total, failed;
            bool connected;
            string? agentName, lastSeen;
            ActivityRecord? activity;
            lock (_gate)
            {
                total = _total;
                failed = _failed;
                connected = Connected(DateTime.UtcNow);
                agentName = _agentName;
                lastSeen = _lastSeenUtc.HasValue ? _lastSeenUtc.Value.ToLocalTime().ToString(TimeFormat) : null;
                activity = _activity;
            }
            return new Dictionary<string, object?>
            {
                ["requests_total"] = total,
                ["requests_failed"] = failed,
                ["recent_logs"] = logs,
                ["agent_connected"] = connected,
                ["agent_name"] = agentName,
                ["last_agent_seen"] = lastSeen,
                ["current_activity"] = activity?.ToDictionary(),
            };
        }

        /// <summary>Forget the in-memory records (the log file is kept); counters are untouched.</summary>
        public void ClearEntries()
        {
            lock (_gate)
            {
                _records.Clear();
            }
            RaiseUpdated();
        }

        /// <summary>Remove the token from free text; a null token changes nothing.</summary>
        public static string Redact(string? text, byte[]? token)
        {
            if (string.IsNullOrEmpty(text))
            {
                return string.Empty;
            }
            if (token is not { Length: > 0 })
            {
                return text!;
            }
            string secret;
            try
            {
                secret = Encoding.UTF8.GetString(token);
            }
            catch (Exception)
            {
                return text!;
            }
            return secret.Length == 0 ? text! : text!.Replace(secret, "***", StringComparison.Ordinal);
        }

        private bool Connected(DateTime now)
        {
            return _lastSeenUtc.HasValue
                   && (now - _lastSeenUtc.Value).TotalSeconds <= AgentConnectedSeconds;
        }

        /// <summary>Trim, drop control characters and cap the length; empty text becomes null.</summary>
        internal static string? Clean(string? text, int maxLength)
        {
            if (string.IsNullOrWhiteSpace(text))
            {
                return null;
            }
            var builder = new StringBuilder(Math.Min(text!.Length, maxLength));
            foreach (var character in text)
            {
                if (!char.IsControl(character))
                {
                    builder.Append(character);
                }
                if (builder.Length >= maxLength)
                {
                    break;
                }
            }
            var value = builder.ToString().Trim();
            return value.Length == 0 ? null : value;
        }

        internal static string NormalizePath(string? path)
        {
            var trimmed = (path ?? "/").Trim();
            while (trimmed.Length > 1 && trimmed.EndsWith('/'))
            {
                trimmed = trimmed.Substring(0, trimmed.Length - 1);
            }
            return trimmed.Length == 0 ? "/" : trimmed;
        }

        private static string Summarise(string? summary)
        {
            var text = (summary ?? string.Empty).Replace('\r', ' ').Replace('\n', ' ');
            return text.Length <= SummaryLength ? text : text.Substring(0, SummaryLength) + "...";
        }

        private void WriteLine(RequestRecord record)
        {
            if (_logFilePath == null)
            {
                return;
            }
            var line = string.Format(
                CultureInfo.InvariantCulture,
                "REQUEST {0} {1} -> {2} in {3:0.###} ms [{4}] agent={5} step={6}{7}{8}",
                record.Method, record.Path, record.Status, record.ElapsedMs,
                record.Ok ? "ok" : record.ErrorCode ?? "error",
                record.AgentName ?? "-",
                record.StepDesc,
                record.Summary.Length == 0 ? string.Empty : " ",
                record.Summary);
            BridgeLog.Write(_logFilePath, "REQUEST", line, null);
        }

        private void RaiseUpdated()
        {
            try
            {
                Updated?.Invoke(this, EventArgs.Empty);
            }
            catch (Exception)
            {
                // A subscriber (e.g. a closing window) must never break the request pipeline.
            }
        }
    }
}
