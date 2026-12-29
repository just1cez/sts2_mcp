using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using System.Text.RegularExpressions;
using HarmonyLib;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Localization;
using MegaCrit.Sts2.Core.Modding;
using MegaCrit.Sts2.Core.Models;

namespace Sts2McpBridge;

/// <summary>
/// Implements GET /mod/diagnose (protocol v1.2):
/// Audits mod load status, Mod.errors, entity registration counts, 3-layer localization/SmartFormat integrity,
/// and live Harmony patches / multi-mod conflict audit.
/// MUST be invoked on Godot's main thread.
/// </summary>
public sealed class ModDiagnostics
{
    private static readonly Regex UnresolvedPlaceholderRegex =
        new(@"\{[A-Za-z_][A-Za-z0-9_.:|\-]*\}", RegexOptions.Compiled);

    private readonly LogBuffer _logBuffer;

    public ModDiagnostics(LogBuffer logBuffer)
    {
        _logBuffer = logBuffer;
    }

    public Dictionary<string, object?> DiagnoseOnMainThread(string? modIdFilter = null, bool includeVanilla = false)
    {
        GameHelpers.EnsureGameStartupComplete();

        var filter = string.IsNullOrWhiteSpace(modIdFilter) ? null : modIdFilter.Trim();
        var allMods = ModManager.Mods.ToList();

        List<Mod> targetMods;
        if (filter is not null)
        {
            targetMods = allMods
                .Where(m => string.Equals(m.manifest?.id, filter, StringComparison.OrdinalIgnoreCase))
                .ToList();
        }
        else
        {
            // Audit only Loaded mods when mod_id is omitted so disabled mods do not falsely fail healthy
            targetMods = allMods
                .Where(m => m.state == ModLoadState.Loaded)
                .ToList();
        }

        // Group all non-mock models by mod_id (or null for vanilla)
        var allModels = ModelDb.All.Where(m => !m.IsMock).ToList();
        var countsByMod = new Dictionary<string, Dictionary<string, int>>(StringComparer.OrdinalIgnoreCase);

        foreach (var model in allModels)
        {
            var (isModded, modId) = GameHelpers.GetModAttribution(model.GetType());
            if (!isModded || string.IsNullOrWhiteSpace(modId)) continue;

            if (!countsByMod.TryGetValue(modId, out var counts))
            {
                counts = CreateEmptyCounts();
                countsByMod[modId] = counts;
            }

            var bucket = ClassifyModelKind(model);
            if (bucket is not null && counts.ContainsKey(bucket))
            {
                counts[bucket]++;
            }
        }

        var modDtos = new List<Dictionary<string, object?>>();
        var totalLoadErrors = 0;
        var allTargetModsLoaded = targetMods.Count > 0 || filter is null;

        foreach (var mod in targetMods)
        {
            var id = mod.manifest?.id ?? "(unknown)";
            var isLoaded = mod.state == ModLoadState.Loaded;
            if (!isLoaded) allTargetModsLoaded = false;

            var loadErrors = new List<string>();
            if (mod.errors is not null)
            {
                foreach (var errLoc in mod.errors)
                {
                    loadErrors.Add(GameHelpers.SafeLoc(errLoc, errLoc?.LocEntryKey ?? "Mod load error"));
                }
            }

            if (mod.state == ModLoadState.Failed && loadErrors.Count == 0)
            {
                loadErrors.Add($"Mod '{id}' failed to load (state={mod.state}).");
            }

            totalLoadErrors += loadErrors.Count;

            countsByMod.TryGetValue(id, out var entityCounts);
            entityCounts ??= CreateEmptyCounts();

            modDtos.Add(new Dictionary<string, object?>
            {
                ["id"] = id,
                ["name"] = mod.manifest?.name ?? id,
                ["version"] = mod.version?.ToString() ?? mod.manifest?.version ?? string.Empty,
                ["loaded"] = isLoaded,
                ["assembly_loaded"] = (mod.assemblies?.Count ?? 0) > 0,
                ["has_dll"] = mod.manifest?.hasDll ?? false,
                ["has_pck"] = mod.manifest?.hasPck ?? false,
                ["load_errors"] = loadErrors,
                ["entity_counts"] = entityCounts
            });
        }

        // Run 3-layer localization audit across scoped entities
        var issues = new List<Dictionary<string, object?>>();
        var entitiesChecked = 0;

        foreach (var model in allModels)
        {
            var (isModded, modId) = GameHelpers.GetModAttribution(model.GetType());
            if (filter is not null)
            {
                if (!isModded || !string.Equals(modId, filter, StringComparison.OrdinalIgnoreCase))
                {
                    continue;
                }
            }
            else if (!isModded && !includeVanilla)
            {
                continue;
            }

            var kind = ClassifyModelKind(model);
            if (kind is null) continue;

            entitiesChecked++;
            AuditModelLocalization(model, kind, modId, issues);
        }

        // Audit live Harmony patches and detect multi-mod overlaps (warning-only; does not fail healthy)
        var (harmonyPatches, harmonyConflictCount) = AuditHarmonyPatches(filter, targetMods);

        // Run bridge private reflection self-check probe against loaded sts2.dll (additive, backward compatible)
        var reflectionAudit = ReflectionAudit.Run();

        var healthy = totalLoadErrors == 0 && issues.Count == 0 && allTargetModsLoaded;
        if (filter is not null && targetMods.Count == 0)
        {
            healthy = false;
        }

        return new Dictionary<string, object?>
        {
            ["mod_id"] = filter,
            ["healthy"] = healthy,
            ["mods"] = modDtos,
            ["localization_issues"] = issues,
            ["harmony_patches"] = harmonyPatches,
            ["harmony_conflict_count"] = harmonyConflictCount,
            ["bridge_reflection_audit"] = reflectionAudit,
            ["issue_count"] = issues.Count,
            ["summary"] = new Dictionary<string, object?>
            {
                ["total_mods_checked"] = modDtos.Count,
                ["total_entities_checked"] = entitiesChecked,
                ["load_error_count"] = totalLoadErrors,
                ["localization_issue_count"] = issues.Count,
                ["harmony_patch_count"] = harmonyPatches.Count,
                ["harmony_conflict_count"] = harmonyConflictCount
            }
        };
    }

