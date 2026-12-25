using System.Collections.Generic;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace Sts2McpBridge;

// ---------------------------------------------------------------------------
// Request DTOs matching docs/protocol.md v1.3
// ---------------------------------------------------------------------------

public sealed class ActionItemRequest
{
    [JsonPropertyName("action")]
    public string Action { get; set; } = string.Empty;

    [JsonPropertyName("params")]
    public Dictionary<string, JsonElement>? Params { get; set; }
}

public sealed class ActRequest
{
    [JsonPropertyName("action")]
    public string? Action { get; set; }

    [JsonPropertyName("params")]
    public Dictionary<string, JsonElement>? Params { get; set; }

    [JsonPropertyName("actions")]
    public List<ActionItemRequest>? Actions { get; set; }

    [JsonPropertyName("expected_state_version")]
    public long? ExpectedStateVersion { get; set; }

    [JsonPropertyName("wait_for_idle")]
    public bool WaitForIdle { get; set; } = true;

    [JsonPropertyName("timeout_ms")]
    public int TimeoutMs { get; set; } = 10000;

    [JsonPropertyName("return_state")]
    public string ReturnState { get; set; } = "standard";

    [JsonPropertyName("stop_on_error")]
    public bool StopOnError { get; set; } = true;
}

public sealed class DebugConsoleRequest
{
    [JsonPropertyName("command")]
    public string Command { get; set; } = string.Empty;

    [JsonPropertyName("wait_for_idle")]
    public bool WaitForIdle { get; set; } = true;

    [JsonPropertyName("timeout_ms")]
    public int TimeoutMs { get; set; } = 5000;
}

public sealed class DebugHelperRequest
{
    [JsonPropertyName("helper")]
    public string Helper { get; set; } = string.Empty;

    [JsonPropertyName("params")]
    public Dictionary<string, JsonElement>? Params { get; set; }

    [JsonPropertyName("wait_for_idle")]
    public bool WaitForIdle { get; set; } = true;

    [JsonPropertyName("timeout_ms")]
    public int TimeoutMs { get; set; } = 5000;
}

public sealed class SceneSetRequest
{
    [JsonPropertyName("path")]
    public string? Path { get; set; }

    [JsonPropertyName("ref")]
    public string? Ref { get; set; }

    [JsonPropertyName("property")]
    public string Property { get; set; } = string.Empty;

    [JsonPropertyName("value")]
    public JsonElement Value { get; set; }
}

public sealed class SceneActionRequest
{
    [JsonPropertyName("path")]
    public string? Path { get; set; }

    [JsonPropertyName("ref")]
    public string? Ref { get; set; }

    [JsonPropertyName("action")]
    public string Action { get; set; } = string.Empty;

    [JsonPropertyName("text")]
    public string? Text { get; set; }

    [JsonPropertyName("method")]
    public string? Method { get; set; }

    [JsonPropertyName("args")]
    public List<JsonElement>? Args { get; set; }
}

public sealed class CropRectRequest
{
    [JsonPropertyName("x")]
    public int X { get; set; }

    [JsonPropertyName("y")]
    public int Y { get; set; }

    [JsonPropertyName("width")]
    public int Width { get; set; }

    [JsonPropertyName("height")]
    public int Height { get; set; }
}

public sealed class ScreenshotRequest
{
    [JsonPropertyName("path")]
    public string? Path { get; set; }

    [JsonPropertyName("viewport_path")]
    public string? ViewportPath { get; set; }

    [JsonPropertyName("max_width")]
    public int? MaxWidth { get; set; }

    [JsonPropertyName("crop_node_path")]
    public string? CropNodePath { get; set; }

    [JsonPropertyName("crop_rect")]
    public CropRectRequest? CropRect { get; set; }

    [JsonPropertyName("annotate_clickable")]
    public bool AnnotateClickable { get; set; }

    [JsonPropertyName("highlight_paths")]
    public List<string>? HighlightPaths { get; set; }

    [JsonPropertyName("include_base64")]
    public bool IncludeBase64 { get; set; }
}

public sealed class SnapshotSaveRequest
{
    [JsonPropertyName("name")]
    public string Name { get; set; } = string.Empty;

    [JsonPropertyName("overwrite")]
    public bool Overwrite { get; set; } = true;
}

public sealed class SnapshotLoadRequest
{
    [JsonPropertyName("name")]
    public string Name { get; set; } = string.Empty;

