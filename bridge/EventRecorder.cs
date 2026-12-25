using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json.Serialization;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Combat.History;
using MegaCrit.Sts2.Core.Combat.History.Entries;
using MegaCrit.Sts2.Core.Context;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Runs.History;

namespace Sts2McpBridge;

public sealed record EventEntryDto(
    [property: JsonPropertyName("seq")] long Seq,
    [property: JsonPropertyName("timestamp_utc")] string TimestampUtc,
    [property: JsonPropertyName("combat_id")] int? CombatId,
    [property: JsonPropertyName("round")] int? Round,
    [property: JsonPropertyName("side")] string? Side,
    [property: JsonPropertyName("kind")] string Kind,
    [property: JsonPropertyName("actor_id")] string? ActorId,
    [property: JsonPropertyName("actor_name")] string? ActorName,
    [property: JsonPropertyName("summary")] string Summary,
    [property: JsonPropertyName("details")] Dictionary<string, object?> Details
);

/// <summary>
/// Thread-safe ring buffer capturing structured STS2 combat & run events from
/// CombatManager.Instance.History (all 17 typed CombatHistoryEntry subclasses),
/// CombatManager lifecycle events, and screen transitions.
/// Buffered reads (GET /events without include_run_history) are lock-only and never block on main thread.
/// </summary>
public sealed class EventRecorder
{
    public const int DefaultCapacity = 2000;

    private readonly object _lock = new();
    private readonly EventEntryDto[] _ring;
    private readonly int _capacity;

    private int _head;
    private int _count;
    private long _nextSeq = 1;
    private long _droppedCount;

    private bool _subscribed;
    private int _lastRecordedHistoryCount;
    private int _combatCounter;
    private string? _lastObservedScreen;

    public EventRecorder(int capacity = DefaultCapacity)
    {
        _capacity = Math.Max(128, capacity);
        _ring = new EventEntryDto[_capacity];
    }

    public bool IsSubscribed
    {
        get
        {
            lock (_lock)
            {
                return _subscribed;
            }
        }
    }

    public long LatestSeq
    {
        get
        {
            lock (_lock)
            {
                return _nextSeq - 1;
            }
        }
    }

    /// <summary>
    /// Idempotently subscribes to CombatManager lifecycle & CombatHistory.Changed on Godot's main thread
    /// once GameStartupComplete finishes.
    /// </summary>
    public void EnsureSubscribedOnMainThread()
    {
        if (_subscribed || !GameHelpers.IsGameStartupComplete()) return;

        try
        {
            var cm = CombatManager.Instance;
            if (cm is null) return;

            lock (_lock)
            {
                if (_subscribed) return;
                _subscribed = true;
            }

            cm.History.Changed += OnCombatHistoryChanged;
            cm.CombatSetUp += OnCombatSetUp;
            cm.CombatBegan += OnCombatBegan;
            cm.TurnStarted += OnTurnStarted;
            cm.TurnEnded += OnTurnEnded;
            cm.CombatWon += OnCombatWon;
            cm.CombatEnded += OnCombatEnded;
        }
        catch
        {
            lock (_lock)
            {
                _subscribed = false;
            }
        }
    }

    public void Unsubscribe()
    {
        lock (_lock)
        {
            if (!_subscribed) return;
            _subscribed = false;
        }

        try
        {
            var cm = CombatManager.Instance;
            if (cm is null) return;
            cm.History.Changed -= OnCombatHistoryChanged;
            cm.CombatSetUp -= OnCombatSetUp;
            cm.CombatBegan -= OnCombatBegan;
            cm.TurnStarted -= OnTurnStarted;
            cm.TurnEnded -= OnTurnEnded;
            cm.CombatWon -= OnCombatWon;
            cm.CombatEnded -= OnCombatEnded;
        }
        catch
        {
            // Ignore shutdown unsubscription errors
        }
    }

