using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Text.Json;
using Godot;
using MegaCrit.Sts2.Core.Bindings.MegaSpine;
using MegaCrit.Sts2.Core.Nodes;
using MegaCrit.Sts2.Core.Nodes.Cards.Holders;
using MegaCrit.Sts2.Core.Nodes.GodotExtensions;

namespace Sts2McpBridge;

/// <summary>
/// Inspects Godot SceneTree (with short node refs, clickable_only/type_filter),
/// performs safe UI actions/bounded invoke (POST /scene/action), updates node properties (POST /scene/set),
/// inspects Spine / AnimationPlayer / AnimatedSprite2D state, and captures focusless GPU Viewport PNG
/// screenshots with optional cropping and offscreen bounding-box annotations (protocol v1.2).
/// MUST be invoked on Godot's main thread (via MainThreadDispatcher).
/// </summary>
public sealed class SceneInspector
{
    private static readonly HashSet<string> DeniedInvokeMethodNames = new(StringComparer.OrdinalIgnoreCase)
    {
        // Godot lifecycle overrides (also blocked by leading '_' check)
        "_notification", "_exittree", "_exit_tree", "_entertree", "_enter_tree",
        "_ready", "_process", "_physicsprocess", "_physics_process",
        "_input", "_unhandledinput", "_unhandled_input",
        "_unhandledkeyinput", "_unhandled_key_input", "_guiinput", "_gui_input",
        "_shortcutinput", "_shortcut_input",
        // Dangerous NGame / Node / Window / OS / IO methods (matched both verbatim and underscore-stripped)
        "free", "queuefree", "queue_free", "dispose", "execute",
        "createprocess", "create_process", "shellopen", "shell_open",
        "kill", "delete", "deletefile", "delete_file", "remove",
        "removeabsolute", "remove_absolute", "removechild", "remove_child",
        "replaceby", "replace_by", "reparent",
        "quit", "crash", "exit",
        "returntomainmenu", "return_to_main_menu",
        "reloadmainmenu", "reload_main_menu",
        "gototimeline", "go_to_timeline",
        "hide", "setmode", "set_mode",
        "set", "setdeferred", "set_deferred", "setindexed", "set_indexed",
        "setscript", "set_script", "setname", "set_name",
        "setblocksignals", "set_block_signals",
        "setmeta", "set_meta", "removemeta", "remove_meta",
        "setprocess", "set_process",
        "setprocessinternal", "set_process_internal",
        "setphysicsprocess", "set_physics_process",
        "setphysicsprocessinternal", "set_physics_process_internal",
        "setprocessmode", "set_process_mode",
        "setprocessinput", "set_process_input",
        "setprocessunhandledinput", "set_process_unhandled_input",
        "setprocessunhandledkeyinput", "set_process_unhandled_key_input",
        "setprocessshortcutinput", "set_process_shortcut_input",
        "setowner", "set_owner", "setscenefilepath", "set_scene_file_path",
        "call", "callv", "calldeferred", "call_deferred",
        "calldeferredthreadgroup", "call_deferred_thread_group",
        "callgroup", "call_group", "callgroupflags", "call_group_flags",
        "callthreadsafe", "call_thread_safe", "propagatecall", "propagate_call",
        "notification", "propagatenotification", "propagate_notification",
        "emitsignal", "emit_signal",
        "rpc", "rpcid", "rpc_id", "requestready", "request_ready",
        "writealltext", "writeallbytes", "openwrite", "start"
    };

    private static readonly HashSet<string> DeniedSetPropertyNames = new(StringComparer.OrdinalIgnoreCase)
    {
        "script", "process_mode", "processmode", "owner", "scene_file_path", "scenefilepath"
    };

    private static readonly string[] DeniedNamespacePrefixes =
    [
        "System.IO", "System.Diagnostics", "System.Reflection", "System.Net", "System.Runtime"
    ];

    private static readonly Color[] AnnotationPalette =
    [
        new Color("#ff4444"),
        new Color("#00e5ff"),
        new Color("#ffea00"),
        new Color("#69f0ae"),
        new Color("#ff6e40"),
        new Color("#e040fb"),
        new Color("#40c4ff"),
        new Color("#b2ff59")
    ];

    private readonly BridgeConfig _config;
    private readonly LogBuffer _logBuffer;
    private readonly object _refLock = new();
    private Dictionary<string, string> _refToPath = new(StringComparer.OrdinalIgnoreCase);
    private Dictionary<string, string> _pathToRef = new(StringComparer.Ordinal);

    public SceneInspector(BridgeConfig config, LogBuffer logBuffer)
    {
        _config = config;
        _logBuffer = logBuffer;
    }

    public SceneTree? GetSceneTree()
    {
        return BridgeRuntimeNode.GetSceneTreeOnMainThread();
    }

    public Node? GetRootNode()
    {
        return GetSceneTree()?.Root;
    }

    public string? TryResolveRefToPath(string? maybeRef)
    {
        if (string.IsNullOrWhiteSpace(maybeRef)) return null;
        lock (_refLock)
        {
            return _refToPath.TryGetValue(maybeRef.Trim(), out var p) ? p : null;
        }
    }

    public string? TryLookupRefForPath(string? path)
    {
        if (string.IsNullOrWhiteSpace(path)) return null;
        lock (_refLock)
        {
            return _pathToRef.TryGetValue(path, out var r) ? r : null;
        }
    }

    public Dictionary<string, object?> InspectTree(
        string? rootPath = "/root",
        int maxDepth = 3,
        string? filter = null,
        bool visibleOnly = false,
        bool includeProps = true,
        int maxNodes = 300,
        bool clickableOnly = false,
        string? typeFilter = null)
    {
        var tree = GetSceneTree()
            ?? throw BridgeException.NotReady("Godot SceneTree is not initialized yet.");

        var root = tree.Root
            ?? throw BridgeException.NotReady("Godot SceneTree.Root is null.");

        maxDepth = Math.Clamp(maxDepth, 0, 12);
        maxNodes = Math.Clamp(maxNodes, 1, 2000);

        var startNode = ResolveNodeOrRef(root, rootPath, null);
        if (startNode is null)
        {
            throw BridgeException.NotFound($"Scene node not found at path '{rootPath}'.");
        }

        var trimmedFilter = string.IsNullOrWhiteSpace(filter) ? null : filter.Trim();
        var trimmedTypeFilter = string.IsNullOrWhiteSpace(typeFilter) ? null : typeFilter.Trim();
        var hasAnyFilter = trimmedFilter is not null || trimmedTypeFilter is not null || clickableOnly;

        var visited = 0;
        var truncated = false;
        var newRefToPath = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        var newPathToRef = new Dictionary<string, string>(StringComparer.Ordinal);

        var rootDto = BuildNodeRecursive(
            startNode,
            depth: 0,
            maxDepth: maxDepth,
            filter: trimmedFilter,
            typeFilter: trimmedTypeFilter,
            clickableOnly: clickableOnly,
            hasAnyFilter: hasAnyFilter,
            visibleOnly: visibleOnly,
            includeProps: includeProps,
            maxNodes: maxNodes,
            visited: ref visited,
            truncated: ref truncated);

        var nodeCount = 0;
        if (rootDto is not null)
        {
            var nextRefIndex = 0;
            nodeCount = AssignRefsPreOrder(rootDto, ref nextRefIndex, newRefToPath, newPathToRef);
        }

        lock (_refLock)
        {
            _refToPath = newRefToPath;
            _pathToRef = newPathToRef;
        }

        return new Dictionary<string, object?>
        {
            ["root_path"] = startNode.GetPath().ToString(),
            ["node_count"] = nodeCount,
            ["truncated"] = truncated,
            ["tree"] = rootDto
        };
    }

    public Dictionary<string, object?> SetNodeProperty(string? path, string? nodeRef, string property, JsonElement value)
    {
        if (string.IsNullOrWhiteSpace(path) && string.IsNullOrWhiteSpace(nodeRef))
        {
            throw BridgeException.InvalidArgument("Either 'path' or 'ref' is required.");
        }

        if (string.IsNullOrWhiteSpace(property))
        {
            throw BridgeException.InvalidArgument("'property' is required.");
        }

        var propTrimmed = property.Trim();
        if (DeniedSetPropertyNames.Contains(propTrimmed))
        {
            throw BridgeException.Forbidden(
                $"Property '{propTrimmed}' is denied by the bridge safety policy.",
                new { property = propTrimmed });
        }

        var root = GetRootNode()
            ?? throw BridgeException.NotReady("Godot SceneTree.Root is null.");

        var (node, resolvedRef) = ResolveTargetNode(root, path, nodeRef);

        if (string.Equals(propTrimmed, "current_animation", StringComparison.OrdinalIgnoreCase))
        {
            var animResult = TrySetCurrentAnimation(node, value, resolvedRef);
            if (animResult is not null)
            {
                return animResult;
            }
        }

        var propName = new StringName(propTrimmed);
        var oldVariant = node.Get(propName);

        var propMeta = FindPropertyMeta(node, propTrimmed);
        if (propMeta is null && oldVariant.VariantType == Variant.Type.Nil)
        {
            throw BridgeException.NotFound(
                $"Property '{propTrimmed}' not found on node '{node.GetPath()}' ({node.GetType().Name} / {node.GetClass()}).");
        }

        var targetType = propMeta?.Type ?? oldVariant.VariantType;
        var newVariant = ConvertJsonToVariant(value, targetType);

        node.Set(propName, newVariant);
        var verifyVariant = node.Get(propName);

        return new Dictionary<string, object?>
        {
            ["path"] = node.GetPath().ToString(),
            ["ref"] = resolvedRef,
            ["property"] = propTrimmed,
            ["old_value"] = VariantToJsonSafe(oldVariant),
            ["new_value"] = VariantToJsonSafe(verifyVariant)
        };
    }

