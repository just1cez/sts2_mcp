using System;
using System.Collections.Generic;
using System.Linq;
using System.Runtime.CompilerServices;
using System.Text.RegularExpressions;
using System.Threading;
using Godot;
using MegaCrit.Sts2.Core.Localization;
using MegaCrit.Sts2.Core.Modding;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Nodes;

namespace Sts2McpBridge;

/// <summary>
/// Tracks monotonic state_version for optimistic concurrency and change detection.
/// </summary>
public sealed class StateVersionTracker
{
    private long _version;
    private readonly object _digestLock = new();
    private string? _lastDigest;

    public long Current => Interlocked.Read(ref _version);

    public long Bump() => Interlocked.Increment(ref _version);

    public long ObserveDigest(string digest)
    {
        lock (_digestLock)
        {
            if (_lastDigest is null)
            {
                _lastDigest = digest;
                if (Interlocked.Read(ref _version) == 0)
                {
                    return Interlocked.Increment(ref _version);
                }

                return Interlocked.Read(ref _version);
            }

            if (!string.Equals(_lastDigest, digest, StringComparison.Ordinal))
            {
                _lastDigest = digest;
                return Interlocked.Increment(ref _version);
            }

            return Interlocked.Read(ref _version);
        }
    }
}

/// <summary>
/// Shared safe helpers for localization, Godot node traversal, ModelDb resolution, and mod attribution.
/// </summary>
public static class GameHelpers
{
    private static readonly Regex EnergyTagRegex = new(@"\[energy:(\d+)\]", RegexOptions.Compiled | RegexOptions.IgnoreCase);
    private static readonly Regex StarTagRegex = new(@"\[star:(\d+)\]", RegexOptions.Compiled | RegexOptions.IgnoreCase);
    private static readonly Regex BbCodeTagRegex = new(@"\[/?[a-zA-Z0-9_=#:\-\s]+\]", RegexOptions.Compiled);

    public static bool IsGameStartupComplete()
    {
        try
        {
            var ngame = NGame.Instance;
            return ngame is not null &&
                   GodotObject.IsInstanceValid(ngame) &&
                   ngame.GameStartupComplete is { IsCompleted: true };
        }
        catch
        {
            return false;
        }
    }

    public static void EnsureGameStartupComplete()
    {
        if (!IsGameStartupComplete())
        {
            throw BridgeException.NotReady("Game startup has not completed yet (NGame.GameStartupComplete is pending).");
        }
    }

    public static string SafeGetGameVersion()
    {
        try
        {
            return NGame.GetGameVersion();
        }
        catch
        {
            return "unknown";
        }
    }

    public static List<string> SafeGetLoadedModIds()
    {
        var ids = new List<string>();
        try
        {
            foreach (var mod in ModManager.GetLoadedMods())
            {
                var id = mod.manifest?.id;
                if (!string.IsNullOrWhiteSpace(id))
                {
                    ids.Add(id);
                }
            }
        }
        catch
        {
            // Ignore if ModManager not ready
        }

        return ids;
    }

    public static string SafeLoc(LocString? loc, string fallback = "")
    {
        if (loc is null) return fallback;
        try
        {
            var formatted = loc.GetFormattedText();
            if (!string.IsNullOrEmpty(formatted))
            {
                return CleanBbCode(formatted);
            }
        }
        catch
        {
            // Missing SmartFormat variables in custom mods or canonical models — fall back cleanly
        }

        try
        {
            var raw = loc.GetRawText();
            if (!string.IsNullOrEmpty(raw))
            {
                return CleanBbCode(raw);
            }
        }
        catch
        {
            // Ignore raw fallback failure
        }

        return fallback;
    }

    public static string CleanBbCode(string? text)
    {
        if (string.IsNullOrEmpty(text)) return string.Empty;
        var s = EnergyTagRegex.Replace(text, "$1 Energy");
        s = StarTagRegex.Replace(s, "$1 Star");
        s = BbCodeTagRegex.Replace(s, string.Empty);
        return s.Trim();
    }

    public static (bool IsModded, string? ModId) GetModAttribution(Type type)
    {
        try
        {
            var mod = AssemblyInfo.ModForType(type, out var isBaseGame);
            var isModded = !isBaseGame;
            var modId = mod?.manifest?.id ?? (isModded ? type.Assembly.GetName().Name : null);
            return (isModded, modId);
        }
        catch
        {
            var asmName = type.Assembly.GetName().Name;
            var isBase = string.Equals(asmName, "sts2", StringComparison.OrdinalIgnoreCase);
            return (!isBase, isBase ? null : asmName);
        }
    }

