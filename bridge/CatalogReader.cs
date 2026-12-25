using System;
using System.Collections.Generic;
using System.Linq;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Modding;
using MegaCrit.Sts2.Core.Models;

namespace Sts2McpBridge;

/// <summary>
/// Dynamically queries runtime-registered entities from ModelDb.All (including custom modded entities
/// registered via library mods or native C# mods) and loaded mods from ModManager.
/// MUST be invoked on Godot's main thread.
/// </summary>
public sealed class CatalogReader
{
    private static readonly string[] ValidKinds =
    [
        "characters", "cards", "relics", "potions", "powers",
        "encounters", "events", "monsters", "acts", "mods"
    ];

    public Dictionary<string, object?> Query(
        string? kind,
        string? query = null,
        bool modOnly = false,
        string? characterId = null,
        int limit = 100,
        int offset = 0)
    {
        if (string.IsNullOrWhiteSpace(kind))
        {
            throw BridgeException.InvalidArgument(
                $"'kind' query parameter is required. Valid values: {string.Join(", ", ValidKinds)}.");
        }

        var normalizedKind = kind.Trim().ToLowerInvariant();
        limit = Math.Clamp(limit, 1, 1000);
        offset = Math.Max(0, offset);

        if (normalizedKind == "mods")
        {
            return QueryMods(query, modOnly, limit, offset);
        }

        GameHelpers.EnsureGameStartupComplete();

        var items = normalizedKind switch
        {
            "characters" => ReadCharacters(),
            "cards" => ReadCards(characterId),
            "relics" => ReadRelics(characterId),
            "potions" => ReadPotions(characterId),
            "powers" => ReadPowers(),
            "encounters" => ReadEncounters(),
            "events" => ReadEvents(),
            "monsters" => ReadMonsters(),
            "acts" => ReadActs(),
            _ => throw BridgeException.InvalidArgument(
                $"Unknown catalog kind '{kind}'. Valid values: {string.Join(", ", ValidKinds)}.")
        };

        var total = items.Count;
        IEnumerable<Dictionary<string, object?>> filtered = items;

        if (modOnly)
        {
            filtered = filtered.Where(item => item.TryGetValue("is_modded", out var m) && m is bool b && b);
        }

        if (!string.IsNullOrWhiteSpace(query))
        {
            var q = query.Trim();
            filtered = filtered.Where(item => MatchesQuery(item, q));
        }

        var filteredList = filtered.ToList();
        var paged = filteredList.Skip(offset).Take(limit).ToList();

        return new Dictionary<string, object?>
        {
            ["kind"] = normalizedKind,
            ["total"] = total,
            ["filtered"] = filteredList.Count,
            ["offset"] = offset,
            ["limit"] = limit,
            ["items"] = paged
        };
    }

    private static Dictionary<string, object?> QueryMods(string? query, bool modOnly, int limit, int offset)
    {
        var items = new List<Dictionary<string, object?>>();
        foreach (var mod in ModManager.Mods)
        {
            var id = mod.manifest?.id ?? "(unknown)";
            var name = mod.manifest?.name ?? id;
            var desc = mod.manifest?.description ?? string.Empty;
            var errors = mod.errors?.Select(e => GameHelpers.SafeLoc(e)).ToList() ?? [];

            items.Add(new Dictionary<string, object?>
            {
                ["id"] = id,
                ["entry"] = id,
                ["category"] = "MOD",
                ["name"] = name,
                ["description"] = desc,
                ["is_modded"] = true,
                ["mod_id"] = id,
                ["type_name"] = mod.assemblies?.FirstOrDefault()?.GetName().Name ?? id,
                ["metadata"] = new Dictionary<string, object?>
                {
                    ["state"] = mod.state.ToString(),
                    ["source"] = mod.modSource.ToString(),
                    ["version"] = mod.version?.ToString() ?? mod.manifest?.version,
                    ["author"] = mod.manifest?.author,
                    ["min_game_version"] = mod.manifest?.minGameVersion,
                    ["has_dll"] = mod.manifest?.hasDll,
                    ["has_pck"] = mod.manifest?.hasPck,
                    ["affects_gameplay"] = mod.manifest?.affectsGameplay,
                    ["path"] = mod.path,
                    ["assembly_count"] = mod.assemblies?.Count ?? 0,
                    ["errors"] = errors
                }
            });
        }

        var total = items.Count;
        IEnumerable<Dictionary<string, object?>> filtered = items;
        if (!string.IsNullOrWhiteSpace(query))
        {
            var q = query.Trim();
            filtered = filtered.Where(item => MatchesQuery(item, q));
        }

        var filteredList = filtered.ToList();
        var paged = filteredList.Skip(offset).Take(limit).ToList();

        return new Dictionary<string, object?>
        {
            ["kind"] = "mods",
            ["total"] = total,
            ["filtered"] = filteredList.Count,
            ["offset"] = offset,
            ["limit"] = limit,
            ["items"] = paged
        };
    }

