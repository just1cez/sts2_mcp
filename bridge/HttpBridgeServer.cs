using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Collections.Specialized;
using System.IO;
using System.Linq;
using System.Net;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Threading;
using System.Threading.Tasks;

namespace Sts2McpBridge;

public sealed record BridgeErrorDto(
    [property: JsonPropertyName("code")] string Code,
    [property: JsonPropertyName("message")] string Message,
    [property: JsonPropertyName("details")] object? Details = null
);

public sealed record BridgeEnvelopeDto(
    [property: JsonPropertyName("ok")] bool Ok,
    [property: JsonPropertyName("data")] object? Data,
    [property: JsonPropertyName("state_version")] long StateVersion,
    [property: JsonPropertyName("error")] BridgeErrorDto? Error
);

public sealed class BridgeRequestContext
{
    public string Method { get; }
    public string Path { get; }
    public NameValueCollection Query { get; }
    public string RawBody { get; }
    public CancellationToken CancellationToken { get; }

    public BridgeRequestContext(
        string method,
        string path,
        NameValueCollection query,
        string rawBody,
        CancellationToken cancellationToken)
    {
        Method = method;
        Path = path;
        Query = query;
        RawBody = rawBody;
        CancellationToken = cancellationToken;
    }

    public string? GetQuery(string key) => Query[key];

    public int GetQueryInt(string key, int defaultValue, int min, int max)
    {
        var raw = Query[key];
        if (!string.IsNullOrWhiteSpace(raw) && int.TryParse(raw.Trim(), out var parsed))
        {
            return Math.Clamp(parsed, min, max);
        }

        return defaultValue;
    }

    public long GetQueryLong(string key, long defaultValue, long min = 0)
    {
        var raw = Query[key];
        if (!string.IsNullOrWhiteSpace(raw) && long.TryParse(raw.Trim(), out var parsed))
        {
            return Math.Max(min, parsed);
        }

        return defaultValue;
    }

    public bool GetQueryBool(string key, bool defaultValue = false)
    {
        var raw = Query[key];
        if (string.IsNullOrWhiteSpace(raw)) return defaultValue;
        return raw.Trim().ToLowerInvariant() switch
        {
            "1" or "true" or "yes" or "on" => true,
            "0" or "false" or "no" or "off" => false,
            _ => defaultValue
        };
    }

    public T ParseJsonBody<T>(JsonSerializerOptions options)
    {
        if (string.IsNullOrWhiteSpace(RawBody))
        {
            throw BridgeException.InvalidArgument("Request body is required and must be valid JSON.");
        }

        try
        {
            var obj = JsonSerializer.Deserialize<T>(RawBody, options);
            if (obj is null)
            {
                throw BridgeException.InvalidArgument("Request JSON deserialized to null.");
            }

            return obj;
        }
        catch (JsonException ex)
        {
            throw BridgeException.InvalidArgument($"Malformed JSON body: {ex.Message}");
        }
    }

    public T? TryParseJsonBody<T>(JsonSerializerOptions options) where T : class
    {
        if (string.IsNullOrWhiteSpace(RawBody))
        {
            return null;
        }

        try
        {
            return JsonSerializer.Deserialize<T>(RawBody, options);
        }
        catch (JsonException ex)
        {
            throw BridgeException.InvalidArgument($"Malformed JSON body: {ex.Message}");
        }
    }
}

public sealed record RouteResult(object? Data, long? StateVersionOverride = null, int StatusCode = 200);