    public void RecordScreenTransition(string newScreen)
    {
        if (string.IsNullOrWhiteSpace(newScreen)) return;
        string? prev;
        lock (_lock)
        {
            if (string.Equals(_lastObservedScreen, newScreen, StringComparison.Ordinal))
            {
                return;
            }

            prev = _lastObservedScreen;
            _lastObservedScreen = newScreen;
        }

        if (prev is null) return;

        Append(
            combatId: null,
            round: null,
            side: null,
            kind: "screen_changed",
            actorId: null,
            actorName: null,
            summary: $"Screen changed: {prev} -> {newScreen}",
            details: new Dictionary<string, object?>
            {
                ["from_screen"] = prev,
                ["to_screen"] = newScreen
            });
    }

    public bool HasEventMatching(long sinceSeq, string kind)
    {
        if (string.IsNullOrWhiteSpace(kind)) return false;
        var target = kind.Trim();
        lock (_lock)
        {
            for (var i = _count - 1; i >= 0; i--)
            {
                var entry = _ring[(_head + i) % _capacity];
                if (entry.Seq <= sinceSeq) break;
                if (string.Equals(entry.Kind, target, StringComparison.OrdinalIgnoreCase))
                {
                    return true;
                }
            }
        }

        return false;
    }

    public Dictionary<string, object?> Query(
        long sinceSeq = 0,
        int limit = 100,
        string? kindCsv = null,
        int? roundFilter = null,
        string? actorFilter = null,
        object? runHistory = null)
    {
        limit = Math.Clamp(limit, 1, 1000);
        HashSet<string>? allowedKinds = null;
        if (!string.IsNullOrWhiteSpace(kindCsv))
        {
            allowedKinds = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (var part in kindCsv.Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries))
            {
                allowedKinds.Add(part);
            }

            if (allowedKinds.Count == 0) allowedKinds = null;
        }

        var hasActorFilter = !string.IsNullOrWhiteSpace(actorFilter);
        var items = new List<EventEntryDto>(Math.Min(limit, 128));
        long latestSeq;
        long oldestSeq;
        long droppedCount;
        int totalBuffered;
        var hasMore = false;

        lock (_lock)
        {
            latestSeq = _nextSeq - 1;
            oldestSeq = _count > 0 ? _ring[_head].Seq : 0;
            droppedCount = _droppedCount;
            totalBuffered = _count;

            for (var i = 0; i < _count; i++)
            {
                var entry = _ring[(_head + i) % _capacity];
                if (entry.Seq <= sinceSeq) continue;

                if (allowedKinds is not null && !allowedKinds.Contains(entry.Kind)) continue;
                if (roundFilter.HasValue && entry.Round != roundFilter.Value) continue;
                if (hasActorFilter)
                {
                    var match =
                        (entry.ActorId?.Contains(actorFilter!, StringComparison.OrdinalIgnoreCase) ?? false) ||
                        (entry.ActorName?.Contains(actorFilter!, StringComparison.OrdinalIgnoreCase) ?? false);
                    if (!match) continue;
                }

                if (items.Count >= limit)
                {
                    hasMore = true;
                    break;
                }

                items.Add(entry);
            }
        }

