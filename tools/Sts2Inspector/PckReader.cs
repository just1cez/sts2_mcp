using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;

namespace Sts2Inspector;

internal sealed record PckEntry(
    string CleanPath,
    string ResPath,
    long AbsoluteOffset,
    long Size,
    uint Flags)
{
    public bool IsEncrypted => (Flags & 0x1u) != 0;
    public bool IsRemoved => (Flags & 0x2u) != 0;
}

internal sealed class PckArchive : IDisposable
{
    private const uint MagicGdpc = 0x43504447u; // "GDPC" little-endian
    private const uint PackDirEncryptedFlag = 0x1u;
    private const uint PackRelFileBaseFlag = 0x2u;

    private readonly FileStream _stream;

    public string FilePath { get; }
    public uint PackVersion { get; }
    public string EngineVersion { get; }
    public uint PackFlags { get; }
    public IReadOnlyList<PckEntry> Entries { get; }

    private PckArchive(
        FileStream stream,
        string filePath,
        uint packVersion,
        string engineVersion,
        uint packFlags,
        List<PckEntry> entries)
    {
        _stream = stream;
        FilePath = filePath;
        PackVersion = packVersion;
        EngineVersion = engineVersion;
        PackFlags = packFlags;
        Entries = entries;
    }

    public static PckArchive Open(string path)
    {
        var fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite);
        try
        {
            using var br = new BinaryReader(fs, Encoding.UTF8, leaveOpen: true);
            long pckStart = LocateHeaderStart(fs, br);
            fs.Position = pckStart;

            uint magic = br.ReadUInt32();
            if (magic != MagicGdpc)
            {
                throw new InvalidDataException($"Not a valid Godot GDPC pack (missing GDPC magic): {path}");
            }

            uint packVersion = br.ReadUInt32();
            uint verMajor = br.ReadUInt32();
            uint verMinor = br.ReadUInt32();
            uint verPatch = br.ReadUInt32();
            string engineVer = $"{verMajor}.{verMinor}.{verPatch}";

            uint packFlags = 0;
            long effectiveFileBase = pckStart;
            long directoryOffset;

            if (packVersion == 1)
            {
                // Godot 3 Pack Format v1: 16 reserved uint32s immediately follow version
                fs.Position += 16 * 4;
                directoryOffset = fs.Position;
            }
            else if (packVersion == 2)
            {
                packFlags = br.ReadUInt32();
                if ((packFlags & PackDirEncryptedFlag) != 0)
                {
                    throw new NotSupportedException(
                        $"Encrypted PCK directory (flags=0x{packFlags:X}) is not supported: {path}");
                }

                ulong fileBase = br.ReadUInt64();
                effectiveFileBase = (packFlags & PackRelFileBaseFlag) != 0
                    ? checked(pckStart + (long)fileBase)
                    : checked((long)fileBase);

                // 16 reserved uint32s
                fs.Position += 16 * 4;
                directoryOffset = fs.Position;
            }
            else if (packVersion == 3)
            {
                packFlags = br.ReadUInt32();
                if ((packFlags & PackDirEncryptedFlag) != 0)
                {
                    throw new NotSupportedException(
                        $"Encrypted PCK directory (flags=0x{packFlags:X}) is not supported: {path}");
                }

                ulong fileBase = br.ReadUInt64();
                ulong dirOff = br.ReadUInt64();

                // PCK v3 offsets are always relative to pckStart
                effectiveFileBase = checked(pckStart + (long)fileBase);
                directoryOffset = checked(pckStart + (long)dirOff);
            }
            else
            {
                throw new NotSupportedException(
                    $"Unsupported Godot PCK format version {packVersion} (expected v1, v2, or v3): {path}");
            }

            if (directoryOffset < 0 || directoryOffset >= fs.Length)
            {
                throw new InvalidDataException(
                    $"PCK directory offset {directoryOffset} is out of bounds (file size {fs.Length}): {path}");
            }

            fs.Position = directoryOffset;
            uint fileCount = br.ReadUInt32();
            if (fileCount > 5_000_000)
            {
                throw new InvalidDataException($"Suspicious PCK file count ({fileCount}): {path}");
            }

            var entries = new List<PckEntry>((int)Math.Min(fileCount, 65536));
            for (uint i = 0; i < fileCount; i++)
            {
                uint pathLen = br.ReadUInt32();
                if (pathLen > 65536)
                {
                    throw new InvalidDataException($"Corrupt PCK path length ({pathLen}) at entry {i}.");
                }

                byte[] pathBytes = new byte[pathLen];
                fs.ReadExactly(pathBytes);
                string rawPath = Encoding.UTF8.GetString(pathBytes).TrimEnd('\0');
                string cleanPath = NormalizePath(rawPath);
                string resPath = "res://" + cleanPath;

                ulong relOffset = br.ReadUInt64();
                ulong size = br.ReadUInt64();
                // 16-byte MD5 digest
                if (fs.Position + 16 > fs.Length)
                {
                    throw new EndOfStreamException($"Unexpected EOF while skipping MD5 digest at entry {i}.");
                }
                fs.Position += 16;
                uint entryFlags = packVersion >= 2 ? br.ReadUInt32() : 0u;

                long absOffset = packVersion >= 2
                    ? checked(effectiveFileBase + (long)relOffset)
                    : checked(pckStart + (long)relOffset);

                if ((entryFlags & 0x2u) == 0) // skip removed tombstone entries
                {
                    entries.Add(new PckEntry(cleanPath, resPath, absOffset, checked((long)size), entryFlags));
                }
            }

            return new PckArchive(fs, path, packVersion, engineVer, packFlags, entries);
        }
        catch
        {
            fs.Dispose();
            throw;
        }
    }

    private static long LocateHeaderStart(FileStream fs, BinaryReader br)
    {
        if (fs.Length < 16)
        {
            throw new InvalidDataException("File is too small to be a Godot PCK archive.");
        }

        // 1. Standalone .pck starts with "GDPC" at offset 0
        fs.Position = 0;
        if (br.ReadUInt32() == MagicGdpc)
        {
            return 0;
        }

        // 2. Embedded PCK appended to PE/ELF executable: tail ends with [uint64 packSize][uint32 "GDPC"]
        fs.Position = fs.Length - 4;
        if (br.ReadUInt32() == MagicGdpc)
        {
            fs.Position = fs.Length - 12;
            ulong packSize = br.ReadUInt64();
            if (packSize <= (ulong)(fs.Length - 12))
            {
                long candidateStart = fs.Length - 12 - (long)packSize;
                if (candidateStart >= 0 && candidateStart < fs.Length - 12)
                {
                    fs.Position = candidateStart;
                    if (br.ReadUInt32() == MagicGdpc)
                    {
                        return candidateStart;
                    }
                }
            }
        }

        throw new InvalidDataException("Neither standalone nor embedded Godot GDPC header was found.");
    }

    public static string NormalizePath(string path)
    {
        string p = path.Trim().Replace('\\', '/');
        if (p.StartsWith("res://", StringComparison.OrdinalIgnoreCase))
        {
            p = p[6..];
        }
        return p.TrimStart('/');
    }

    public byte[] ReadBytes(PckEntry entry, int maxBytes = -1)
    {
        if (entry.IsEncrypted)
        {
            throw new NotSupportedException($"PCK entry '{entry.ResPath}' is encrypted and cannot be read offline.");
        }
        if (entry.Size < 0 || entry.AbsoluteOffset < 0 || entry.AbsoluteOffset > _stream.Length || entry.Size > _stream.Length - entry.AbsoluteOffset)
        {
            throw new InvalidDataException(
                $"PCK entry '{entry.ResPath}' offset/size ({entry.AbsoluteOffset}+{entry.Size}) exceeds file size {_stream.Length}.");
        }
        if (maxBytes < 0 && entry.Size > int.MaxValue)
        {
            throw new InvalidDataException(
                $"PCK entry '{entry.ResPath}' size ({entry.Size} bytes) exceeds maximum supported in-memory read size ({int.MaxValue}).");
        }

        int toRead = maxBytes >= 0 ? (int)Math.Min(entry.Size, (long)maxBytes) : (int)entry.Size;
        byte[] buffer = new byte[toRead];
        _stream.Position = entry.AbsoluteOffset;
        int totalRead = 0;
        while (totalRead < toRead)
        {
            int n = _stream.Read(buffer, totalRead, toRead - totalRead);
            if (n <= 0) break;
            totalRead += n;
        }
        if (totalRead < toRead)
        {
            Array.Resize(ref buffer, totalRead);
        }
        return buffer;
    }

    public void Dispose() => _stream.Dispose();
}

