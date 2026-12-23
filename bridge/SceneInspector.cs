using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Text.Json;
using Godot;
using MegaCrit.Sts2.Core.Bindings.MegaSpine;
using MegaCrit.Sts2.Core.Nodes;

namespace Sts2McpBridge;

/// <summary>
/// Inspects Godot SceneTree, reads/writes node properties safely on the main thread,
/// inspects Spine / AnimationPlayer / AnimatedSprite2D state, and captures focusless Viewport PNG screenshots.
/// MUST be invoked on Godot's main thread (via MainThreadDispatcher).
/// </summary>
public sealed class SceneInspector
{
    private readonly BridgeConfig _config;
    private readonly LogBuffer _logBuffer;

    public SceneInspector(BridgeConfig config, LogBuffer logBuffer)
    {
        _config = config;
        _logBuffer = logBuffer;
    }

    public SceneTree? GetSceneTree()
    {
        try
        {
            var ngame = NGame.Instance;
            if (ngame is not null && GodotObject.IsInstanceValid(ngame))
            {
                var tree = ngame.GetTree();
                if (tree is not null) return tree;
            }
        }
        catch
        {
            // Fallback to Engine.GetMainLoop
        }

        return Engine.GetMainLoop() as SceneTree;
    }

    public Node? GetRootNode()
    {
        return GetSceneTree()?.Root;
    }

    public Dictionary<string, object?> InspectTree(
        string? rootPath = "/root",
        int maxDepth = 3,
        string? filter = null,
        bool visibleOnly = false,
        bool includeProps = true,
        int maxNodes = 300)
    {
        var tree = GetSceneTree()
            ?? throw BridgeException.NotReady("Godot SceneTree is not initialized yet.");

        var root = tree.Root
            ?? throw BridgeException.NotReady("Godot SceneTree.Root is null.");

        maxDepth = Math.Clamp(maxDepth, 0, 12);
        maxNodes = Math.Clamp(maxNodes, 1, 2000);

        var startNode = ResolveNode(root, rootPath);
        if (startNode is null)
        {
            throw BridgeException.NotFound($"Scene node not found at path '{rootPath}'.");
        }

        var trimmedFilter = string.IsNullOrWhiteSpace(filter) ? null : filter.Trim();
        var visited = 0;
        var truncated = false;

        var rootDto = BuildNodeRecursive(
            startNode,
            depth: 0,
            maxDepth: maxDepth,
            filter: trimmedFilter,
            visibleOnly: visibleOnly,
            includeProps: includeProps,
            maxNodes: maxNodes,
            visited: ref visited,
            truncated: ref truncated);

        return new Dictionary<string, object?>
        {
            ["root_path"] = startNode.GetPath().ToString(),
            ["node_count"] = visited,
            ["truncated"] = truncated,
            ["tree"] = rootDto
        };
    }

    public Dictionary<string, object?> SetNodeProperty(string path, string property, JsonElement value)
    {
        if (string.IsNullOrWhiteSpace(path))
        {
            throw BridgeException.InvalidArgument("'path' is required.");
        }

        if (string.IsNullOrWhiteSpace(property))
        {
            throw BridgeException.InvalidArgument("'property' is required.");
        }

        var root = GetRootNode()
            ?? throw BridgeException.NotReady("Godot SceneTree.Root is null.");

        var node = ResolveNode(root, path);
        if (node is null)
        {
            throw BridgeException.NotFound($"Scene node not found at path '{path}'.");
        }

        var propTrimmed = property.Trim();

        // Special animation helper per docs/protocol.md section 4.9
        if (string.Equals(propTrimmed, "current_animation", StringComparison.OrdinalIgnoreCase))
        {
            var animResult = TrySetCurrentAnimation(node, value);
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
            ["property"] = propTrimmed,
            ["old_value"] = VariantToJsonSafe(oldVariant),
            ["new_value"] = VariantToJsonSafe(verifyVariant)
        };
    }

    public Dictionary<string, object?> CaptureScreenshot(
        string? requestedPath = null,
        string? viewportNodePath = null,
        int? maxWidth = null,
        string? cropNodePath = null,
        CropRectRequest? cropRect = null,
        bool includeBase64 = false,
        string currentScreen = "unknown")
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
            var node = ResolveNode(tree.Root, viewportNodePath);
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
        Image workingImage = rawImage;
        Image? croppedOwned = null;

