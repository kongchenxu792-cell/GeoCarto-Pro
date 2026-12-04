using System;
using System.Text;
using ArcGIS.Desktop.Core;
using ArcGIS.Desktop.Framework.Contracts;

namespace GeoCartoBridge
{
    /// <summary>
    /// Add-In module loaded with ArcGIS Pro.  It starts the loopback HTTP server in the background
    /// and stops it when the Add-In is unloaded.  Start-up problems (port in use, socket errors)
    /// are logged and reported through the status button; they never prevent Pro from starting.
    /// </summary>
    internal sealed class GeoCartoModule : Module
    {
        private static readonly object Gate = new();
        private static HttpBridgeServer? _server;
        private static string? _startError;

        /// <summary>Starts the bridge; returns the base result so Pro keeps its default module handling.</summary>
        protected override bool Initialize()
        {
            lock (Gate)
            {
                if (_server != null)
                {
                    return base.Initialize();
                }
                try
                {
                    var options = BridgeOptions.FromEnvironment();
                    if (options.Warning != null)
                    {
                        BridgeLog.Error(options.Warning, null);
                    }
                    var server = new HttpBridgeServer(new ProOperations(), options);
                    if (server.Start())
                    {
                        _server = server;
                        _startError = null;
                    }
                    else
                    {
                        _startError = server.LastError ?? "The loopback listener could not be started.";
                    }
                }
                catch (Exception ex)
                {
                    _startError = "GeoCarto HTTP Bridge could not start: " + ex.Message;
                    BridgeLog.Error("module initialize failed", ex);
                }
            }
            return base.Initialize();
        }

        protected override void Uninitialize()
        {
            lock (Gate)
            {
                try
                {
                    _server?.Dispose();
                }
                catch (Exception ex)
                {
                    BridgeLog.Error("module uninitialize failed", ex);
                }
                finally
                {
                    _server = null;
                }
            }
        }

        /// <summary>Start failure of this session, or null (shown by the console window).</summary>
        internal static string? StartError
        {
            get { lock (Gate) { return _startError; } }
        }

        /// <summary>The running server, or null when the bridge could not start.</summary>
        internal static HttpBridgeServer? Server
        {
            get { lock (Gate) { return _server; } }
        }

        /// <summary>Opens the singleton console window (or brings it to the front).</summary>
        internal static void ShowConsoleWindow()
        {
            try
            {
                BridgeConsoleWindow.ShowFor(Server, StartError, ProOperations.ProVersion,
                                            () => Project.Current?.Path, ProApp.Current?.MainWindow);
            }
            catch (Exception ex)
            {
                BridgeLog.Error("console window could not be opened", ex);
            }
        }

        /// <summary>Human readable status for the ribbon button; never contains the token.</summary>
        public static string DescribeStatus()
        {
            HttpBridgeServer? server;
            string? startError;
            lock (Gate)
            {
                server = _server;
                startError = _startError;
            }
            if (server == null)
            {
                return "GeoCarto HTTP Bridge is not running." + Environment.NewLine
                       + (startError ?? "The module has not been initialized.") + Environment.NewLine
                       + "Details: " + new BridgeOptions().LogFilePath;
            }
            string projectState;
            try
            {
                projectState = Project.Current == null
                    ? "no project is open (Pro is on the start page)"
                    : "project open: " + Project.Current.Path;
            }
            catch (Exception ex)
            {
                projectState = "project state unknown: " + ex.Message;
            }
            var builder = new StringBuilder();
            builder.AppendLine("GeoCarto HTTP Bridge is running.");
            builder.AppendLine("Listening : " + server.BaseUrl);
            builder.AppendLine("Token     : " + (server.TokenRequired ? "required (X-Bridge-Token)" : "not required"));
            builder.AppendLine("Requests  : " + server.RequestsServed);
            builder.AppendLine("Project   : " + projectState);
            builder.AppendLine("Session   : " + new BridgeOptions().SessionFilePath);
            return builder.ToString().TrimEnd();
        }
    }
}