internal static class PckCommands
{
    private static readonly HashSet<string> DefaultTextExtensions = new(StringComparer.OrdinalIgnoreCase)
    {
        ".json", ".tscn", ".tres", ".gdshader", ".gdshaderinc", ".shader",
        ".gd", ".cfg", ".txt", ".md", ".atlas", ".csv", ".xml", ".import", ".ini", ".yaml", ".yml"
    };

    private static readonly JsonSerializerOptions PrettyJson = new()
    {
        WriteIndented = true,
        Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping
    };

    private const long MaxSearchableFileSize = 8 * 1024 * 1024; // 8 MB safety cap per text file

    public static int RunList(string pckPath, string[] args)
    {
        string pattern = "";
        int maxResults = 200;
        bool asJson = false;

        var positional = new List<string>();
        for (int i = 0; i < args.Length; i++)
        {
            if (args[i] == "--max" && i + 1 < args.Length && int.TryParse(args[i + 1], out var m))
            {
                maxResults = Math.Clamp(m, 1, 50000);
                i++;
            }
            else if (args[i] == "--json")
            {
                asJson = true;
            }
            else if (!args[i].StartsWith("--", StringComparison.Ordinal))
            {
                positional.Add(args[i]);
            }
        }

        if (positional.Count >= 1)
        {
            if (positional.Count == 1 && int.TryParse(positional[0], out var onlyMax))
            {
                maxResults = Math.Clamp(onlyMax, 1, 50000);
            }
            else
            {
                pattern = positional[0];
                if (positional.Count >= 2 && int.TryParse(positional[1], out var posMax))
                {
                    maxResults = Math.Clamp(posMax, 1, 50000);
                }
            }
        }

        using var archive = PckArchive.Open(pckPath);
        string cleanPattern = PckArchive.NormalizePath(pattern);
        var matched = archive.Entries
            .Where(e => string.IsNullOrEmpty(cleanPattern) ||
                        e.ResPath.Contains(pattern, StringComparison.OrdinalIgnoreCase) ||
                        e.CleanPath.Contains(cleanPattern, StringComparison.OrdinalIgnoreCase))
            .OrderBy(e => e.ResPath, StringComparer.OrdinalIgnoreCase)
            .ToList();

        var shown = matched.Take(maxResults).ToList();

        if (asJson)
        {
            var payload = new
            {
                pck_path = archive.FilePath,
                pack_version = archive.PackVersion,
                engine_version = archive.EngineVersion,
                total_entries = archive.Entries.Count,
                matched_count = matched.Count,
                truncated = matched.Count > shown.Count,
                entries = shown.Select(e => new { path = e.ResPath, size = e.Size, encrypted = e.IsEncrypted })
            };
            Console.WriteLine(JsonSerializer.Serialize(payload, PrettyJson));
            return 0;
        }

        Console.WriteLine($"# PCK v{archive.PackVersion} (Godot {archive.EngineVersion}) | {archive.Entries.Count} total files");
        foreach (var e in shown)
        {
            string enc = e.IsEncrypted ? " [ENCRYPTED]" : "";
            Console.WriteLine($"{e.Size,10}  {e.ResPath}{enc}");
        }
        if (matched.Count > shown.Count)
        {
            Console.WriteLine($"--- Showing {shown.Count} of {matched.Count} matching files (truncated at {maxResults}) ---");
        }
        else
        {
            Console.WriteLine($"--- Total: {matched.Count} ---");
        }
        return 0;
    }