    private static (List<Dictionary<string, object?>> Patches, int ConflictCount) AuditHarmonyPatches(
        string? modIdFilter,
        List<Mod> targetMods)
    {
        var results = new List<Dictionary<string, object?>>();
        var conflictCount = 0;

        try
        {
            var targetAssemblies = new HashSet<Assembly>();
            if (!string.IsNullOrWhiteSpace(modIdFilter))
            {
                foreach (var mod in targetMods)
                {
                    if (mod.assemblies is null) continue;
                    foreach (var asm in mod.assemblies)
                    {
                        targetAssemblies.Add(asm);
                    }
                }
            }

            foreach (var method in Harmony.GetAllPatchedMethods())
            {
                if (method is null) continue;
                var info = Harmony.GetPatchInfo(method);
                if (info is null) continue;

                var owners = info.Owners?.Where(o => !string.IsNullOrWhiteSpace(o)).Distinct(StringComparer.OrdinalIgnoreCase).ToList()
                    ?? [];

                if (!string.IsNullOrWhiteSpace(modIdFilter))
                {
                    var matchesOwner = owners.Any(o =>
                        o.Contains(modIdFilter, StringComparison.OrdinalIgnoreCase));
                    var matchesAssembly = !matchesOwner && AnyPatchInAssemblies(info, targetAssemblies);
                    if (!matchesOwner && !matchesAssembly)
                    {
                        continue;
                    }
                }

                var hasConflict = owners.Count > 1;
                if (hasConflict) conflictCount++;

                var prefixCount = (info.Prefixes?.Count ?? 0) + (info.InnerPrefixes?.Count ?? 0);
                var postfixCount = (info.Postfixes?.Count ?? 0) + (info.InnerPostfixes?.Count ?? 0);
                var transpilerCount = info.Transpilers?.Count ?? 0;
                var finalizerCount = info.Finalizers?.Count ?? 0;

                results.Add(new Dictionary<string, object?>
                {
                    ["target_type"] = method.DeclaringType?.FullName ?? "(global)",
                    ["target_method"] = method.Name,
                    ["owners"] = owners,
                    ["prefix_count"] = prefixCount,
                    ["postfix_count"] = postfixCount,
                    ["transpiler_count"] = transpilerCount,
                    ["finalizer_count"] = finalizerCount,
                    ["has_multi_mod_conflict"] = hasConflict
                });
            }
        }
        catch
        {
            // Defensive: never fail /mod/diagnose if Harmony reflection throws on dynamic methods
        }

        return (results, conflictCount);
    }

    private static bool AnyPatchInAssemblies(Patches info, HashSet<Assembly> assemblies)
    {
        if (assemblies.Count == 0) return false;
        IEnumerable<Patch> all = (info.Prefixes ?? Enumerable.Empty<Patch>())
            .Concat(info.Postfixes ?? Enumerable.Empty<Patch>())
            .Concat(info.Transpilers ?? Enumerable.Empty<Patch>())
            .Concat(info.Finalizers ?? Enumerable.Empty<Patch>())
            .Concat(info.InnerPrefixes ?? Enumerable.Empty<Patch>())
            .Concat(info.InnerPostfixes ?? Enumerable.Empty<Patch>());

        foreach (var patch in all)
        {
            var asm = patch.PatchMethod?.DeclaringType?.Assembly;
            if (asm is not null && assemblies.Contains(asm))
            {
                return true;
            }
        }

        return false;
    }

