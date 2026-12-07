using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;

namespace GeoCartoBridge
{
    /// <summary>
    /// Loopback HTTP server that exposes the eleven bridge endpoints.  It owns routing, the optional
    /// token check, request-body parsing, the JSON envelope and the request telemetry; every ArcGIS
    /// Pro call is delegated to <see cref="IProOperationExecutor"/>.  Nothing in here can take Pro
    /// down: each request is handled on its own task, every exception becomes a 500 envelope and the
    /// accept loop survives listener errors.
    /// </summary>
    public sealed class HttpBridgeServer : IDisposable
    {
        private readonly IProOperationExecutor _executor;
        private readonly BridgeOptions _options;
        private readonly BridgeTelemetry _telemetry;
        private readonly object _gate = new();
        private HttpListener? _listener;
        private CancellationTokenSource? _cancellation;
        private Task? _loop;
        private long _requests;
        private bool _disposed;

        public HttpBridgeServer(IProOperationExecutor executor, BridgeOptions options,
                               BridgeTelemetry? telemetry = null)
        {
            _executor = executor ?? throw new ArgumentNullException(nameof(executor));
            _options = options ?? throw new ArgumentNullException(nameof(options));
            _telemetry = telemetry ?? new BridgeTelemetry(options.LogFilePath, options.Token);
        }

        /// <summary>Request telemetry (ring buffer, totals and the console window's event source).</summary>
        public BridgeTelemetry Telemetry => _telemetry;

        /// <summary>The append-only request log file of the bridge.</summary>
        public string TelemetryLogPath => _options.LogFilePath;

        /// <summary>true while the listener accepts requests.</summary>
        public bool IsListening
        {
            get
            {
                lock (_gate)
                {
                    return _listener is { IsListening: true };
                }
            }
        }

        /// <summary>The port actually bound (0 before <see cref="Start"/> or when the port was chosen by the OS).</summary>
        public int Port { get; private set; }

        /// <summary>Number of requests that reached the router (authenticated or not).</summary>
        public long RequestsServed => Interlocked.Read(ref _requests);

        /// <summary>Loopback base URL, e.g. http://127.0.0.1:18765/</summary>
        public string BaseUrl => _options.UrlFor(Port);

        /// <summary>true when every request must carry the shared token.</summary>
        public bool TokenRequired => _options.TokenRequired;

        /// <summary>UTC start time in ISO 8601, or null before <see cref="Start"/>.</summary>
        public string? StartedAt { get; private set; }

        /// <summary>The last start failure, or null.  Never contains the token.</summary>
        public string? LastError { get; private set; }

        /// <summary>
        /// Bind the loopback port and start serving.  Returns false (and logs the reason) when the
        /// port is taken or the listener cannot be created; it never throws into the caller.
        /// </summary>
        public bool Start()
        {
            lock (_gate)
            {
                if (_listener != null)
                {
                    return _listener.IsListening;
                }
                var wanted = _options.Port == 0 ? BridgeOptions.FindFreePort() : _options.Port;
                HttpListener? listener = null;
                try
                {
                    listener = new HttpListener();
                    listener.Prefixes.Add(_options.UrlFor(wanted));
                    try
                    {
                        listener.Start();
                    }
                    // Some Windows setups only grant non-elevated listeners the "localhost" name;
                    // it resolves to the same loopback interface, so fall back to it.
                    catch (HttpListenerException)
                    {
                        listener.Close();
                        listener = new HttpListener();
                        listener.Prefixes.Add("http://localhost:" + wanted + "/");
                        listener.Start();
                    }
                    Port = wanted;                       // HttpListener does not expose its bound endpoint
                    StartedAt = DateTime.UtcNow.ToString("yyyy-MM-dd'T'HH:mm:ss.fff'Z'");
                    LastError = null;
                    _cancellation = new CancellationTokenSource();
                    _listener = listener;
                    _loop = Task.Run(() => AcceptLoopAsync(listener, _cancellation.Token));
                }
                catch (Exception ex)
                {
                    listener?.Close();
                    _listener = null;
                    Port = 0;
                    LastError = "Could not listen on port " + wanted + ": " + ex.Message;
                    Log(BridgeLog.ErrorLevel, "bridge start failed", ex);
                    return false;
                }
            }
            WriteSessionFile();
            Log(BridgeLog.InfoLevel, "bridge listening on " + BaseUrl + " (token " + (_options.TokenRequired ? "required" : "disabled") + ")");
            return true;
        }