    [JsonPropertyName("wait_for_idle")]
    public bool WaitForIdle { get; set; } = true;

    [JsonPropertyName("timeout_ms")]
    public int TimeoutMs { get; set; } = 15000;

    [JsonPropertyName("return_state")]
    public string ReturnState { get; set; } = "standard";
}

// ---------------------------------------------------------------------------
// Response DTOs matching docs/protocol.md v1.3
// ---------------------------------------------------------------------------

public sealed record ActionExecutionItemResult(
    [property: JsonPropertyName("index")] int Index,
    [property: JsonPropertyName("action")] string Action,
    [property: JsonPropertyName("ok")] bool Ok,
    [property: JsonPropertyName("message")] string Message,
    [property: JsonPropertyName("elapsed_ms")] long ElapsedMs,
    [property: JsonPropertyName("error")] BridgeErrorDto? Error,
    [property: JsonPropertyName("details")] [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] object? Details = null
);

public sealed record ActResponseDto(
    [property: JsonPropertyName("results")] IReadOnlyList<ActionExecutionItemResult> Results,
    [property: JsonPropertyName("settled")] bool Settled,
    [property: JsonPropertyName("is_idle")] bool IsIdle,
    [property: JsonPropertyName("state")] object? State
);

public static class ParamHelpers
{
    public static string? GetString(Dictionary<string, JsonElement>? p, string key)
    {
        if (p is null || !p.TryGetValue(key, out var el)) return null;
        return el.ValueKind switch
        {
            JsonValueKind.String => el.GetString(),
            JsonValueKind.Null or JsonValueKind.Undefined => null,
            _ => el.GetRawText()
        };
    }

    public static int? GetInt(Dictionary<string, JsonElement>? p, string key)
    {
        if (p is null || !p.TryGetValue(key, out var el)) return null;
        if (el.ValueKind == JsonValueKind.Number && el.TryGetInt32(out var n)) return n;
        if (el.ValueKind == JsonValueKind.String && int.TryParse(el.GetString(), out var sn)) return sn;
        return null;
    }

    public static long? GetLong(Dictionary<string, JsonElement>? p, string key)
    {
        if (p is null || !p.TryGetValue(key, out var el)) return null;
        if (el.ValueKind == JsonValueKind.Number && el.TryGetInt64(out var n)) return n;
        if (el.ValueKind == JsonValueKind.String && long.TryParse(el.GetString(), out var sn)) return sn;
        return null;
    }

    public static ulong? GetULong(Dictionary<string, JsonElement>? p, string key)
    {
        if (p is null || !p.TryGetValue(key, out var el)) return null;
        if (el.ValueKind == JsonValueKind.Number && el.TryGetUInt64(out var n)) return n;
        if (el.ValueKind == JsonValueKind.String && ulong.TryParse(el.GetString(), out var sn)) return sn;
        return null;
    }

    public static double? GetDouble(Dictionary<string, JsonElement>? p, string key)
    {
        if (p is null || !p.TryGetValue(key, out var el)) return null;
        if (el.ValueKind == JsonValueKind.Number && el.TryGetDouble(out var d)) return d;
        if (el.ValueKind == JsonValueKind.String && double.TryParse(el.GetString(), System.Globalization.NumberStyles.Float, System.Globalization.CultureInfo.InvariantCulture, out var sd)) return sd;
        return null;
    }

    public static bool? GetBool(Dictionary<string, JsonElement>? p, string key)
    {
        if (p is null || !p.TryGetValue(key, out var el)) return null;
        if (el.ValueKind == JsonValueKind.True) return true;
        if (el.ValueKind == JsonValueKind.False) return false;
        if (el.ValueKind == JsonValueKind.String && bool.TryParse(el.GetString(), out var b)) return b;
        return null;
    }

    public static List<int>? GetIntList(Dictionary<string, JsonElement>? p, string key)
    {
        if (p is null || !p.TryGetValue(key, out var el)) return null;
        if (el.ValueKind != JsonValueKind.Array) return null;
        var list = new List<int>();
        foreach (var item in el.EnumerateArray())
        {
            if (item.ValueKind == JsonValueKind.Number && item.TryGetInt32(out var n))
            {
                list.Add(n);
            }
            else if (item.ValueKind == JsonValueKind.String && int.TryParse(item.GetString(), out var sn))
            {
                list.Add(sn);
            }
            else
            {
                throw BridgeException.ValidationError($"All elements of '{key}' must be integers.");
            }
        }

        return list;
    }
}