    public Dictionary<string, object?> ExecuteNodeAction(SceneActionRequest req)
    {
        if (req is null)
        {
            throw BridgeException.InvalidArgument("Request body is required.");
        }

        if (string.IsNullOrWhiteSpace(req.Path) && string.IsNullOrWhiteSpace(req.Ref))
        {
            throw BridgeException.InvalidArgument("Either 'path' or 'ref' is required.");
        }

        if (string.IsNullOrWhiteSpace(req.Action))
        {
            throw BridgeException.InvalidArgument("'action' is required (click|focus|hover|set_text|invoke).");
        }

        var root = GetRootNode()
            ?? throw BridgeException.NotReady("Godot SceneTree.Root is null.");

        var (node, resolvedRef) = ResolveTargetNode(root, req.Path, req.Ref);
        var nodePath = node.GetPath().ToString();
        var action = req.Action.Trim().ToLowerInvariant();

        switch (action)
        {
            case "click":
            {
                string msg;
                if (node is NClickableControl clickable)
                {
                    clickable.ForceClick();
                    msg = $"Clicked {node.Name} via NClickableControl.ForceClick().";
                }
                else if (node is NCardHolder holder)
                {
                    holder.EmitSignal(NCardHolder.SignalName.Pressed, holder);
                    msg = $"Clicked {node.Name} via NCardHolder.Pressed signal.";
                }
                else if (node is BaseButton btn)
                {
                    if (btn.Disabled)
                    {
                        throw BridgeException.IllegalAction($"Button '{nodePath}' is disabled.");
                    }

                    btn.EmitSignal(BaseButton.SignalName.Pressed);
                    msg = $"Clicked {node.Name} via BaseButton.Pressed signal.";
                }
                else if (GameHelpers.FindFirst<NClickableControl>(node) is { IsEnabled: true } childClickable)
                {
                    childClickable.ForceClick();
                    msg = $"Clicked child NClickableControl '{childClickable.Name}' under {node.Name}.";
                }
                else
                {
                    throw BridgeException.IllegalAction(
                        $"Node '{nodePath}' ({node.GetType().Name} / {node.GetClass()}) is not clickable.");
                }

                return MakeSceneActionResult(nodePath, resolvedRef, "click", null, null, msg);
            }

            case "focus":
            {
                if (node is not Control ctrl)
                {
                    throw BridgeException.IllegalAction($"Node '{nodePath}' is not a Control and cannot grab focus.");
                }

                ctrl.GrabFocus();
                return MakeSceneActionResult(nodePath, resolvedRef, "focus", null, null, $"Focused Control '{node.Name}'.");
            }

            case "hover":
            {
                if (node is not Control ctrl)
                {
                    throw BridgeException.IllegalAction($"Node '{nodePath}' is not a Control and cannot be hovered.");
                }

                ctrl.EmitSignal(Control.SignalName.MouseEntered);
                return MakeSceneActionResult(nodePath, resolvedRef, "hover", null, null, $"Emitted mouse_entered on '{node.Name}'.");
            }

            case "set_text":
            {
                var text = req.Text ?? throw BridgeException.InvalidArgument("'text' is required for set_text.");
                if (node is LineEdit lineEdit)
                {
                    lineEdit.Text = text;
                    lineEdit.EmitSignal(LineEdit.SignalName.TextChanged, text);
                    return MakeSceneActionResult(nodePath, resolvedRef, "set_text", null, text,
                        $"Set LineEdit '{node.Name}' text.");
                }

                if (node is TextEdit textEdit)
                {
                    textEdit.Text = text;
                    textEdit.EmitSignal(TextEdit.SignalName.TextChanged);
                    return MakeSceneActionResult(nodePath, resolvedRef, "set_text", null, text,
                        $"Set TextEdit '{node.Name}' text.");
                }

                throw BridgeException.IllegalAction($"Node '{nodePath}' ({node.GetClass()}) is neither a LineEdit nor a TextEdit.");
            }

            case "invoke":
            {
                var methodName = req.Method?.Trim();
                if (string.IsNullOrWhiteSpace(methodName))
                {
                    throw BridgeException.InvalidArgument("'method' is required for invoke.");
                }

                ValidateSafeInvokeMethodName(methodName);
                var rawArgs = req.Args ?? [];
                var invokeResult = InvokeSafeNodeMethod(node, methodName, rawArgs);

                return MakeSceneActionResult(
                    nodePath,
                    resolvedRef,
                    "invoke",
                    methodName,
                    invokeResult,
                    $"Invoked '{methodName}' on {node.Name}.");
            }

            default:
                throw BridgeException.InvalidArgument(
                    $"Unknown scene action '{req.Action}'. Expected click, focus, hover, set_text, or invoke.");
        }
    }