    private void AuditModelLocalization(
        AbstractModel model,
        string kind,
        string? modId,
        List<Dictionary<string, object?>> issues)
    {
        var modelId = model.Id.ToString();

        switch (model)
        {
            case CharacterModel c:
                CheckLocString(kind, modelId, modId, "title", c.Title, issues);
                break;

            case CardModel card:
                CheckCardTitle(kind, modelId, modId, card, issues);
                CheckCardDescription(kind, modelId, modId, card, issues);
                break;

            case RelicModel relic:
                CheckLocString(kind, modelId, modId, "title", relic.Title, issues);
                CheckDynamicLocString(kind, modelId, modId, "description", () => relic.DynamicDescription, issues);
                break;

            case PotionModel potion:
                CheckLocString(kind, modelId, modId, "title", potion.Title, issues);
                CheckDynamicLocString(kind, modelId, modId, "description", () => potion.DynamicDescription, issues);
                break;

            case PowerModel power:
                CheckLocString(kind, modelId, modId, "title", power.Title, issues);
                CheckPowerDescription(kind, modelId, modId, power, issues);
                break;

            case EncounterModel enc:
                CheckLocString(kind, modelId, modId, "title", enc.Title, issues);
                break;

            case EventModel ev:
                CheckLocString(kind, modelId, modId, "title", ev.Title, issues);
                break;

            case MonsterModel monster:
                CheckLocString(kind, modelId, modId, "title", monster.Title, issues);
                break;
        }
    }

    private void CheckCardTitle(
        string kind,
        string modelId,
        string? modId,
        CardModel card,
        List<Dictionary<string, object?>> issues)
    {
        try
        {
            var titleLoc = card.TitleLocString;
            if (titleLoc is not null)
            {
                CheckLocString(kind, modelId, modId, "title", titleLoc, issues);
                return;
            }

            var title = card.Title;
            if (string.IsNullOrWhiteSpace(title))
            {
                AddIssue(issues, kind, modelId, modId, "title", "empty_text", title ?? string.Empty, "Card title is empty.");
            }
        }
        catch (Exception ex)
        {
            AddIssue(issues, kind, modelId, modId, "title", "exception", string.Empty, $"{ex.GetType().Name}: {ex.Message}");
        }
    }

    private void CheckCardDescription(
        string kind,
        string modelId,
        string? modId,
        CardModel card,
        List<Dictionary<string, object?>> issues)
    {
        try
        {
            var descLoc = card.Description;
            if (descLoc is not null)
            {
                if (!descLoc.Exists())
                {
                    AddIssue(issues, kind, modelId, modId, "description", "missing_key",
                        $"{descLoc.LocTable}.{descLoc.LocEntryKey}",
                        "Localization key not found in LocManager.");
                    return;
                }

                var raw = descLoc.GetRawText();
                if (!LocValidator.ValidateFormatString(raw, out var syntaxErr))
                {
                    AddIssue(issues, kind, modelId, modId, "description", "format_error", raw,
                        syntaxErr ?? "SmartFormat syntax validation failed.");
                    return;
                }
            }

            var beforeSeq = _logBuffer.LatestSeq;
            var formatted = card.GetDescriptionForPile(PileType.None);
            CheckPostFormatOutput(kind, modelId, modId, "description", formatted, beforeSeq, allowEmpty: false, issues);
        }
        catch (Exception ex)
        {
            AddIssue(issues, kind, modelId, modId, "description", "exception", string.Empty,
                $"{ex.GetType().Name}: {ex.Message}");
        }
    }

    private void CheckPowerDescription(
        string kind,
        string modelId,
        string? modId,
        PowerModel power,
        List<Dictionary<string, object?>> issues)
    {
        try
        {
            var descLoc = power.Description;
            if (descLoc is not null && !descLoc.Exists())
            {
                AddIssue(issues, kind, modelId, modId, "description", "missing_key",
                    $"{descLoc.LocTable}.{descLoc.LocEntryKey}",
                    "Localization key not found in LocManager.");
                return;
            }

            if (descLoc is not null)
            {
                var raw = descLoc.GetRawText();
                if (!LocValidator.ValidateFormatString(raw, out var syntaxErr))
                {
                    AddIssue(issues, kind, modelId, modId, "description", "format_error", raw,
                        syntaxErr ?? "SmartFormat syntax validation failed.");
                    return;
                }
            }

            var beforeSeq = _logBuffer.LatestSeq;
            var tip = power.GetDumbHoverTip();
            CheckPostFormatOutput(kind, modelId, modId, "description", tip.Description, beforeSeq, allowEmpty: false, issues);
        }
        catch (Exception ex)
        {
            AddIssue(issues, kind, modelId, modId, "description", "exception", string.Empty,
                $"{ex.GetType().Name}: {ex.Message}");
        }
    }

