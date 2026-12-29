using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using Xunit;

namespace Sts2Inspector.Tests;

[Collection("ConsoleCapture")]
public sealed class PckAuditorTests
{
    private static JsonDocument RunAuditJson(string pckPath, params string[] extraArgs)
    {
        var args = new List<string> { "--no-base-pck", "--json" };
        args.AddRange(extraArgs);
        var (code, stdout, stderr) = ConsoleCapture.Run(() => PckAuditor.Run(pckPath, null, args.ToArray()));
        Assert.Equal(0, code);
        Assert.Equal("", stderr);
        return JsonDocument.Parse(stdout);
    }

    private static List<(string Severity, string Category, string Source, string? Target)> ReadIssues(JsonDocument doc)
    {
        var list = new List<(string, string, string, string?)>();
        foreach (var el in doc.RootElement.GetProperty("issues").EnumerateArray())
        {
            list.Add((
                el.GetProperty("severity").GetString() ?? "",
                el.GetProperty("category").GetString() ?? "",
                el.GetProperty("source").GetString() ?? "",
                el.GetProperty("target").ValueKind == JsonValueKind.Null ? null : el.GetProperty("target").GetString()
            ));
        }
        return list;
    }

    [Fact]
    public void Audit_HealthyPck_PassesWithZeroErrorsAndWarnings()
    {
        using var tmp = new TempDir("pck_audit_ok");
        string tscn = "[gd_scene load_steps=2 format=3]\n[ext_resource type=\"Texture2D\" path=\"res://images/card.png\" id=\"1\"]\n[node name=\"Root\" type=\"Node2D\"]\n";
        string importFile = "[remap]\nimporter=\"texture\"\npath=\"res://.godot/imported/card.ctex\"\n[deps]\nsource_file=\"res://images/card.png\"\ndest_files=[\"res://.godot/imported/card.ctex\"]\n";
        string atlas = "\nhero.png\nsize: 512,512\nformat: RGBA8888\nfilter: Linear,Linear\nrepeat: none\n";
        string spineJson = "{\"skeleton\":{\"hash\":\"abc\",\"spine\":\"4.2.0\",\"width\":128,\"height\":128},\"bones\":[]}";
        string locJson = "{\"CARD.SAMPLE_ICE_BOLT.title\":\"Ice Bolt\",\"CARD.SAMPLE_ICE_BOLT.description\":\"Deal {Damage:diff()} damage.\"}";

        string pckPath = SyntheticPckBuilder.WritePckV3(
            tmp.Combine("healthy.pck"),
            new[]
            {
                ("scenes/sample.tscn", SyntheticPckBuilder.Utf8(tscn), 0u),
                ("images/card.png.import", SyntheticPckBuilder.Utf8NulPadded(importFile, 4), 0u),
                (".godot/imported/card.ctex", new byte[] { 0x47, 0x53, 0x54, 0x32, 0x00, 0x01 }, 0u),
                ("spine/hero.atlas", SyntheticPckBuilder.Utf8(atlas), 0u),
                ("spine/hero.png", new byte[] { 0x89, 0x50, 0x4E, 0x47 }, 0u),
                ("spine/hero.json", SyntheticPckBuilder.Utf8(spineJson), 0u),
                ("localization/eng/cards.json", SyntheticPckBuilder.Utf8(locJson), 0u),
            });

        using var doc = RunAuditJson(pckPath);
        Assert.True(doc.RootElement.GetProperty("healthy").GetBoolean());
        Assert.Equal(0, doc.RootElement.GetProperty("error_count").GetInt32());
        Assert.Equal(0, doc.RootElement.GetProperty("warning_count").GetInt32());
    }

    [Fact]
    public void Audit_MissingExtResourceAndCaseMismatch_ReportsErrors()
    {
        using var tmp = new TempDir("pck_audit_ext");
        string tscn =
            "[gd_scene format=3]\n" +
            "[ext_resource type=\"Texture2D\" path=\"res://images/missing.png\" id=\"1\"]\n" +
            "[ext_resource type=\"Texture2D\" path=\"res://images/Hero.png\" id=\"2\"]\n";

        string pckPath = SyntheticPckBuilder.WritePckV3(
            tmp.Combine("bad_ext.pck"),
            new[]
            {
                ("scenes/main.tscn", SyntheticPckBuilder.Utf8(tscn), 0u),
                ("images/hero.png", new byte[] { 0x89, 0x50, 0x4E, 0x47 }, 0u),
            });

        using var doc = RunAuditJson(pckPath);
        Assert.False(doc.RootElement.GetProperty("healthy").GetBoolean());
        var issues = ReadIssues(doc);
        Assert.Contains(issues, i => i.Severity == "error" && i.Category == "ext_resource_missing" && i.Target == "res://images/missing.png");
        Assert.Contains(issues, i => i.Severity == "error" && i.Category == "ext_resource_case_mismatch" && i.Target == "res://images/Hero.png");
    }

    [Fact]
    public void Audit_BrokenSpineTriplet_UnrelatedJsonFilesDoNotSuppressMissingSkeleton()
    {
        using var tmp = new TempDir("pck_audit_spine");
        string atlas = "\nhero_sheet.png\nsize: 256,256\nformat: RGBA8888\nfilter: Linear,Linear\n";
        string manifestJson = "{\"id\":\"SampleMod\",\"name\":\"Sample Mod\",\"version\":\"0.1.0\"}";
        string cardsJson = "{\"CARD.SAMPLE.title\":\"Sample\"}";

        string pckPath = SyntheticPckBuilder.WritePckV3(
            tmp.Combine("broken_spine.pck"),
            new[]
            {
                ("hero.atlas", SyntheticPckBuilder.Utf8(atlas), 0u),
                ("manifest.json", SyntheticPckBuilder.Utf8(manifestJson), 0u),
                ("cards.json", SyntheticPckBuilder.Utf8(cardsJson), 0u),
                // Note: neither hero.skel nor hero_sheet.png exist!
            });

        using var doc = RunAuditJson(pckPath);
        Assert.False(doc.RootElement.GetProperty("healthy").GetBoolean());
        var issues = ReadIssues(doc);
        Assert.Contains(issues, i => i.Severity == "error" && i.Category == "spine_texture_missing" && i.Target == "res://hero_sheet.png");
        Assert.Contains(issues, i => i.Severity == "warning" && i.Category == "spine_skeleton_missing" && i.Source == "res://hero.atlas");
    }

    [Fact]
    public void Audit_InvalidSmartFormatBraces_ReportsLocalizationError()
    {
        using var tmp = new TempDir("pck_audit_loc");
        string badLoc = "{\"CARD.BROKEN.description\":\"Deal {Damage:diff( damage.\",\"CARD.EXTRA.description\":\"Gain 5} Block.\"}";

        string pckPath = SyntheticPckBuilder.WritePckV3(
            tmp.Combine("bad_loc.pck"),
            new[]
            {
                ("localization/eng/cards.json", SyntheticPckBuilder.Utf8(badLoc), 0u),
            });

        using var doc = RunAuditJson(pckPath);
        Assert.False(doc.RootElement.GetProperty("healthy").GetBoolean());
        var issues = ReadIssues(doc);
        Assert.Equal(2, issues.Count(i => i.Severity == "error" && i.Category == "loc_unbalanced_braces"));
    }
}
