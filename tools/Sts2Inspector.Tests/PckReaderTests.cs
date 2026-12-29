using System;
using System.IO;
using System.Text.Json;
using Xunit;

namespace Sts2Inspector.Tests;

[Collection("ConsoleCapture")]
public sealed class PckReaderTests
{
    [Fact]
    public void ReadPckV2_ListsSearchesAndReadsEntries()
    {
        using var tmp = new TempDir("pck_v2");
        string pckPath = SyntheticPckBuilder.WritePckV2(
            tmp.Combine("sample_v2.pck"),
            new[]
            {
                ("localization/eng/cards.json", SyntheticPckBuilder.Utf8("{\"CARD.SAMPLE.title\": \"Sample Strike\"}"), 0u),
                ("scenes/hero.tscn", SyntheticPckBuilder.Utf8("[gd_scene format=3]\n[node name=\"Hero\" type=\"Node2D\"]\n"), 0u),
            });

        using (var archive = PckArchive.Open(pckPath))
        {
            Assert.Equal(2u, archive.PackVersion);
            Assert.Equal("4.3.0", archive.EngineVersion);
            Assert.Equal(2, archive.Entries.Count);
        }

        var (listCode, listOut, _) = ConsoleCapture.Run(() => PckCommands.RunList(pckPath, new[] { "--json" }));
        Assert.Equal(0, listCode);
        using var listDoc = JsonDocument.Parse(listOut);
        Assert.Equal(2, listDoc.RootElement.GetProperty("total_entries").GetInt32());

        var (readCode, readOut, _) = ConsoleCapture.Run(() => PckCommands.RunRead(pckPath, new[] { "res://scenes/hero.tscn" }));
        Assert.Equal(0, readCode);
        Assert.Contains("[gd_scene format=3]", readOut);

        var (searchCode, searchOut, _) = ConsoleCapture.Run(() => PckCommands.RunSearch(pckPath, new[] { "Sample Strike", "--json" }));
        Assert.Equal(0, searchCode);
        using var searchDoc = JsonDocument.Parse(searchOut);
        Assert.Equal(1, searchDoc.RootElement.GetProperty("hit_count").GetInt32());
    }

    [Fact]
    public void ReadPckV3_ReadsAndDecodesNulPaddedImportFiles()
    {
        using var tmp = new TempDir("pck_v3_nul");
        string importBody = "[remap]\nimporter=\"texture\"\npath=\"res://.godot/imported/icon.ctex\"\n";
        string pckPath = SyntheticPckBuilder.WritePckV3(
            tmp.Combine("sample_v3.pck"),
            new[]
            {
                ("images/icon.png.import", SyntheticPckBuilder.Utf8NulPadded(importBody, trailingNuls: 8), 0u),
                ("bin/blob.ctex", new byte[] { 0x47, 0x53, 0x54, 0x32, 0x00, 0x01, 0x02, 0x03 }, 0u),
                ("bin/zeros.bin", new byte[] { 0x00, 0x00, 0x00, 0x00 }, 0u),
            });

        using (var archive = PckArchive.Open(pckPath))
        {
            Assert.Equal(3u, archive.PackVersion);
            Assert.Equal("4.5.1", archive.EngineVersion);
            Assert.Equal(3, archive.Entries.Count);
        }

        // Trailing NUL bytes on Godot 4 .import files must NOT be flagged as binary
        Assert.False(PckCommands.LooksBinary(SyntheticPckBuilder.Utf8NulPadded(importBody, 8)));
        Assert.True(PckCommands.LooksBinary(new byte[] { 0x41, 0x00, 0x42 }));
        Assert.True(PckCommands.LooksBinary(new byte[] { 0x00, 0x00, 0x00 }));

        var (readCode, readOut, readErr) = ConsoleCapture.Run(() =>
            PckCommands.RunRead(pckPath, new[] { "res://images/icon.png.import" }));
        Assert.Equal(0, readCode);
        Assert.Equal("", readErr);
        Assert.Contains("importer=\"texture\"", readOut);
        Assert.DoesNotContain('\0', readOut);

        var (searchCode, searchOut, _) = ConsoleCapture.Run(() =>
            PckCommands.RunSearch(pckPath, new[] { "icon.ctex", "--ext", ".import", "--json" }));
        Assert.Equal(0, searchCode);
        using var searchDoc = JsonDocument.Parse(searchOut);
        Assert.Equal(1, searchDoc.RootElement.GetProperty("hit_count").GetInt32());

        // Real binary files with embedded or all-NUL bytes are still rejected by pck-read
        var (binCode, _, binErr) = ConsoleCapture.Run(() =>
            PckCommands.RunRead(pckPath, new[] { "res://bin/blob.ctex" }));
        Assert.Equal(1, binCode);
        Assert.Contains("appears to be binary", binErr);

        var (zeroCode, _, zeroErr) = ConsoleCapture.Run(() =>
            PckCommands.RunRead(pckPath, new[] { "res://bin/zeros.bin" }));
        Assert.Equal(1, zeroCode);
        Assert.Contains("appears to be binary", zeroErr);
    }

    [Fact]
    public void Open_EncryptedDirectoryFlag_ThrowsNotSupportedException()
    {
        using var tmp = new TempDir("pck_enc");
        string pckPath = SyntheticPckBuilder.WritePckV3(
            tmp.Combine("encrypted.pck"),
            new[] { ("readme.txt", SyntheticPckBuilder.Utf8("hello"), 0u) },
            packFlags: 0x1u); // PackDirEncryptedFlag

        var ex = Assert.Throws<NotSupportedException>(() => PckArchive.Open(pckPath));
        Assert.Contains("Encrypted PCK directory", ex.Message);
    }

    [Fact]
    public void Open_TruncatedArchive_ThrowsIOException()
    {
        using var tmp = new TempDir("pck_trunc");
        string fullPath = SyntheticPckBuilder.WritePckV3(
            tmp.Combine("full.pck"),
            new[] { ("localization/eng/cards.json", SyntheticPckBuilder.Utf8("{\"A\": \"B\"}"), 0u) });

        // Truncate right in the middle of the directory table
        byte[] fullBytes = File.ReadAllBytes(fullPath);
        string truncPath = tmp.Combine("truncated.pck");
        File.WriteAllBytes(truncPath, fullBytes[..(fullBytes.Length - 12)]);

        Assert.ThrowsAny<IOException>(() => PckArchive.Open(truncPath));

        // Too-small garbage file also fails cleanly
        string tinyPath = tmp.Combine("tiny.pck");
        File.WriteAllBytes(tinyPath, new byte[] { 0x47, 0x44, 0x50, 0x43, 0x03 });
        Assert.Throws<InvalidDataException>(() => PckArchive.Open(tinyPath));
    }
}
