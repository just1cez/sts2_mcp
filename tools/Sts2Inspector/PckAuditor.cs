using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection.Metadata;
using System.Reflection.Metadata.Ecma335;
using System.Reflection.PortableExecutable;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace Sts2Inspector;

internal static class PckAuditor
{
    private const long MaxTextFileSize = 16 * 1024 * 1024;

    private static readonly Regex ExtResourceLineRegex = new(
        @"\[ext_resource\b[^\]]*\bpath\s*=\s*""(res://[^""]+)""[^\]]*\]",
        RegexOptions.Compiled);

    private static readonly Regex ExtResourceTypeRegex = new(
        @"\btype\s*=\s*""([^""]+)""",
        RegexOptions.Compiled);

    private static readonly Regex ImportRemapPathRegex = new(
        @"^\s*path(?:\.[A-Za-z0-9_]+)?\s*=\s*""(res://[^""]+)""",
        RegexOptions.Compiled);

    private static readonly Regex ImportSourceFileRegex = new(
        @"^\s*source_file\s*=\s*""(res://[^""]+)""",
        RegexOptions.Compiled);

    private static readonly Regex QuotedResPathRegex = new(
        @"""(res://[^""]+)""",
        RegexOptions.Compiled);

    private static readonly Regex LocPathRegex = new(
        @"^(?:.*?/)?localization/([^/]+)/(.+\.json)$",
        RegexOptions.Compiled | RegexOptions.IgnoreCase);

    private static readonly HashSet<string> ImageExtensions = new(StringComparer.OrdinalIgnoreCase)
    {
        ".png", ".webp", ".jpg", ".jpeg", ".tga", ".ktx", ".dds", ".bmp", ".svg", ".ctex"
    };

    private static readonly string[] SpineHeaderKeys =
    {
        "size:", "format:", "filter:", "repeat:", "pma:", "scale:"
    };

    private static readonly string[] SpineSkeletonExts =
    {
        ".skel", ".skel.bytes", ".skel.json", ".spine-json"
    };

    private static readonly JsonSerializerOptions PrettyJson = new()
    {
        WriteIndented = true,
        Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping
    };

    public static int Run(string? targetPckPath, string? leadingDllPath, string[] args)
    {
        string? basePckPath = null;
        bool noBasePck = false;
        string? dllPath = leadingDllPath;
        string? langFilter = null;
        bool asJson = false;
        int maxIssues = 100;

        for (int i = 0; i < args.Length; i++)
        {
            string a = args[i];
            if (a == "--pck" && i + 1 < args.Length)
            {
                targetPckPath = args[++i];
            }
            else if (a == "--base-pck" && i + 1 < args.Length)
            {
                basePckPath = args[++i];
            }
            else if (a == "--no-base-pck")
            {
                noBasePck = true;
            }
            else if (a == "--dll" && i + 1 < args.Length)
            {
                dllPath = args[++i];
            }
            else if (a == "--lang" && i + 1 < args.Length)
            {
                langFilter = args[++i].Trim();
            }
            else if (a == "--json")
            {
                asJson = true;
            }
            else if (a == "--max" && i + 1 < args.Length && int.TryParse(args[i + 1], out var m))
            {
                maxIssues = Math.Clamp(m, 1, 10000);
                i++;
            }
            else if (!a.StartsWith("--", StringComparison.Ordinal) &&
                     string.IsNullOrWhiteSpace(targetPckPath) &&
                     a.EndsWith(".pck", StringComparison.OrdinalIgnoreCase))
            {
                targetPckPath = a;
            }
        }

        string? resolvedTarget = targetPckPath ?? Discovery.DiscoverDefaultPckPath();
        if (string.IsNullOrWhiteSpace(resolvedTarget) || !File.Exists(resolvedTarget))
        {
            Console.Error.WriteLine($"PCK archive not found: {resolvedTarget ?? "(auto-discovery failed)"}");
            Console.Error.WriteLine("Set STS2_PCK or STS2_GAME_DIR, or pass --pck <path-to-archive.pck>.");
            return 1;
        }
        resolvedTarget = Path.GetFullPath(resolvedTarget);

        string? resolvedBase = null;
        if (!string.IsNullOrWhiteSpace(basePckPath))
        {
            if (!File.Exists(basePckPath))
            {
                Console.Error.WriteLine($"Base PCK archive not found: {basePckPath}");
                return 1;
            }
            string fullBase = Path.GetFullPath(basePckPath);
            if (!string.Equals(fullBase, resolvedTarget, StringComparison.OrdinalIgnoreCase))
            {
                resolvedBase = fullBase;
            }
        }
        else if (!noBasePck)
        {
            string? autoBase = Discovery.DiscoverDefaultPckPath();
            if (!string.IsNullOrWhiteSpace(autoBase) && File.Exists(autoBase))
            {
                string fullAutoBase = Path.GetFullPath(autoBase);
                if (!string.Equals(fullAutoBase, resolvedTarget, StringComparison.OrdinalIgnoreCase))
                {
                    resolvedBase = fullAutoBase;
                }
            }
        }

        if (!string.IsNullOrWhiteSpace(dllPath) && !File.Exists(dllPath))
        {
            Console.Error.WriteLine($"Mod DLL not found: {dllPath}");
            return 1;
        }

        using var targetArchive = PckArchive.Open(resolvedTarget);
        using var baseArchive = resolvedBase != null ? PckArchive.Open(resolvedBase) : null;

        var index = new PckPathIndex(targetArchive, baseArchive);
        var allIssues = new List<AuditIssue>();

        // 1. .tscn / .tres ext_resource reference validation (+ collect valid SpineSkeletonDataResource bindings)
        var tresBoundAtlases = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var extResStats = AuditExtResources(targetArchive, baseArchive, index, tresBoundAtlases, allIssues);

        // 2. Spine asset triad check
        var spineStats = AuditSpineTriads(targetArchive, baseArchive, index, tresBoundAtlases, allIssues);

        // 3. .import / .remap consistency check
        var importStats = AuditImportsAndRemaps(targetArchive, index, allIssues);

        // 4. Localization JSON audit
        var locStats = AuditLocalization(targetArchive, langFilter, allIssues);

        // 5. Optional Mod DLL res:// string reference audit
        var dllStats = AuditDllResStrings(dllPath, index, allIssues);

        // Order errors first so truncation never hides critical errors behind warnings
        var orderedIssues = allIssues
            .OrderBy(i => i.Severity == "error" ? 0 : 1)
            .ThenBy(i => i.Category, StringComparer.Ordinal)
            .ThenBy(i => i.Source, StringComparer.OrdinalIgnoreCase)
            .ThenBy(i => i.Target ?? "", StringComparer.OrdinalIgnoreCase)
            .ToList();

        int errorCount = orderedIssues.Count(i => i.Severity == "error");
        int warningCount = orderedIssues.Count(i => i.Severity == "warning");
        bool healthy = errorCount == 0;
        var shownIssues = orderedIssues.Take(maxIssues).ToList();
        bool truncated = orderedIssues.Count > shownIssues.Count;

        if (asJson)
        {
            var payload = new
            {
                healthy,
                pck_path = targetArchive.FilePath,
                base_pck_path = baseArchive?.FilePath,
                pack_version = targetArchive.PackVersion,
                engine_version = targetArchive.EngineVersion,
                total_entries = targetArchive.Entries.Count,
                base_entries = baseArchive?.Entries.Count ?? 0,
                error_count = errorCount,
                warning_count = warningCount,
                total_issues_count = orderedIssues.Count,
                truncated,
                max_issues = maxIssues,
                checks = new
                {
                    ext_resources = new
                    {
                        files_checked = extResStats.FilesChecked,
                        references_checked = extResStats.ReferencesChecked,
                        errors = extResStats.Errors,
                        warnings = extResStats.Warnings
                    },
                    spine_triads = new
                    {
                        atlases_checked = spineStats.AtlasesChecked,
                        pages_checked = spineStats.PagesChecked,
                        errors = spineStats.Errors,
                        warnings = spineStats.Warnings
                    },
                    imports_and_remaps = new
                    {
                        import_files_checked = importStats.ImportFilesChecked,
                        remap_files_checked = importStats.RemapFilesChecked,
                        errors = importStats.Errors,
                        warnings = importStats.Warnings
                    },
                    localization = new
                    {
                        files_checked = locStats.FilesChecked,
                        keys_checked = locStats.KeysChecked,
                        languages = locStats.Languages,
                        errors = locStats.Errors,
                        warnings = locStats.Warnings,
                        cross_language_missing = locStats.CrossLanguageMissing.Select(c => new
                        {
                            lang = c.Lang,
                            missing_count = c.MissingCount,
                            missing_tables_count = c.MissingTablesCount,
                            sample_keys = c.SampleKeys
                        })
                    },
                    dll_references = new
                    {
                        enabled = dllStats.Enabled,
                        dll_path = dllStats.DllPath,
                        strings_checked = dllStats.StringsChecked,
                        errors = dllStats.Errors,
                        warnings = dllStats.Warnings
                    }
                },
                issues = shownIssues.Select(i => new
                {
                    severity = i.Severity,
                    category = i.Category,
                    source = i.Source,
                    target = i.Target,
                    message = i.Message
                })
            };

            Console.WriteLine(JsonSerializer.Serialize(payload, PrettyJson));
            return 0;
        }

        WriteTextReport(
            targetArchive,
            baseArchive,
            healthy,
            errorCount,
            warningCount,
            orderedIssues.Count,
            truncated,
            maxIssues,
            extResStats,
            spineStats,
            importStats,
            locStats,
            dllStats,
            shownIssues);

        return 0;
    }

