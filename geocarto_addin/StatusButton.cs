using ArcGIS.Desktop.Framework.Contracts;

namespace GeoCartoBridge
{
    /// <summary>
    /// Ribbon button "GeoCarto HTTP Bridge": opens (or brings to the front) the live status and log
    /// console window of the bridge.
    /// </summary>
    internal sealed class StatusButton : Button
    {
        protected override void OnClick()
        {
            GeoCartoModule.ShowConsoleWindow();
        }
    }
}