    private static List<Dictionary<string, object?>> ReadCharacters()
    {
        var list = new List<Dictionary<string, object?>>();
        foreach (var c in ModelDb.All.OfType<CharacterModel>().Where(m => !m.IsMock))
        {
            var (isModded, modId) = GameHelpers.GetModAttribution(c.GetType());
            var name = GameHelpers.SafeLoc(c.Title, c.Id.Entry);
            var desc = string.Empty;
            try { desc = GameHelpers.CleanBbCode(c.CharacterSelectDesc); } catch { }

            list.Add(BuildModelItem(c, name, desc, isModded, modId, new Dictionary<string, object?>
            {
                ["starting_hp"] = c.StartingHp,
                ["starting_gold"] = c.StartingGold,
                ["max_energy"] = c.MaxEnergy,
                ["card_pool_id"] = SafePoolId(c.CardPool),
                ["relic_pool_id"] = SafePoolId(c.RelicPool),
                ["potion_pool_id"] = SafePoolId(c.PotionPool),
                ["starting_deck"] = SafeModelIdList(c.StartingDeck),
                ["starting_relics"] = SafeModelIdList(c.StartingRelics)
            }));
        }

        return list;
    }

    private static List<Dictionary<string, object?>> ReadCards(string? characterId)
    {
        var poolFilter = ResolveCharacterPoolFilter(characterId, c => c.CardPool);
        var list = new List<Dictionary<string, object?>>();

        foreach (var card in ModelDb.All.OfType<CardModel>().Where(m => !m.IsMock))
        {
            if (!MatchesPoolFilter(card.Pool, characterId, poolFilter)) continue;

            var (isModded, modId) = GameHelpers.GetModAttribution(card.GetType());
            string title;
            try { title = card.Title ?? card.Id.Entry; } catch { title = card.Id.Entry; }

            int cost = -1;
            bool costsX = false;
            try
            {
                costsX = card.EnergyCost.CostsX;
                cost = card.EnergyCost.GetWithModifiers(CostModifiers.All);
            }
            catch
            {
                // Ignore cost read errors on special canonical cards
            }

            string? poolEntry = null;
            try { poolEntry = card.Pool?.Id.Entry; } catch { }

            var keywords = new List<string>();
            try
            {
                foreach (var kw in card.Keywords)
                {
                    keywords.Add(GameHelpers.ToSnakeCase(kw.ToString()));
                }
            }
            catch { }

            list.Add(BuildModelItem(card, title, GameHelpers.SafeCardDescription(card, PileType.None), isModded, modId,
                new Dictionary<string, object?>
                {
                    ["card_type"] = GameHelpers.ToSnakeCase(card.Type.ToString()),
                    ["rarity"] = GameHelpers.ToSnakeCase(card.Rarity.ToString()),
                    ["cost"] = cost,
                    ["cost_x"] = costsX,
                    ["star_cost"] = SafeInt(() => card.CurrentStarCost),
                    ["target_type"] = GameHelpers.ToSnakeCase(card.TargetType.ToString()),
                    ["pool"] = poolEntry,
                    ["keywords"] = keywords
                }));
        }

        return list;
    }

    private static List<Dictionary<string, object?>> ReadRelics(string? characterId)
    {
        var poolFilter = ResolveCharacterPoolFilter(characterId, c => c.RelicPool);
        var list = new List<Dictionary<string, object?>>();

        foreach (var r in ModelDb.All.OfType<RelicModel>().Where(m => !m.IsMock))
        {
            if (!MatchesPoolFilter(r.Pool, characterId, poolFilter)) continue;

            var (isModded, modId) = GameHelpers.GetModAttribution(r.GetType());
            var name = GameHelpers.SafeLoc(r.Title, r.Id.Entry);
            var desc = SafeDynamicRelicDesc(r);
            string? poolEntry = null;
            try { poolEntry = r.Pool?.Id.Entry; } catch { }

            list.Add(BuildModelItem(r, name, desc, isModded, modId, new Dictionary<string, object?>
            {
                ["rarity"] = GameHelpers.ToSnakeCase(r.Rarity.ToString()),
                ["pool"] = poolEntry
            }));
        }

        return list;
    }