    private void CheckDynamicLocString(
        string kind,
        string modelId,
        string? modId,
        string field,
        Func<LocString?> getter,
        List<Dictionary<string, object?>> issues)
    {
        try
        {
            var loc = getter();
            CheckLocString(kind, modelId, modId, field, loc, issues);
        }
        catch (Exception ex)
        {
            AddIssue(issues, kind, modelId, modId, field, "exception", string.Empty,
                $"{ex.GetType().Name}: {ex.Message}");
        }
    }

    private void CheckLocString(
        string kind,
        string modelId,
        string? modId,
        string field,
        LocString? loc,
        List<Dictionary<string, object?>> issues)
    {
        if (loc is null)
        {
            AddIssue(issues, kind, modelId, modId, field, "missing_key", string.Empty, "LocString is null.");
            return;
        }

        try
        {
            if (!loc.Exists())
            {
                AddIssue(issues, kind, modelId, modId, field, "missing_key",
                    $"{loc.LocTable}.{loc.LocEntryKey}",
                    "Localization key not found in LocManager.");
                return;
            }

            var raw = loc.GetRawText();
            if (!LocValidator.ValidateFormatString(raw, out var syntaxErr))
            {
                AddIssue(issues, kind, modelId, modId, field, "format_error", raw,
                    syntaxErr ?? "SmartFormat syntax validation failed.");
                return;
            }

            var beforeSeq = _logBuffer.LatestSeq;
            var formatted = loc.GetFormattedText();
            CheckPostFormatOutput(kind, modelId, modId, field, formatted, beforeSeq, allowEmpty: false, issues);
        }
        catch (Exception ex)
        {
            AddIssue(issues, kind, modelId, modId, field, "exception",
                $"{loc.LocTable}.{loc.LocEntryKey}",
                $"{ex.GetType().Name}: {ex.Message}");
        }
    }

    private void CheckPostFormatOutput(
        string kind,
        string modelId,
        string? modId,
        string field,
        string? formatted,
        long beforeSeq,
        bool allowEmpty,
        List<Dictionary<string, object?>> issues)
    {
        // Layer 3a: check whether STS2's LocManager silently logged a formatting error during GetFormattedText()
        var newLogs = _logBuffer.Query(sinceSeq: beforeSeq, limit: 20, levelCsv: "error,exception");
        var fmtErr = newLogs.Entries.FirstOrDefault(e =>
            e.Message.Contains("Localization formatting error", StringComparison.OrdinalIgnoreCase));
        if (fmtErr is not null)
        {
            AddIssue(issues, kind, modelId, modId, field, "format_error", formatted ?? string.Empty, fmtErr.Message);
            return;
        }

        if (!allowEmpty && string.IsNullOrWhiteSpace(formatted))
        {
            AddIssue(issues, kind, modelId, modId, field, "empty_text", string.Empty, "Formatted localization text is empty.");
            return;
        }

        if (!string.IsNullOrEmpty(formatted))
        {
            var match = UnresolvedPlaceholderRegex.Match(formatted);
            if (match.Success)
            {
                AddIssue(issues, kind, modelId, modId, field, "unresolved_placeholder", formatted,
                    $"Unresolved SmartFormat placeholder '{match.Value}' in formatted text.");
            }
        }
    }

    private static void AddIssue(
        List<Dictionary<string, object?>> issues,
        string kind,
        string id,
        string? modId,
        string field,
        string issueType,
        string value,
        string message)
    {
        issues.Add(new Dictionary<string, object?>
        {
            ["kind"] = kind,
            ["id"] = id,
            ["mod_id"] = modId,
            ["field"] = field,
            ["issue_type"] = issueType,
            ["value"] = value,
            ["message"] = message
        });
    }

    private static string? ClassifyModelKind(AbstractModel model) => model switch
    {
        CharacterModel => "characters",
        CardModel => "cards",
        RelicModel => "relics",
        PotionModel => "potions",
        PowerModel => "powers",
        EncounterModel => "encounters",
        EventModel => "events",
        MonsterModel => "monsters",
        _ => null
    };

    private static Dictionary<string, int> CreateEmptyCounts() => new()
    {
        ["characters"] = 0,
        ["cards"] = 0,
        ["relics"] = 0,
        ["potions"] = 0,
        ["powers"] = 0,
        ["encounters"] = 0,
        ["events"] = 0,
        ["monsters"] = 0
    };
}
