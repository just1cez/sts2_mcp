using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text.RegularExpressions;

namespace Sts2Inspector;

internal static class Discovery
{
    public static string? DiscoverGameDir()
    {
        var envGameDir = Environment.GetEnvironmentVariable("STS2_GAME_DIR");
        if (!string.IsNullOrWhiteSpace(envGameDir) && Directory.Exists(envGameDir.Trim()))
        {
            return envGameDir.Trim();
        }

        var envDll = Environment.GetEnvironmentVariable("STS2_DLL");
        if (!string.IsNullOrWhiteSpace(envDll))
        {
            var dllDir = Path.GetDirectoryName(envDll.Trim());
            if (!string.IsNullOrEmpty(dllDir))
            {
                var parent = Directory.GetParent(dllDir)?.FullName;
                if (!string.IsNullOrEmpty(parent) && Directory.Exists(parent))
                {
                    return parent;
                }
            }
        }

        foreach (var candidate in EnumerateGameDirCandidates())
        {
            if (Directory.Exists(candidate) &&
                (File.Exists(Path.Combine(candidate, "data_sts2_windows_x86_64", "sts2.dll")) ||
                 File.Exists(Path.Combine(candidate, "SlayTheSpire2.pck"))))
            {
                return candidate;
            }
        }

        return null;
    }

    public static string? DiscoverDefaultDllPath()
    {
        var envDll = Environment.GetEnvironmentVariable("STS2_DLL");
        if (!string.IsNullOrWhiteSpace(envDll))
        {
            return envDll.Trim();
        }

        var envGameDir = Environment.GetEnvironmentVariable("STS2_GAME_DIR");
        if (!string.IsNullOrWhiteSpace(envGameDir))
        {
            return Path.Combine(envGameDir.Trim(), "data_sts2_windows_x86_64", "sts2.dll");
        }

        foreach (var gameDir in EnumerateGameDirCandidates())
        {
            var dll = Path.Combine(gameDir, "data_sts2_windows_x86_64", "sts2.dll");
            if (File.Exists(dll))
            {
                return dll;
            }
        }

        return @"C:\Program Files (x86)\Steam\steamapps\common\Slay the Spire 2\data_sts2_windows_x86_64\sts2.dll";
    }

    public static string? DiscoverDefaultPckPath()
    {
        var envPck = Environment.GetEnvironmentVariable("STS2_PCK");
        if (!string.IsNullOrWhiteSpace(envPck))
        {
            return envPck.Trim();
        }

        var gameDir = DiscoverGameDir();
        if (!string.IsNullOrEmpty(gameDir))
        {
            var direct = Path.Combine(gameDir, "SlayTheSpire2.pck");
            if (File.Exists(direct))
            {
                return direct;
            }

            var anyPck = Directory.GetFiles(gameDir, "*.pck", SearchOption.TopDirectoryOnly)
                .OrderBy(p => p, StringComparer.OrdinalIgnoreCase)
                .FirstOrDefault();
            if (!string.IsNullOrEmpty(anyPck))
            {
                return anyPck;
            }

            var exe = Path.Combine(gameDir, "SlayTheSpire2.exe");
            if (File.Exists(exe))
            {
                return exe;
            }
        }

        foreach (var dir in EnumerateGameDirCandidates())
        {
            var pck = Path.Combine(dir, "SlayTheSpire2.pck");
            if (File.Exists(pck))
            {
                return pck;
            }
        }

        return @"C:\Program Files (x86)\Steam\steamapps\common\Slay the Spire 2\SlayTheSpire2.pck";
    }

    private static IEnumerable<string> EnumerateGameDirCandidates()
    {
        var candidates = new List<string>();
        var steamRoots = new[]
        {
            @"C:\Program Files (x86)\Steam",
            @"C:\Program Files\Steam"
        };

        foreach (var steamRoot in steamRoots)
        {
            candidates.Add(Path.Combine(steamRoot, "steamapps", "common", "Slay the Spire 2"));
            var vdf = Path.Combine(steamRoot, "steamapps", "libraryfolders.vdf");
            if (File.Exists(vdf))
            {
                try
                {
                    var text = File.ReadAllText(vdf);
                    foreach (Match m in Regex.Matches(text, "\"path\"\\s+\"([^\"]+)\""))
                    {
                        var libPath = m.Groups[1].Value.Replace(@"\\", @"\");
                        candidates.Add(Path.Combine(libPath, "steamapps", "common", "Slay the Spire 2"));
                    }
                }
                catch
                {
                    // Ignore VDF read errors
                }
            }
        }

        try
        {
            foreach (var drive in DriveInfo.GetDrives().Where(d => d.DriveType == DriveType.Fixed && d.IsReady))
            {
                var root = drive.RootDirectory.FullName;
                candidates.Add(Path.Combine(root, "SteamLibrary", "steamapps", "common", "Slay the Spire 2"));
                candidates.Add(Path.Combine(root, "Steam", "steamapps", "common", "Slay the Spire 2"));
            }
        }
        catch
        {
            // Ignore drive enumeration errors
        }

        return candidates.Distinct(StringComparer.OrdinalIgnoreCase);
    }
}