    private static List<Dictionary<string, object?>> ReadPotions(string? characterId)
    {
        var poolFilter = ResolveCharacterPoolFilter(characterId, c => c.PotionPool);
        var list = new List<Dictionary<string, object?>>();

        foreach (var p in ModelDb.All.OfType<PotionModel>().Where(m => !m.IsMock))
        {
            if (!MatchesPoolFilter(p.Pool, characterId, poolFilter)) continue;

            var (isModded, modId) = GameHelpers.GetModAttribution(p.GetType());
            var name = GameHelpers.SafeLoc(p.Title, p.Id.Entry);
            var desc = SafeDynamicPotionDesc(p);
            string? poolEntry = null;
            try { poolEntry = p.Pool?.Id.Entry; } catch { }

            list.Add(BuildModelItem(p, name, desc, isModded, modId, new Dictionary<string, object?>
            {
                ["rarity"] = GameHelpers.ToSnakeCase(p.Rarity.ToString()),
                ["usage"] = GameHelpers.ToSnakeCase(p.Usage.ToString()),
                ["target_type"] = GameHelpers.ToSnakeCase(p.TargetType.ToString()),
                ["pool"] = poolEntry
            }));
        }

        return list;
    }

    private static List<Dictionary<string, object?>> ReadPowers()
    {
        var list = new List<Dictionary<string, object?>>();
        foreach (var pw in ModelDb.All.OfType<PowerModel>().Where(m => !m.IsMock))
        {
            var (isModded, modId) = GameHelpers.GetModAttribution(pw.GetType());
            var name = GameHelpers.SafeLoc(pw.Title, pw.Id.Entry);
            var desc = GameHelpers.SafePowerDescription(pw);

            list.Add(BuildModelItem(pw, name, desc, isModded, modId, new Dictionary<string, object?>
            {
                ["power_type"] = GameHelpers.ToSnakeCase(pw.Type.ToString()),
                ["stack_type"] = GameHelpers.ToSnakeCase(pw.StackType.ToString())
            }));
        }

        return list;
    }

    private static List<Dictionary<string, object?>> ReadEncounters()
    {
        var list = new List<Dictionary<string, object?>>();
        foreach (var e in ModelDb.All.OfType<EncounterModel>().Where(m => !m.IsMock))
        {
            var (isModded, modId) = GameHelpers.GetModAttribution(e.GetType());
            var name = GameHelpers.SafeLoc(e.Title, e.Id.Entry);
            var monsters = new List<string>();
            try
            {
                foreach (var m in e.AllPossibleMonsters)
                {
                    monsters.Add(m.Id.ToString());
                }
            }
            catch { }

            list.Add(BuildModelItem(e, name, string.Empty, isModded, modId, new Dictionary<string, object?>
            {
                ["room_type"] = GameHelpers.ToSnakeCase(e.RoomType.ToString()),
                ["is_weak"] = e.IsWeak,
                ["monsters"] = monsters
            }));
        }

        return list;
    }

    private static List<Dictionary<string, object?>> ReadEvents()
    {
        var list = new List<Dictionary<string, object?>>();
        foreach (var ev in ModelDb.All.OfType<EventModel>().Where(m => !m.IsMock))
        {
            var (isModded, modId) = GameHelpers.GetModAttribution(ev.GetType());
            var name = GameHelpers.SafeLoc(ev.Title, ev.Id.Entry);
            list.Add(BuildModelItem(ev, name, string.Empty, isModded, modId, new Dictionary<string, object?>()));
        }

        return list;
    }

    private static List<Dictionary<string, object?>> ReadMonsters()
    {
        var list = new List<Dictionary<string, object?>>();
        foreach (var m in ModelDb.All.OfType<MonsterModel>().Where(m => !m.IsMock))
        {
            var (isModded, modId) = GameHelpers.GetModAttribution(m.GetType());
            var name = GameHelpers.SafeLoc(m.Title, m.Id.Entry);
            list.Add(BuildModelItem(m, name, string.Empty, isModded, modId, new Dictionary<string, object?>
            {
                ["min_hp"] = SafeInt(() => m.MinInitialHp),
                ["max_hp"] = SafeInt(() => m.MaxInitialHp)
            }));
        }

        return list;
    }