    public static T? ResolveModel<T>(string rawIdentifier, Func<T, string?>? getTitle = null) where T : AbstractModel
    {
        if (string.IsNullOrWhiteSpace(rawIdentifier)) return null;
        var query = rawIdentifier.Trim();
        var normalizedQuery = NormalizeIdentifier(query);

        var candidates = ModelDb.All.OfType<T>().Where(m => !m.IsMock).ToList();

        // 1. Exact full ModelId ("CATEGORY.ENTRY")
        var hit = candidates.FirstOrDefault(m =>
            string.Equals(m.Id.ToString(), query, StringComparison.OrdinalIgnoreCase));
        if (hit is not null) return hit;

        // 2. Exact Entry ("MY_CUSTOM_HERO" / "STRIKE_IRONCLAD")
        hit = candidates.FirstOrDefault(m =>
            string.Equals(m.Id.Entry, query, StringComparison.OrdinalIgnoreCase));
        if (hit is not null) return hit;

        // 3. Exact C# type name ("MyCustomHero" / "Ironclad")
        hit = candidates.FirstOrDefault(m =>
            string.Equals(m.GetType().Name, query, StringComparison.OrdinalIgnoreCase));
        if (hit is not null) return hit;

        // 4. Exact localized title
        if (getTitle is not null)
        {
            hit = candidates.FirstOrDefault(m =>
                string.Equals(getTitle(m), query, StringComparison.OrdinalIgnoreCase));
            if (hit is not null) return hit;
        }

        // 5. Normalized match (ignoring underscores, hyphens, spaces, dots)
        hit = candidates.FirstOrDefault(m =>
            string.Equals(NormalizeIdentifier(m.Id.Entry), normalizedQuery, StringComparison.Ordinal) ||
            string.Equals(NormalizeIdentifier(m.GetType().Name), normalizedQuery, StringComparison.Ordinal) ||
            (getTitle is not null && string.Equals(NormalizeIdentifier(getTitle(m)), normalizedQuery, StringComparison.Ordinal)));
        if (hit is not null) return hit;

        // 6. Substring fallback on entry, type name, full ID, or title
        hit = candidates.FirstOrDefault(m =>
            m.Id.ToString().Contains(query, StringComparison.OrdinalIgnoreCase) ||
            m.GetType().Name.Contains(query, StringComparison.OrdinalIgnoreCase) ||
            (getTitle is not null && (getTitle(m)?.Contains(query, StringComparison.OrdinalIgnoreCase) ?? false)));
        return hit;
    }

    public static string NormalizeIdentifier(string? value)
    {
        if (string.IsNullOrWhiteSpace(value)) return string.Empty;
        Span<char> buf = value.Length <= 256
            ? stackalloc char[value.Length]
            : new char[value.Length];
        var len = 0;
        foreach (var ch in value)
        {
            if (char.IsLetterOrDigit(ch))
            {
                buf[len++] = char.ToLowerInvariant(ch);
            }
        }

        return new string(buf[..len]);
    }

    /// <summary>
    /// Returns a reference-identity-stable card instance identifier that does not shift when
    /// earlier cards leave the hand during batch play_card sequences.
    /// </summary>
    public static string GetCardInstanceId(CardModel card)
    {
        return $"card_0x{RuntimeHelpers.GetHashCode(card):x}";
    }

    public static T? FindFirst<T>(Node? root) where T : class
    {
        if (root is null || !GodotObject.IsInstanceValid(root)) return null;
        if (root is T match) return match;

        var count = root.GetChildCount();
        for (var i = 0; i < count; i++)
        {
            var child = root.GetChild(i);
            var found = FindFirst<T>(child);
            if (found is not null) return found;
        }

        return null;
    }

    public static List<T> FindAll<T>(Node? root) where T : class
    {
        var results = new List<T>();
        if (root is null || !GodotObject.IsInstanceValid(root)) return results;
        FindAllRecursive(root, results);
        return results;
    }

    private static void FindAllRecursive<T>(Node node, List<T> results) where T : class
    {
        if (!GodotObject.IsInstanceValid(node)) return;
        if (node is T match)
        {
            results.Add(match);
        }

        var count = node.GetChildCount();
        for (var i = 0; i < count; i++)
        {
            var child = node.GetChild(i);
            if (child is not null)
            {
                FindAllRecursive(child, results);
            }
        }
    }

    public static string SafeCardDescription(CardModel card, MegaCrit.Sts2.Core.Entities.Cards.PileType? pileOverride = null)
    {
        try
        {
            var pile = pileOverride ?? card.Pile?.Type ?? MegaCrit.Sts2.Core.Entities.Cards.PileType.None;
            var desc = card.GetDescriptionForPile(pile);
            return CleanBbCode(desc);
        }
        catch
        {
            try
            {
                return SafeLoc(card.Description, string.Empty);
            }
            catch
            {
                return string.Empty;
            }
        }
    }

    public static string SafePowerDescription(PowerModel power)
    {
        try
        {
            var tip = power.GetDumbHoverTip();
            if (!string.IsNullOrWhiteSpace(tip.Description))
            {
                return CleanBbCode(tip.Description);
            }
        }
        catch
        {
            // Fallback below
        }

        return SafeLoc(power.Description, string.Empty);
    }

    public static string ToSnakeCase(string? input)
    {
        if (string.IsNullOrWhiteSpace(input)) return string.Empty;
        var sb = new System.Text.StringBuilder(input.Length + 8);
        for (var i = 0; i < input.Length; i++)
        {
            var c = input[i];
            if (char.IsUpper(c))
            {
                if (i > 0 && (char.IsLower(input[i - 1]) || (i + 1 < input.Length && char.IsLower(input[i + 1]))))
                {
                    sb.Append('_');
                }

                sb.Append(char.ToLowerInvariant(c));
            }
            else
            {
                sb.Append(c);
            }
        }

        return sb.ToString();
    }
}