    public static int RunSearch(string pckPath, string[] args)
    {
        string pattern = "";
        int maxHits = 100;
        HashSet<string>? extFilter = null;
        bool asJson = false;

        var positional = new List<string>();
        for (int i = 0; i < args.Length; i++)
        {
            if (args[i] == "--ext" && i + 1 < args.Length && !args[i + 1].StartsWith("--", StringComparison.Ordinal))
            {
                var parsedExt = new HashSet<string>(
                    args[i + 1]
                        .Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries)
                        .Select(x => x.StartsWith('.') ? x : "." + x),
                    StringComparer.OrdinalIgnoreCase);
                if (parsedExt.Count > 0)
                {
                    extFilter = parsedExt;
                }
                i++;
            }
            else if (args[i] == "--max" && i + 1 < args.Length && int.TryParse(args[i + 1], out var m))
            {
                maxHits = Math.Clamp(m, 1, 5000);
                i++;
            }
            else if (args[i] == "--json")
            {
                asJson = true;
            }
            else if (!args[i].StartsWith("--", StringComparison.Ordinal))
            {
                positional.Add(args[i]);
            }
        }

        if (positional.Count == 0 || string.IsNullOrWhiteSpace(positional[0]))
        {
            Console.Error.WriteLine("Usage: Sts2Inspector [--pck <path>] pck-search <pattern> [--ext .json,.tscn,.gdshader] [max=100]");
            return 1;
        }
        pattern = positional[0];
        if (positional.Count >= 2 && int.TryParse(positional[1], out var posMax))
        {
            maxHits = Math.Clamp(posMax, 1, 5000);
        }