    private static ExtResourceCheckStats AuditExtResources(
        PckArchive targetArchive,
        PckArchive? baseArchive,
        PckPathIndex index,
        HashSet<string> tresBoundAtlases,
        List<AuditIssue> issues)
    {
        int filesChecked = 0;
        int refsChecked = 0;
        int errors = 0;
        int warnings = 0;

        var targetEntryByPath = new Dictionary<string, PckEntry>(StringComparer.Ordinal);
        foreach (var e in targetArchive.Entries) targetEntryByPath[e.CleanPath] = e;
        var baseEntryByPath = new Dictionary<string, PckEntry>(StringComparer.Ordinal);
        if (baseArchive != null)
        {
            foreach (var e in baseArchive.Entries) baseEntryByPath[e.CleanPath] = e;
        }
        var jsonSkelCache = new Dictionary<string, bool>(StringComparer.OrdinalIgnoreCase);

        foreach (var entry in targetArchive.Entries)
        {
            if (entry.IsEncrypted || entry.Size <= 0 || entry.Size > MaxTextFileSize)
                continue;

            bool isTscn = entry.CleanPath.EndsWith(".tscn", StringComparison.OrdinalIgnoreCase);
            bool isTres = entry.CleanPath.EndsWith(".tres", StringComparison.OrdinalIgnoreCase);
            if (!isTscn && !isTres) continue;

            byte[] raw = targetArchive.ReadBytes(entry);
            if (!TryDecodeText(raw, out string text))
                continue;

            filesChecked++;

            var atlasRefsInTres = new List<string>();
            bool hasResolvedSkelInTres = false;

            foreach (Match m in ExtResourceLineRegex.Matches(text))
            {
                string refPath = m.Groups[1].Value.Trim();
                if (string.IsNullOrEmpty(refPath)) continue;

                refsChecked++;
                var (status, actualPath) = index.ResolveResourcePath(refPath);

                if (isTres)
                {
                    string cleanRef = PckArchive.NormalizePath(refPath);
                    if (cleanRef.EndsWith(".atlas", StringComparison.OrdinalIgnoreCase))
                    {
                        atlasRefsInTres.Add(cleanRef);
                    }
                    else if (status == ResolveStatus.Found &&
                             IsSpineSkeletonAsset(
                                 actualPath ?? cleanRef,
                                 targetArchive,
                                 baseArchive,
                                 targetEntryByPath,
                                 baseEntryByPath,
                                 jsonSkelCache))
                    {
                        hasResolvedSkelInTres = true;
                    }
                    else if (status == ResolveStatus.Found)
                    {
                        var typeMatch = ExtResourceTypeRegex.Match(m.Value);
                        if (typeMatch.Success && typeMatch.Groups[1].Value.Contains("SpineSkeleton", StringComparison.OrdinalIgnoreCase))
                        {
                            hasResolvedSkelInTres = true;
                        }
                    }
                }

                if (status == ResolveStatus.Missing)
                {
                    errors++;
                    issues.Add(new AuditIssue(
                        "error",
                        "ext_resource_missing",
                        entry.ResPath,
                        refPath,
                        $"Referenced ext_resource '{refPath}' was not found in target or base PCK."));
                }
                else if (status == ResolveStatus.CaseMismatch)
                {
                    errors++;
                    issues.Add(new AuditIssue(
                        "error",
                        "ext_resource_case_mismatch",
                        entry.ResPath,
                        refPath,
                        $"Case mismatch for ext_resource '{refPath}'; actual PCK entry is 'res://{actualPath}'."));
                }
            }

            if (isTres && hasResolvedSkelInTres && atlasRefsInTres.Count > 0)
            {
                foreach (var a in atlasRefsInTres)
                {
                    tresBoundAtlases.Add(a);
                }
            }
        }

        return new ExtResourceCheckStats(filesChecked, refsChecked, errors, warnings);
    }

