using System;

namespace Sts2McpBridge;

/// <summary>
/// Domain-level error carrying an HTTP status code and canonical error code from docs/protocol.md.
/// </summary>
public sealed class BridgeException : Exception
{
    public int StatusCode { get; }
    public string ErrorCode { get; }
    public object? Details { get; }
    public object? PartialData { get; }

    public BridgeException(
        int statusCode,
        string errorCode,
        string message,
        object? details = null,
        object? partialData = null,
        Exception? innerException = null)
        : base(message, innerException)
    {
        StatusCode = statusCode;
        ErrorCode = errorCode;
        Details = details;
        PartialData = partialData;
    }

    public static BridgeException InvalidArgument(string message, object? details = null) =>
        new(400, "INVALID_ARGUMENT", message, details);

    public static BridgeException Forbidden(string message, object? details = null) =>
        new(403, "FORBIDDEN", message, details);

    public static BridgeException NotFound(string message, object? details = null) =>
        new(404, "NOT_FOUND", message, details);

    public static BridgeException StateVersionMismatch(long expected, long actual) =>
        new(409, "STATE_VERSION_MISMATCH",
            $"Expected state_version {expected}, current is {actual}.",
            new { expected, actual });

    public static BridgeException IllegalAction(string message, object? details = null, object? partialData = null) =>
        new(409, "ILLEGAL_ACTION", message, details, partialData);

    public static BridgeException NotIdle(string message, object? details = null) =>
        new(409, "NOT_IDLE", message, details);

    public static BridgeException AlreadyExists(string message, object? details = null) =>
        new(409, "ALREADY_EXISTS", message, details);

    public static BridgeException ValidationError(string message, object? details = null) =>
        new(422, "VALIDATION_ERROR", message, details);

    public static BridgeException ActionFailed(string message, object? details = null, object? partialData = null, Exception? inner = null) =>
        new(500, "ACTION_FAILED", message, details, partialData, inner);

    public static BridgeException ConsoleError(string message, object? details = null, Exception? inner = null) =>
        new(500, "CONSOLE_ERROR", message, details, null, inner);

    public static BridgeException NotReady(string message, object? details = null) =>
        new(503, "NOT_READY", message, details);

    public static BridgeException Timeout(string message, object? details = null) =>
        new(504, "TIMEOUT", message, details);
}