        return new Dictionary<string, object?>
        {
            ["entries"] = items,
            ["latest_seq"] = latestSeq,
            ["oldest_seq"] = oldestSeq,
            ["dropped_count"] = droppedCount,
            ["total_buffered"] = totalBuffered,
            ["has_more"] = hasMore,
            ["run_history"] = runHistory
        };
    }

    public object? ReadRunHistoryOnMainThread()
    {
        if (!GameHelpers.IsGameStartupComplete() || !RunManager.Instance.IsInProgress)
        {
            return null;
        }

        var rs = RunManager.Instance.DebugOnlyGetState();
        if (rs?.MapPointHistory is null) return null;

        var me = LocalContext.GetMe(rs);
        var floors = new List<Dictionary<string, object?>>();
        var floorNum = 0;

        for (var actIdx = 0; actIdx < rs.MapPointHistory.Count; actIdx++)
        {
            var actList = rs.MapPointHistory[actIdx];
            if (actList is null) continue;

            for (var f = 0; f < actList.Count; f++)
            {
                floorNum++;
                var mp = actList[f];
                var rooms = new List<Dictionary<string, object?>>();
                if (mp.Rooms is not null)
                {
                    foreach (var r in mp.Rooms)
                    {
                        rooms.Add(new Dictionary<string, object?>
                        {
                            ["room_type"] = GameHelpers.ToSnakeCase(r.RoomType.ToString()),
                            ["model_id"] = r.ModelId?.ToString(),
                            ["monsters"] = r.MonsterIds?.Select(m => m.ToString()).ToList() ?? [],
                            ["turns_taken"] = r.TurnsTaken
                        });
                    }
                }

                Dictionary<string, object?>? playerStatsDto = null;
                try
                {
                    PlayerMapPointHistoryEntry? ps = me is not null
                        ? mp.PlayerStats?.FirstOrDefault(s => s.PlayerId == me.NetId) ?? mp.PlayerStats?.FirstOrDefault()
                        : mp.PlayerStats?.FirstOrDefault();

                    if (ps is not null)
                    {
                        playerStatsDto = new Dictionary<string, object?>
                        {
                            ["hp"] = ps.CurrentHp,
                            ["max_hp"] = ps.MaxHp,
                            ["gold"] = ps.CurrentGold,
                            ["damage_taken"] = ps.DamageTaken,
                            ["hp_healed"] = ps.HpHealed,
                            ["gold_gained"] = ps.GoldGained,
                            ["gold_spent"] = ps.GoldSpent,
                            ["cards_gained"] = ps.CardsGained?.Count ?? 0,
                            ["cards_removed"] = ps.CardsRemoved?.Count ?? 0,
                            ["upgraded_cards"] = ps.UpgradedCards?.Count ?? 0,
                            ["rest_site_choices"] = ps.RestSiteChoices?.ToList() ?? []
                        };
                    }
                }
                catch
                {
                    // Non-fatal
                }

                floors.Add(new Dictionary<string, object?>
                {
                    ["act_index"] = actIdx,
                    ["act_floor"] = f + 1,
                    ["floor"] = floorNum,
                    ["map_point_type"] = GameHelpers.ToSnakeCase(mp.MapPointType.ToString()),
                    ["rooms"] = rooms,
                    ["player_stats"] = playerStatsDto
                });
            }
        }

        return floors;
    }

    // -----------------------------------------------------------------------
    // CombatManager & CombatHistory callbacks (NEVER throw!)
    // -----------------------------------------------------------------------

    private void OnCombatSetUp(CombatState cs)
    {
        try
        {
            int cid;
            lock (_lock)
            {
                _combatCounter++;
                _lastRecordedHistoryCount = 0;
                cid = _combatCounter;
            }

            Append(
                cid,
                cs.RoundNumber,
                GameHelpers.ToSnakeCase(cs.CurrentSide.ToString()),
                "combat_setup",
                null,
                null,
                $"Combat #{cid} set up ({cs.Enemies.Count} enemies)",
                new Dictionary<string, object?>
                {
                    ["enemy_count"] = cs.Enemies.Count,
                    ["enemies"] = cs.Enemies.Select(e => e.Monster?.Id.ToString() ?? e.Name).ToList()
                });
        }
        catch { }
    }

    private void OnCombatBegan(CombatState cs)
    {
        try
        {
            Append(
                GetCurrentCombatId(),
                cs.RoundNumber,
                GameHelpers.ToSnakeCase(cs.CurrentSide.ToString()),
                "combat_started",
                null,
                null,
                $"Combat started (round {cs.RoundNumber})",
                new Dictionary<string, object?> { ["enemy_count"] = cs.Enemies.Count });
        }
        catch { }
    }

    private void OnTurnStarted(CombatState cs)
    {
        try
        {
            var side = GameHelpers.ToSnakeCase(cs.CurrentSide.ToString());
            Append(
                GetCurrentCombatId(),
                cs.RoundNumber,
                side,
                "turn_started",
                null,
                null,
                $"Round {cs.RoundNumber} {side} turn started",
                new Dictionary<string, object?> { ["round"] = cs.RoundNumber, ["side"] = side });
        }
        catch { }
    }

    private void OnTurnEnded(CombatState cs)
    {
        try
        {
            var side = GameHelpers.ToSnakeCase(cs.CurrentSide.ToString());
            Append(
                GetCurrentCombatId(),
                cs.RoundNumber,
                side,
                "turn_ended",
                null,
                null,
                $"Round {cs.RoundNumber} {side} turn ended",
                new Dictionary<string, object?> { ["round"] = cs.RoundNumber, ["side"] = side });
        }
        catch { }
    }

    private void OnCombatWon(CombatRoom room)
    {
        try
        {
            Append(
                GetCurrentCombatId(),
                room.CombatState?.RoundNumber,
                null,
                "combat_won",
                null,
                null,
                $"Combat won ({room.Encounter?.Id.ToString() ?? "encounter"})",
                new Dictionary<string, object?>
                {
                    ["encounter_id"] = room.Encounter?.Id.ToString(),
                    ["room_type"] = GameHelpers.ToSnakeCase(room.RoomType.ToString())
                });
        }
        catch { }
    }

    private void OnCombatEnded(CombatRoom room)
    {
        try
        {
            Append(
                GetCurrentCombatId(),
                room.CombatState?.RoundNumber,
                null,
                "combat_ended",
                null,
                null,
                $"Combat ended ({room.Encounter?.Id.ToString() ?? "encounter"})",
                new Dictionary<string, object?>
                {
                    ["encounter_id"] = room.Encounter?.Id.ToString(),
                    ["room_type"] = GameHelpers.ToSnakeCase(room.RoomType.ToString())
                });
        }
        catch { }
    }

    private void OnCombatHistoryChanged()
    {
        try
        {
            var entries = CombatManager.Instance?.History?.Entries?.ToList();
            if (entries is null) return;

            int startIdx;
            int combatId;
            lock (_lock)
            {
                // TRAP verified in sts2.dll: CombatHistory.Clear() clears _entries AND fires Changed!
                if (entries.Count < _lastRecordedHistoryCount)
                {
                    _lastRecordedHistoryCount = 0;
                }

                startIdx = _lastRecordedHistoryCount;
                _lastRecordedHistoryCount = entries.Count;
                combatId = _combatCounter > 0 ? _combatCounter : 1;
            }

            if (startIdx >= entries.Count) return;

            var cs = CombatManager.Instance?.DebugOnlyGetState();
            int? round = cs?.RoundNumber;
            string? side = cs is not null ? GameHelpers.ToSnakeCase(cs.CurrentSide.ToString()) : null;

            for (var i = startIdx; i < entries.Count; i++)
            {
                RecordHistoryEntry(entries[i], combatId, round, side);
            }
        }
        catch
        {
            // Never throw inside CombatHistory.Changed callback
        }
    }

    private void RecordHistoryEntry(CombatHistoryEntry entry, int combatId, int? round, string? side)
    {
        var (actorId, actorName) = DescribeCreature(entry.Actor);
        var details = new Dictionary<string, object?>();
        string kind;
        string summary;

        switch (entry)
        {
            case CardPlayStartedEntry e:
                kind = "card_play_started";
                details["card_id"] = e.CardPlay?.Card?.Id.ToString();
                details["card_name"] = SafeCardTitle(e.CardPlay?.Card);
                details["target_id"] = DescribeCreature(e.CardPlay?.Target).Id;
                details["target_name"] = DescribeCreature(e.CardPlay?.Target).Name;
                details["is_auto_play"] = e.CardPlay?.IsAutoPlay ?? false;
                summary = SafeEntrySummary(e, $"Played {details["card_name"]}");
                break;

            case CardPlayFinishedEntry e:
                kind = "card_play_finished";
                details["card_id"] = e.CardPlay?.Card?.Id.ToString();
                details["card_name"] = SafeCardTitle(e.CardPlay?.Card);
                details["result_pile"] = e.CardPlay is not null ? GameHelpers.ToSnakeCase(e.CardPlay.ResultPile.ToString()) : null;
                details["was_ethereal"] = e.WasEthereal;
                summary = SafeEntrySummary(e, $"Finished playing {details["card_name"]}");
                break;

            case CardDrawnEntry e:
                kind = "card_drawn";
                details["card_id"] = e.Card?.Id.ToString();
                details["card_name"] = SafeCardTitle(e.Card);
                details["from_hand_draw"] = e.FromHandDraw;
                summary = SafeEntrySummary(e, $"Drew {details["card_name"]}");
                break;

            case CardDiscardedEntry e:
                kind = "card_discarded";
                details["card_id"] = e.Card?.Id.ToString();
                details["card_name"] = SafeCardTitle(e.Card);
                summary = SafeEntrySummary(e, $"Discarded {details["card_name"]}");
                break;

            case CardExhaustedEntry e:
                kind = "card_exhausted";
                details["card_id"] = e.Card?.Id.ToString();
                details["card_name"] = SafeCardTitle(e.Card);
                summary = SafeEntrySummary(e, $"Exhausted {details["card_name"]}");
                break;

            case CardGeneratedEntry e:
                kind = "card_generated";
                details["card_id"] = e.Card?.Id.ToString();
                details["card_name"] = SafeCardTitle(e.Card);
                details["creator_id"] = e.Creator?.Character?.Id.ToString();
                summary = SafeEntrySummary(e, $"Generated {details["card_name"]}");
                break;

            case CardAfflictedEntry e:
                kind = "card_afflicted";
                details["card_id"] = e.Card?.Id.ToString();
                details["card_name"] = SafeCardTitle(e.Card);
                details["affliction_id"] = e.Affliction?.Id.ToString();
                summary = SafeEntrySummary(e, $"Afflicted {details["card_name"]}");
                break;

            case CreatureAttackedEntry e:
                kind = "creature_attacked";
                var hits = e.DamageResults?.Select(dr => new Dictionary<string, object?>
                {
                    ["receiver_id"] = DescribeCreature(dr.Receiver).Id,
                    ["receiver_name"] = DescribeCreature(dr.Receiver).Name,
                    ["total_damage"] = dr.TotalDamage,
                    ["blocked"] = dr.BlockedDamage,
                    ["unblocked"] = dr.UnblockedDamage,
                    ["overkill"] = dr.OverkillDamage,
                    ["was_killed"] = dr.WasTargetKilled
                }).ToList() ?? [];
                details["hit_count"] = hits.Count;
                details["total_damage"] = e.DamageResults?.Sum(d => d.TotalDamage) ?? 0;
                details["results"] = hits;
                summary = SafeEntrySummary(e, $"{actorName} attacked ({hits.Count} hit(s))");
                break;

            case DamageReceivedEntry e:
                kind = "damage_received";
                var (dealerId, dealerName) = DescribeCreature(e.Dealer);
                var (recvId, recvName) = DescribeCreature(e.Receiver);
                actorId = recvId ?? actorId;
                actorName = recvName ?? actorName;
                details["damage"] = e.Result?.TotalDamage ?? 0;
                details["blocked"] = e.Result?.BlockedDamage ?? 0;
                details["unblocked"] = e.Result?.UnblockedDamage ?? 0;
                details["overkill"] = e.Result?.OverkillDamage ?? 0;
                details["was_block_broken"] = e.Result?.WasBlockBroken ?? false;
                details["was_killed"] = e.Result?.WasTargetKilled ?? false;
                details["dealer_id"] = dealerId;
                details["dealer_name"] = dealerName;
                details["card_source_id"] = e.CardSource?.Id.ToString();
                summary = SafeEntrySummary(e,
                    $"{actorName} took {details["damage"]} damage (blocked {details["blocked"]})");
                break;

            case BlockGainedEntry e:
                kind = "block_gained";
                var (bId, bName) = DescribeCreature(e.Receiver);
                actorId = bId ?? actorId;
                actorName = bName ?? actorName;
                details["amount"] = e.Amount;
                details["card_id"] = e.CardPlay?.Card?.Id.ToString();
                summary = SafeEntrySummary(e, $"{actorName} gained {e.Amount} Block");
                break;

            case EnergySpentEntry e:
                kind = "energy_spent";
                details["amount"] = e.Amount;
                summary = SafeEntrySummary(e, $"{actorName} spent {e.Amount} Energy");
                break;

            case MonsterPerformedMoveEntry e:
                kind = "monster_performed_move";
                details["monster_id"] = e.Monster?.Id.ToString();
                details["move_id"] = e.Move?.Id;
                details["targets"] = e.Targets?.Select(t => DescribeCreature(t).Id).ToList() ?? [];
                summary = SafeEntrySummary(e, $"{actorName} performed move {e.Move?.Id}");
                break;

            case OrbChanneledEntry e:
                kind = "orb_channeled";
                details["orb_id"] = e.Orb?.Id.ToString();
                details["orb_name"] = e.Orb is not null ? GameHelpers.SafeLoc(e.Orb.Title, e.Orb.Id.Entry) : null;
                summary = SafeEntrySummary(e, $"Channeled {details["orb_name"]}");
                break;

            case PotionUsedEntry e:
                kind = "potion_used";
                details["potion_id"] = e.Potion?.Id.ToString();
                details["potion_name"] = e.Potion is not null ? GameHelpers.SafeLoc(e.Potion.Title, e.Potion.Id.Entry) : null;
                details["target_id"] = DescribeCreature(e.Target).Id;
                details["target_name"] = DescribeCreature(e.Target).Name;
                summary = SafeEntrySummary(e, $"Used potion {details["potion_name"]}");
                break;

            case PowerReceivedEntry e:
                kind = "power_received";
                details["power_id"] = e.Power?.Id.ToString();
                details["power_name"] = e.Power is not null ? GameHelpers.SafeLoc(e.Power.Title, e.Power.Id.Entry) : null;
                details["amount"] = (int)e.Amount;
                details["applier_id"] = DescribeCreature(e.Applier).Id;
                summary = SafeEntrySummary(e, $"{actorName} received {(int)e.Amount} {details["power_name"]}");
                break;

            case StarsModifiedEntry e:
                kind = "stars_modified";
                details["amount"] = e.Amount;
                summary = SafeEntrySummary(e, $"Stars modified by {e.Amount}");
                break;

            case SummonedEntry e:
                kind = "summoned";
                details["amount"] = e.Amount;
                summary = SafeEntrySummary(e, $"Summoned {e.Amount}");
                break;

            default:
                kind = GameHelpers.ToSnakeCase(entry.GetType().Name.Replace("Entry", string.Empty));
                summary = SafeEntrySummary(entry, kind);
                break;
        }

        Append(combatId, round, side, kind, actorId, actorName, summary, details);
    }

    private void Append(
        int? combatId,
        int? round,
        string? side,
        string kind,
        string? actorId,
        string? actorName,
        string summary,
        Dictionary<string, object?> details)
    {
        var ts = DateTimeOffset.UtcNow.ToString("O");
        lock (_lock)
        {
            var dto = new EventEntryDto(
                Seq: _nextSeq++,
                TimestampUtc: ts,
                CombatId: combatId,
                Round: round,
                Side: side,
                Kind: kind,
                ActorId: actorId,
                ActorName: actorName,
                Summary: summary ?? string.Empty,
                Details: details);

            if (_count < _capacity)
            {
                _ring[(_head + _count) % _capacity] = dto;
                _count++;
            }
            else
            {
                _ring[_head] = dto;
                _head = (_head + 1) % _capacity;
                _droppedCount++;
            }
        }
    }

    private int GetCurrentCombatId()
    {
        lock (_lock)
        {
            return _combatCounter > 0 ? _combatCounter : 1;
        }
    }

    private static (string? Id, string? Name) DescribeCreature(Creature? c)
    {
        if (c is null) return (null, null);
        try
        {
            var id = c.Player?.Character?.Id.ToString() ?? c.Monster?.Id.ToString() ?? c.ModelId?.ToString();
            var name = c.Name ?? c.Monster?.Id.Entry ?? c.Player?.Character?.Id.Entry;
            return (id, name);
        }
        catch
        {
            return (null, null);
        }
    }

    private static string SafeCardTitle(MegaCrit.Sts2.Core.Models.CardModel? card)
    {
        if (card is null) return string.Empty;
        try { return card.Title ?? card.Id.Entry; } catch { return card.Id.Entry; }
    }

    private static string SafeEntrySummary(CombatHistoryEntry entry, string fallback)
    {
        try
        {
            var hr = entry.HumanReadableString;
            if (!string.IsNullOrWhiteSpace(hr)) return GameHelpers.CleanBbCode(hr);
        }
        catch { }

        return fallback;
    }
}