    private static SpineCheckStats AuditSpineTriads(
        PckArchive targetArchive,
        PckArchive? baseArchive,
        PckPathIndex index,
        HashSet<string> tresBoundAtlases,
        List<AuditIssue> issues)
    {
        int atlasesChecked = 0;
        int pagesChecked = 0;
        int errors = 0;
        int warnings = 0;

        // Map CleanPath -> PckEntry for reading .spatlas targets and inspecting Spine .json files
        var targetEntryByPath = new Dictionary<string, PckEntry>(StringComparer.Ordinal);
        foreach (var e in targetArchive.Entries) targetEntryByPath[e.CleanPath] = e;
        var baseEntryByPath = new Dictionary<string, PckEntry>(StringComparer.Ordinal);
        if (baseArchive != null)
        {
            foreach (var e in baseArchive.Entries) baseEntryByPath[e.CleanPath] = e;
        }
        var jsonSkelCache = new Dictionary<string, bool>(StringComparer.OrdinalIgnoreCase);

        // Precompute directories that contain at least one actual skeleton asset (in target or base PCK).
        // Unrelated .json files (e.g. manifest.json, cards.json) are NOT treated as Spine skeletons unless
        // they actually contain Spine "skeleton" metadata or a Spine skeleton .import definition.
        var skeletonDirs = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (var path in index.ExactPaths)
        {
            if (IsSpineSkeletonAsset(path, targetArchive, baseArchive, targetEntryByPath, baseEntryByPath, jsonSkelCache))
            {
                string basePath = path.EndsWith(".import", StringComparison.OrdinalIgnoreCase)
                    ? path[..^7]
                    : path;
                skeletonDirs.Add(GetDir(basePath));
            }
        }

        var checkedLogicalAtlases = new HashSet<string>(StringComparer.OrdinalIgnoreCase);

        foreach (var entry in targetArchive.Entries)
        {
            if (entry.IsEncrypted || entry.Size <= 0 || entry.Size > MaxTextFileSize)
                continue;

            bool isRawAtlas = entry.CleanPath.EndsWith(".atlas", StringComparison.OrdinalIgnoreCase);
            bool isAtlasImport = entry.CleanPath.EndsWith(".atlas.import", StringComparison.OrdinalIgnoreCase);
            if (!isRawAtlas && !isAtlasImport) continue;

            string logicalAtlasClean = isAtlasImport ? entry.CleanPath[..^7] : entry.CleanPath;
            if (!checkedLogicalAtlases.Add(logicalAtlasClean)) continue;

            string? atlasText = null;
            if (isRawAtlas)
            {
                byte[] raw = targetArchive.ReadBytes(entry);
                if (TryDecodeText(raw, out string t)) atlasText = t;
            }
            else
            {
                // Follow [remap] path="res://.godot/imported/....spatlas"
                byte[] importRaw = targetArchive.ReadBytes(entry);
                if (TryDecodeText(importRaw, out string importText))
                {
                    string? spatlasRes = ExtractFirstImportRemapPath(importText);
                    if (!string.IsNullOrEmpty(spatlasRes))
                    {
                        string spatlasClean = PckArchive.NormalizePath(spatlasRes);
                        byte[]? spatlasRaw = null;
                        if (targetEntryByPath.TryGetValue(spatlasClean, out var te) && !te.IsEncrypted && te.Size <= MaxTextFileSize)
                        {
                            spatlasRaw = targetArchive.ReadBytes(te);
                        }
                        else if (baseArchive != null && baseEntryByPath.TryGetValue(spatlasClean, out var be) && !be.IsEncrypted && be.Size <= MaxTextFileSize)
                        {
                            spatlasRaw = baseArchive.ReadBytes(be);
                        }

                        if (spatlasRaw != null && TryDecodeText(spatlasRaw, out string spText))
                        {
                            atlasText = ExtractAtlasDataFromSpatlas(spText);
                        }
                    }
                }
            }

            atlasesChecked++;
            string atlasDir = GetDir(logicalAtlasClean);
            string stem = logicalAtlasClean[..^6]; // strip ".atlas"

            // 2a. Parse and validate texture pages declared in atlas text
            if (atlasText != null)
            {
                var pages = ParseSpineAtlasPages(atlasText);
                if (pages.Count == 0)
                {
                    warnings++;
                    issues.Add(new AuditIssue(
                        "warning",
                        "spine_atlas_no_pages",
                        entry.ResPath,
                        null,
                        $"Spine atlas '{entry.ResPath}' contained no parseable texture page filenames."));
                }
                else
                {
                    foreach (var pageName in pages)
                    {
                        pagesChecked++;
                        string expectedClean = CombineCleanPath(atlasDir, pageName);
                        string expectedRes = "res://" + expectedClean;
                        var (status, actualPath) = index.ResolveResourcePath(expectedRes);

                        if (status == ResolveStatus.Missing)
                        {
                            errors++;
                            issues.Add(new AuditIssue(
                                "error",
                                "spine_texture_missing",
                                entry.ResPath,
                                expectedRes,
                                $"Spine atlas '{entry.ResPath}' references texture page '{pageName}' ('{expectedRes}'), which is missing from target and base PCK."));
                        }
                        else if (status == ResolveStatus.CaseMismatch)
                        {
                            errors++;
                            issues.Add(new AuditIssue(
                                "error",
                                "spine_texture_case_mismatch",
                                entry.ResPath,
                                expectedRes,
                                $"Spine texture page '{expectedRes}' has a case mismatch; actual PCK entry is 'res://{actualPath}'."));
                        }
                    }
                }
            }

            // 2b. Verify corresponding skeleton file exists (.skel / .skel.bytes / .skel.json / .spine-json / Spine .json)
            bool skelFound = false;
            string? skelCaseMismatchTarget = null;
            string? skelCaseMismatchActual = null;

            foreach (var ext in SpineSkeletonExts)
            {
                string candRes = "res://" + stem + ext;
                var (status, actual) = index.ResolveResourcePath(candRes);
                if (status == ResolveStatus.Found)
                {
                    skelFound = true;
                    break;
                }
                if (status == ResolveStatus.CaseMismatch && skelCaseMismatchTarget == null)
                {
                    skelCaseMismatchTarget = candRes;
                    skelCaseMismatchActual = actual;
                }
            }

            if (!skelFound)
            {
                string jsonCandRes = "res://" + stem + ".json";
                var (jsonStatus, jsonActual) = index.ResolveResourcePath(jsonCandRes);
                if (jsonStatus == ResolveStatus.Found &&
                    jsonActual != null &&
                    IsSpineSkeletonAsset(jsonActual, targetArchive, baseArchive, targetEntryByPath, baseEntryByPath, jsonSkelCache))
                {
                    skelFound = true;
                }
                else if (jsonStatus == ResolveStatus.CaseMismatch &&
                         jsonActual != null &&
                         skelCaseMismatchTarget == null &&
                         IsSpineSkeletonAsset(jsonActual, targetArchive, baseArchive, targetEntryByPath, baseEntryByPath, jsonSkelCache))
                {
                    skelCaseMismatchTarget = jsonCandRes;
                    skelCaseMismatchActual = jsonActual;
                }
            }

            if (!skelFound && skelCaseMismatchTarget != null)
            {
                errors++;
                issues.Add(new AuditIssue(
                    "error",
                    "spine_skeleton_case_mismatch",
                    entry.ResPath,
                    skelCaseMismatchTarget,
                    $"Spine skeleton '{skelCaseMismatchTarget}' has a case mismatch; actual PCK entry is 'res://{skelCaseMismatchActual}'."));
            }
            else if (!skelFound && !tresBoundAtlases.Contains(logicalAtlasClean) && !skeletonDirs.Contains(atlasDir))
            {
                warnings++;
                issues.Add(new AuditIssue(
                    "warning",
                    "spine_skeleton_missing",
                    entry.ResPath,
                    "res://" + stem + ".skel",
                    $"Spine atlas '{entry.ResPath}' has no matching .skel/.skel.bytes/.skel.json or Spine .json skeleton file in '{(string.IsNullOrEmpty(atlasDir) ? "res://" : "res://" + atlasDir)}' and no SpineSkeletonDataResource .tres binding."));
            }
        }

        return new SpineCheckStats(atlasesChecked, pagesChecked, errors, warnings);
    }

    private static ImportCheckStats AuditImportsAndRemaps(
        PckArchive targetArchive,
        PckPathIndex index,
        List<AuditIssue> issues)
    {
        int importFilesChecked = 0;
        int remapFilesChecked = 0;
        int errors = 0;
        int warnings = 0;

        foreach (var entry in targetArchive.Entries)
        {
            if (entry.IsEncrypted || entry.Size <= 0 || entry.Size > MaxTextFileSize)
                continue;

            bool isImport = entry.CleanPath.EndsWith(".import", StringComparison.OrdinalIgnoreCase);
            bool isRemap = entry.CleanPath.EndsWith(".remap", StringComparison.OrdinalIgnoreCase);
            if (!isImport && !isRemap) continue;

            byte[] raw = targetArchive.ReadBytes(entry);
            if (!TryDecodeText(raw, out string text))
                continue;

            if (isImport)
            {
                importFilesChecked++;
                AuditSingleImportFile(entry, text, index, issues, ref errors, ref warnings);
            }
            else
            {
                remapFilesChecked++;
                AuditSingleRemapFile(entry, text, index, issues, ref errors);
            }
        }

        return new ImportCheckStats(importFilesChecked, remapFilesChecked, errors, warnings);
    }

    private static void AuditSingleImportFile(
        PckEntry entry,
        string text,
        PckPathIndex index,
        List<AuditIssue> issues,
        ref int errors,
        ref int warnings)
    {
        var remapTargets = new List<string>();
        var destFiles = new List<string>();
        string? sourceFile = null;

        string section = "";
        bool inDestFilesArray = false;
        var destFilesBuffer = new StringBuilder();

        using var sr = new StringReader(text);
        string? line;
        while ((line = sr.ReadLine()) != null)
        {
            string trimmed = line.Trim();
            if (trimmed.StartsWith('[') && trimmed.EndsWith(']'))
            {
                if (inDestFilesArray)
                {
                    ExtractQuotedResPaths(destFilesBuffer.ToString(), destFiles);
                    destFilesBuffer.Clear();
                    inDestFilesArray = false;
                }
                section = trimmed.ToLowerInvariant();
                continue;
            }

            if (inDestFilesArray)
            {
                destFilesBuffer.AppendLine(trimmed);
                if (trimmed.Contains(']'))
                {
                    ExtractQuotedResPaths(destFilesBuffer.ToString(), destFiles);
                    destFilesBuffer.Clear();
                    inDestFilesArray = false;
                }
                continue;
            }

            if (section == "[remap]")
            {
                var m = ImportRemapPathRegex.Match(trimmed);
                if (m.Success)
                {
                    remapTargets.Add(m.Groups[1].Value);
                }
            }
            else if (section == "[deps]")
            {
                var sm = ImportSourceFileRegex.Match(trimmed);
                if (sm.Success)
                {
                    sourceFile = sm.Groups[1].Value;
                }
                else if (trimmed.StartsWith("dest_files", StringComparison.Ordinal))
                {
                    destFilesBuffer.Clear();
                    destFilesBuffer.AppendLine(trimmed);
                    if (trimmed.Contains(']'))
                    {
                        ExtractQuotedResPaths(destFilesBuffer.ToString(), destFiles);
                        destFilesBuffer.Clear();
                    }
                    else
                    {
                        inDestFilesArray = true;
                    }
                }
            }
        }

        if (inDestFilesArray)
        {
            ExtractQuotedResPaths(destFilesBuffer.ToString(), destFiles);
        }

        var allDestTargets = new List<string>();
        var seenDest = new HashSet<string>(StringComparer.Ordinal);
        foreach (var p in remapTargets.Concat(destFiles))
        {
            if (seenDest.Add(p)) allDestTargets.Add(p);
        }

        bool anyValidDest = false;
        foreach (var dest in allDestTargets)
        {
            var (status, actual) = index.ResolveExactFile(dest);
            if (status == ResolveStatus.Found)
            {
                anyValidDest = true;
            }
            else if (status == ResolveStatus.CaseMismatch)
            {
                errors++;
                issues.Add(new AuditIssue(
                    "error",
                    "import_dest_case_mismatch",
                    entry.ResPath,
                    dest,
                    $"Import destination '{dest}' has a case mismatch; actual PCK entry is 'res://{actual}'."));
            }
            else
            {
                errors++;
                issues.Add(new AuditIssue(
                    "error",
                    "import_dest_missing",
                    entry.ResPath,
                    dest,
                    $"Import destination '{dest}' referenced by '{entry.ResPath}' is missing from target and base PCK."));
            }
        }

        // Validate source_file gracefully: in exported Godot PCKs, raw source files (e.g. .png) are intentionally
        // replaced by .import + .godot/imported/*.ctex; only flag unexpected mismatches or dangling sources without valid dests.
        if (!string.IsNullOrEmpty(sourceFile))
        {
            string expectedSourceClean = entry.CleanPath[..^7]; // strip ".import"
            string actualSourceClean = PckArchive.NormalizePath(sourceFile);

            if (actualSourceClean.Equals(expectedSourceClean, StringComparison.Ordinal))
            {
                // Matches this .import's own virtual asset path. Valid if either raw source or compiled dest exists.
                if (!anyValidDest && !index.ExactPaths.Contains(actualSourceClean))
                {
                    warnings++;
                    issues.Add(new AuditIssue(
                        "warning",
                        "import_source_missing",
                        entry.ResPath,
                        sourceFile,
                        $"Import '{entry.ResPath}' has neither raw source '{sourceFile}' nor any valid remapped destination in PCK."));
                }
            }
            else if (actualSourceClean.Equals(expectedSourceClean, StringComparison.OrdinalIgnoreCase))
            {
                errors++;
                issues.Add(new AuditIssue(
                    "error",
                    "import_source_case_mismatch",
                    entry.ResPath,
                    sourceFile,
                    $"Import source_file '{sourceFile}' casing does not match '{entry.ResPath}' (expected 'res://{expectedSourceClean}')."));
            }
            else
            {
                var (srcStatus, actualSrc) = index.ResolveResourcePath(sourceFile);
                if (srcStatus == ResolveStatus.CaseMismatch)
                {
                    errors++;
                    issues.Add(new AuditIssue(
                        "error",
                        "import_source_case_mismatch",
                        entry.ResPath,
                        sourceFile,
                        $"Import source_file '{sourceFile}' has a case mismatch; actual PCK entry is 'res://{actualSrc}'."));
                }
                else if (srcStatus == ResolveStatus.Missing)
                {
                    warnings++;
                    issues.Add(new AuditIssue(
                        "warning",
                        "import_source_missing",
                        entry.ResPath,
                        sourceFile,
                        $"Import source_file '{sourceFile}' does not match '{entry.ResPath}' and was not found in target or base PCK."));
                }
            }
        }
    }

    private static void AuditSingleRemapFile(
        PckEntry entry,
        string text,
        PckPathIndex index,
        List<AuditIssue> issues,
        ref int errors)
    {
        using var sr = new StringReader(text);
        string? line;
        while ((line = sr.ReadLine()) != null)
        {
            var m = ImportRemapPathRegex.Match(line);
            if (!m.Success) continue;

            string targetRes = m.Groups[1].Value;
            var (status, actual) = index.ResolveExactFile(targetRes);
            if (status == ResolveStatus.Missing)
            {
                errors++;
                issues.Add(new AuditIssue(
                    "error",
                    "remap_target_missing",
                    entry.ResPath,
                    targetRes,
                    $"Remap target '{targetRes}' referenced by '{entry.ResPath}' is missing from target and base PCK."));
            }
            else if (status == ResolveStatus.CaseMismatch)
            {
                errors++;
                issues.Add(new AuditIssue(
                    "error",
                    "remap_target_case_mismatch",
                    entry.ResPath,
                    targetRes,
                    $"Remap target '{targetRes}' has a case mismatch; actual PCK entry is 'res://{actual}'."));
            }
        }
    }

    private static LocalizationCheckStats AuditLocalization(
        PckArchive targetArchive,
        string? langFilter,
        List<AuditIssue> issues)
    {
        int filesChecked = 0;
        int keysChecked = 0;
        int errors = 0;
        int warnings = 0;

        bool filterActive = !string.IsNullOrWhiteSpace(langFilter) &&
                            langFilter != "*" &&
                            !langFilter.Equals("all", StringComparison.OrdinalIgnoreCase);

        var languagesFound = new SortedSet<string>(StringComparer.OrdinalIgnoreCase);
        // tableRelPath -> lang -> keys
        var tableKeys = new Dictionary<string, Dictionary<string, HashSet<string>>>(StringComparer.OrdinalIgnoreCase);

        foreach (var entry in targetArchive.Entries.OrderBy(e => e.ResPath, StringComparer.OrdinalIgnoreCase))
        {
            if (entry.IsEncrypted || entry.Size <= 0 || entry.Size > MaxTextFileSize)
                continue;

            var match = LocPathRegex.Match(entry.CleanPath);
            if (!match.Success) continue;

            string lang = match.Groups[1].Value;
            string tableRel = match.Groups[2].Value;

            if (filterActive && !lang.Equals(langFilter, StringComparison.OrdinalIgnoreCase))
                continue;

            languagesFound.Add(lang);
            filesChecked++;

            byte[] raw = targetArchive.ReadBytes(entry);
            if (!TryDecodeText(raw, out string text))
            {
                errors++;
                issues.Add(new AuditIssue(
                    "error",
                    "loc_invalid_json",
                    entry.ResPath,
                    null,
                    $"Localization file '{entry.ResPath}' appears to be binary rather than valid UTF-8 JSON."));
                continue;
            }

            try
            {
                using var doc = JsonDocument.Parse(text);
                if (doc.RootElement.ValueKind != JsonValueKind.Object)
                {
                    warnings++;
                    issues.Add(new AuditIssue(
                        "warning",
                        "loc_unexpected_root",
                        entry.ResPath,
                        null,
                        $"Localization file '{entry.ResPath}' root JSON value is {doc.RootElement.ValueKind}, expected Object."));
                    continue;
                }

                if (!tableKeys.TryGetValue(tableRel, out var byLang))
                {
                    byLang = new Dictionary<string, HashSet<string>>(StringComparer.OrdinalIgnoreCase);
                    tableKeys[tableRel] = byLang;
                }
                if (!byLang.TryGetValue(lang, out var keySet))
                {
                    keySet = new HashSet<string>(StringComparer.Ordinal);
                    byLang[lang] = keySet;
                }

                foreach (var prop in doc.RootElement.EnumerateObject())
                {
                    keysChecked++;
                    keySet.Add(prop.Name);

                    if (prop.Value.ValueKind != JsonValueKind.String)
                        continue;

                    string val = prop.Value.GetString() ?? "";
                    if (string.IsNullOrWhiteSpace(val))
                    {
                        warnings++;
                        issues.Add(new AuditIssue(
                            "warning",
                            "loc_empty_value",
                            entry.ResPath,
                            prop.Name,
                            $"Localization key '{prop.Name}' in '{entry.ResPath}' has an empty value."));
                        continue;
                    }

                    var (balanced, braceReason) = CheckSmartFormatBraces(val);
                    if (!balanced)
                    {
                        errors++;
                        string snippet = val.Replace("\r", "\\r").Replace("\n", "\\n");
                        if (snippet.Length > 100) snippet = snippet[..100] + "...";
                        issues.Add(new AuditIssue(
                            "error",
                            "loc_unbalanced_braces",
                            entry.ResPath,
                            prop.Name,
                            $"Unbalanced SmartFormat braces in key '{prop.Name}' ({braceReason}): \"{snippet}\""));
                    }
                }
            }
            catch (JsonException jex)
            {
                errors++;
                issues.Add(new AuditIssue(
                    "error",
                    "loc_invalid_json",
                    entry.ResPath,
                    null,
                    $"Invalid JSON syntax in '{entry.ResPath}': {jex.Message}"));
            }
        }

        // Cross-language missing keys summary when 2+ languages exist
        var crossLangMissing = new List<CrossLanguageMissingSummary>();
        if (languagesFound.Count >= 2)
        {
            // Union of all keys per table across all audited languages
            var unionByTable = new Dictionary<string, HashSet<string>>(StringComparer.OrdinalIgnoreCase);
            foreach (var (table, byLang) in tableKeys)
            {
                var union = new HashSet<string>(StringComparer.Ordinal);
                foreach (var ks in byLang.Values) union.UnionWith(ks);
                unionByTable[table] = union;
            }

            foreach (var lang in languagesFound)
            {
                int missingTotal = 0;
                int missingTables = 0;
                var samples = new List<string>();

                foreach (var (table, allKeys) in unionByTable.OrderBy(kv => kv.Key, StringComparer.OrdinalIgnoreCase))
                {
                    tableKeys[table].TryGetValue(lang, out var langKeys);
                    int tableMissing = 0;

                    foreach (var key in allKeys)
                    {
                        if (langKeys == null || !langKeys.Contains(key))
                        {
                            tableMissing++;
                            missingTotal++;
                            if (samples.Count < 10)
                            {
                                samples.Add($"{table}:{key}");
                            }
                        }
                    }

                    if (tableMissing > 0) missingTables++;
                }

                if (missingTotal > 0)
                {
                    crossLangMissing.Add(new CrossLanguageMissingSummary(lang, missingTotal, missingTables, samples));
                    warnings++;
                    string samplePreview = string.Join(", ", samples.Take(5));
                    issues.Add(new AuditIssue(
                        "warning",
                        "loc_missing_keys",
                        $"localization/{lang}/",
                        lang,
                        $"Language '{lang}' is missing {missingTotal} key(s) across {missingTables} table(s) relative to other languages (e.g. {samplePreview})."));
                }
            }
        }

        return new LocalizationCheckStats(
            filesChecked,
            keysChecked,
            languagesFound.ToList(),
            errors,
            warnings,
            crossLangMissing);
    }

    private static DllReferenceCheckStats AuditDllResStrings(
        string? dllPath,
        PckPathIndex index,
        List<AuditIssue> issues)
    {
        if (string.IsNullOrWhiteSpace(dllPath))
        {
            return new DllReferenceCheckStats(false, null, 0, 0, 0);
        }

        string fullDll = Path.GetFullPath(dllPath);
        string dllFileName = Path.GetFileName(fullDll);
        int stringsChecked = 0;
        int errors = 0;
        int warnings = 0;

        // Map each candidate res:// string -> first Type::Method source (or DLL filename)
        var resStrings = new Dictionary<string, string>(StringComparer.Ordinal);

        using (var fs = File.OpenRead(fullDll))
        using (var pe = new PEReader(fs))
        {
            var md = pe.GetMetadataReader();
            var tokenToCaller = new Dictionary<int, string>();

            // 1. Walk IL ldstr tokens to attribute res:// literals to exact Type::Method
            foreach (var typeHandle in md.TypeDefinitions)
            {
                var td = md.GetTypeDefinition(typeHandle);
                string typeName = IlHelper.GetTypeName(md, td);
                foreach (var methodHandle in td.GetMethods())
                {
                    var m = md.GetMethodDefinition(methodHandle);
                    if (m.RelativeVirtualAddress == 0) continue;

                    var body = pe.GetMethodBody(m.RelativeVirtualAddress);
                    var il = body.GetILBytes();
                    if (il == null) continue;

                    string? caller = null;
                    foreach (var token in IlHelper.ScanIlTokens(il, opcodeFilter: 0x72))
                    {
                        int rid = token & 0x00FFFFFF;
                        if (!tokenToCaller.ContainsKey(rid))
                        {
                            caller ??= $"{typeName}::{md.GetString(m.Name)}";
                            tokenToCaller[rid] = caller;
                        }
                    }
                }
            }

            // 2. Enumerate the entire #US user-string heap
            var usHandle = MetadataTokens.UserStringHandle(0);
            while (true)
            {
                usHandle = md.GetNextHandle(usHandle);
                if (usHandle.IsNil) break;

                string s;
                try { s = md.GetUserString(usHandle); }
                catch { continue; }

                if (string.IsNullOrWhiteSpace(s)) continue;
                string trimmed = s.Trim();
                if (!trimmed.StartsWith("res://", StringComparison.OrdinalIgnoreCase)) continue;

                int rid = MetadataTokens.GetHeapOffset(usHandle);
                string source = tokenToCaller.TryGetValue(rid, out var c) ? c : dllFileName;
                resStrings.TryAdd(trimmed, source);
            }

            // 3. Also inspect const string fields via FieldDefinitions -> GetDefaultValue()
            foreach (var fieldHandle in md.FieldDefinitions)
            {
                var f = md.GetFieldDefinition(fieldHandle);
                var constHandle = f.GetDefaultValue();
                if (constHandle.IsNil) continue;
                var c = md.GetConstant(constHandle);
                if (c.TypeCode != ConstantTypeCode.String) continue;
                try
                {
                    var blob = md.GetBlobReader(c.Value);
                    string s = blob.ReadUTF16(blob.Length).Trim();
                    if (!s.StartsWith("res://", StringComparison.OrdinalIgnoreCase)) continue;

                    var t = md.GetTypeDefinition(f.GetDeclaringType());
                    string source = $"{IlHelper.GetTypeName(md, t)}::{md.GetString(f.Name)}";
                    resStrings.TryAdd(s, source);
                }
                catch { /* ignore malformed constant */ }
            }
        }

        foreach (var (resPath, source) in resStrings.OrderBy(kv => kv.Key, StringComparer.OrdinalIgnoreCase))
        {
            if (IsTemplateOrPrefixResPath(resPath))
                continue;

            string clean = PckArchive.NormalizePath(resPath);
            if (string.IsNullOrEmpty(clean)) continue;

            // Check if it is a known directory path (e.g., "res://localization/eng")
            if (index.ExactDirectoryPrefixes.Contains(clean))
            {
                stringsChecked++;
                continue;
            }
            if (index.CaseInsensitiveDirectoryPrefixes.TryGetValue(clean, out var actualDir))
            {
                stringsChecked++;
                errors++;
                issues.Add(new AuditIssue(
                    "error",
                    "dll_res_case_mismatch",
                    source,
                    resPath,
                    $"DLL directory reference '{resPath}' has a case mismatch; actual PCK directory is 'res://{actualDir}'."));
                continue;
            }

            // Skip extensionless partial path prefixes (e.g., "res://images/cards/foo" concatenated with ".png" at runtime)
            string lastSeg = clean.Contains('/') ? clean[(clean.LastIndexOf('/') + 1)..] : clean;
            if (!lastSeg.Contains('.'))
                continue;

            stringsChecked++;
            var (status, actual) = index.ResolveResourcePath(resPath);
            if (status == ResolveStatus.Missing)
            {
                errors++;
                issues.Add(new AuditIssue(
                    "error",
                    "dll_res_missing",
                    source,
                    resPath,
                    $"DLL string reference '{resPath}' (in {source}) was not found in target or base PCK."));
            }
            else if (status == ResolveStatus.CaseMismatch)
            {
                errors++;
                issues.Add(new AuditIssue(
                    "error",
                    "dll_res_case_mismatch",
                    source,
                    resPath,
                    $"DLL string reference '{resPath}' (in {source}) has a case mismatch; actual PCK entry is 'res://{actual}'."));
            }
        }

        return new DllReferenceCheckStats(true, fullDll, stringsChecked, errors, warnings);
    }

    private static bool IsTemplateOrPrefixResPath(string resPath)
    {
        if (resPath.Length <= 6) return true; // just "res://"
        if (resPath.EndsWith("/", StringComparison.Ordinal)) return true;
        if (resPath.EndsWith("_", StringComparison.Ordinal) ||
            resPath.EndsWith("-", StringComparison.Ordinal) ||
            resPath.EndsWith(".", StringComparison.Ordinal))
        {
            return true;
        }
        if (resPath.Contains('{') || resPath.Contains('}') ||
            resPath.Contains('*') || resPath.Contains('?') ||
            resPath.Contains('<') || resPath.Contains('>') ||
            resPath.Contains('|') || resPath.Contains('"') ||
            resPath.Contains('\n') || resPath.Contains('\r') || resPath.Contains('\t') ||
            resPath.Contains("%s", StringComparison.Ordinal) ||
            resPath.Contains("%d", StringComparison.Ordinal))
        {
            return true;
        }
        return false;
    }

    internal static (bool Balanced, string Reason) CheckSmartFormatBraces(string value)
    {
        int depth = 0;
        for (int i = 0; i < value.Length; i++)
        {
            char c = value[i];
            if (c == '\\' && i + 1 < value.Length && (value[i + 1] == '{' || value[i + 1] == '}'))
            {
                // Backslash-escaped literal brace
                i++;
                continue;
            }

            if (depth == 0)
            {
                if (c == '{')
                {
                    if (i + 1 < value.Length && value[i + 1] == '{')
                    {
                        // Escaped literal '{{'
                        i++;
                        continue;
                    }
                    depth = 1;
                }
                else if (c == '}')
                {
                    if (i + 1 < value.Length && value[i + 1] == '}')
                    {
                        // Escaped literal '}}'
                        i++;
                        continue;
                    }
                    return (false, $"unmatched '}}' at index {i}");
                }
            }
            else
            {
                if (c == '{')
                {
                    depth++;
                }
                else if (c == '}')
                {
                    depth--;
                }
            }
        }

        return depth == 0
            ? (true, "ok")
            : (false, $"{depth} unclosed '{{' brace(s)");
    }

    private static List<string> ParseSpineAtlasPages(string atlasText)
    {
        var pages = new List<string>();
        var rawLines = atlasText.Replace("\r\n", "\n").Replace('\r', '\n').Split('\n');

        bool expectingPage = true;
        for (int i = 0; i < rawLines.Length; i++)
        {
            string trimmed = rawLines[i].Trim();
            if (string.IsNullOrEmpty(trimmed))
            {
                expectingPage = true;
                continue;
            }

            if (!expectingPage)
                continue;

            // A page header filename never contains ':'
            if (trimmed.Contains(':'))
            {
                expectingPage = false;
                continue;
            }

            string ext = Path.GetExtension(trimmed);
            bool hasImageExt = !string.IsNullOrEmpty(ext) && ImageExtensions.Contains(ext);
            bool nextIsHeaderKey = false;
            if (i + 1 < rawLines.Length)
            {
                string nextTrimmed = rawLines[i + 1].Trim();
                nextIsHeaderKey = SpineHeaderKeys.Any(k => nextTrimmed.StartsWith(k, StringComparison.OrdinalIgnoreCase));
            }

            if (hasImageExt || nextIsHeaderKey)
            {
                pages.Add(trimmed);
            }
            expectingPage = false;
        }

        return pages;
    }

    private static string? ExtractFirstImportRemapPath(string importText)
    {
        using var sr = new StringReader(importText);
        string? line;
        while ((line = sr.ReadLine()) != null)
        {
            var m = ImportRemapPathRegex.Match(line);
            if (m.Success) return m.Groups[1].Value;
        }
        return null;
    }

    private static string ExtractAtlasDataFromSpatlas(string spText)
    {
        string trimmed = spText.TrimStart();
        if (trimmed.StartsWith('{'))
        {
            try
            {
                using var doc = JsonDocument.Parse(trimmed);
                if (doc.RootElement.ValueKind == JsonValueKind.Object &&
                    doc.RootElement.TryGetProperty("atlas_data", out var ad) &&
                    ad.ValueKind == JsonValueKind.String)
                {
                    return ad.GetString() ?? "";
                }
            }
            catch
            {
                // Fall back to raw text
            }
        }
        return spText;
    }

    private static void ExtractQuotedResPaths(string text, List<string> sink)
    {
        foreach (Match m in QuotedResPathRegex.Matches(text))
        {
            sink.Add(m.Groups[1].Value);
        }
    }

    private static bool IsSpineSkeletonPath(string cleanPath)
    {
        foreach (var ext in SpineSkeletonExts)
        {
            if (cleanPath.EndsWith(ext, StringComparison.OrdinalIgnoreCase))
                return true;
        }
        return false;
    }

    private static bool IsSpineSkeletonAsset(
        string exactCleanPath,
        PckArchive targetArchive,
        PckArchive? baseArchive,
        Dictionary<string, PckEntry> targetEntryByPath,
        Dictionary<string, PckEntry> baseEntryByPath,
        Dictionary<string, bool> jsonCache)
    {
        bool isImport = exactCleanPath.EndsWith(".import", StringComparison.OrdinalIgnoreCase);
        string logicalPath = isImport ? exactCleanPath[..^7] : exactCleanPath;

        if (IsSpineSkeletonPath(logicalPath))
            return true;

        if (!logicalPath.EndsWith(".json", StringComparison.OrdinalIgnoreCase))
            return false;

        if (jsonCache.TryGetValue(exactCleanPath, out bool cached))
            return cached;

        bool result = false;
        byte[]? raw = null;
        if (targetEntryByPath.TryGetValue(exactCleanPath, out var te) && !te.IsEncrypted && te.Size > 0 && te.Size <= MaxTextFileSize)
        {
            raw = targetArchive.ReadBytes(te);
        }
        else if (baseArchive != null && baseEntryByPath.TryGetValue(exactCleanPath, out var be) && !be.IsEncrypted && be.Size > 0 && be.Size <= MaxTextFileSize)
        {
            raw = baseArchive.ReadBytes(be);
        }

        if (raw != null && TryDecodeText(raw, out string text))
        {
            if (isImport)
            {
                // Exported Godot .json.import for a Spine JSON skeleton declares a Spine importer/resource type
                result = text.Contains("SpineSkeleton", StringComparison.OrdinalIgnoreCase)
                    || text.Contains("spine_skeleton", StringComparison.OrdinalIgnoreCase);
            }
            else
            {
                result = IsSpineSkeletonJsonText(text);
            }
        }

        jsonCache[exactCleanPath] = result;
        return result;
    }

    internal static bool IsSpineSkeletonJsonText(string text)
    {
        // Fast pre-check before JSON parsing
        if (!text.Contains("\"skeleton\"", StringComparison.Ordinal))
            return false;

        try
        {
            using var doc = JsonDocument.Parse(text, new JsonDocumentOptions
            {
                CommentHandling = JsonCommentHandling.Skip,
                AllowTrailingCommas = true
            });
            return doc.RootElement.ValueKind == JsonValueKind.Object &&
                   doc.RootElement.TryGetProperty("skeleton", out var skelProp) &&
                   skelProp.ValueKind == JsonValueKind.Object;
        }
        catch
        {
            return false;
        }
    }

    private static string GetDir(string cleanPath)
    {
        int slash = cleanPath.LastIndexOf('/');
        return slash > 0 ? cleanPath[..slash] : "";
    }

    private static string CombineCleanPath(string dir, string rel)
    {
        string cleanRel = PckArchive.NormalizePath(rel);
        string combined = string.IsNullOrEmpty(dir) ? cleanRel : $"{dir}/{cleanRel}";
        var parts = new List<string>();
        foreach (var seg in combined.Split('/', StringSplitOptions.RemoveEmptyEntries))
        {
            if (seg == ".") continue;
            if (seg == "..")
            {
                if (parts.Count > 0) parts.RemoveAt(parts.Count - 1);
                continue;
            }
            parts.Add(seg);
        }
        return string.Join('/', parts);
    }

    private static bool TryDecodeText(byte[] raw, out string text)
    {
        // Godot 4 exported .import files often include trailing NUL byte(s); trim trailing NULs before binary check.
        int len = raw.Length;
        while (len > 0 && raw[len - 1] == 0)
        {
            len--;
        }

        int checkLen = Math.Min(len, 1024);
        for (int i = 0; i < checkLen; i++)
        {
            if (raw[i] == 0)
            {
                text = "";
                return false;
            }
        }

        int offset = 0;
        if (len >= 3 && raw[0] == 0xEF && raw[1] == 0xBB && raw[2] == 0xBF)
        {
            offset = 3;
        }
        text = Encoding.UTF8.GetString(raw, offset, len - offset);
        return true;
    }

    private static void WriteTextReport(
        PckArchive targetArchive,
        PckArchive? baseArchive,
        bool healthy,
        int errorCount,
        int warningCount,
        int totalIssuesCount,
        bool truncated,
        int maxIssues,
        ExtResourceCheckStats extRes,
        SpineCheckStats spine,
        ImportCheckStats imports,
        LocalizationCheckStats loc,
        DllReferenceCheckStats dll,
        List<AuditIssue> shownIssues)
    {
        var sb = new StringBuilder();
        sb.AppendLine($"# PCK Integrity Audit: {(healthy ? "HEALTHY" : "UNHEALTHY")}");
        sb.AppendLine();
        sb.AppendLine($"- **Target PCK**: `{targetArchive.FilePath}` (v{targetArchive.PackVersion}, Godot {targetArchive.EngineVersion}, {targetArchive.Entries.Count} entries)");
        if (baseArchive != null)
            sb.AppendLine($"- **Base PCK**: `{baseArchive.FilePath}` ({baseArchive.Entries.Count} entries)");
        if (dll.Enabled)
            sb.AppendLine($"- **Mod DLL**: `{dll.DllPath}`");
        sb.AppendLine($"- **Errors**: {errorCount} | **Warnings**: {warningCount}");
        sb.AppendLine();
        sb.AppendLine("## Check Summary");
        sb.AppendLine();
        sb.AppendLine("| Check | Inspected | Errors | Warnings |");
        sb.AppendLine("|---|---:|---:|---:|");
        sb.AppendLine($"| ext_resources (.tscn/.tres) | {extRes.FilesChecked} files / {extRes.ReferencesChecked} refs | {extRes.Errors} | {extRes.Warnings} |");
        sb.AppendLine($"| spine_triads (.atlas/.spatlas) | {spine.AtlasesChecked} atlases / {spine.PagesChecked} pages | {spine.Errors} | {spine.Warnings} |");
        sb.AppendLine($"| imports_and_remaps | {imports.ImportFilesChecked} .import / {imports.RemapFilesChecked} .remap | {imports.Errors} | {imports.Warnings} |");
        sb.AppendLine($"| localization ({loc.Languages.Count} lang) | {loc.FilesChecked} files / {loc.KeysChecked} keys | {loc.Errors} | {loc.Warnings} |");
        if (dll.Enabled)
            sb.AppendLine($"| dll_references (res://) | {dll.StringsChecked} strings | {dll.Errors} | {dll.Warnings} |");
        sb.AppendLine();

        if (shownIssues.Count == 0)
        {
            sb.AppendLine("No issues found.");
        }
        else
        {
            sb.AppendLine($"## Issues ({shownIssues.Count}{(truncated ? $" of {totalIssuesCount}" : "")})");
            foreach (var issue in shownIssues)
            {
                string tag = issue.Severity.ToUpperInvariant();
                string tgt = string.IsNullOrEmpty(issue.Target) ? "" : $" -> `{issue.Target}`";
                sb.AppendLine($"- [{tag}] `{issue.Category}` in `{issue.Source}`{tgt}: {issue.Message}");
            }
            if (truncated)
            {
                sb.AppendLine($"- *... truncated at {maxIssues} issues (total {totalIssuesCount}; pass `--max <N>` to increase)*");
            }
        }

        Console.Write(sb.ToString());
    }

    private enum ResolveStatus
    {
        Found,
        CaseMismatch,
        Missing
    }

    private sealed class PckPathIndex
    {
        public HashSet<string> ExactPaths { get; } = new(StringComparer.Ordinal);
        public Dictionary<string, string> CaseInsensitivePaths { get; } = new(StringComparer.OrdinalIgnoreCase);
        public HashSet<string> ExactDirectoryPrefixes { get; } = new(StringComparer.Ordinal);
        public Dictionary<string, string> CaseInsensitiveDirectoryPrefixes { get; } = new(StringComparer.OrdinalIgnoreCase);

        public PckPathIndex(PckArchive target, PckArchive? baseArchive)
        {
            AddArchive(target);
            if (baseArchive != null)
            {
                AddArchive(baseArchive);
            }
        }

        private void AddArchive(PckArchive archive)
        {
            foreach (var entry in archive.Entries)
            {
                string p = entry.CleanPath;
                ExactPaths.Add(p);
                CaseInsensitivePaths.TryAdd(p, p);

                int idx = p.IndexOf('/');
                while (idx > 0)
                {
                    string dir = p[..idx];
                    ExactDirectoryPrefixes.Add(dir);
                    CaseInsensitiveDirectoryPrefixes.TryAdd(dir, dir);
                    idx = p.IndexOf('/', idx + 1);
                }
            }
        }

        public (ResolveStatus Status, string? ActualPath) ResolveExactFile(string resPath)
        {
            string clean = PckArchive.NormalizePath(resPath);
            if (ExactPaths.Contains(clean))
                return (ResolveStatus.Found, clean);
            if (CaseInsensitivePaths.TryGetValue(clean, out var actual))
                return (ResolveStatus.CaseMismatch, actual);
            return (ResolveStatus.Missing, null);
        }

        public (ResolveStatus Status, string? ActualPath) ResolveResourcePath(string resPath)
        {
            string clean = PckArchive.NormalizePath(resPath);

            // 1. Exact matches: direct file, Godot .import sidecar, or .remap sidecar
            if (ExactPaths.Contains(clean))
                return (ResolveStatus.Found, clean);
            if (ExactPaths.Contains(clean + ".import"))
                return (ResolveStatus.Found, clean + ".import");
            if (ExactPaths.Contains(clean + ".remap"))
                return (ResolveStatus.Found, clean + ".remap");

            // 2. Case-insensitive matches (catches Linux/PCK case-sensitivity bugs!)
            if (CaseInsensitivePaths.TryGetValue(clean, out var actualDirect))
                return (ResolveStatus.CaseMismatch, actualDirect);
            if (CaseInsensitivePaths.TryGetValue(clean + ".import", out var actualImport))
                return (ResolveStatus.CaseMismatch, actualImport);
            if (CaseInsensitivePaths.TryGetValue(clean + ".remap", out var actualRemap))
                return (ResolveStatus.CaseMismatch, actualRemap);

            return (ResolveStatus.Missing, null);
        }
    }

    private sealed record AuditIssue(
        string Severity,
        string Category,
        string Source,
        string? Target,
        string Message);

    private sealed record ExtResourceCheckStats(int FilesChecked, int ReferencesChecked, int Errors, int Warnings);
    private sealed record SpineCheckStats(int AtlasesChecked, int PagesChecked, int Errors, int Warnings);
    private sealed record ImportCheckStats(int ImportFilesChecked, int RemapFilesChecked, int Errors, int Warnings);
    private sealed record CrossLanguageMissingSummary(string Lang, int MissingCount, int MissingTablesCount, List<string> SampleKeys);
    private sealed record LocalizationCheckStats(
        int FilesChecked,
        int KeysChecked,
        List<string> Languages,
        int Errors,
        int Warnings,
        List<CrossLanguageMissingSummary> CrossLanguageMissing);
    private sealed record DllReferenceCheckStats(bool Enabled, string? DllPath, int StringsChecked, int Errors, int Warnings);
}