        /// <summary>Stop the listener and release the port; safe to call more than once.</summary>
        public void Stop()
        {
            HttpListener? listener;
            CancellationTokenSource? cancellation;
            Task? loop;
            lock (_gate)
            {
                listener = _listener;
                cancellation = _cancellation;
                loop = _loop;
                _listener = null;
                _cancellation = null;
                _loop = null;
            }
            if (listener == null)
            {
                return;
            }
            try
            {
                cancellation?.Cancel();
            }
            catch (ObjectDisposedException)
            {
            }
            try
            {
                listener.Stop();
                listener.Close();
            }
            catch (Exception ex)
            {
                Log(BridgeLog.ErrorLevel, "listener stop failed", ex);
            }
            try
            {
                loop?.Wait(TimeSpan.FromSeconds(3));
            }
            catch (Exception ex)
            {
                Log(BridgeLog.ErrorLevel, "bridge loop did not finish", ex);
            }
            DeleteSessionFile();
            Log(BridgeLog.InfoLevel, "bridge stopped");
        }

        public void Dispose()
        {
            lock (_gate)
            {
                if (_disposed)
                {
                    return;
                }
                _disposed = true;
            }
            Stop();
        }

        private void Log(string level, string message, Exception? exception = null)
        {
            BridgeLog.Write(_options.LogFilePath, level, message, exception);
        }

        // ------------------------------------------------------------------ accept loop ------
        private async Task AcceptLoopAsync(HttpListener listener, CancellationToken token)
        {
            while (!token.IsCancellationRequested)
            {
                HttpListenerContext context;
                try
                {
                    context = await listener.GetContextAsync().ConfigureAwait(false);
                }
                catch (Exception) when (token.IsCancellationRequested || !listener.IsListening)
                {
                    return;                                             // normal shutdown
                }
                catch (Exception ex)
                {
                    Log(BridgeLog.ErrorLevel, "accept failed; continuing", ex);   // keep serving
                    continue;
                }
                Interlocked.Increment(ref _requests);
                _ = Task.Run(() => HandleAsync(context), CancellationToken.None);
            }
        }

        private async Task HandleAsync(HttpListenerContext context)
        {
            var stopwatch = Stopwatch.StartNew();
            var status = 200;
            var ok = false;
            object? data = null;
            string? code = null;
            string? message = null;
            var method = "GET";
            var path = "/";
            string? stepDesc = null;
            string? agentName = null;
            var ownsActivity = false;
            try
            {
                var request = context.Request;
                method = request.HttpMethod.ToUpperInvariant();
                path = NormalizePath(request.Url?.AbsolutePath ?? "/");
                agentName = DecodeHeader(request, BridgeContract.AgentNameHeader);
                // The version is optional and informational only: decode it so a malformed value is
                // handled here too, but the telemetry schema keeps its documented set of keys.
                _ = DecodeHeader(request, BridgeContract.AgentVersionHeader);
                stepDesc = BridgeTelemetry.ResolveStep(DecodeHeader(request, BridgeContract.StepDescHeader), path);
                Authorize(request);
                ownsActivity = _telemetry.BeginActivity(method, path, stepDesc, agentName);   // live console refresh
                (status, data) = await RouteAsync(request).ConfigureAwait(false);
                ok = true;
            }
            catch (BridgeException ex)
            {
                status = ex.Status;
                code = ex.Code;
                message = ex.Message;
            }
            catch (Exception ex)
            {
                // An unexpected failure (including anything thrown by the Pro SDK) is reported, never
                // propagated: the listener thread must stay alive.
                status = 500;
                code = BridgeContract.Codes.InternalError;
                message = ex.Message;
                Log(BridgeLog.ErrorLevel, "request failed: " + context.Request.HttpMethod + " " + context.Request.RawUrl, ex);
            }
            var diagnostic = ok
                ? BridgeTelemetry.DiagnoseWarnings(WarningsOf(data))
                : BridgeTelemetry.Diagnose(code, message);
            _telemetry.EndActivity(ownsActivity);
            _telemetry.Record(method, path, status, stopwatch.Elapsed.TotalMilliseconds, ok, code,
                              ok ? "ok" : message, stepDesc, agentName, diagnostic);
            WriteEnvelope(context.Response, status, BridgeContract.Envelope(ok, data, code, message,
                                                                              stopwatch.Elapsed.TotalMilliseconds));
        }

