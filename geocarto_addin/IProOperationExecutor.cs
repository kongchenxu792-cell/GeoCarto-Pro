using System;
using System.Text.Json;
using System.Threading.Tasks;

namespace GeoCartoBridge
{
    /// <summary>
    /// The fourteen Pro-side operations behind the bridge endpoints.  The HTTP layer only knows this
    /// interface; <see cref="ProOperations"/> implements it with the ArcGIS Pro SDK and the
    /// self-check host implements it with an in-memory fake.  Each method returns the "data" object
    /// of the envelope or throws a <see cref="BridgeException"/> with the HTTP status and code.
    /// </summary>
    public interface IProOperationExecutor
    {
        /// <summary>GET /health</summary>
        Task<object> HealthAsync();

        /// <summary>GET /status</summary>
        Task<object> StatusAsync();

        /// <summary>POST /project/ensure</summary>
        Task<object> EnsureProjectAsync(JsonElement body);

        /// <summary>POST /map/create</summary>
        Task<object> CreateMapAsync(JsonElement body);

        /// <summary>POST /map/add_layer</summary>
        Task<object> AddLayerAsync(JsonElement body);

        /// <summary>POST /layout/create</summary>
        Task<object> CreateLayoutAsync(JsonElement body);

        /// <summary>POST /layout/export</summary>
        Task<object> ExportLayoutAsync(JsonElement body);

        /// <summary>POST /project/save</summary>
        Task<object> SaveProjectAsync();

        /// <summary>POST /arcpy/run</summary>
        Task<object> RunArcpyAsync(JsonElement body);

        /// <summary>POST /layer/style</summary>
        Task<object> StyleLayerAsync(JsonElement body);

        /// <summary>POST /layout/assemble_academic</summary>
        Task<object> AssembleAcademicLayoutAsync(JsonElement body);

        /// <summary>POST /layout/save_template</summary>
        Task<object> SaveLayoutTemplateAsync(JsonElement body);

        /// <summary>POST /layout/assemble_multipanel</summary>
        Task<object> AssembleMultipanelLayoutAsync(JsonElement body);

        /// <summary>POST /layout/inspect</summary>
        Task<object> InspectLayoutAsync(JsonElement body);

        /// <summary>POST /layout/tweak_element</summary>
        Task<object> TweakLayoutElementAsync(JsonElement body);

        /// <summary>POST /layout/batch_tweak</summary>
        Task<object> BatchTweakLayoutAsync(JsonElement body);

        /// <summary>POST /layout/add_picture</summary>
        Task<object> AddLayoutPictureAsync(JsonElement body);
    }
}