        try
        {
            Rect2I? targetRegion = null;

            if (!string.IsNullOrWhiteSpace(cropNodePath))
            {
                var targetNode = ResolveNode(tree.Root, cropNodePath)
                    ?? throw BridgeException.NotFound($"Crop target node not found at path '{cropNodePath}'.");
                targetRegion = ComputeNodePixelCropRect(targetNode, viewport, fullWidth, fullHeight);
            }
            else if (cropRect is not null)
            {
                if (cropRect.Width <= 0 || cropRect.Height <= 0)
                {
                    throw BridgeException.ValidationError("crop_rect width and height must be positive integers.");
                }

                targetRegion = ClampRegion(cropRect.X, cropRect.Y, cropRect.Width, cropRect.Height, fullWidth, fullHeight);
            }

            if (targetRegion.HasValue)
            {
                var reg = targetRegion.Value;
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

            if (maxWidth.HasValue && maxWidth.Value > 0 && workingImage.GetWidth() > maxWidth.Value)
            {
                var targetWidth = Math.Max(16, maxWidth.Value);
                var ratio = (double)targetWidth / workingImage.GetWidth();
                var targetHeight = Math.Max(16, (int)Math.Round(workingImage.GetHeight() * ratio));
                workingImage.Resize(targetWidth, targetHeight, Image.Interpolation.Lanczos);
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
            // For SpineSprite, use MegaSkeleton.GetBounds() if non-empty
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

    private Dictionary<string, object?>? TrySetCurrentAnimation(Node node, JsonElement value)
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
                ["property"] = "current_animation",
                ["old_value"] = oldAnim,
                ["new_value"] = animPlayer.CurrentAnimation.ToString()
            };
        }

        if (node is AnimatedSprite2D animatedSprite)
        {
            var oldAnim = animatedSprite.Animation.ToString();
            animatedSprite.Play(animName);
            return new Dictionary<string, object?>
            {
                ["path"] = node.GetPath().ToString(),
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
                        ["property"] = "current_animation",
                        ["old_value"] = string.IsNullOrEmpty(oldAnim) ? null : oldAnim,
                        ["new_value"] = animName
                    };
                }
            }
        }

        if (node.HasMethod("get_animation_state"))
        {
            var animStateObj = node.Call("get_animation_state").AsGodotObject();
            if (animStateObj is not null && animStateObj.HasMethod("set_animation"))
            {
                object? oldAnim = null;
                if (animStateObj.HasMethod("get_current"))
                {
                    var track0 = animStateObj.Call("get_current", 0).AsGodotObject();
                    var animObj = track0 is not null && track0.HasMethod("get_animation")
                        ? track0.Call("get_animation").AsGodotObject()
                        : null;
                    if (animObj is not null)
                    {
                        oldAnim = SafeCallVariant(animObj, "get_name");
                    }
                }

                animStateObj.Call("set_animation", animName, true, 0);
                return new Dictionary<string, object?>
                {
                    ["path"] = node.GetPath().ToString(),
                    ["property"] = "current_animation",
                    ["old_value"] = oldAnim,
                    ["new_value"] = animName
                };
            }
        }

        return null;
    }

    private string ResolveScreenshotOutputPath(string? requestedPath)
    {
        if (!string.IsNullOrWhiteSpace(requestedPath))
        {
            var expanded = Path.GetFullPath(requestedPath.Trim());
            if (!expanded.EndsWith(".png", StringComparison.OrdinalIgnoreCase))
            {
                expanded += ".png";
            }

            return expanded;
        }

        Directory.CreateDirectory(_config.DefaultScreenshotDir);
        var fileName = $"sts2_{DateTimeOffset.UtcNow:yyyyMMdd_HHmmss_fff}.png";
        return Path.Combine(_config.DefaultScreenshotDir, fileName);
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

    private static bool MatchesFilter(Node node, string filter)
    {
        var name = node.Name.ToString();
        var godotClass = node.GetClass();
        var csType = node.GetType().FullName ?? node.GetType().Name;
        return name.Contains(filter, StringComparison.OrdinalIgnoreCase) ||
               godotClass.Contains(filter, StringComparison.OrdinalIgnoreCase) ||
               csType.Contains(filter, StringComparison.OrdinalIgnoreCase);
    }

    private Dictionary<string, object?>? BuildNodeRecursive(
        Node node,
        int depth,
        int maxDepth,
        string? filter,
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

        if (visited >= maxNodes)
        {
            truncated = true;
            return null;
        }

        var selfMatches = filter is null || MatchesFilter(node, filter);
        var childCount = node.GetChildCount();
        var childDtos = new List<Dictionary<string, object?>>();

        // When no filter is set, count this node before descending so breadth/depth stay bounded cleanly
        if (filter is null)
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

        // Retain node if no filter, it matches directly, or it is an ancestor of matching nodes (or root)
        if (filter is not null)
        {
            if (!selfMatches && childDtos.Count == 0 && depth > 0)
            {
                return null;
            }

            if (visited >= maxNodes)
            {
                truncated = true;
                return null;
            }

            visited++;
        }

        var dto = BuildSingleNodeDict(node, includeProps);
        dto["child_count"] = childCount;
        dto["children"] = childDtos;
        return dto;
    }

    private Dictionary<string, object?> BuildSingleNodeDict(Node node, bool includeProps)
    {
        bool? visible = node switch
        {
            CanvasItem ci => ci.Visible,
            Window w => w.Visible,
            _ => null
        };

        var dict = new Dictionary<string, object?>
        {
            ["name"] = node.Name.ToString(),
            ["path"] = node.GetPath().ToString(),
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
        var props = new Dictionary<string, object?>();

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
            // Use MegaSprite / MegaSkeleton / MegaSkeletonDataResource (do NOT dispose scene-owned wrappers!)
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

    private static object? SafeCallVariant(GodotObject obj, string method)
    {
        try
        {
            if (!obj.HasMethod(method)) return null;
            return VariantToJsonSafe(obj.Call(method));
        }
        catch
        {
            return null;
        }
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
        catch
        {
            // Fallback
        }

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
                return Variant.From(value.ValueKind == JsonValueKind.True ||
                    (value.ValueKind == JsonValueKind.String && bool.TryParse(value.GetString(), out var b) && b));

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

        throw BridgeException.InvalidArgument("Expected Vector2 as {x, y} or [x, y].");
    }

    private static Color ParseColor(JsonElement el)
    {
        if (el.ValueKind == JsonValueKind.String)
        {
            return new Color(el.GetString() ?? "#ffffffff");
        }

        if (el.ValueKind == JsonValueKind.Object)
        {
            var r = el.TryGetProperty("r", out var re) ? (float)re.GetDouble() : 1f;
            var g = el.TryGetProperty("g", out var ge) ? (float)ge.GetDouble() : 1f;
            var b = el.TryGetProperty("b", out var be) ? (float)be.GetDouble() : 1f;
            var a = el.TryGetProperty("a", out var ae) ? (float)ae.GetDouble() : 1f;
            return new Color(r, g, b, a);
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