    public Dictionary<string, object?> CaptureScreenshot(
        string? requestedPath = null,
        string? viewportNodePath = null,
        int? maxWidth = null,
        string? cropNodePath = null,
        CropRectRequest? cropRect = null,
        bool includeBase64 = false,
        string currentScreen = "unknown",
        bool annotateClickable = false,
        List<string>? highlightPaths = null)
    {
        if (!string.IsNullOrWhiteSpace(cropNodePath) && cropRect is not null)
        {
            throw BridgeException.InvalidArgument("Provide either 'crop_node_path' or 'crop_rect', not both.");
        }

        var tree = GetSceneTree()
            ?? throw BridgeException.NotReady("Godot SceneTree is not initialized yet.");

        Viewport? viewport;
        if (!string.IsNullOrWhiteSpace(viewportNodePath))
        {
            var node = ResolveNodeOrRef(tree.Root, viewportNodePath, null);
            viewport = node as Viewport
                ?? throw BridgeException.InvalidArgument(
                    $"Node '{viewportNodePath}' was not found or is not a Godot Viewport.");
        }
        else
        {
            var ngame = NGame.Instance;
            viewport = (ngame is not null && GodotObject.IsInstanceValid(ngame))
                ? ngame.GetViewport() ?? tree.Root
                : tree.Root;
        }

        if (viewport is null)
        {
            throw BridgeException.NotReady("Viewport is null.");
        }

        var texture = viewport.GetTexture()
            ?? throw BridgeException.NotReady("Viewport.GetTexture() returned null (renderer may not have drawn a frame yet).");

        using var rawImage = texture.GetImage();
        if (rawImage is null || rawImage.IsEmpty())
        {
            throw BridgeException.NotReady("Viewport texture returned an empty image.");
        }

        var fullWidth = rawImage.GetWidth();
        var fullHeight = rawImage.GetHeight();
        var cropped = false;
        Dictionary<string, int>? appliedCropRect = null;
        Rect2I? appliedRegion = null;
        var annotations = new List<Dictionary<string, object?>>();

        Image workingImage = rawImage;
        Image? croppedOwned = null;

        try
        {
            if (!string.IsNullOrWhiteSpace(cropNodePath))
            {
                var targetNode = ResolveNodeOrRef(tree.Root, cropNodePath, null)
                    ?? throw BridgeException.NotFound($"Crop target node not found at path '{cropNodePath}'.");
                appliedRegion = ComputeNodePixelCropRect(targetNode, viewport, fullWidth, fullHeight);
            }
            else if (cropRect is not null)
            {
                if (cropRect.Width <= 0 || cropRect.Height <= 0)
                {
                    throw BridgeException.ValidationError("crop_rect width and height must be positive integers.");
                }

                appliedRegion = ClampRegion(cropRect.X, cropRect.Y, cropRect.Width, cropRect.Height, fullWidth, fullHeight);
            }

            if (appliedRegion.HasValue)
            {
                var reg = appliedRegion.Value;
                if (reg.Size.X <= 0 || reg.Size.Y <= 0)
                {
                    throw BridgeException.ValidationError(
                        $"Computed crop region is outside the viewport bounds ({fullWidth}x{fullHeight}).");
                }

                croppedOwned = rawImage.GetRegion(reg);
                if (croppedOwned is null || croppedOwned.IsEmpty())
                {
                    throw new BridgeException(500, "INTERNAL_ERROR", "Godot Image.GetRegion returned an empty image.");
                }

                workingImage = croppedOwned;
                cropped = true;
                appliedCropRect = new Dictionary<string, int>
                {
                    ["x"] = reg.Position.X,
                    ["y"] = reg.Position.Y,
                    ["width"] = reg.Size.X,
                    ["height"] = reg.Size.Y
                };
            }

            var preResizeW = workingImage.GetWidth();
            var preResizeH = workingImage.GetHeight();

            // Resize FIRST when max_width downscales the image so annotation outlines are drawn
            // crisply at output resolution and recorded annotation rects match output PNG dimensions.
            if (maxWidth.HasValue && maxWidth.Value > 0 && workingImage.GetWidth() > maxWidth.Value)
            {
                if (workingImage.IsCompressed())
                {
                    workingImage.Decompress();
                }

                var targetWidth = Math.Max(16, maxWidth.Value);
                var ratio = (double)targetWidth / workingImage.GetWidth();
                var targetHeight = Math.Max(16, (int)Math.Round(workingImage.GetHeight() * ratio));
                workingImage.Resize(targetWidth, targetHeight, Image.Interpolation.Lanczos);
            }

            // Draw offscreen bounding-box annotations (v1.2) — NEVER modifies the live scene!
            if (annotateClickable || (highlightPaths is { Count: > 0 }))
            {
                var nodesToAnnotate = CollectAnnotationTargets(tree.Root, annotateClickable, highlightPaths);
                if (nodesToAnnotate.Count > 0)
                {
                    // Ensure pixel-writable uncompressed format before SetPixel
                    if (workingImage.IsCompressed())
                    {
                        workingImage.Decompress();
                    }

                    if (workingImage.GetFormat() is not (Image.Format.Rgba8 or Image.Format.Rgb8))
                    {
                        workingImage.Convert(Image.Format.Rgba8);
                    }

                    var offsetX = appliedRegion?.Position.X ?? 0;
                    var offsetY = appliedRegion?.Position.Y ?? 0;
                    var imgW = workingImage.GetWidth();
                    var imgH = workingImage.GetHeight();
                    var scaleX = preResizeW > 0 ? (double)imgW / preResizeW : 1.0;
                    var scaleY = preResizeH > 0 ? (double)imgH / preResizeH : 1.0;

                    for (var i = 0; i < nodesToAnnotate.Count; i++)
                    {
                        var (n, nodeRef) = nodesToAnnotate[i];
                        Rect2I fullRect;
                        try
                        {
                            fullRect = ComputeNodePixelCropRect(n, viewport, fullWidth, fullHeight);
                        }
                        catch
                        {
                            continue;
                        }

                        var cropLocal = ClampRegion(
                            fullRect.Position.X - offsetX,
                            fullRect.Position.Y - offsetY,
                            fullRect.Size.X,
                            fullRect.Size.Y,
                            preResizeW,
                            preResizeH);

                        if (cropLocal.Size.X <= 0 || cropLocal.Size.Y <= 0) continue;

                        var scaledX = (int)Math.Floor(cropLocal.Position.X * scaleX);
                        var scaledY = (int)Math.Floor(cropLocal.Position.Y * scaleY);
                        var scaledRight = (int)Math.Ceiling((cropLocal.Position.X + cropLocal.Size.X) * scaleX);
                        var scaledBottom = (int)Math.Ceiling((cropLocal.Position.Y + cropLocal.Size.Y) * scaleY);

                        var localRect = ClampRegion(
                            scaledX,
                            scaledY,
                            Math.Max(1, scaledRight - scaledX),
                            Math.Max(1, scaledBottom - scaledY),
                            imgW,
                            imgH);

                        if (localRect.Size.X < 4 || localRect.Size.Y < 4) continue;

                        var color = AnnotationPalette[i % AnnotationPalette.Length];
                        DrawRectOutline(workingImage, localRect, color, thickness: 2);

                        annotations.Add(new Dictionary<string, object?>
                        {
                            ["ref"] = nodeRef,
                            ["path"] = n.GetPath().ToString(),
                            ["name"] = n.Name.ToString(),
                            ["godot_class"] = n.GetClass(),
                            ["rect"] = new Dictionary<string, int>
                            {
                                ["x"] = localRect.Position.X,
                                ["y"] = localRect.Position.Y,
                                ["width"] = localRect.Size.X,
                                ["height"] = localRect.Size.Y
                            },
                            ["color"] = "#" + color.ToHtml(false)
                        });
                    }
                }
            }

            var outputPath = ResolveScreenshotOutputPath(requestedPath);
            var dir = Path.GetDirectoryName(outputPath);
            if (!string.IsNullOrWhiteSpace(dir))
            {
                Directory.CreateDirectory(dir);
            }

            var saveErr = workingImage.SavePng(outputPath);
            if (saveErr != Error.Ok)
            {
                throw new BridgeException(500, "INTERNAL_ERROR",
                    $"Godot Image.SavePng failed with error {saveErr} for path '{outputPath}'.");
            }

            var width = workingImage.GetWidth();
            var height = workingImage.GetHeight();
            var timestamp = DateTimeOffset.UtcNow.ToString("O");
            long fileSize = 0;
            string? pngBase64 = null;

            try
            {
                if (includeBase64)
                {
                    var bytes = File.ReadAllBytes(outputPath);
                    fileSize = bytes.Length;
                    pngBase64 = Convert.ToBase64String(bytes);
                }
                else
                {
                    fileSize = new FileInfo(outputPath).Length;
                }
            }
            catch (Exception ex)
            {
                _logBuffer.Warn($"Could not read screenshot metadata for '{outputPath}': {ex.Message}", "SceneInspector");
            }

            return new Dictionary<string, object?>
            {
                ["path"] = outputPath,
                ["width"] = width,
                ["height"] = height,
                ["full_width"] = fullWidth,
                ["full_height"] = fullHeight,
                ["cropped"] = cropped,
                ["crop_rect"] = appliedCropRect,
                ["annotations"] = annotations,
                ["bytes"] = fileSize,
                ["timestamp_utc"] = timestamp,
                ["screen"] = currentScreen,
                ["png_base64"] = pngBase64
            };
        }
        finally
        {
            croppedOwned?.Dispose();
        }
    }

    // -----------------------------------------------------------------------
    // Annotation & safe invoke helpers
    // -----------------------------------------------------------------------

    private List<(Node Node, string? Ref)> CollectAnnotationTargets(
        Node root,
        bool annotateClickable,
        List<string>? highlightPaths)
    {
        var results = new List<(Node, string?)>();
        var seen = new HashSet<string>(StringComparer.Ordinal);

        if (highlightPaths is not null)
        {
            foreach (var raw in highlightPaths)
            {
                if (string.IsNullOrWhiteSpace(raw)) continue;
                var resolvedRef = TryResolveRefToPath(raw) is not null ? raw.Trim() : null;
                var node = ResolveNodeOrRef(root, resolvedRef is null ? raw : null, resolvedRef);
                if (node is null || !GodotObject.IsInstanceValid(node)) continue;
                var p = node.GetPath().ToString();
                if (!seen.Add(p)) continue;
                results.Add((node, resolvedRef ?? TryLookupRefForPath(p)));
            }
        }

        if (annotateClickable)
        {
            CollectVisibleClickableNodes(root, results, seen, maxCount: 60);
        }

        return results;
    }

    private void CollectVisibleClickableNodes(
        Node node,
        List<(Node, string?)> output,
        HashSet<string> seen,
        int maxCount)
    {
        if (output.Count >= maxCount || !GodotObject.IsInstanceValid(node)) return;
        if (!IsNodeVisible(node)) return;

        if (IsClickableNode(node) && IsNodeEnabled(node) && node is Control ctrl && ctrl.Size.X >= 8 && ctrl.Size.Y >= 8)
        {
            var p = node.GetPath().ToString();
            if (seen.Add(p))
            {
                output.Add((node, TryLookupRefForPath(p)));
            }
        }

        var count = node.GetChildCount();
        for (var i = 0; i < count; i++)
        {
            if (output.Count >= maxCount) break;
            var child = node.GetChild(i);
            if (child is not null)
            {
                CollectVisibleClickableNodes(child, output, seen, maxCount);
            }
        }
    }