        var allowedExt = extFilter ?? DefaultTextExtensions;

        using var archive = PckArchive.Open(pckPath);
        var hits = new List<(string Path, int Line, string Text)>();
        int filesScanned = 0;
        bool truncated = false;

        foreach (var entry in archive.Entries.OrderBy(e => e.ResPath, StringComparer.OrdinalIgnoreCase))
        {
            if (entry.IsEncrypted || entry.Size <= 0 || entry.Size > MaxSearchableFileSize)
                continue;

            string ext = Path.GetExtension(entry.CleanPath);
            if (!allowedExt.Contains(ext))
                continue;

            byte[] raw = archive.ReadBytes(entry);
            if (LooksBinary(raw))
                continue;

            filesScanned++;
            string text = DecodeUtf8(raw);
            if (!text.Contains(pattern, StringComparison.OrdinalIgnoreCase))
                continue;

            using var sr = new StringReader(text);
            int lineNo = 0;
            string? line;
            while ((line = sr.ReadLine()) != null)
            {
                lineNo++;
                if (line.Contains(pattern, StringComparison.OrdinalIgnoreCase))
                {
                    string snippet = line.Trim();
                    if (snippet.Length > 240) snippet = snippet[..240] + "...";
                    hits.Add((entry.ResPath, lineNo, snippet));
                    if (hits.Count >= maxHits)
                    {
                        truncated = true;
                        break;
                    }
                }
            }
            if (truncated) break;
        }

        if (asJson)
        {
            var payload = new
            {
                pck_path = archive.FilePath,
                pattern,
                files_scanned = filesScanned,
                hit_count = hits.Count,
                truncated,
                hits = hits.Select(h => new { path = h.Path, line = h.Line, text = h.Text })
            };
            Console.WriteLine(JsonSerializer.Serialize(payload, PrettyJson));
            return 0;
        }

