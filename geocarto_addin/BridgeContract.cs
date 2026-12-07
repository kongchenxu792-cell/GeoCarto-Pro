using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;

namespace GeoCartoBridge
{
    /// <summary>
    /// Wire contract of the bridge: endpoint paths, error codes and the JSON request helpers.  It is
    /// kept free of every ArcGIS Pro type so the HTTP layer can be exercised without Pro.
    /// </summary>
    public static class BridgeContract
    {
        public const string ApiVersion = "1.0";
        public const string AddInVersion = "0.6.0";
        public const string AuthorHandle = "kongchenxu792-cell";
        public const string AuthorEmail = "kongchenxu792@gmail.com";
        public const string RepositoryUrl = "https://github.com/kongchenxu792-cell/GeoCarto-Pro";
        public const string LoopbackHost = "127.0.0.1";
        public const int DefaultPort = 18765;
        public const string PortVariable = "GEOCARTO_BRIDGE_PORT";
        public const string TokenVariable = "GEOCARTO_BRIDGE_TOKEN";
        public const string TokenHeader = "X-Bridge-Token";
        public const int MaxBodyBytes = 4 * 1024 * 1024;

        /// <summary>Optional agent identity / progress headers, UTF-8 percent-encoded on the wire.</summary>
        public const string AgentNameHeader = "X-Agent-Name";
        public const string AgentVersionHeader = "X-Agent-Version";
        public const string StepDescHeader = "X-Step-Desc";

        /// <summary>Endpoints of the Python client in scripts/pro_http_bridge.py, in its order.</summary>
        public static readonly string[] GetEndpoints = { "/health", "/status" };

        public static readonly string[] PostEndpoints =
        {
            "/project/ensure", "/map/create", "/map/add_layer", "/layout/create", "/layout/export",
            "/project/save", "/arcpy/run", "/layer/style", "/layout/assemble_academic",
            "/layout/save_template", "/layout/assemble_multipanel", "/layout/tweak_element",
            "/layout/add_picture", "/layout/inspect", "/layout/batch_tweak",
        };

        /// <summary>The style kinds accepted by POST /layer/style.</summary>
        public static readonly string[] StyleKinds =
        {
            "raster_classify", "raster_unique", "raster_stretch", "polygon_outline",
            "polygon_unique", "polygon_graduated", "polygon_hatch", "point_symbol", "line_symbol",
        };

        /// <summary>The native marker shapes accepted by POST /layer/style (point_symbol).</summary>
        public static readonly string[] MarkerStyles =
        {
            "circle", "double_circle", "square", "triangle", "diamond", "star",
            "cross", "plus", "city_seat",
        };

        /// <summary>The layer insertion positions accepted by POST /map/add_layer.</summary>
        public static readonly string[] LayerPositions = { "top", "bottom" };

        /// <summary>Optional basemaps accepted by POST /map/create.</summary>
        public static readonly string[] BasemapKinds =
        {
            "none", "world_hillshade_light", "light_gray", "world_topo",
        };

        /// <summary>The north arrow styles accepted by layout assembly endpoints.</summary>
        public static readonly string[] NorthArrowStyles = { "default", "compass", "compass_rose" };

        /// <summary>The raster resampling modes accepted by POST /layer/style.</summary>
        public static readonly string[] ResamplingModes = { "bilinear", "nearest", "cubic" };

        /// <summary>The graticule styles accepted by POST /layout/assemble_academic (template_style).</summary>
        public static readonly string[] GraticuleStyles = { "grid", "ticks_only", "none" };

        /// <summary>The scale bar units accepted by POST /layout/assemble_academic (template_style).</summary>
        public static readonly string[] ScalebarUnits = { "kilometers", "meters" };

        public static class Codes
        {
            public const string AuthFailed = "AUTH_FAILED";
            public const string NoOpenProject = "NO_OPEN_PROJECT";
            public const string MapNotFound = "MAP_NOT_FOUND";
            public const string LayerNotFound = "LAYER_NOT_FOUND";
            public const string LayoutNotFound = "LAYOUT_NOT_FOUND";
            public const string ElementNotFound = "ELEMENT_NOT_FOUND";
            public const string UnsupportedAction = "UNSUPPORTED_ACTION";
            public const string InvalidJson = "INVALID_JSON";
            public const string InvalidRequest = "INVALID_REQUEST";
            public const string NotFound = "NOT_FOUND";
            public const string MethodNotAllowed = "METHOD_NOT_ALLOWED";
            public const string ExportFailed = "EXPORT_FAILED";
            public const string LayerCreateFailed = "LAYER_CREATE_FAILED";
            public const string StyleFailed = "STYLE_FAILED";
            public const string LayoutAssembleFailed = "LAYOUT_ASSEMBLE_FAILED";
            public const string PictureFailed = "PICTURE_FAILED";
            public const string GpFailed = "GP_FAILED";
            public const string ProjectFailed = "PROJECT_FAILED";
            public const string InternalError = "INTERNAL_ERROR";
        }