    private static void DrawRectOutline(Image img, Rect2I rect, Color color, int thickness = 2)
    {
        var w = img.GetWidth();
        var h = img.GetHeight();
        var x0 = Math.Clamp(rect.Position.X, 0, w - 1);
        var y0 = Math.Clamp(rect.Position.Y, 0, h - 1);
        var x1 = Math.Clamp(rect.Position.X + rect.Size.X - 1, 0, w - 1);
        var y1 = Math.Clamp(rect.Position.Y + rect.Size.Y - 1, 0, h - 1);

        for (var t = 0; t < thickness; t++)
        {
            var top = Math.Clamp(y0 + t, 0, h - 1);
            var bottom = Math.Clamp(y1 - t, 0, h - 1);
            var left = Math.Clamp(x0 + t, 0, w - 1);
            var right = Math.Clamp(x1 - t, 0, w - 1);

            for (var x = x0; x <= x1; x++)
            {
                img.SetPixel(x, top, color);
                img.SetPixel(x, bottom, color);
            }

            for (var y = y0; y <= y1; y++)
            {
                img.SetPixel(left, y, color);
                img.SetPixel(right, y, color);
            }
        }
    }

    private static void ValidateSafeInvokeMethodName(string methodName)
    {
        var normalized = methodName.Trim();

        // Block ALL Godot underscore lifecycle overrides (_Notification, _ExitTree, _EnterTree,
        // _Ready, _Process, _PhysicsProcess, _Input, _UnhandledInput, etc.).
        if (normalized.StartsWith("_", StringComparison.Ordinal))
        {
            throw BridgeException.Forbidden(
                $"Godot underscore lifecycle/internal method '{normalized}' is denied by the bridge safety policy.",
                new { method = normalized });
        }

        var compact = normalized.Replace("_", string.Empty);
        if (DeniedInvokeMethodNames.Contains(normalized) || DeniedInvokeMethodNames.Contains(compact))
        {
            throw BridgeException.Forbidden(
                $"Method '{normalized}' is denied by the bridge safety policy.",
                new { method = normalized });
        }

        var lower = normalized.ToLowerInvariant();
        if (lower.StartsWith("call_", StringComparison.Ordinal) ||
            lower.StartsWith("calldeferred", StringComparison.Ordinal) ||
            lower.StartsWith("callgroup", StringComparison.Ordinal) ||
            lower.StartsWith("callthread", StringComparison.Ordinal) ||
            lower.StartsWith("abandon", StringComparison.Ordinal) ||
            lower.StartsWith("free", StringComparison.Ordinal) ||
            lower.StartsWith("dispose", StringComparison.Ordinal) ||
            lower.Contains("shell") || lower.Contains("delete") ||
            lower.Contains("remove_dir") || lower.Contains("queue_free") || lower.Contains("queuefree") ||
            lower.Contains("createprocess") || lower.Contains("create_process"))
        {
            throw BridgeException.Forbidden(
                $"Method '{normalized}' is denied by the bridge safety policy.",
                new { method = normalized });
        }
    }

    private static object? InvokeSafeNodeMethod(Node node, string methodName, List<JsonElement> rawArgs)
    {
        // 1. Try public C# instance method on node matching name and arity with primitive args
        var candidates = node.GetType()
            .GetMethods(BindingFlags.Instance | BindingFlags.Public)
            .Where(m => string.Equals(m.Name, methodName, StringComparison.OrdinalIgnoreCase) &&
                        !m.IsSpecialName &&
                        m.GetParameters().Length == rawArgs.Count)
            .ToList();

        foreach (var mi in candidates)
        {
            ValidateSafeInvokeMethodName(mi.Name);
            var declaringNs = mi.DeclaringType?.Namespace ?? string.Empty;
            if (DeniedNamespacePrefixes.Any(p => declaringNs.StartsWith(p, StringComparison.OrdinalIgnoreCase)))
            {
                throw BridgeException.Forbidden(
                    $"Method '{mi.DeclaringType?.FullName}.{mi.Name}' is in a restricted namespace.",
                    new { method = methodName });
            }

            if (TryBindPrimitiveArgs(mi.GetParameters(), rawArgs, out var boundArgs))
            {
                var ret = mi.Invoke(node, boundArgs);
                return ConvertClrReturnToJsonSafe(ret);
            }
        }

        // 2. Fallback to Godot dynamic method call (e.g. snake_case built-in Godot methods)
        if (node.HasMethod(methodName))
        {
            var variants = new Variant[rawArgs.Count];
            for (var i = 0; i < rawArgs.Count; i++)
            {
                variants[i] = ConvertJsonToVariant(rawArgs[i], Variant.Type.Nil);
            }

            var res = node.Call(methodName, variants);
            return VariantToJsonSafe(res);
        }

        throw BridgeException.NotFound(
            $"Safe invocable method '{methodName}' (with {rawArgs.Count} arg(s)) not found on node '{node.GetPath()}' ({node.GetType().Name}).");
    }

    private static bool TryBindPrimitiveArgs(ParameterInfo[] parameters, List<JsonElement> rawArgs, out object?[] bound)
    {
        bound = new object?[parameters.Length];
        for (var i = 0; i < parameters.Length; i++)
        {
            var pt = Nullable.GetUnderlyingType(parameters[i].ParameterType) ?? parameters[i].ParameterType;
            var el = rawArgs[i];
            try
            {
                if (el.ValueKind == JsonValueKind.Null)
                {
                    if (parameters[i].ParameterType.IsValueType && Nullable.GetUnderlyingType(parameters[i].ParameterType) is null)
                        return false;
                    bound[i] = null;
                }
                else if (pt == typeof(string))
                    bound[i] = el.ValueKind == JsonValueKind.String ? el.GetString() : el.GetRawText();
                else if (pt == typeof(bool))
                {
                    if (el.ValueKind == JsonValueKind.True)
                        bound[i] = true;
                    else if (el.ValueKind == JsonValueKind.False)
                        bound[i] = false;
                    else
                        return false;
                }
                else if (pt == typeof(int))
                    bound[i] = el.GetInt32();
                else if (pt == typeof(long))
                    bound[i] = el.GetInt64();
                else if (pt == typeof(float))
                    bound[i] = (float)el.GetDouble();
                else if (pt == typeof(double))
                    bound[i] = el.GetDouble();
                else if (pt == typeof(StringName))
                    bound[i] = new StringName(el.GetString() ?? string.Empty);
                else
                    return false;
            }
            catch
            {
                return false;
            }
        }

        return true;
    }

    private static object? ConvertClrReturnToJsonSafe(object? val)
    {
        return val switch
        {
            null => null,
            bool or int or long or float or double or decimal or string => val,
            Variant v => VariantToJsonSafe(v),
            Vector2 v2 => Vec2ToDict(v2),
            Rect2 r2 => new Dictionary<string, float>
            {
                ["x"] = r2.Position.X,
                ["y"] = r2.Position.Y,
                ["width"] = r2.Size.X,
                ["height"] = r2.Size.Y
            },
            Color c => "#" + c.ToHtml(true),
            StringName sn => sn.ToString(),
            NodePath np => np.ToString(),
            _ => val.ToString()
        };
    }

    private static Dictionary<string, object?> MakeSceneActionResult(
        string path,
        string? nodeRef,
        string action,
        string? method,
        object? result,
        string message) =>
        new()
        {
            ["path"] = path,
            ["ref"] = nodeRef,
            ["action"] = action,
            ["method"] = method,
            ["result"] = result,
            ["message"] = message
        };

    // -----------------------------------------------------------------------
    // Geometry & node resolution
    // -----------------------------------------------------------------------

    private (Node Node, string? ResolvedRef) ResolveTargetNode(Node root, string? path, string? nodeRef)
    {
        var resolvedPath = path;
        string? effectiveRef = null;

        if (!string.IsNullOrWhiteSpace(nodeRef))
        {
            effectiveRef = nodeRef.Trim();
            resolvedPath = TryResolveRefToPath(effectiveRef)
                ?? throw BridgeException.NotFound(
                    $"Scene node ref '{effectiveRef}' not found in latest GET /scene snapshot.");
        }
        else if (!string.IsNullOrWhiteSpace(path))
        {
            var maybePath = TryResolveRefToPath(path);
            if (maybePath is not null)
            {
                effectiveRef = path.Trim();
                resolvedPath = maybePath;
            }
        }

        var node = ResolveNode(root, resolvedPath)
            ?? throw BridgeException.NotFound($"Scene node not found at path '{resolvedPath}'.");

        effectiveRef ??= TryLookupRefForPath(node.GetPath().ToString());
        return (node, effectiveRef);
    }

    private Node? ResolveNodeOrRef(Node root, string? path, string? nodeRef)
    {
        if (!string.IsNullOrWhiteSpace(nodeRef))
        {
            var mapped = TryResolveRefToPath(nodeRef);
            return mapped is not null ? ResolveNode(root, mapped) : null;
        }

        if (!string.IsNullOrWhiteSpace(path))
        {
            var mapped = TryResolveRefToPath(path);
            if (mapped is not null)
            {
                return ResolveNode(root, mapped);
            }
        }

        return ResolveNode(root, path);
    }