        /// <summary>
        /// Decode an optional UTF-8 percent-encoded header.  A malformed escape sequence falls back to
        /// the raw value instead of crashing the request, and control characters are removed.
        /// </summary>
        internal static string? DecodeHeader(HttpListenerRequest request, string name)
        {
            var raw = request.Headers[name];
            if (string.IsNullOrWhiteSpace(raw))
            {
                return null;
            }
            string text;
            try
            {
                text = Uri.UnescapeDataString(raw.Trim());
            }
            catch (Exception)
            {
                text = raw.Trim();                       // malformed % escape: keep what the client sent
            }
            return BridgeTelemetry.Clean(text, name == BridgeContract.StepDescHeader
                ? BridgeTelemetry.StepDescLength
                : BridgeTelemetry.AgentNameLength);
        }

        /// <summary>The warnings of a response payload, or null when it has none.</summary>
        private static IEnumerable<string>? WarningsOf(object? data)
        {
            if (data is Dictionary<string, object?> payload
                && payload.TryGetValue("warnings", out var warnings)
                && warnings is IEnumerable<string> items)
            {
                return items;
            }
            return null;
        }

        private void Authorize(HttpListenerRequest request)
        {
            if (!_options.TokenRequired)
            {
                return;
            }
            var header = request.Headers[BridgeContract.TokenHeader];
            var provided = Encoding.UTF8.GetBytes(header ?? string.Empty);
            // Constant time whatever the length or the first differing byte.
            if (!CryptographicOperations.FixedTimeEquals(provided, _options.Token))
            {
                throw new BridgeException(401, BridgeContract.Codes.AuthFailed,
                                          "Invalid or missing " + BridgeContract.TokenHeader);
            }
        }

        /// <summary>Route one request to its executor method; returns the HTTP status and the data object.</summary>
        private async Task<(int Status, object Data)> RouteAsync(HttpListenerRequest request)
        {
            var path = NormalizePath(request.Url?.AbsolutePath ?? "/");
            var method = request.HttpMethod.ToUpperInvariant();
            if (method == "GET")
            {
                if (path == "/health")
                {
                    return (200, await _executor.HealthAsync().ConfigureAwait(false));
                }
                if (path == "/status")
                {
                    return (200, WithTelemetry(await _executor.StatusAsync().ConfigureAwait(false)));
                }
                if (IsPostEndpoint(path))
                {
                    throw new BridgeException(405, BridgeContract.Codes.MethodNotAllowed, "Use POST for " + path);
                }
                throw new BridgeException(404, BridgeContract.Codes.NotFound, "Unknown endpoint " + path);
            }
            if (method != "POST")
            {
                throw new BridgeException(405, BridgeContract.Codes.MethodNotAllowed,
                                          "Unsupported HTTP method " + method);
            }
            // Like the Python bridge, the body is parsed before the path is resolved.
            var body = ReadBody(request);
            if (path == "/project/ensure")
            {
                return (200, await _executor.EnsureProjectAsync(body).ConfigureAwait(false));
            }
            if (path == "/health" || path == "/status")
            {
                throw new BridgeException(405, BridgeContract.Codes.MethodNotAllowed, "Use GET for " + path);
            }
            if (!IsPostEndpoint(path))
            {
                throw new BridgeException(404, BridgeContract.Codes.NotFound, "Unknown endpoint " + path);
            }
            // The remaining endpoints all need an open project; the executor checks that on the
            // Pro thread and raises 409 NO_OPEN_PROJECT itself.
            object data = path switch
            {
                "/map/create" => await _executor.CreateMapAsync(body).ConfigureAwait(false),
                "/map/add_layer" => await _executor.AddLayerAsync(body).ConfigureAwait(false),
                "/layout/create" => await _executor.CreateLayoutAsync(body).ConfigureAwait(false),
                "/layout/export" => await _executor.ExportLayoutAsync(body).ConfigureAwait(false),
                "/project/save" => await _executor.SaveProjectAsync().ConfigureAwait(false),
                "/layer/style" => await _executor.StyleLayerAsync(body).ConfigureAwait(false),
                "/layout/assemble_academic" => await _executor.AssembleAcademicLayoutAsync(body).ConfigureAwait(false),
                "/layout/save_template" => await _executor.SaveLayoutTemplateAsync(body).ConfigureAwait(false),
                "/layout/assemble_multipanel" => await _executor.AssembleMultipanelLayoutAsync(body).ConfigureAwait(false),
                "/layout/tweak_element" => await _executor.TweakLayoutElementAsync(body).ConfigureAwait(false),
                "/layout/batch_tweak" => await _executor.BatchTweakLayoutAsync(body).ConfigureAwait(false),
                "/layout/inspect" => await _executor.InspectLayoutAsync(body).ConfigureAwait(false),
                "/layout/add_picture" => await _executor.AddLayoutPictureAsync(body).ConfigureAwait(false),
                _ => await _executor.RunArcpyAsync(body).ConfigureAwait(false),
            };
            return (200, data);
        }