    private static List<Dictionary<string, object?>> ReadActs()
    {
        var list = new List<Dictionary<string, object?>>();
        foreach (var a in ModelDb.All.OfType<ActModel>().Where(m => !m.IsMock))
        {
            var (isModded, modId) = GameHelpers.GetModAttribution(a.GetType());
            var name = GameHelpers.SafeLoc(a.Title, a.Id.Entry);
            list.Add(BuildModelItem(a, name, string.Empty, isModded, modId, new Dictionary<string, object?>
            {
                ["is_default"] = a.IsDefault
            }));
        }

        return list;
    }

    private static Dictionary<string, object?> BuildModelItem(
        AbstractModel model,
        string name,
        string description,
        bool isModded,
        string? modId,
        Dictionary<string, object?> metadata)
    {
        return new Dictionary<string, object?>
        {
            ["id"] = model.Id.ToString(),
            ["entry"] = model.Id.Entry,
            ["category"] = model.Id.Category,
            ["name"] = name,
            ["description"] = description,
            ["is_modded"] = isModded,
            ["mod_id"] = modId,
            ["type_name"] = model.GetType().FullName ?? model.GetType().Name,
            ["metadata"] = metadata
        };
    }

    private static string? ResolveCharacterPoolFilter(string? characterId, Func<CharacterModel, AbstractModel?> poolSelector)
    {
        if (string.IsNullOrWhiteSpace(characterId)) return null;
        var character = GameHelpers.ResolveModel<CharacterModel>(
            characterId,
            c => GameHelpers.SafeLoc(c.Title, c.Id.Entry));
        if (character is not null)
        {
            try
            {
                return poolSelector(character)?.Id.Entry;
            }
            catch { }
        }

        return characterId.Trim();
    }

    private static bool MatchesPoolFilter(AbstractModel? pool, string? rawFilter, string? resolvedPoolEntry)
    {
        if (string.IsNullOrWhiteSpace(rawFilter)) return true;
        if (pool is null) return false;

        var entry = pool.Id.Entry;
        var fullId = pool.Id.ToString();
        var typeName = pool.GetType().Name;

        if (!string.IsNullOrWhiteSpace(resolvedPoolEntry) &&
            (string.Equals(entry, resolvedPoolEntry, StringComparison.OrdinalIgnoreCase) ||
             string.Equals(fullId, resolvedPoolEntry, StringComparison.OrdinalIgnoreCase) ||
             entry.Contains(resolvedPoolEntry, StringComparison.OrdinalIgnoreCase)))
        {
            return true;
        }

        var trimmed = rawFilter.Trim();
        return entry.Contains(trimmed, StringComparison.OrdinalIgnoreCase) ||
               fullId.Contains(trimmed, StringComparison.OrdinalIgnoreCase) ||
               typeName.Contains(trimmed, StringComparison.OrdinalIgnoreCase);
    }

    private static bool MatchesQuery(Dictionary<string, object?> item, string query)
    {
        return ContainsField(item, "id", query) ||
               ContainsField(item, "entry", query) ||
               ContainsField(item, "name", query) ||
               ContainsField(item, "description", query) ||
               ContainsField(item, "mod_id", query) ||
               ContainsField(item, "type_name", query);
    }

    private static bool ContainsField(Dictionary<string, object?> item, string key, string query)
    {
        return item.TryGetValue(key, out var val) &&
               val is string s &&
               s.Contains(query, StringComparison.OrdinalIgnoreCase);
    }

    private static string? SafePoolId(AbstractModel? pool)
    {
        try { return pool?.Id.ToString(); } catch { return null; }
    }

    private static List<string> SafeModelIdList<T>(IEnumerable<T>? models) where T : AbstractModel
    {
        var ids = new List<string>();
        if (models is null) return ids;
        try
        {
            foreach (var m in models)
            {
                ids.Add(m.Id.ToString());
            }
        }
        catch { }

        return ids;
    }

    private static string SafeDynamicRelicDesc(RelicModel r)
    {
        try { return GameHelpers.SafeLoc(r.DynamicDescription, string.Empty); }
        catch { return string.Empty; }
    }

    private static string SafeDynamicPotionDesc(PotionModel p)
    {
        try { return GameHelpers.SafeLoc(p.DynamicDescription, string.Empty); }
        catch { return string.Empty; }
    }

    private static int SafeInt(Func<int> getter, int fallback = 0)
    {
        try { return getter(); } catch { return fallback; }
    }
}