    private static Rect2I ComputeNodePixelCropRect(Node targetNode, Viewport viewport, int fullWidth, int fullHeight)
    {
        var visibleSize = viewport.GetVisibleRect().Size;
        var scaleX = visibleSize.X > 0 ? fullWidth / visibleSize.X : 1f;
        var scaleY = visibleSize.Y > 0 ? fullHeight / visibleSize.Y : 1f;

        if (targetNode is Control control)
        {
            var xform = control.GetGlobalTransformWithCanvas();
            var size = control.Size;
            var p0 = xform * Vector2.Zero;
            var p1 = xform * new Vector2(size.X, 0);
            var p2 = xform * new Vector2(0, size.Y);
            var p3 = xform * size;

            var minX = MathF.Min(MathF.Min(p0.X, p1.X), MathF.Min(p2.X, p3.X));
            var maxX = MathF.Max(MathF.Max(p0.X, p1.X), MathF.Max(p2.X, p3.X));
            var minY = MathF.Min(MathF.Min(p0.Y, p1.Y), MathF.Min(p2.Y, p3.Y));
            var maxY = MathF.Max(MathF.Max(p0.Y, p1.Y), MathF.Max(p2.Y, p3.Y));

            var px = (int)MathF.Floor(minX * scaleX);
            var py = (int)MathF.Floor(minY * scaleY);
            var pw = (int)MathF.Ceiling((maxX - minX) * scaleX);
            var ph = (int)MathF.Ceiling((maxY - minY) * scaleY);
            return ClampRegion(px, py, Math.Max(1, pw), Math.Max(1, ph), fullWidth, fullHeight);
        }

        if (targetNode is Node2D node2D)
        {
            if (string.Equals(targetNode.GetClass(), "SpineSprite", StringComparison.OrdinalIgnoreCase))
            {
                try
                {
                    var sprite = new MegaSprite(Variant.From(targetNode));
                    if (sprite.IsAnimationStateReady())
                    {
                        var bounds = sprite.GetSkeleton()?.GetBounds();
                        if (bounds is { Size.X: > 1f, Size.Y: > 1f } rect)
                        {
                            var xform = node2D.GetGlobalTransformWithCanvas();
                            var p0 = xform * rect.Position;
                            var p1 = xform * new Vector2(rect.End.X, rect.Position.Y);
                            var p2 = xform * new Vector2(rect.Position.X, rect.End.Y);
                            var p3 = xform * rect.End;

                            var minX = MathF.Min(MathF.Min(p0.X, p1.X), MathF.Min(p2.X, p3.X));
                            var maxX = MathF.Max(MathF.Max(p0.X, p1.X), MathF.Max(p2.X, p3.X));
                            var minY = MathF.Min(MathF.Min(p0.Y, p1.Y), MathF.Min(p2.Y, p3.Y));
                            var maxY = MathF.Max(MathF.Max(p0.Y, p1.Y), MathF.Max(p2.Y, p3.Y));

                            var spx = (int)MathF.Floor(minX * scaleX);
                            var spy = (int)MathF.Floor(minY * scaleY);
                            var spw = (int)MathF.Ceiling((maxX - minX) * scaleX);
                            var sph = (int)MathF.Ceiling((maxY - minY) * scaleY);
                            var clamped = ClampRegion(spx, spy, Math.Max(1, spw), Math.Max(1, sph), fullWidth, fullHeight);
                            if (clamped.Size.X > 8 && clamped.Size.Y > 8)
                            {
                                return clamped;
                            }
                        }
                    }
                }
                catch
                {
                    // Fall back to centered box below
                }
            }

            var origin = node2D.GetGlobalTransformWithCanvas().Origin;
            var boxW = 360f;
            var boxH = 360f;
            var px = (int)MathF.Floor((origin.X - boxW * 0.5f) * scaleX);
            var py = (int)MathF.Floor((origin.Y - boxH * 0.75f) * scaleY);
            var pw = (int)MathF.Ceiling(boxW * scaleX);
            var ph = (int)MathF.Ceiling(boxH * scaleY);
            return ClampRegion(px, py, Math.Max(1, pw), Math.Max(1, ph), fullWidth, fullHeight);
        }

        throw BridgeException.ValidationError(
            $"Node '{targetNode.GetPath()}' ({targetNode.GetClass()}) is neither a Control nor a Node2D and cannot be cropped.");
    }

    private static Rect2I ClampRegion(int x, int y, int w, int h, int fullWidth, int fullHeight)
    {
        var x1 = Math.Clamp(x, 0, fullWidth);
        var y1 = Math.Clamp(y, 0, fullHeight);
        var x2 = Math.Clamp(x + w, 0, fullWidth);
        var y2 = Math.Clamp(y + h, 0, fullHeight);
        return new Rect2I(x1, y1, Math.Max(0, x2 - x1), Math.Max(0, y2 - y1));
    }

    private Dictionary<string, object?>? TrySetCurrentAnimation(Node node, JsonElement value, string? resolvedRef)
    {
        var animName = value.ValueKind == JsonValueKind.String ? value.GetString() : value.ToString();
        if (string.IsNullOrWhiteSpace(animName))
        {
            throw BridgeException.InvalidArgument("'value' must be a non-empty animation name string.");
        }

        if (node is AnimationPlayer animPlayer)
        {
            var oldAnim = animPlayer.CurrentAnimation.ToString();
            if (!animPlayer.HasAnimation(animName))
            {
                throw BridgeException.NotFound($"Animation '{animName}' not found on AnimationPlayer '{node.GetPath()}'.");
            }

            animPlayer.Play(animName);
            return new Dictionary<string, object?>
            {
                ["path"] = node.GetPath().ToString(),
                ["ref"] = resolvedRef,
                ["property"] = "current_animation",
                ["old_value"] = oldAnim,
                ["new_value"] = animPlayer.CurrentAnimation.ToString()
            };
        }

        if (node is AnimatedSprite2D animatedSprite)
        {
            if (animatedSprite.SpriteFrames is null || !animatedSprite.SpriteFrames.HasAnimation(animName))
            {
                throw BridgeException.NotFound(
                    $"Animation '{animName}' not found on AnimatedSprite2D '{node.GetPath()}'.",
                    new { available_animations = animatedSprite.SpriteFrames?.GetAnimationNames() ?? Array.Empty<string>() });
            }

            var oldAnim = animatedSprite.Animation.ToString();
            animatedSprite.Play(animName);
            return new Dictionary<string, object?>
            {
                ["path"] = node.GetPath().ToString(),
                ["ref"] = resolvedRef,
                ["property"] = "current_animation",
                ["old_value"] = oldAnim,
                ["new_value"] = animatedSprite.Animation.ToString()
            };
        }

        if (string.Equals(node.GetClass(), "SpineSprite", StringComparison.OrdinalIgnoreCase))
        {
            var megaSprite = new MegaSprite(Variant.From(node));
            if (megaSprite.IsAnimationStateReady())
            {
                var data = megaSprite.GetSkeleton()?.GetData();
                if (data is not null && !data.HasAnimation(animName))
                {
                    throw BridgeException.NotFound(
                        $"Spine animation '{animName}' not found on node '{node.GetPath()}'.",
                        new { available_animations = data.GetAnimationNames() });
                }

                var animState = megaSprite.TryGetAnimationState();
                if (animState is not null)
                {
                    var oldAnim = animState.GetCurrentAnimationName(0);
                    animState.SetAnimation(animName, loop: true, trackId: 0);
                    return new Dictionary<string, object?>
                    {
                        ["path"] = node.GetPath().ToString(),
                        ["ref"] = resolvedRef,
                        ["property"] = "current_animation",
                        ["old_value"] = string.IsNullOrEmpty(oldAnim) ? null : oldAnim,
                        ["new_value"] = animName
                    };
                }
            }
        }

        return null;
    }