        /// <summary>
        /// The executor's /status data plus requests_total, requests_failed and recent_logs.  The
        /// original fields are copied unchanged, so older clients keep working.
        /// </summary>
        private object WithTelemetry(object statusData)
        {
            if (statusData is not Dictionary<string, object?> data)
            {
                return statusData;
            }
            var merged = new Dictionary<string, object?>(data);
            foreach (var item in _telemetry.Snapshot())
            {
                merged[item.Key] = item.Value;
            }
            return merged;
        }

        internal static bool IsPostEndpoint(string path)
        {
            return Array.IndexOf(BridgeContract.PostEndpoints, path) >= 0;
        }

        internal static string NormalizePath(string rawPath)
        {
            var trimmed = rawPath.Trim();
            while (trimmed.Length > 1 && trimmed.EndsWith('/'))
            {
                trimmed = trimmed.Substring(0, trimmed.Length - 1);
            }
            return trimmed.Length == 0 ? "/" : trimmed;
        }

        /// <summary>Parse the JSON object body of a POST; an empty body is an empty object.</summary>
        internal static JsonElement ReadBody(HttpListenerRequest request)
        {
            string text;
            using (var reader = new StreamReader(request.InputStream, Encoding.UTF8))
            {
                text = reader.ReadToEnd();
            }
            if (string.IsNullOrWhiteSpace(text))
            {
                return default;                                        // ValueKind.Undefined == "no fields"
            }
            if (Encoding.UTF8.GetByteCount(text) > BridgeContract.MaxBodyBytes)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "Request body exceeds " + BridgeContract.MaxBodyBytes + " bytes");
            }
            JsonDocument document;
            try
            {
                document = JsonDocument.Parse(text);
            }
            catch (JsonException)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidJson, "Request body is not valid JSON");
            }
            if (document.RootElement.ValueKind != JsonValueKind.Object)
            {
                document.Dispose();
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest, "Request body must be a JSON object");
            }
            // Clone so the document can be disposed while the executor works on the element.
            var clone = document.RootElement.Clone();
            document.Dispose();
            return clone;
        }

        private void WriteEnvelope(HttpListenerResponse response, int status, Dictionary<string, object?> envelope)
        {
            try
            {
                var body = JsonSerializer.SerializeToUtf8Bytes(envelope, BridgeContract.Json);
                response.StatusCode = status;
                response.ContentType = "application/json; charset=utf-8";
                response.Headers[HttpResponseHeader.Connection] = "close";
                response.ContentLength64 = body.Length;
                response.OutputStream.Write(body, 0, body.Length);
                response.OutputStream.Close();
                response.Close();
            }
            catch (Exception ex)
            {
                // The client went away or the socket is gone: nothing sensible is left to do.
                Log(BridgeLog.ErrorLevel, "response could not be written", ex);
                try
                {
                    response.Abort();
                }
                catch (Exception abortFailure)
                {
                    Log(BridgeLog.ErrorLevel, "response could not be aborted", abortFailure);
                }
            }
        }

        // ------------------------------------------------------------------ session file ----
        /// <summary>
        /// Write the discovery file for clients: pid, port, api_version, started_at.  The token is
        /// deliberately not part of it; clients get it from their own environment.
        /// </summary>
        private void WriteSessionFile()
        {
            try
            {
                Directory.CreateDirectory(_options.StateDirectory);
                var payload = new Dictionary<string, object?>
                {
                    ["pid"] = Environment.ProcessId,
                    ["port"] = Port,
                    ["api_version"] = BridgeContract.ApiVersion,
                    ["started_at"] = StartedAt,
                };
                var path = _options.SessionFilePath;
                var temporary = path + ".tmp";
                File.WriteAllBytes(temporary, JsonSerializer.SerializeToUtf8Bytes(payload, BridgeContract.Json));
                File.Move(temporary, path, true);
            }
            catch (Exception ex)
            {
                Log(BridgeLog.ErrorLevel, "session file could not be written", ex);
            }
        }

        private void DeleteSessionFile()
        {
            try
            {
                var path = _options.SessionFilePath;
                if (File.Exists(path))
                {
                    File.Delete(path);
                }
            }
            catch (Exception ex)
            {
                Log(BridgeLog.ErrorLevel, "session file could not be removed", ex);
            }
        }
    }
}