        public static readonly JsonSerializerOptions Json = new JsonSerializerOptions
        {
            PropertyNamingPolicy = null,                                   // snake_case keys exactly as sent
            Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping,
            DefaultIgnoreCondition = System.Text.Json.Serialization.JsonIgnoreCondition.Never,
        };

        /// <summary>The one response envelope: {"ok", "api_version", "data", "error", "elapsed_ms"}.</summary>
        public static Dictionary<string, object?> Envelope(bool ok, object? data, string? code, string? message,
                                                           double elapsedMs)
        {
            return new Dictionary<string, object?>
            {
                ["ok"] = ok,
                ["api_version"] = ApiVersion,
                ["data"] = ok ? data : null,
                ["error"] = ok || code == null ? null : Error(code, message ?? string.Empty),
                ["elapsed_ms"] = Math.Round(elapsedMs, 3),
            };
        }

        public static Dictionary<string, object?> Error(string code, string message)
        {
            return new Dictionary<string, object?> { ["code"] = code, ["message"] = message };
        }
    }

    /// <summary>A protocol-level failure that becomes a JSON error envelope with an HTTP status.</summary>
    public sealed class BridgeException : Exception
    {
        public BridgeException(int status, string code, string message) : base(message)
        {
            Status = status;
            Code = code;
        }

        public int Status { get; }
        public string Code { get; }
    }

