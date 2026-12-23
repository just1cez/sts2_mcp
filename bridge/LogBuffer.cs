using System;
using System.Collections.Generic;
using System.Text.Json.Serialization;
using System.Threading.Tasks;
using MegaCrit.Sts2.Core.Logging;

namespace Sts2McpBridge;

public sealed record LogEntryDto(
    [property: JsonPropertyName("seq")] long Seq,
    [property: JsonPropertyName("timestamp_utc")] string TimestampUtc,
    [property: JsonPropertyName("level")] string Level,
    [property: JsonPropertyName("category")] string Category,
    [property: JsonPropertyName("message")] string Message,
    [property: JsonPropertyName("exception_type")] string? ExceptionType,
    [property: JsonPropertyName("stack_trace")] string? StackTrace
);

public sealed record LogQueryResponseDto(
    [property: JsonPropertyName("entries")] IReadOnlyList<LogEntryDto> Entries,
    [property: JsonPropertyName("latest_seq")] long LatestSeq,
    [property: JsonPropertyName("oldest_seq")] long OldestSeq,
    [property: JsonPropertyName("dropped_count")] long DroppedCount,
    [property: JsonPropertyName("total_buffered")] int TotalBuffered,
    [property: JsonPropertyName("has_more")] bool HasMore
);

/// <summary>
/// Thread-safe in-memory ring buffer capturing STS2 logs, bridge diagnostics,
/// AppDomain unhandled exceptions, and unobserved task exceptions.
/// </summary>
public sealed class LogBuffer
{
    private readonly object _lock = new();
    private readonly LogEntryDto[] _ring;
    private readonly int _capacity;

    private int _head;
    private int _count;
    private long _nextSeq = 1;
    private long _droppedCount;
    private bool _globalExceptionHooksInstalled;
    private bool _sts2LogHookInstalled;

    public LogBuffer(int capacity = BridgeConfig.DefaultLogBufferCapacity)
    {
        _capacity = Math.Max(64, capacity);
        _ring = new LogEntryDto[_capacity];
    }

    public long LatestSeq
    {
        get
        {
            lock (_lock)
            {
                return _nextSeq - 1;
            }
        }
    }

    public void InstallGlobalExceptionHooks()
    {
        lock (_lock)
        {
            if (_globalExceptionHooksInstalled)
            {
                return;
            }

            _globalExceptionHooksInstalled = true;
        }

        AppDomain.CurrentDomain.UnhandledException += OnUnhandledException;
        TaskScheduler.UnobservedTaskException += OnUnobservedTaskException;
    }

    public void UninstallGlobalExceptionHooks()
    {
        lock (_lock)
        {
            if (!_globalExceptionHooksInstalled)
            {
                return;
            }

            _globalExceptionHooksInstalled = false;
        }

        AppDomain.CurrentDomain.UnhandledException -= OnUnhandledException;
        TaskScheduler.UnobservedTaskException -= OnUnobservedTaskException;
    }

    public void InstallSts2LogHook()
    {
        lock (_lock)
        {
            if (_sts2LogHookInstalled)
            {
                return;
            }

            _sts2LogHookInstalled = true;
        }

        Log.LogCallback += OnSts2LogCallback;
    }

    public void UninstallSts2LogHook()
    {
        lock (_lock)
        {
            if (!_sts2LogHookInstalled)
            {
                return;
            }

            _sts2LogHookInstalled = false;
        }

        Log.LogCallback -= OnSts2LogCallback;
    }

    /// <summary>
    /// IMPORTANT: Runs inside STS2's Logger._lockObj. NEVER call Log.* from here!
    /// </summary>
    private void OnSts2LogCallback(LogLevel level, string message, int skipFrames)
    {
        try
        {
            var mappedLevel = level switch
            {
                LogLevel.VeryDebug or LogLevel.Debug or LogLevel.Load => "debug",
                LogLevel.Info => "info",
                LogLevel.Warn => "warn",
                LogLevel.Error => "error",
                _ => "info"
            };

            var (category, body) = ParseBracketedCategory(message);
            Append(mappedLevel, category, body);
        }
        catch
        {
            // Never throw or log back into STS2 Logger
        }
    }

    private static (string Category, string Body) ParseBracketedCategory(string? raw)
    {
        if (string.IsNullOrEmpty(raw))
        {
            return ("Game", string.Empty);
        }

        if (raw[0] == '[')
        {
            var closeIdx = raw.IndexOf(']');
            if (closeIdx > 1 && closeIdx < 64)
            {
                var cat = raw.Substring(1, closeIdx - 1).Trim();
                var rest = closeIdx + 1 < raw.Length ? raw.Substring(closeIdx + 1).TrimStart() : string.Empty;
                if (!string.IsNullOrWhiteSpace(cat))
                {
                    return (cat, rest);
                }
            }
        }

        return ("Game", raw);
    }