/// <summary>
/// Lightweight embedded HTTP JSON server backed by HttpListener on localhost.
/// Never touches Godot/STS2 objects on request threads; handlers marshal via MainThreadDispatcher.
/// </summary>
public sealed class HttpBridgeServer : IDisposable
{
    public static readonly JsonSerializerOptions JsonOptions = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower,
        PropertyNameCaseInsensitive = true,
        DefaultIgnoreCondition = JsonIgnoreCondition.Never,
        WriteIndented = false,
        NumberHandling = JsonNumberHandling.AllowNamedFloatingPointLiterals
    };

    private const int MaxBodyBytes = 4 * 1024 * 1024; // 4 MiB
    private const int BodyReadTimeoutMs = 10_000;

    private readonly BridgeConfig _config;
    private readonly LogBuffer _logBuffer;
    private readonly Func<long> _stateVersionProvider;
    private readonly Dictionary<(string Method, string Path), Func<BridgeRequestContext, Task<RouteResult>>> _routes = new();
    private readonly SemaphoreSlim _concurrencyGate = new(16, 16);
    private readonly ConcurrentDictionary<long, Task> _inFlightTasks = new();
    private long _nextRequestId;

    private HttpListener? _listener;
    private CancellationTokenSource? _cts;
    private Task? _acceptLoopTask;
    private volatile bool _isRunning;
    private volatile bool _disposed;

    public bool IsRunning => _isRunning;
    public string Prefix => _config.Prefix;

    public HttpBridgeServer(
        BridgeConfig config,
        LogBuffer logBuffer,
        Func<long> stateVersionProvider)
    {
        _config = config ?? throw new ArgumentNullException(nameof(config));
        _logBuffer = logBuffer ?? throw new ArgumentNullException(nameof(logBuffer));
        _stateVersionProvider = stateVersionProvider ?? (() => 0);
    }

    public void Map(string method, string path, Func<BridgeRequestContext, Task<RouteResult>> handler)
    {
        var normalizedMethod = method.Trim().ToUpperInvariant();
        var normalizedPath = NormalizePath(path);
        _routes[(normalizedMethod, normalizedPath)] = handler;
    }

    public bool TryStart(out string? error)
    {
        error = null;
        if (_isRunning) return true;

        try
        {
            var listener = new HttpListener();
            listener.Prefixes.Add(_config.Prefix);
            listener.Start();

            _listener = listener;
            _cts = new CancellationTokenSource();
            _isRunning = true;
            _acceptLoopTask = Task.Run(() => AcceptLoopAsync(listener, _cts.Token));

            _logBuffer.Info($"HTTP bridge listening on {_config.Prefix}", "HttpBridgeServer");
            return true;
        }
        catch (Exception ex)
        {
            error = $"{ex.GetType().Name}: {ex.Message}";
            _logBuffer.Error($"Failed to start HTTP bridge on {_config.Prefix}", ex, "HttpBridgeServer");
            SafeCloseListener();
            return false;
        }
    }

    public void Stop()
    {
        if (!_isRunning) return;
        _isRunning = false;

        try
        {
            _cts?.Cancel();
        }
        catch
        {
            // Ignore cancellation errors
        }

        SafeCloseListener();

        try
        {
            _acceptLoopTask?.Wait(TimeSpan.FromSeconds(2));
        }
        catch
        {
            // Ignore shutdown wait errors
        }

        var inFlight = _inFlightTasks.Values.ToArray();
        if (inFlight.Length > 0)
        {
            try
            {
                Task.WhenAll(inFlight).Wait(TimeSpan.FromSeconds(3));
            }
            catch
            {
                // Ignore shutdown drain errors
            }
        }

        _logBuffer.Info("HTTP bridge stopped.", "HttpBridgeServer");
    }

    public void Dispose()
    {
        if (_disposed) return;
        _disposed = true;
        Stop();
        var cts = Interlocked.Exchange(ref _cts, null);
        cts?.Dispose();
        try
        {
            _concurrencyGate.Dispose();
        }
        catch
        {
            // Ignore dispose race if a timed-out task still holds a reference
        }
    }

    private void SafeCloseListener()
    {
        var listener = Interlocked.Exchange(ref _listener, null);
        if (listener is null) return;

        try
        {
            if (listener.IsListening)
            {
                listener.Stop();
            }
        }
        catch
        {
            // Ignore stop failures
        }

        try
        {
            listener.Close();
        }
        catch
        {
            // Ignore close failures
        }
    }

    private async Task AcceptLoopAsync(HttpListener listener, CancellationToken ct)
    {
        while (!ct.IsCancellationRequested && _isRunning)
        {
            HttpListenerContext? context;
            try
            {
                context = await listener.GetContextAsync().ConfigureAwait(false);
            }
            catch (HttpListenerException) when (ct.IsCancellationRequested || !_isRunning)
            {
                break;
            }
            catch (ObjectDisposedException)
            {
                break;
            }
            catch (Exception ex)
            {
                _logBuffer.Error("AcceptLoop encountered error", ex, "HttpBridgeServer");
                if (ct.IsCancellationRequested || !_isRunning) break;
                await Task.Delay(100, CancellationToken.None).ConfigureAwait(false);
                continue;
            }

            var requestId = Interlocked.Increment(ref _nextRequestId);
            var startGate = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            var handlerTask = Task.Run(async () =>
            {
                try
                {
                    await startGate.Task.ConfigureAwait(false);
                    await HandleRequestSafelyAsync(context, ct).ConfigureAwait(false);
                }
                finally
                {
                    _inFlightTasks.TryRemove(requestId, out _);
                }
            }, CancellationToken.None);
            _inFlightTasks[requestId] = handlerTask;
            startGate.TrySetResult();
        }
    }

    private async Task HandleRequestSafelyAsync(HttpListenerContext httpContext, CancellationToken serverCt)
    {
        var acquired = false;
        try
        {
            var req = httpContext.Request;
            var method = (req.HttpMethod ?? "GET").ToUpperInvariant();
            var path = NormalizePath(req.Url?.AbsolutePath ?? "/");

            // Exempt fast diagnostic endpoints (GET /health and GET /logs) from the mutating/general
            // concurrency gate so 16 queued mutating calls can never starve health or log inspection.
            var bypassConcurrencyGate = method == "GET" && (path == "/health" || path == "/logs");
            if (!bypassConcurrencyGate)
            {
                acquired = await _concurrencyGate.WaitAsync(TimeSpan.FromSeconds(5), serverCt).ConfigureAwait(false);
                if (!acquired)
                {
                    await WriteJsonAsync(
                        httpContext.Response,
                        503,
                        new BridgeEnvelopeDto(
                            Ok: false,
                            Data: null,
                            StateVersion: SafeGetStateVersion(),
                            Error: new BridgeErrorDto("NOT_READY", "Too many concurrent bridge requests.")))
                        .ConfigureAwait(false);
                    return;
                }
            }

            // Browser CSRF / cross-origin defense: local-only bridge never serves browser origins.
            var origin = req.Headers["Origin"];
            if (!string.IsNullOrWhiteSpace(origin))
            {
                throw BridgeException.Forbidden(
                    "Requests carrying an Origin header are forbidden on the local bridge.");
            }

            var secFetchSite = req.Headers["Sec-Fetch-Site"];
            if (!string.IsNullOrWhiteSpace(secFetchSite))
            {
                var site = secFetchSite.Trim();
                if (string.Equals(site, "cross-site", StringComparison.OrdinalIgnoreCase))
                {
                    throw BridgeException.Forbidden(
                        "Cross-site browser requests (Sec-Fetch-Site: cross-site) are forbidden on the local bridge.");
                }

                var isMutatingRequest =
                    method == "POST" ||
                    method == "DELETE" ||
                    (method == "GET" && path == "/perf" && IsTruthyQueryFlag(req.QueryString["reset_baseline"]));
                if (isMutatingRequest &&
                    string.Equals(site, "same-site", StringComparison.OrdinalIgnoreCase))
                {
                    throw BridgeException.Forbidden(
                        "Same-site browser requests (Sec-Fetch-Site: same-site) are forbidden on mutating local bridge endpoints.");
                }
            }

            if (method == "OPTIONS")
            {
                httpContext.Response.StatusCode = 204;
                AddCommonHeaders(httpContext.Response);
                httpContext.Response.Close();
                return;
            }

            if (!_routes.TryGetValue((method, path), out var handler))
            {
                await WriteJsonAsync(
                    httpContext.Response,
                    404,
                    new BridgeEnvelopeDto(
                        Ok: false,
                        Data: null,
                        StateVersion: SafeGetStateVersion(),
                        Error: new BridgeErrorDto("NOT_FOUND", $"No route registered for {method} {path}.")))
                    .ConfigureAwait(false);
                return;
            }

            if (method == "POST" && req.ContentLength64 > 0 && !IsJsonContentType(req.ContentType))
            {
                throw BridgeException.InvalidArgument(
                    "POST requests with a non-empty body must specify Content-Type: application/json.");
            }

            var rawBody = await ReadBodyAsync(req, serverCt).ConfigureAwait(false);
            if (method == "POST" && !string.IsNullOrEmpty(rawBody) && !IsJsonContentType(req.ContentType))
            {
                throw BridgeException.InvalidArgument(
                    "POST requests with a non-empty body must specify Content-Type: application/json.");
            }

            var ctx = new BridgeRequestContext(method, path, req.QueryString, rawBody, serverCt);

            var result = await handler(ctx).ConfigureAwait(false);
            var stateVersion = result.StateVersionOverride ?? SafeGetStateVersion();

            await WriteJsonAsync(
                httpContext.Response,
                result.StatusCode,
                new BridgeEnvelopeDto(
                    Ok: true,
                    Data: result.Data,
                    StateVersion: stateVersion,
                    Error: null))
                .ConfigureAwait(false);
        }
        catch (BridgeException bex)
        {
            await SafeWriteErrorAsync(
                httpContext.Response,
                bex.StatusCode,
                bex.ErrorCode,
                bex.Message,
                bex.Details,
                bex.PartialData).ConfigureAwait(false);
        }
        catch (TimeoutException tex)
        {
            await SafeWriteErrorAsync(httpContext.Response, 504, "TIMEOUT", tex.Message, null, null)
                .ConfigureAwait(false);
        }
        catch (OperationCanceledException)
        {
            await SafeWriteErrorAsync(httpContext.Response, 504, "TIMEOUT", "Request was cancelled.", null, null)
                .ConfigureAwait(false);
        }
        catch (ObjectDisposedException) when (_disposed)
        {
            // Server is shutting down; ignore disposed gate/listener errors
        }
        catch (Exception ex)
        {
            _logBuffer.Error($"Unhandled exception handling {httpContext.Request.HttpMethod} {httpContext.Request.Url?.AbsolutePath}", ex, "HttpBridgeServer");
            await SafeWriteErrorAsync(
                httpContext.Response,
                500,
                "INTERNAL_ERROR",
                $"{ex.GetType().Name}: {ex.Message}",
                new { exception_type = ex.GetType().FullName, stack_trace = ex.StackTrace },
                null).ConfigureAwait(false);
        }
        finally
        {
            if (acquired)
            {
                try { _concurrencyGate.Release(); } catch { }
            }
        }
    }

    private static async Task<string> ReadBodyAsync(HttpListenerRequest req, CancellationToken ct)
    {
        if (!req.HasEntityBody) return string.Empty;

        if (req.ContentLength64 > MaxBodyBytes)
        {
            throw BridgeException.InvalidArgument($"Request body exceeds {MaxBodyBytes} byte limit.");
        }

        using var readCts = CancellationTokenSource.CreateLinkedTokenSource(ct);
        readCts.CancelAfter(BodyReadTimeoutMs);

        using var ms = new MemoryStream();
        var buffer = new byte[8192];
        int read;
        long total = 0;

        try
        {
            while ((read = await req.InputStream.ReadAsync(buffer, readCts.Token).ConfigureAwait(false)) > 0)
            {
                total += read;
                if (total > MaxBodyBytes)
                {
                    throw BridgeException.InvalidArgument($"Request body exceeds {MaxBodyBytes} byte limit.");
                }

                ms.Write(buffer, 0, read);
            }
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        {
            throw BridgeException.Timeout($"Reading request body timed out after {BodyReadTimeoutMs}ms.");
        }

        var encoding = req.ContentEncoding ?? Encoding.UTF8;
        return encoding.GetString(ms.ToArray());
    }

    private static bool IsJsonContentType(string? contentType)
    {
        if (string.IsNullOrWhiteSpace(contentType)) return false;
        var mediaType = contentType.Split(';', 2)[0].Trim();
        return string.Equals(mediaType, "application/json", StringComparison.OrdinalIgnoreCase);
    }

    private async Task SafeWriteErrorAsync(
        HttpListenerResponse response,
        int statusCode,
        string code,
        string message,
        object? details,
        object? partialData)
    {
        try
        {
            var envelope = new BridgeEnvelopeDto(
                Ok: false,
                Data: partialData,
                StateVersion: SafeGetStateVersion(),
                Error: new BridgeErrorDto(code, message, details));
            await WriteJsonAsync(response, statusCode, envelope).ConfigureAwait(false);
        }
        catch
        {
            try { response.Abort(); } catch { }
        }
    }

    private static async Task WriteJsonAsync(HttpListenerResponse response, int statusCode, BridgeEnvelopeDto envelope)
    {
        var json = JsonSerializer.Serialize(envelope, JsonOptions);
        var bytes = Encoding.UTF8.GetBytes(json);

        response.StatusCode = statusCode;
        response.ContentType = "application/json; charset=utf-8";
        response.ContentEncoding = Encoding.UTF8;
        response.ContentLength64 = bytes.Length;
        AddCommonHeaders(response);

        await response.OutputStream.WriteAsync(bytes).ConfigureAwait(false);
        await response.OutputStream.FlushAsync().ConfigureAwait(false);
        response.Close();
    }

    private static void AddCommonHeaders(HttpListenerResponse response)
    {
        response.Headers["Cache-Control"] = "no-store";
        response.Headers["X-Sts2-Mcp-Bridge"] = BridgeConfig.BridgeVersion;
    }

    private long SafeGetStateVersion()
    {
        try
        {
            return _stateVersionProvider();
        }
        catch
        {
            return 0;
        }
    }

    private static bool IsTruthyQueryFlag(string? raw)
    {
        if (string.IsNullOrWhiteSpace(raw)) return false;
        return raw.Trim().ToLowerInvariant() is "1" or "true" or "yes" or "on";
    }

    private static string NormalizePath(string path)
    {
        if (string.IsNullOrWhiteSpace(path)) return "/";
        var trimmed = path.Trim();
        if (!trimmed.StartsWith('/')) trimmed = "/" + trimmed;
        if (trimmed.Length > 1 && trimmed.EndsWith('/')) trimmed = trimmed.TrimEnd('/');
        return trimmed.ToLowerInvariant();
    }
}