        foreach (var h in hits)
        {
            Console.WriteLine($"{h.Path}:{h.Line}: {h.Text}");
        }
        Console.WriteLine(truncated
            ? $"--- Truncated at {maxHits} hits (scanned {filesScanned} files) ---"
            : $"--- Total hits: {hits.Count} (scanned {filesScanned} files) ---");
        return 0;
    }

    public static int RunRead(string pckPath, string[] args)
    {
        int maxChars = 40000;
        var positional = new List<string>();
        for (int i = 0; i < args.Length; i++)
        {
            if ((args[i] == "--max-chars" || args[i] == "--max") && i + 1 < args.Length && int.TryParse(args[i + 1], out var m))
            {
                maxChars = Math.Clamp(m, 256, 500000);
                i++;
            }
            else if (!args[i].StartsWith("--", StringComparison.Ordinal))
            {
                positional.Add(args[i]);
            }
        }

        if (positional.Count == 0 || string.IsNullOrWhiteSpace(positional[0]))
        {
            Console.Error.WriteLine("Usage: Sts2Inspector [--pck <path>] pck-read <res_path> [max_chars=40000]");
            return 1;
        }
        string requested = positional[0];
        if (positional.Count >= 2 && int.TryParse(positional[1], out var posMax))
        {
            maxChars = Math.Clamp(posMax, 256, 500000);
        }

        string targetClean = PckArchive.NormalizePath(requested);
        using var archive = PckArchive.Open(pckPath);

        var entry = archive.Entries.FirstOrDefault(e => e.CleanPath.Equals(targetClean, StringComparison.Ordinal))
            ?? archive.Entries.FirstOrDefault(e => e.CleanPath.Equals(targetClean, StringComparison.OrdinalIgnoreCase));

        if (entry == null)
        {
            Console.Error.WriteLine($"Entry not found in PCK: {requested}");
            var suggestions = archive.Entries
                .Where(e => e.CleanPath.Contains(Path.GetFileName(targetClean), StringComparison.OrdinalIgnoreCase))
                .Take(5)
                .Select(e => e.ResPath)
                .ToList();
            if (suggestions.Count > 0)
            {
                Console.Error.WriteLine("Did you mean:");
                foreach (var s in suggestions) Console.Error.WriteLine($"  {s}");
            }
            return 1;
        }

        // Read bounded bytes (UTF-8 max 4 bytes/char, add small margin)
        int maxBytesToRead = (int)Math.Min(entry.Size, Math.Min((long)maxChars * 4L + 1024L, 16L * 1024L * 1024L));
        byte[] raw = archive.ReadBytes(entry, maxBytesToRead);
        if (LooksBinary(raw))
        {
            Console.Error.WriteLine(
                $"Entry '{entry.ResPath}' appears to be binary ({entry.Size} bytes, ext='{Path.GetExtension(entry.CleanPath)}').");
            return 1;
        }

        string text = DecodeUtf8(raw);
        if (text.Length > maxChars || raw.Length < entry.Size)
        {
            Console.Write(text.Length > maxChars ? text[..maxChars] : text);
            Console.WriteLine($"\n... [truncated; entry size={entry.Size} bytes, cap={maxChars} chars]");
        }
        else
        {
            Console.Write(text);
            if (!text.EndsWith('\n')) Console.WriteLine();
        }
        return 0;
    }

    public static int RunLoc(string pckPath, string[] args)
    {
        string lang = "eng";
        int maxResults = 100;
        bool asJson = false;
        var positional = new List<string>();

        for (int i = 0; i < args.Length; i++)
        {
            if (args[i] == "--lang" && i + 1 < args.Length)
            {
                lang = args[i + 1].Trim();
                i++;
            }
            else if (args[i] == "--max" && i + 1 < args.Length && int.TryParse(args[i + 1], out var m))
            {
                maxResults = Math.Clamp(m, 1, 5000);
                i++;
            }
            else if (args[i] == "--json")
            {
                asJson = true;
            }
            else if (!args[i].StartsWith("--", StringComparison.Ordinal))
            {
                positional.Add(args[i]);
            }
        }

        if (positional.Count == 0)
        {
            Console.Error.WriteLine("Usage: Sts2Inspector [--pck <path>] pck-loc <query> [--lang eng] [max=100]");
            return 1;
        }

        string query = positional[0];
        bool matchAll = string.IsNullOrWhiteSpace(query) || query == "*";
        if (positional.Count >= 2 && int.TryParse(positional[1], out var posMax))
        {
            maxResults = Math.Clamp(posMax, 1, 5000);
        }

        bool allLangs = string.IsNullOrWhiteSpace(lang) || lang == "*" || lang.Equals("all", StringComparison.OrdinalIgnoreCase);
        string langSegment = $"localization/{lang}/";

        using var archive = PckArchive.Open(pckPath);
        var locFiles = archive.Entries
            .Where(e => !e.IsEncrypted &&
                        e.CleanPath.EndsWith(".json", StringComparison.OrdinalIgnoreCase) &&
                        (allLangs
                            ? e.CleanPath.Contains("localization/", StringComparison.OrdinalIgnoreCase)
                            : e.CleanPath.Contains(langSegment, StringComparison.OrdinalIgnoreCase)))
            .OrderBy(e => e.ResPath, StringComparer.OrdinalIgnoreCase)
            .ToList();

        var matches = new List<(string File, string Key, string Value)>();
        bool truncated = false;
        var jsonOpts = new JsonDocumentOptions
        {
            CommentHandling = JsonCommentHandling.Skip,
            AllowTrailingCommas = true
        };

        foreach (var entry in locFiles)
        {
            if (entry.Size <= 0 || entry.Size > MaxSearchableFileSize) continue;
            byte[] raw = archive.ReadBytes(entry);
            string text = DecodeUtf8(raw);

            try
            {
                using var doc = JsonDocument.Parse(text, jsonOpts);
                if (doc.RootElement.ValueKind != JsonValueKind.Object) continue;

                foreach (var prop in doc.RootElement.EnumerateObject())
                {
                    string key = prop.Name;
                    string val = prop.Value.ValueKind == JsonValueKind.String
                        ? prop.Value.GetString() ?? ""
                        : prop.Value.GetRawText();

                    if (matchAll ||
                        key.Contains(query, StringComparison.OrdinalIgnoreCase) ||
                        val.Contains(query, StringComparison.OrdinalIgnoreCase))
                    {
                        matches.Add((entry.ResPath, key, val));
                        if (matches.Count >= maxResults)
                        {
                            truncated = true;
                            break;
                        }
                    }
                }
            }
            catch
            {
                // Skip non-table JSON files (e.g., completion.json or malformed files)
            }

            if (truncated) break;
        }

        if (asJson)
        {
            var payload = new
            {
                pck_path = archive.FilePath,
                lang,
                query,
                files_scanned = locFiles.Count,
                match_count = matches.Count,
                truncated,
                matches = matches.Select(m => new { file = m.File, key = m.Key, value = m.Value })
            };
            Console.WriteLine(JsonSerializer.Serialize(payload, PrettyJson));
            return 0;
        }

        Console.WriteLine($"# PCK Localization ({lang}) | {locFiles.Count} table file(s) scanned");
        foreach (var m in matches)
        {
            string flatVal = m.Value.Replace("\r", "\\r").Replace("\n", "\\n");
            Console.WriteLine($"[{m.File}] {m.Key} = {flatVal}");
        }
        Console.WriteLine(truncated
            ? $"--- Truncated at {maxResults} matches ---"
            : $"--- Total matches: {matches.Count} ---");
        return 0;
    }

    internal static bool LooksBinary(byte[] data)
    {
        // Godot 4 exported .import files often include trailing NUL byte(s); trim trailing NULs before binary check.
        int len = data.Length;
        while (len > 0 && data[len - 1] == 0)
        {
            len--;
        }
        if (len == 0 && data.Length > 0)
        {
            return true;
        }
        int checkLen = Math.Min(len, 1024);
        for (int i = 0; i < checkLen; i++)
        {
            if (data[i] == 0) return true;
        }
        return false;
    }

    internal static string DecodeUtf8(byte[] data)
    {
        int len = data.Length;
        while (len > 0 && data[len - 1] == 0)
        {
            len--;
        }
        int offset = 0;
        if (len >= 3 && data[0] == 0xEF && data[1] == 0xBB && data[2] == 0xBF)
        {
            offset = 3;
        }
        return Encoding.UTF8.GetString(data, offset, len - offset);
    }
}
