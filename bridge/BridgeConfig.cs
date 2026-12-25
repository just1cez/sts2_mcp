using System;
using System.IO;
using System.Net;
using System.Net.Sockets;

namespace Sts2McpBridge;

public sealed class BridgeConfig
{
    public const string BridgeVersion = "0.3.0";
    public const string ProtocolVersion = "1.2";
    public const int DefaultPort = 15526;
    public const string DefaultHost = "127.0.0.1";
    public const int DefaultMainThreadTimeoutMs = 15000;
    public const int DefaultIdleTimeoutMs = 10000;
    public const int DefaultLogBufferCapacity = 2000;

    private string _host = DefaultHost;

    public string Host
    {
        get => _host;
        init => _host = SanitizeLoopbackHost(value);
    }

    public int Port { get; init; } = DefaultPort;
    public int MainThreadTimeoutMs { get; init; } = DefaultMainThreadTimeoutMs;
    public int DefaultIdleWaitTimeoutMs { get; init; } = DefaultIdleTimeoutMs;
    public int LogBufferCapacity { get; init; } = DefaultLogBufferCapacity;
    public string DefaultScreenshotDir { get; init; } = ResolveDefaultScreenshotDir();
    public string DefaultSnapshotDir { get; init; } = ResolveDefaultSnapshotDir();

    public string Prefix => $"http://{Host}:{Port}/";

    public static BridgeConfig LoadFromEnvironment()
    {
        var host = SanitizeLoopbackHost(Environment.GetEnvironmentVariable("STS2_MCP_HOST"));

        var port = ParseEnvInt("STS2_MCP_PORT", DefaultPort, 1024, 65535);
        var timeoutMs = ParseEnvInt("STS2_MCP_TIMEOUT_MS", DefaultMainThreadTimeoutMs, 500, 120000);
        var logCap = ParseEnvInt("STS2_MCP_LOG_CAPACITY", DefaultLogBufferCapacity, 100, 50000);

        var screenshotDir = Environment.GetEnvironmentVariable("STS2_MCP_SCREENSHOT_DIR");
        if (string.IsNullOrWhiteSpace(screenshotDir))
        {
            screenshotDir = ResolveDefaultScreenshotDir();
        }

        var snapshotDir = Environment.GetEnvironmentVariable("STS2_MCP_SNAPSHOT_DIR");
        if (string.IsNullOrWhiteSpace(snapshotDir))
        {
            snapshotDir = ResolveDefaultSnapshotDir();
        }

        return new BridgeConfig
        {
            Host = host,
            Port = port,
            MainThreadTimeoutMs = timeoutMs,
            LogBufferCapacity = logCap,
            DefaultScreenshotDir = screenshotDir,
            DefaultSnapshotDir = snapshotDir
        };
    }

    public static string SanitizeLoopbackHost(string? rawHost)
    {
        if (string.IsNullOrWhiteSpace(rawHost))
        {
            return DefaultHost;
        }

        var trimmed = rawHost.Trim();
        if (string.Equals(trimmed, "127.0.0.1", StringComparison.Ordinal) ||
            string.Equals(trimmed, "localhost", StringComparison.OrdinalIgnoreCase) ||
            string.Equals(trimmed, "[::1]", StringComparison.Ordinal))
        {
            return trimmed;
        }

        var unbracketed = trimmed.StartsWith('[') && trimmed.EndsWith(']') && trimmed.Length > 2
            ? trimmed[1..^1]
            : trimmed;
        if (IPAddress.TryParse(unbracketed, out var ip) && IPAddress.IsLoopback(ip))
        {
            return ip.AddressFamily == AddressFamily.InterNetworkV6
                ? $"[{ip}]"
                : ip.ToString();
        }

        return DefaultHost;
    }

    private static int ParseEnvInt(string name, int fallback, int min, int max)
    {
        var raw = Environment.GetEnvironmentVariable(name);
        if (!string.IsNullOrWhiteSpace(raw) && int.TryParse(raw.Trim(), out var parsed))
        {
            return Math.Clamp(parsed, min, max);
        }

        return fallback;
    }

    private static string ResolveDefaultScreenshotDir()
    {
        return Path.Combine(Path.GetTempPath(), "sts2_mcp_screenshots");
    }

    private static string ResolveDefaultSnapshotDir()
    {
        return Path.Combine(Path.GetTempPath(), "sts2_mcp_snapshots");
    }
}