    public void Append(
        string level,
        string category,
        string message,
        string? exceptionType = null,
        string? stackTrace = null)
    {
        var normalizedLevel = NormalizeLevel(level);
        var entryCategory = string.IsNullOrWhiteSpace(category) ? "Game" : category;
        var entryMessage = message ?? string.Empty;
        var timestamp = DateTimeOffset.UtcNow.ToString("O");

        lock (_lock)
        {
            var entry = new LogEntryDto(
                Seq: _nextSeq++,
                TimestampUtc: timestamp,
                Level: normalizedLevel,
                Category: entryCategory,
                Message: entryMessage,
                ExceptionType: string.IsNullOrWhiteSpace(exceptionType) ? null : exceptionType,
                StackTrace: string.IsNullOrWhiteSpace(stackTrace) ? null : stackTrace
            );

            if (_count < _capacity)
            {
                var idx = (_head + _count) % _capacity;
                _ring[idx] = entry;
                _count++;
            }
            else
            {
                _ring[_head] = entry;
                _head = (_head + 1) % _capacity;
                _droppedCount++;
            }
        }
    }

    public void Debug(string message, string category = "Sts2McpBridge") =>
        Append("debug", category, message);

    public void Info(string message, string category = "Sts2McpBridge") =>
        Append("info", category, message);

    public void Warn(string message, string category = "Sts2McpBridge") =>
        Append("warn", category, message);

    public void Error(string message, Exception? ex = null, string category = "Sts2McpBridge") =>
        Append(
            ex is null ? "error" : "exception",
            category,
            ex is null ? message : $"{message}: {ex.GetType().Name}: {ex.Message}",
            ex?.GetType().FullName,
            ex?.ToString());

    public LogQueryResponseDto Query(
        long sinceSeq = 0,
        int limit = 200,
        string? levelCsv = null,
        string? containsText = null,
        string? categoryFilter = null)
    {
        limit = Math.Clamp(limit, 1, 2000);
        HashSet<string>? allowedLevels = null;
        if (!string.IsNullOrWhiteSpace(levelCsv))
        {
            allowedLevels = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (var part in levelCsv.Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries))
            {
                allowedLevels.Add(NormalizeLevel(part));
            }

            if (allowedLevels.Count == 0)
            {
                allowedLevels = null;
            }
        }

        var hasTextFilter = !string.IsNullOrWhiteSpace(containsText);
        var hasCategoryFilter = !string.IsNullOrWhiteSpace(categoryFilter);

        var result = new List<LogEntryDto>(Math.Min(limit, 256));
        long latestSeq;
        long oldestSeq;
        long droppedCount;
        int totalBuffered;
        var hasMore = false;

        lock (_lock)
        {
            latestSeq = _nextSeq - 1;
            oldestSeq = _count > 0 ? _ring[_head].Seq : 0;
            droppedCount = _droppedCount;
            totalBuffered = _count;

            for (var i = 0; i < _count; i++)
            {
                var entry = _ring[(_head + i) % _capacity];
                if (entry.Seq <= sinceSeq)
                {
                    continue;
                }

                if (allowedLevels is not null && !allowedLevels.Contains(entry.Level))
                {
                    continue;
                }

                if (hasCategoryFilter && !entry.Category.Contains(categoryFilter!, StringComparison.OrdinalIgnoreCase))
                {
                    continue;
                }

                if (hasTextFilter)
                {
                    var match =
                        entry.Message.Contains(containsText!, StringComparison.OrdinalIgnoreCase) ||
                        (entry.StackTrace?.Contains(containsText!, StringComparison.OrdinalIgnoreCase) ?? false) ||
                        (entry.ExceptionType?.Contains(containsText!, StringComparison.OrdinalIgnoreCase) ?? false);
                    if (!match)
                    {
                        continue;
                    }
                }

                if (result.Count >= limit)
                {
                    hasMore = true;
                    break;
                }

                result.Add(entry);
            }
        }

        return new LogQueryResponseDto(result, latestSeq, oldestSeq, droppedCount, totalBuffered, hasMore);
    }

    private void OnUnhandledException(object sender, UnhandledExceptionEventArgs e)
    {
        try
        {
            if (e.ExceptionObject is Exception ex)
            {
                Append("exception", "AppDomain.UnhandledException",
                    $"{ex.GetType().Name}: {ex.Message} (IsTerminating={e.IsTerminating})",
                    ex.GetType().FullName,
                    ex.ToString());
            }
            else
            {
                Append("exception", "AppDomain.UnhandledException",
                    $"Non-Exception object: {e.ExceptionObject} (IsTerminating={e.IsTerminating})");
            }
        }
        catch
        {
            // Never throw inside UnhandledException handler
        }
    }

    private void OnUnobservedTaskException(object? sender, UnobservedTaskExceptionEventArgs e)
    {
        try
        {
            Append("exception", "TaskScheduler.UnobservedTaskException",
                $"{e.Exception.GetType().Name}: {e.Exception.Message}",
                e.Exception.GetType().FullName,
                e.Exception.ToString());
        }
        catch
        {
            // Never throw inside event handler
        }
    }

    public static string NormalizeLevel(string? level)
    {
        if (string.IsNullOrWhiteSpace(level)) return "info";
        return level.Trim().ToLowerInvariant() switch
        {
            "verydebug" or "verbose" or "trace" or "debug" => "debug",
            "info" or "information" => "info",
            "warn" or "warning" => "warn",
            "err" or "error" => "error",
            "exception" or "fatal" or "critical" => "exception",
            var other => other
        };
    }
}