    private string ResolveScreenshotOutputPath(string? requestedPath)
    {
        if (!string.IsNullOrWhiteSpace(requestedPath))
        {
            var trimmed = requestedPath.Trim();
            if (trimmed.Contains('\0'))
            {
                throw BridgeException.InvalidArgument("Screenshot path contains an invalid null character.");
            }

            if (trimmed.StartsWith(@"\\", StringComparison.Ordinal) ||
                trimmed.StartsWith("//", StringComparison.Ordinal) ||
                trimmed.StartsWith(@"\/", StringComparison.Ordinal) ||
                trimmed.StartsWith(@"/\", StringComparison.Ordinal))
            {
                throw BridgeException.InvalidArgument(
                    $"Screenshot path '{trimmed}' cannot be a UNC or Windows device path.");
            }

            // Reject any '..' traversal segment upfront (both relative and explicit paths)
            var rawSegments = trimmed.Split(['/', '\\'], StringSplitOptions.RemoveEmptyEntries);
            if (rawSegments.Any(seg => string.Equals(seg, "..", StringComparison.Ordinal)))
            {
                throw BridgeException.InvalidArgument(
                    $"Screenshot path '{trimmed}' must not contain '..' path traversal segments.");
            }

            // Reject NTFS Alternate Data Streams (e.g. 'file.png:stream') on Windows
            if (OperatingSystem.IsWindows())
            {
                var colonIdx = trimmed.IndexOf(':');
                var hasDrivePrefix = trimmed.Length >= 2 && char.IsLetter(trimmed[0]) && trimmed[1] == ':';
                if ((hasDrivePrefix && trimmed.IndexOf(':', 2) >= 0) || (!hasDrivePrefix && colonIdx >= 0))
                {
                    throw BridgeException.InvalidArgument(
                        $"Screenshot path '{trimmed}' contains an invalid ':' character.");
                }
            }

            string expanded;
            bool isExplicitAbsolute;
            try
            {
                if (Path.IsPathFullyQualified(trimmed))
                {
                    expanded = Path.GetFullPath(trimmed);
                    isExplicitAbsolute = true;
                }
                else if (Path.IsPathRooted(trimmed))
                {
                    throw BridgeException.InvalidArgument(
                        $"Screenshot path '{trimmed}' must be either a fully qualified local path or a relative path within the default screenshot directory.");
                }
                else
                {
                    var baseDir = Path.GetFullPath(_config.DefaultScreenshotDir);
                    expanded = Path.GetFullPath(Path.Combine(baseDir, trimmed));
                    if (!IsPathUnderDirectory(expanded, baseDir))
                    {
                        throw BridgeException.InvalidArgument(
                            $"Relative screenshot path '{trimmed}' escapes the default screenshot directory.");
                    }

                    isExplicitAbsolute = false;
                }
            }
            catch (BridgeException)
            {
                throw;
            }
            catch (Exception ex) when (ex is ArgumentException or NotSupportedException or PathTooLongException)
            {
                throw BridgeException.InvalidArgument($"Invalid screenshot path '{trimmed}': {ex.Message}");
            }

            if (expanded.StartsWith(@"\\", StringComparison.Ordinal) ||
                expanded.StartsWith("//", StringComparison.Ordinal))
            {
                throw BridgeException.InvalidArgument(
                    $"Screenshot path '{trimmed}' cannot resolve to a UNC or device path.");
            }

            var fileName = Path.GetFileName(expanded);
            if (string.IsNullOrWhiteSpace(fileName))
            {
                throw BridgeException.InvalidArgument(
                    $"Screenshot path '{trimmed}' must specify a file name.");
            }

            // Enforce .png extension safely (reject non-.png extensions such as .exe/.dll/.save/.bat)
            var ext = Path.GetExtension(expanded);
            if (string.IsNullOrEmpty(ext))
            {
                expanded += ".png";
            }
            else if (!string.Equals(ext, ".png", StringComparison.OrdinalIgnoreCase))
            {
                throw BridgeException.InvalidArgument(
                    $"Screenshot path '{trimmed}' must end with '.png' (got '{ext}').");
            }

            if (isExplicitAbsolute && !IsAllowedExplicitScreenshotPath(expanded))
            {
                throw BridgeException.Forbidden(
                    $"Screenshot path '{trimmed}' is outside allowed screenshot directories (STS2_MCP_SCREENSHOT_DIR, temp directory, or workspace screenshots/reports directory).",
                    new { path = trimmed });
            }

            return expanded;
        }

        Directory.CreateDirectory(_config.DefaultScreenshotDir);
        var fileNameDefault = $"sts2_{DateTimeOffset.UtcNow:yyyyMMdd_HHmmss_fff}.png";
        return Path.Combine(_config.DefaultScreenshotDir, fileNameDefault);
    }

    private bool IsAllowedExplicitScreenshotPath(string fullPath)
    {
        // 1. Always allow within configured STS2_MCP_SCREENSHOT_DIR
        try
        {
            var configuredDir = Path.GetFullPath(_config.DefaultScreenshotDir);
            if (IsPathUnderDirectory(fullPath, configuredDir))
            {
                return true;
            }
        }
        catch { }

        // 2. Always allow within OS temp directory
        try
        {
            var tempDir = Path.GetFullPath(Path.GetTempPath());
            if (IsPathUnderDirectory(fullPath, tempDir))
            {
                return true;
            }
        }
        catch { }

        // 3. Reject system, game-executable, and STS2 save/appdata directories
        if (IsUnderBlockedScreenshotDirectory(fullPath))
        {
            return false;
        }

        // 4. Allow explicit workspace paths under a 'screenshots' or 'reports' directory
        var parentDir = Path.GetDirectoryName(fullPath);
        if (string.IsNullOrWhiteSpace(parentDir))
        {
            return false;
        }

        var parentSegments = parentDir.Split(['/', '\\'], StringSplitOptions.RemoveEmptyEntries);
        return parentSegments.Any(seg =>
            string.Equals(seg, "screenshots", StringComparison.OrdinalIgnoreCase) ||
            string.Equals(seg, "reports", StringComparison.OrdinalIgnoreCase));
    }

    private static bool IsUnderBlockedScreenshotDirectory(string fullPath)
    {
        var blockedRoots = new List<string>();

        static void AddIfNonEmpty(List<string> list, string? candidate)
        {
            if (string.IsNullOrWhiteSpace(candidate)) return;
            try
            {
                list.Add(Path.GetFullPath(candidate));
            }
            catch { }
        }

        if (OperatingSystem.IsWindows())
        {
            AddIfNonEmpty(blockedRoots, System.Environment.GetFolderPath(System.Environment.SpecialFolder.Windows));
            AddIfNonEmpty(blockedRoots, System.Environment.GetFolderPath(System.Environment.SpecialFolder.System));
            AddIfNonEmpty(blockedRoots, System.Environment.GetFolderPath(System.Environment.SpecialFolder.SystemX86));
            AddIfNonEmpty(blockedRoots, System.Environment.GetFolderPath(System.Environment.SpecialFolder.ProgramFiles));
            AddIfNonEmpty(blockedRoots, System.Environment.GetFolderPath(System.Environment.SpecialFolder.ProgramFilesX86));
            AddIfNonEmpty(blockedRoots, System.Environment.GetFolderPath(System.Environment.SpecialFolder.CommonApplicationData));

            var appData = System.Environment.GetFolderPath(System.Environment.SpecialFolder.ApplicationData);
            if (!string.IsNullOrWhiteSpace(appData))
            {
                AddIfNonEmpty(blockedRoots, Path.Combine(appData, "SlayTheSpire2"));
            }

            var localAppData = System.Environment.GetFolderPath(System.Environment.SpecialFolder.LocalApplicationData);
            if (!string.IsNullOrWhiteSpace(localAppData))
            {
                AddIfNonEmpty(blockedRoots, Path.Combine(localAppData, "SlayTheSpire2"));
            }
        }
        else
        {
            foreach (var unixSys in new[] { "/etc", "/usr", "/bin", "/sbin", "/boot", "/dev", "/proc", "/sys", "/var", "/System", "/Library" })
            {
                AddIfNonEmpty(blockedRoots, unixSys);
            }
        }

        AddIfNonEmpty(blockedRoots, System.Environment.GetEnvironmentVariable("STS2_APPDATA_DIR"));
        AddIfNonEmpty(blockedRoots, System.Environment.GetEnvironmentVariable("STS2_GAME_DIR"));
        AddIfNonEmpty(blockedRoots, AppContext.BaseDirectory);

        foreach (var root in blockedRoots)
        {
            if (IsPathUnderDirectory(fullPath, root))
            {
                return true;
            }
        }

        return false;
    }

    private static bool IsPathUnderDirectory(string candidateFullPath, string baseDirectoryFullPath)
    {
        var baseNormalized = baseDirectoryFullPath.TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
        var baseWithSep = baseNormalized + Path.DirectorySeparatorChar;
        var comparison = OperatingSystem.IsWindows()
            ? StringComparison.OrdinalIgnoreCase
            : StringComparison.Ordinal;
        return candidateFullPath.StartsWith(baseWithSep, comparison);
    }

    private static Node? ResolveNode(Node root, string? path)
    {
        if (string.IsNullOrWhiteSpace(path) || path.Trim() == "/root" || path.Trim() == "/")
        {
            return root;
        }

        var trimmed = path.Trim();
        if (trimmed.StartsWith("/root/", StringComparison.Ordinal))
        {
            var relative = trimmed.Substring("/root/".Length);
            return root.GetNodeOrNull(relative);
        }

        return root.GetNodeOrNull(trimmed);
    }

    private static bool IsNodeVisible(Node node)
    {
        if (node is CanvasItem ci) return ci.Visible;
        if (node is Window w) return w.Visible;
        return true;
    }

    public static bool IsClickableNode(Node node)
    {
        return node is NClickableControl
            or BaseButton
            or NCardHolder
            or LineEdit
            or TextEdit
            or OptionButton
            or Godot.Range;
    }

    public static bool IsNodeEnabled(Node node)
    {
        return node switch
        {
            NClickableControl nc => nc.IsEnabled,
            BaseButton bb => !bb.Disabled,
            LineEdit le => le.Editable,
            TextEdit te => te.Editable,
            _ => true
        };
    }

    private static bool MatchesFilters(Node node, string? filter, string? typeFilter, bool clickableOnly)
    {
        if (clickableOnly && !IsClickableNode(node))
        {
            return false;
        }

        if (filter is not null)
        {
            var name = node.Name.ToString();
            var godotClass = node.GetClass();
            var csType = node.GetType().FullName ?? node.GetType().Name;
            if (!name.Contains(filter, StringComparison.OrdinalIgnoreCase) &&
                !godotClass.Contains(filter, StringComparison.OrdinalIgnoreCase) &&
                !csType.Contains(filter, StringComparison.OrdinalIgnoreCase))
            {
                return false;
            }
        }

        if (typeFilter is not null)
        {
            if (!MatchesTypeHierarchy(node, typeFilter))
            {
                return false;
            }
        }

        return true;
    }

    private static bool MatchesTypeHierarchy(Node node, string typeFilter)
    {
        if (node.GetClass().Contains(typeFilter, StringComparison.OrdinalIgnoreCase))
        {
            return true;
        }

        for (var t = node.GetType(); t is not null && t != typeof(object); t = t.BaseType)
        {
            if (t.Name.Contains(typeFilter, StringComparison.OrdinalIgnoreCase) ||
                (t.FullName?.Contains(typeFilter, StringComparison.OrdinalIgnoreCase) ?? false))
            {
                return true;
            }
        }

        return false;
    }

    private Dictionary<string, object?>? BuildNodeRecursive(
        Node node,
        int depth,
        int maxDepth,
        string? filter,
        string? typeFilter,
        bool clickableOnly,
        bool hasAnyFilter,
        bool visibleOnly,
        bool includeProps,
        int maxNodes,
        ref int visited,
        ref bool truncated)
    {
        if (visibleOnly && !IsNodeVisible(node))
        {
            return null;
        }

        if (depth > 0 && visited >= maxNodes)
        {
            truncated = true;
            return null;
        }

        var selfMatches = !hasAnyFilter || MatchesFilters(node, filter, typeFilter, clickableOnly);
        var childCount = node.GetChildCount();
        var childDtos = new List<Dictionary<string, object?>>();

        if (!hasAnyFilter || selfMatches)
        {
            visited++;
        }

        if (depth < maxDepth && childCount > 0)
        {
            for (var i = 0; i < childCount; i++)
            {
                if (visited >= maxNodes)
                {
                    truncated = true;
                    break;
                }

                var child = node.GetChild(i);
                if (child is null) continue;

                var childDto = BuildNodeRecursive(
                    child,
                    depth + 1,
                    maxDepth,
                    filter,
                    typeFilter,
                    clickableOnly,
                    hasAnyFilter,
                    visibleOnly,
                    includeProps,
                    maxNodes,
                    ref visited,
                    ref truncated);

                if (childDto is not null)
                {
                    childDtos.Add(childDto);
                }
            }
        }

        if (hasAnyFilter)
        {
            if (!selfMatches && childDtos.Count == 0 && depth > 0)
            {
                return null;
            }

            // Never discard depth == 0 or ancestors that already have non-empty childDtos.
            if (!selfMatches)
            {
                visited++;
            }
        }

        var nodePath = node.GetPath().ToString();
        var dto = BuildSingleNodeDict(node, nodePath, string.Empty, includeProps);
        dto["child_count"] = childCount;
        dto["children"] = childDtos;
        return dto;
    }

    private static int AssignRefsPreOrder(
        Dictionary<string, object?> dto,
        ref int nextRefIndex,
        Dictionary<string, string> refToPath,
        Dictionary<string, string> pathToRef)
    {
        var nodeRef = $"n{nextRefIndex++}";
        dto["ref"] = nodeRef;
        if (dto.TryGetValue("path", out var pathObj) && pathObj is string nodePath)
        {
            refToPath[nodeRef] = nodePath;
            pathToRef[nodePath] = nodeRef;
        }

        var count = 1;
        if (dto.TryGetValue("children", out var childrenObj) && childrenObj is List<Dictionary<string, object?>> children)
        {
            foreach (var child in children)
            {
                count += AssignRefsPreOrder(child, ref nextRefIndex, refToPath, pathToRef);
            }
        }

        return count;
    }

    private Dictionary<string, object?> BuildSingleNodeDict(Node node, string nodePath, string nodeRef, bool includeProps)
    {
        bool? visible = node switch
        {
            CanvasItem ci => ci.Visible,
            Window w => w.Visible,
            _ => null
        };

        var dict = new Dictionary<string, object?>
        {
            ["ref"] = nodeRef,
            ["name"] = node.Name.ToString(),
            ["path"] = nodePath,
            ["godot_class"] = node.GetClass(),
            ["csharp_type"] = node.GetType().FullName ?? node.GetType().Name,
            ["visible"] = visible
        };

        if (includeProps)
        {
            dict["props"] = BuildPropsDict(node);
        }

        dict["animation"] = TryReadAnimationInfo(node);
        return dict;
    }

    private static Dictionary<string, object?> BuildPropsDict(Node node)
    {
        var props = new Dictionary<string, object?>
        {
            ["is_clickable"] = IsClickableNode(node),
            ["enabled"] = IsNodeEnabled(node)
        };

        if (node is Control control)
        {
            var globalRect = control.GetGlobalRect();
            props["position"] = Vec2ToDict(control.Position);
            props["global_position"] = Vec2ToDict(control.GlobalPosition);
            props["size"] = Vec2ToDict(control.Size);
            props["global_rect"] = new Dictionary<string, float>
            {
                ["x"] = globalRect.Position.X,
                ["y"] = globalRect.Position.Y,
                ["width"] = globalRect.Size.X,
                ["height"] = globalRect.Size.Y
            };
            props["scale"] = Vec2ToDict(control.Scale);
            props["rotation_degrees"] = control.RotationDegrees;
        }
        else if (node is Node2D node2D)
        {
            props["position"] = Vec2ToDict(node2D.Position);
            props["global_position"] = Vec2ToDict(node2D.GlobalPosition);
            props["global_rect"] = null;
            props["scale"] = Vec2ToDict(node2D.Scale);
            props["rotation_degrees"] = node2D.RotationDegrees;
        }
        else if (node is Window win)
        {
            props["position"] = new Dictionary<string, float> { ["x"] = win.Position.X, ["y"] = win.Position.Y };
            props["size"] = new Dictionary<string, float> { ["x"] = win.Size.X, ["y"] = win.Size.Y };
            props["global_rect"] = new Dictionary<string, float>
            {
                ["x"] = 0f,
                ["y"] = 0f,
                ["width"] = win.Size.X,
                ["height"] = win.Size.Y
            };
        }

        if (node is CanvasItem ci)
        {
            props["z_index"] = ci.ZIndex;
            props["modulate"] = "#" + ci.Modulate.ToHtml(true);
            props["visible_in_tree"] = ci.IsVisibleInTree();
        }

        if (node is Label label)
        {
            props["text"] = label.Text;
        }
        else if (node is RichTextLabel rtl)
        {
            props["text"] = rtl.Text;
        }
        else if (node is LineEdit le)
        {
            props["text"] = le.Text;
        }
        else if (node is TextEdit te)
        {
            props["text"] = te.Text;
        }
        else if (node is Button button)
        {
            props["text"] = button.Text;
            props["disabled"] = button.Disabled;
        }
        else if (node is BaseButton baseButton)
        {
            props["disabled"] = baseButton.Disabled;
        }

        return props;
    }

    private static Dictionary<string, object?>? TryReadAnimationInfo(Node node)
    {
        if (node is AnimationPlayer animPlayer)
        {
            return new Dictionary<string, object?>
            {
                ["kind"] = "AnimationPlayer",
                ["current_animation"] = animPlayer.CurrentAnimation.ToString(),
                ["queued_animations"] = Array.Empty<string>(),
                ["is_playing"] = animPlayer.IsPlaying(),
                ["speed_scale"] = animPlayer.SpeedScale,
                ["skin"] = null,
                ["animations"] = animPlayer.GetAnimationList()
            };
        }

        if (node is AnimatedSprite2D animatedSprite)
        {
            var anims = animatedSprite.SpriteFrames?.GetAnimationNames() ?? Array.Empty<string>();
            return new Dictionary<string, object?>
            {
                ["kind"] = "AnimatedSprite2D",
                ["current_animation"] = animatedSprite.Animation.ToString(),
                ["queued_animations"] = Array.Empty<string>(),
                ["is_playing"] = animatedSprite.IsPlaying(),
                ["speed_scale"] = animatedSprite.SpeedScale,
                ["skin"] = null,
                ["animations"] = anims
            };
        }

        var godotClass = node.GetClass();
        var typeName = node.GetType().Name;
        var isSpine =
            string.Equals(godotClass, "SpineSprite", StringComparison.OrdinalIgnoreCase) ||
            godotClass.Contains("Spine", StringComparison.OrdinalIgnoreCase) ||
            typeName.Contains("Spine", StringComparison.OrdinalIgnoreCase);

        if (!isSpine) return null;

        var info = new Dictionary<string, object?>
        {
            ["kind"] = godotClass,
            ["current_animation"] = null,
            ["queued_animations"] = Array.Empty<string>(),
            ["is_playing"] = null,
            ["speed_scale"] = null,
            ["skin"] = null,
            ["animations"] = Array.Empty<string>()
        };

        try
        {
            if (string.Equals(godotClass, "SpineSprite", StringComparison.OrdinalIgnoreCase))
            {
                var megaSprite = new MegaSprite(Variant.From(node));
                if (megaSprite.IsAnimationStateReady())
                {
                    var animState = megaSprite.TryGetAnimationState();
                    if (animState is not null)
                    {
                        var currentName = animState.GetCurrentAnimationName(0);
                        info["current_animation"] = string.IsNullOrEmpty(currentName) ? null : currentName;
                        info["is_playing"] = !string.IsNullOrEmpty(currentName);
                        var queued = animState.GetQueuedAnimationNames(0);
                        if (queued is not null)
                        {
                            info["queued_animations"] = queued;
                        }
                    }

                    var skelData = megaSprite.GetSkeleton()?.GetData();
                    if (skelData is not null)
                    {
                        var allAnims = skelData.GetAnimationNames();
                        if (allAnims is not null)
                        {
                            info["animations"] = allAnims;
                        }
                    }
                }
            }

            var previewSkin = node.Get("preview_skin");
            if (previewSkin.VariantType == Variant.Type.String)
            {
                var skinStr = previewSkin.AsString();
                if (!string.IsNullOrEmpty(skinStr))
                {
                    info["skin"] = skinStr;
                }
            }
        }
        catch (Exception ex)
        {
            info["inspect_error"] = ex.Message;
        }

        return info;
    }

    private sealed record PropMeta(string Name, Variant.Type Type);

    private static PropMeta? FindPropertyMeta(Node node, string propertyName)
    {
        try
        {
            foreach (var entry in node.GetPropertyList())
            {
                if (!entry.TryGetValue("name", out var nameVar)) continue;
                if (!string.Equals(nameVar.AsString(), propertyName, StringComparison.Ordinal)) continue;

                var typeInt = entry.TryGetValue("type", out var typeVar) ? typeVar.AsInt32() : (int)Variant.Type.Nil;
                return new PropMeta(propertyName, (Variant.Type)typeInt);
            }
        }
        catch { }

        return null;
    }

    private static Variant ConvertJsonToVariant(JsonElement value, Variant.Type targetType)
    {
        if (value.ValueKind == JsonValueKind.Null)
        {
            return default;
        }

        switch (targetType)
        {
            case Variant.Type.Bool:
                if (value.ValueKind == JsonValueKind.True)
                    return Variant.From(true);
                if (value.ValueKind == JsonValueKind.False)
                    return Variant.From(false);
                throw BridgeException.InvalidArgument("Expected boolean value (true/false) for property type Bool.");

            case Variant.Type.Int:
                if (value.ValueKind == JsonValueKind.Number && value.TryGetInt64(out var i64))
                    return Variant.From(i64);
                if (value.ValueKind == JsonValueKind.String && long.TryParse(value.GetString(), out var si64))
                    return Variant.From(si64);
                throw BridgeException.InvalidArgument("Expected integer value for property type Int.");

            case Variant.Type.Float:
                if (value.ValueKind == JsonValueKind.Number && value.TryGetDouble(out var d))
                    return Variant.From(d);
                if (value.ValueKind == JsonValueKind.String && double.TryParse(value.GetString(), NumberStyles.Float, CultureInfo.InvariantCulture, out var sd))
                    return Variant.From(sd);
                throw BridgeException.InvalidArgument("Expected numeric value for property type Float.");

            case Variant.Type.String:
                return Variant.From(value.ValueKind == JsonValueKind.String ? value.GetString() ?? "" : value.GetRawText());

            case Variant.Type.StringName:
                return Variant.From(new StringName(value.ValueKind == JsonValueKind.String ? value.GetString() ?? "" : value.GetRawText()));

            case Variant.Type.Vector2:
                return Variant.From(ParseVector2(value));

            case Variant.Type.Vector2I:
            {
                var v = ParseVector2(value);
                return Variant.From(new Vector2I((int)MathF.Round(v.X), (int)MathF.Round(v.Y)));
            }

            case Variant.Type.Color:
                return Variant.From(ParseColor(value));

            default:
                return value.ValueKind switch
                {
                    JsonValueKind.True => Variant.From(true),
                    JsonValueKind.False => Variant.From(false),
                    JsonValueKind.Number when value.TryGetInt64(out var n) => Variant.From(n),
                    JsonValueKind.Number => Variant.From(value.GetDouble()),
                    JsonValueKind.String => Variant.From(value.GetString() ?? ""),
                    _ => throw BridgeException.InvalidArgument($"Unsupported value type '{value.ValueKind}' for Godot Variant type '{targetType}'.")
                };
        }
    }

    private static Vector2 ParseVector2(JsonElement el)
    {
        try
        {
            if (el.ValueKind == JsonValueKind.Object)
            {
                var x = el.TryGetProperty("x", out var xe) ? (float)xe.GetDouble() : 0f;
                var y = el.TryGetProperty("y", out var ye) ? (float)ye.GetDouble() : 0f;
                return new Vector2(x, y);
            }

            if (el.ValueKind == JsonValueKind.Array && el.GetArrayLength() >= 2)
            {
                return new Vector2((float)el[0].GetDouble(), (float)el[1].GetDouble());
            }
        }
        catch (Exception ex) when (ex is InvalidOperationException or FormatException or OverflowException or ArgumentException)
        {
            throw BridgeException.InvalidArgument($"Invalid Vector2 value: {ex.Message}");
        }

        throw BridgeException.InvalidArgument("Expected Vector2 as {x, y} or [x, y].");
    }

    private static Color ParseColor(JsonElement el)
    {
        try
        {
            if (el.ValueKind == JsonValueKind.String)
            {
                var raw = el.GetString();
                if (string.IsNullOrWhiteSpace(raw))
                {
                    throw BridgeException.InvalidArgument("Color string cannot be empty.");
                }

                return new Color(raw);
            }

            if (el.ValueKind == JsonValueKind.Object)
            {
                var r = el.TryGetProperty("r", out var re) ? (float)re.GetDouble() : 1f;
                var g = el.TryGetProperty("g", out var ge) ? (float)ge.GetDouble() : 1f;
                var b = el.TryGetProperty("b", out var be) ? (float)be.GetDouble() : 1f;
                var a = el.TryGetProperty("a", out var ae) ? (float)ae.GetDouble() : 1f;
                return new Color(r, g, b, a);
            }
        }
        catch (BridgeException)
        {
            throw;
        }
        catch (Exception ex) when (ex is ArgumentException or ArgumentOutOfRangeException or InvalidOperationException or FormatException or OverflowException)
        {
            throw BridgeException.InvalidArgument($"Invalid Color value: {ex.Message}");
        }

        throw BridgeException.InvalidArgument("Expected Color as hex string or {r, g, b, a}.");
    }

    private static object? VariantToJsonSafe(Variant v)
    {
        return v.VariantType switch
        {
            Variant.Type.Nil => null,
            Variant.Type.Bool => v.AsBool(),
            Variant.Type.Int => v.AsInt64(),
            Variant.Type.Float => v.AsDouble(),
            Variant.Type.String => v.AsString(),
            Variant.Type.StringName => v.AsStringName().ToString(),
            Variant.Type.NodePath => v.AsNodePath().ToString(),
            Variant.Type.Vector2 => Vec2ToDict(v.AsVector2()),
            Variant.Type.Vector2I => new Dictionary<string, int> { ["x"] = v.AsVector2I().X, ["y"] = v.AsVector2I().Y },
            Variant.Type.Rect2 => new Dictionary<string, float>
            {
                ["x"] = v.AsRect2().Position.X,
                ["y"] = v.AsRect2().Position.Y,
                ["width"] = v.AsRect2().Size.X,
                ["height"] = v.AsRect2().Size.Y
            },
            Variant.Type.Color => "#" + v.AsColor().ToHtml(true),
            _ => v.ToString()
        };
    }

    private static Dictionary<string, float> Vec2ToDict(Vector2 v) => new()
    {
        ["x"] = v.X,
        ["y"] = v.Y
    };
}