    /// <summary>
    /// Validation of JSON request bodies with the same messages as the Python bridge
    /// (e.g. "name must be a non-empty string"); every violation is a 400 INVALID_REQUEST.
    /// </summary>
    public static class BridgeBody
    {
        public static string RequiredText(JsonElement body, string key)
        {
            if (body.ValueKind != JsonValueKind.Object || !body.TryGetProperty(key, out var value)
                || value.ValueKind != JsonValueKind.String || string.IsNullOrWhiteSpace(value.GetString()))
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          key + " must be a non-empty string");
            }
            return value.GetString()!.Trim();
        }

        public static string? OptionalText(JsonElement body, string key)
        {
            if (body.ValueKind != JsonValueKind.Object || !body.TryGetProperty(key, out var value)
                || value.ValueKind == JsonValueKind.Null)
            {
                return null;
            }
            if (value.ValueKind != JsonValueKind.String)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          key + " must be a string or null");
            }
            return value.GetString();
        }

        public static bool Boolean(JsonElement body, string key, bool fallback)
        {
            if (body.ValueKind != JsonValueKind.Object || !body.TryGetProperty(key, out var value)
                || value.ValueKind == JsonValueKind.Null)
            {
                return fallback;
            }
            if (value.ValueKind != JsonValueKind.True && value.ValueKind != JsonValueKind.False)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest, key + " must be a boolean");
            }
            return value.ValueKind == JsonValueKind.True;
        }

        /// <summary>An optional boolean: null when the key is absent or null, 400 for a wrong type.</summary>
        public static bool? OptionalBoolean(JsonElement body, string key)
        {
            if (body.ValueKind != JsonValueKind.Object || !body.TryGetProperty(key, out var value)
                || value.ValueKind == JsonValueKind.Null)
            {
                return null;
            }
            if (value.ValueKind != JsonValueKind.True && value.ValueKind != JsonValueKind.False)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest, key + " must be a boolean");
            }
            return value.ValueKind == JsonValueKind.True;
        }

        /// <summary>An optional finite number: null when absent or null, 400 for a wrong type/NaN/Infinity.</summary>
        public static double? OptionalNumber(JsonElement body, string key)
        {
            if (body.ValueKind != JsonValueKind.Object || !body.TryGetProperty(key, out var value)
                || value.ValueKind == JsonValueKind.Null)
            {
                return null;
            }
            if (value.ValueKind != JsonValueKind.Number || !value.TryGetDouble(out var number)
                || double.IsNaN(number) || double.IsInfinity(number))
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          key + " must be a finite number");
            }
            return number;
        }

        public static double Number(JsonElement body, string key, double fallback)
        {
            if (body.ValueKind != JsonValueKind.Object || !body.TryGetProperty(key, out var value)
                || value.ValueKind == JsonValueKind.Null)
            {
                return fallback;
            }
            if (value.ValueKind != JsonValueKind.Number || !value.TryGetDouble(out var number)
                || double.IsNaN(number) || double.IsInfinity(number))
            {
                throw InvalidNumber(key);
            }
            return number;
        }

        public static double PositiveNumber(JsonElement body, string key, double fallback)
        {
            var number = Number(body, key, fallback);
            if (number <= 0.0)
            {
                throw InvalidNumber(key);
            }
            return number;
        }

        public static JsonElement Object(JsonElement body, string key)
        {
            if (body.ValueKind != JsonValueKind.Object || !body.TryGetProperty(key, out var value)
                || value.ValueKind != JsonValueKind.Object)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest, key + " must be an object");
            }
            return value;
        }

        /// <summary>Optional object member: a missing or null value returns null, anything else must be an object.</summary>
        public static JsonElement? OptionalObject(JsonElement body, string key)
        {
            if (body.ValueKind != JsonValueKind.Object || !body.TryGetProperty(key, out var value)
                || value.ValueKind == JsonValueKind.Null)
            {
                return null;
            }
            if (value.ValueKind != JsonValueKind.Object)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest, key + " must be an object or null");
            }
            return value;
        }

        /// <summary>Integer member with a minimum (default: any integer).</summary>
        public static int Integer(JsonElement body, string key, int fallback, int minimum = int.MinValue)
        {
            if (body.ValueKind != JsonValueKind.Object || !body.TryGetProperty(key, out var value)
                || value.ValueKind == JsonValueKind.Null)
            {
                return fallback;
            }
            if (value.ValueKind != JsonValueKind.Number || !value.TryGetInt32(out var number) || number < minimum)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          key + " must be an integer >= " + minimum);
            }
            return number;
        }

        /// <summary>String member restricted to <paramref name="allowed"/> (case insensitive).</summary>
        public static string TextChoice(JsonElement body, string key, string[] allowed, string fallback)
        {
            var text = OptionalText(body, key);
            if (string.IsNullOrWhiteSpace(text))
            {
                return fallback;
            }
            var value = text!.Trim().ToLowerInvariant();
            if (Array.IndexOf(allowed, value) < 0)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          key + " must be one of " + string.Join(", ", allowed));
            }
            return value;
        }

        /// <summary>One entry of a ``unique_values`` array: [code, label, [r, g, b]].</summary>
        public sealed class UniqueValueEntry
        {
            public UniqueValueEntry(string code, string label, int[] rgb)
            {
                Code = code;
                Label = label;
                Rgb = rgb;
            }

            public string Code { get; }
            public string Label { get; }
            public int[] Rgb { get; }
        }

        /// <summary>Array of numbers; ``minimumLength`` is checked after parsing.</summary>
        public static List<double> NumberArray(JsonElement body, string key, bool required, int minimumLength = 0)
        {
            var values = new List<double>();
            var element = OptionalArray(body, key, required);
            if (!element.HasValue)
            {
                return values;
            }
            foreach (var item in element.Value.EnumerateArray())
            {
                if (item.ValueKind != JsonValueKind.Number || !item.TryGetDouble(out var number)
                    || double.IsNaN(number) || double.IsInfinity(number))
                {
                    throw InvalidField(key, "must be an array of finite numbers");
                }
                values.Add(number);
            }
            if (values.Count < minimumLength)
            {
                throw InvalidField(key, "must hold at least " + minimumLength + " numbers");
            }
            return values;
        }

        /// <summary>Array of non-empty strings, or null when the field is missing.</summary>
        public static List<string>? OptionalTextArray(JsonElement body, string key)
        {
            var element = OptionalArray(body, key, false);
            if (!element.HasValue)
            {
                return null;
            }
            var values = new List<string>();
            foreach (var item in element.Value.EnumerateArray())
            {
                if (item.ValueKind != JsonValueKind.String || string.IsNullOrWhiteSpace(item.GetString()))
                {
                    throw InvalidField(key, "must be an array of non-empty strings");
                }
                values.Add(item.GetString()!.Trim());
            }
            return values;
        }

        /// <summary>Three integer channels 0..255; ``fallback`` is used when the field is missing.</summary>
        public static int[] Rgb(JsonElement body, string key, int[] fallback)
        {
            var element = OptionalArray(body, key, false);
            return element.HasValue ? ReadRgb(element.Value, key) : fallback;
        }

        /// <summary>Array of RGB triples; every triple is checked and the count must match.</summary>
        public static List<int[]> RgbArray(JsonElement body, string key, int expectedCount)
        {
            var element = OptionalArray(body, key, true);
            var colors = new List<int[]>();
            foreach (var item in element!.Value.EnumerateArray())
            {
                colors.Add(ReadRgb(item, key));
            }
            if (colors.Count != expectedCount)
            {
                throw InvalidField(key, "must hold " + expectedCount + " [r, g, b] triples");
            }
            return colors;
        }

        /// <summary>``[[r, g, b], ...]`` with an arbitrary count of at least <paramref name="minimumCount"/>.</summary>
        public static List<int[]> RgbArrayAtLeast(JsonElement body, string key, int minimumCount)
        {
            var element = OptionalArray(body, key, true);
            var colors = new List<int[]>();
            foreach (var item in element!.Value.EnumerateArray())
            {
                colors.Add(ReadRgb(item, key));
            }
            if (colors.Count < minimumCount)
            {
                throw InvalidField(key, "must hold at least " + minimumCount + " [r, g, b] triples");
            }
            return colors;
        }

        /// <summary>``[[code, label, [r, g, b]], ...]`` used by the unique-value style.</summary>
        public static List<UniqueValueEntry> UniqueValues(JsonElement body, string key)
        {
            var element = OptionalArray(body, key, true);
            var entries = new List<UniqueValueEntry>();
            foreach (var item in element!.Value.EnumerateArray())
            {
                if (item.ValueKind != JsonValueKind.Array || item.GetArrayLength() < 3)
                {
                    throw InvalidField(key, "must hold [code, label, [r, g, b]] entries");
                }
                var parts = item.EnumerateArray().ToArray();
                var code = CodeText(parts[0], key);
                if (parts[1].ValueKind != JsonValueKind.String || string.IsNullOrWhiteSpace(parts[1].GetString()))
                {
                    throw InvalidField(key, "every entry needs a non-empty label");
                }
                entries.Add(new UniqueValueEntry(code, parts[1].GetString()!.Trim(), ReadRgb(parts[2], key)));
            }
            if (entries.Count == 0)
            {
                throw InvalidField(key, "must hold at least one entry");
            }
            return entries;
        }

        /// <summary>Rectangle ``[x, y, width, height]`` (millimetres on the layout page).</summary>
        public static double[] Rect(JsonElement body, string key, double[] fallback)
        {
            var element = OptionalArray(body, key, false);
            if (!element.HasValue)
            {
                return fallback;
            }
            var numbers = new List<double>();
            foreach (var item in element.Value.EnumerateArray())
            {
                if (item.ValueKind != JsonValueKind.Number || !item.TryGetDouble(out var number)
                    || double.IsNaN(number) || double.IsInfinity(number))
                {
                    throw InvalidField(key, "must be four finite numbers");
                }
                numbers.Add(number);
            }
            if (numbers.Count != 4 || numbers[2] <= 0 || numbers[3] <= 0)
            {
                throw InvalidField(key, "must be [x, y, width, height] with a positive width and height");
            }
            return numbers.ToArray();
        }

        private static JsonElement? OptionalArray(JsonElement body, string key, bool required)
        {
            if (body.ValueKind != JsonValueKind.Object || !body.TryGetProperty(key, out var value)
                || value.ValueKind == JsonValueKind.Null)
            {
                if (required)
                {
                    throw InvalidField(key, "is required");
                }
                return null;
            }
            if (value.ValueKind != JsonValueKind.Array)
            {
                throw InvalidField(key, "must be an array");
            }
            return value;
        }

        private static int[] ReadRgb(JsonElement value, string key)
        {
            if (value.ValueKind != JsonValueKind.Array || value.GetArrayLength() != 3)
            {
                throw InvalidField(key, "colours must be [r, g, b] arrays");
            }
            var channels = new int[3];
            var index = 0;
            foreach (var channel in value.EnumerateArray())
            {
                if (channel.ValueKind != JsonValueKind.Number || !channel.TryGetInt32(out var number)
                    || number < 0 || number > 255)
                {
                    throw InvalidField(key, "colour channels must be integers in 0..255");
                }
                channels[index++] = number;
            }
            return channels;
        }

        private static string CodeText(JsonElement value, string key)
        {
            if (value.ValueKind == JsonValueKind.String)
            {
                var text = value.GetString();
                if (string.IsNullOrWhiteSpace(text))
                {
                    throw InvalidField(key, "class codes must not be empty");
                }
                return text.Trim();
            }
            if (value.ValueKind == JsonValueKind.Number && value.TryGetDouble(out var number)
                && !double.IsNaN(number) && !double.IsInfinity(number))
            {
                return number == Math.Floor(number) && Math.Abs(number) < 1e15
                    ? ((long)number).ToString(System.Globalization.CultureInfo.InvariantCulture)
                    : number.ToString("R", System.Globalization.CultureInfo.InvariantCulture);
            }
            throw InvalidField(key, "class codes must be numbers or strings");
        }

        private static BridgeException InvalidField(string key, string message)
        {
            return new BridgeException(400, BridgeContract.Codes.InvalidRequest, key + " " + message);
        }

        private static BridgeException InvalidNumber(string key)
        {
            return new BridgeException(400, BridgeContract.Codes.InvalidRequest, key + " must be a positive number");
        }
    }
}
