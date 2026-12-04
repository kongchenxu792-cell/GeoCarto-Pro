using System;
using System.IO;
using System.Net;
using System.Net.Sockets;

namespace GeoCartoBridge
{
    /// <summary>
    /// Run-time settings of the bridge: the loopback port and the optional shared token, both read
    /// from environment variables.  A bad port value falls back to the default (Pro must start, no
    /// matter what); the token is only ever kept in memory as bytes.
    /// </summary>
    public sealed class BridgeOptions
    {
        public const string SessionFolderName = "GeoCartoBridge";
        public const string SessionFileName = "session.json";
        public const string LogFileName = "bridge.log";

        public int Port { get; init; } = BridgeContract.DefaultPort;

        /// <summary>UTF-8 bytes of the shared token, or null when authentication is off.</summary>
        public byte[]? Token { get; init; }

        /// <summary>%LOCALAPPDATA%\GeoCartoBridge: session file and log.</summary>
        public string StateDirectory { get; init; } = DefaultStateDirectory();

        /// <summary>Set when GEOCARTO_BRIDGE_PORT could not be used (never contains the token).</summary>
        public string? Warning { get; init; }

        public bool TokenRequired => Token != null && Token.Length > 0;

        public string SessionFilePath => Path.Combine(StateDirectory, SessionFileName);

        public string LogFilePath => Path.Combine(StateDirectory, LogFileName);

        public string UrlFor(int port)
        {
            return "http://" + BridgeContract.LoopbackHost + ":" + port + "/";
        }

        public static BridgeOptions FromEnvironment(Func<string, string?>? getVariable = null, string? localAppData = null)
        {
            getVariable ??= Environment.GetEnvironmentVariable;
            string? warning = null;
            var port = BridgeContract.DefaultPort;
            var portText = getVariable(BridgeContract.PortVariable);
            if (!string.IsNullOrWhiteSpace(portText))
            {
                if (!int.TryParse(portText.Trim(), out var parsed) || parsed < 1 || parsed > 65535)
                {
                    warning = BridgeContract.PortVariable + "=" + portText.Trim()
                              + " is not a port number; using " + BridgeContract.DefaultPort + ".";
                }
                else
                {
                    port = parsed;
                }
            }
            var tokenText = getVariable(BridgeContract.TokenVariable);
            var token = string.IsNullOrEmpty(tokenText) ? null : System.Text.Encoding.UTF8.GetBytes(tokenText);
            return new BridgeOptions
            {
                Port = port,
                Token = token,
                StateDirectory = localAppData != null
                    ? Path.Combine(localAppData, SessionFolderName)
                    : DefaultStateDirectory(),
                Warning = warning,
            };
        }

        /// <summary>A free loopback port handed out by the OS (used by the self-check host).</summary>
        public static int FindFreePort()
        {
            var listener = new TcpListener(IPAddress.Loopback, 0);
            try
            {
                listener.Start();
                return ((IPEndPoint)listener.LocalEndpoint).Port;
            }
            finally
            {
                listener.Stop();
            }
        }

        private static string DefaultStateDirectory()
        {
            var local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            return Path.Combine(string.IsNullOrEmpty(local) ? Path.GetTempPath() : local, SessionFolderName);
        }
    }

    /// <summary>Small append-only log next to the session file; logging never throws.</summary>
    public static class BridgeLog
    {
        public const string InfoLevel = "INFO";
        public const string ErrorLevel = "ERROR";

        /// <summary>Log to the default per-user location (%LOCALAPPDATA%\GeoCartoBridgeridge.log).</summary>
        public static void Info(string message)
        {
            Write(new BridgeOptions().LogFilePath, InfoLevel, message, null);
        }

        public static void Error(string message, Exception? exception)
        {
            Write(new BridgeOptions().LogFilePath, ErrorLevel, message, exception);
        }

        /// <summary>Append one line to <paramref name="logFilePath"/>; any failure is silently ignored.</summary>
        public static void Write(string logFilePath, string level, string message, Exception? exception)
        {
            try
            {
                Directory.CreateDirectory(Path.GetDirectoryName(logFilePath)!);
                var text = DateTime.UtcNow.ToString("yyyy-MM-dd HH:mm:ss.fff 'UTC'") + " [" + level + "] " + message;
                if (exception != null)
                {
                    text += " :: " + exception.GetType().Name + ": " + exception.Message;
                }
                File.AppendAllText(logFilePath, text + Environment.NewLine);
            }
            catch
            {
                // The log is diagnostics only: a locked or read-only profile must never break Pro.
            }
        }
    }
}
