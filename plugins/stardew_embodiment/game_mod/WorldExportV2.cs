using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json.Nodes;
using Microsoft.Xna.Framework;
using StardewValley;
using StardewValley.Characters;
using StardewValley.Locations;

namespace StardewEmbodiment
{
    /// <summary>
    /// v2 只读世界导出：真实可钓岸边、NPC/宠物实时归属与当日真实日程、特殊地图状态、跨图连通图。
    /// 全部来自游戏内对象，不写死任何坐标；只在主线程调用。
    /// </summary>
    internal static class WorldExportV2
    {
        private static readonly Point[] DirVec =
        {
            new(0, -1), // 0 Up
            new(1, 0),  // 1 Right
            new(0, 1),  // 2 Down
            new(-1, 0), // 3 Left
        };

        /// <summary>真实可抛竿站立格：直接复用 GameActions 的 BestCast（与 fish 动作同一套判定）。</summary>
        public static JsonObject BuildAllFishingSpots(int maxSpotsPerLocation = 24)
        {
            return GameActions.DumpRealFishingSpots(maxSpotsPerLocation);
        }

        /// <summary>旧的纯水面扫描（保留作为对照，不用于训练/执行）。</summary>
        public static JsonObject BuildWaterTileProbe(int maxSpotsPerLocation = 24)
        {
            var byLocation = new JsonObject();
            Utility.ForEachLocation(loc =>
            {
                if (loc?.Map == null) return true;
                int w = Pathfinder.MapWidth(loc);
                int h = Pathfinder.MapHeight(loc);
                var spots = new List<(int x, int y, int dir, int clear)>();

                for (int y = 1; y < h - 1; y++)
                {
                    for (int x = 1; x < w - 1; x++)
                    {
                        if (loc.isWaterTile(x, y)) continue;
                        if (!Pathfinder.IsPassable(loc, x, y)) continue;
                        if (Pathfinder.IsTouchWarp(loc, x, y)) continue;

                        for (int dir = 0; dir < 4; dir++)
                        {
                            var d = DirVec[dir];
                            int wx = x + d.X;
                            int wy = y + d.Y;
                            if (!loc.isWaterTile(wx, wy)) continue;

                            int clear = 0;
                            for (int step = 1; step <= 5; step++)
                            {
                                if (loc.isWaterTile(x + d.X * step, y + d.Y * step))
                                    clear++;
                                else
                                    break;
                            }
                            if (clear >= 1)
                                spots.Add((x, y, dir, clear));
                        }
                    }
                }

                if (spots.Count == 0) return true;

                var picked = new List<(int x, int y, int dir, int clear)>();
                foreach (var s in spots.OrderByDescending(v => v.clear))
                {
                    if (picked.Any(p => Math.Abs(p.x - s.x) + Math.Abs(p.y - s.y) < 3))
                        continue;
                    picked.Add(s);
                    if (picked.Count >= maxSpotsPerLocation) break;
                }

                var arr = new JsonArray();
                foreach (var p in picked)
                {
                    arr.Add(new JsonObject
                    {
                        ["stand"] = new JsonArray(p.x, p.y),
                        ["dir"] = p.dir,
                        ["clear"] = p.clear,
                    });
                }
                byLocation[loc.NameOrUniqueName] = arr;
                return true;
            }, true, true);

            return new JsonObject
            {
                ["ok"] = true,
                ["season"] = Game1.currentSeason ?? "",
                ["day"] = Game1.dayOfMonth,
                ["year"] = Game1.year,
                ["weather"] = Game1.isRaining ? "rain" : (Game1.isSnowing ? "snow" : "sun"),
                ["locations"] = byLocation,
            };
        }

        /// <summary>全图 NPC 与宠物实时所在地图/坐标 + 当日真实 NPC.Schedule 节点。</summary>
        public static JsonObject BuildNpcsAndPets()
        {
            var npcs = new JsonArray();
            var pets = new JsonArray();

            foreach (var ch in Utility.getAllCharacters())
            {
                if (ch == null || ch.currentLocation == null) continue;
                var tile = ch.TilePoint;
                string locName = ch.currentLocation.NameOrUniqueName ?? "";

                if (ch is Pet pet)
                {
                    pets.Add(new JsonObject
                    {
                        ["id"] = "pet:" + pet.Name,
                        ["name"] = pet.Name,
                        ["display"] = pet.displayName ?? pet.Name,
                        ["map"] = locName,
                        ["position"] = new JsonArray(tile.X, tile.Y),
                        ["in_house"] = pet.currentLocation is FarmHouse,
                    });
                    continue;
                }

                if (!ch.IsVillager) continue;

                var scheduleArr = new JsonArray();
                if (ch.Schedule != null)
                {
                    foreach (var kv in ch.Schedule.OrderBy(k => k.Key))
                    {
                        var desc = kv.Value;
                        if (desc == null) continue;
                        scheduleArr.Add(new JsonObject
                        {
                            ["time"] = kv.Key,
                            ["target_map"] = desc.targetLocationName ?? "",
                            ["target_tile"] = new JsonArray(desc.targetTile.X, desc.targetTile.Y),
                            ["end_behavior"] = desc.endOfRouteBehavior ?? "",
                            ["facing"] = desc.facingDirection,
                        });
                    }
                }

                var friendship = new JsonObject();
                try
                {
                    if (Game1.player?.friendshipData != null && Game1.player.friendshipData.TryGetValue(ch.Name, out var fw))
                    {
                        friendship["points"] = fw.Points;
                        friendship["status"] = fw.Status.ToString();
                        friendship["gifts_this_week"] = fw.GiftsThisWeek;
                    }
                }
                catch { }

                npcs.Add(new JsonObject
                {
                    ["id"] = "npc:" + ch.Name,
                    ["name"] = ch.Name,
                    ["display"] = ch.displayName ?? ch.Name,
                    ["map"] = locName,
                    ["position"] = new JsonArray(tile.X, tile.Y),
                    ["schedule"] = scheduleArr,
                    ["friendship"] = friendship,
                });
            }

            return new JsonObject
            {
                ["ok"] = true,
                ["season"] = Game1.currentSeason ?? "",
                ["day"] = Game1.dayOfMonth,
                ["time"] = Game1.timeOfDay,
                ["weekday"] = Game1.Date.DayOfWeek.ToString(),
                ["weather"] = Game1.isRaining ? "rain" : (Game1.isSnowing ? "snow" : "sun"),
                ["festival"] = Game1.isFestival(),
                ["npcs"] = npcs,
                ["pets"] = pets,
            };
        }

        /// <summary>节日 Temp 地图 / 危险矿洞 / 当前矿洞层级 / 姜岛状态。</summary>
        public static JsonObject BuildSpecialMapsStatus()
        {
            var cur = Game1.currentLocation;
            bool isFestival = Game1.isFestival();
            bool isDangerousMine = false;
            try { isDangerousMine = Game1.netWorldState != null && Game1.netWorldState.Value != null && Game1.netWorldState.Value.MinesDifficulty > 0; } catch { }
            int mineLevel = 0;
            if (cur is MineShaft ms) mineLevel = ms.mineLevel;
            bool isSkullCavern = mineLevel >= 121;

            return new JsonObject
            {
                ["ok"] = true,
                ["current_map"] = cur?.NameOrUniqueName ?? "",
                ["is_festival"] = isFestival,
                ["festival_id"] = isFestival ? (Game1.CurrentEvent?.FestivalName ?? "festival") : "",
                ["is_dangerous_mine"] = isDangerousMine,
                ["mine_level"] = mineLevel,
                ["is_skull_cavern"] = isSkullCavern,
                ["is_island"] = false,
                ["has_rusty_key"] = false,
            };
        }

        /// <summary>跨图连通图：每个地点的 warps + 建筑 humanDoor，全部真实坐标。</summary>
        public static JsonObject BuildWorldGraph()
        {
            var nodes = new JsonArray();
            var edges = new JsonArray();

            // includeInteriors=true：1.6 的联机小屋室内（Cabin*）与地窖是独立地点，
            // 不能只扫 Game1.locations，否则多小屋存档的室内不会进连通图。
            Utility.ForEachLocation(loc =>
            {
                if (loc?.Map == null) return true;
                string name = loc.NameOrUniqueName;
                nodes.Add(new JsonObject
                {
                    ["name"] = name,
                    ["type"] = loc.GetType().Name,
                    ["outdoors"] = loc.IsOutdoors,
                    ["width"] = Pathfinder.MapWidth(loc),
                    ["height"] = Pathfinder.MapHeight(loc),
                });

                foreach (var w in loc.warps)
                {
                    edges.Add(new JsonObject
                    {
                        ["from"] = name,
                        ["from_x"] = w.X,
                        ["from_y"] = w.Y,
                        ["to"] = w.TargetName ?? "",
                        ["to_x"] = w.TargetX,
                        ["to_y"] = w.TargetY,
                        ["kind"] = "warp",
                    });
                }

                foreach (var b in loc.buildings)
                {
                    if (b == null) continue;
                    string indoors;
                    try { indoors = b.GetIndoorsName(); } catch { continue; }
                    if (string.IsNullOrWhiteSpace(indoors)) continue;
                    Point door = WorldDump.DoorPoint(b);
                    edges.Add(new JsonObject
                    {
                        ["from"] = name,
                        ["from_x"] = door.X,
                        ["from_y"] = door.Y,
                        ["to"] = indoors,
                        ["to_x"] = -1,
                        ["to_y"] = -1,
                        ["kind"] = "building_door",
                    });
                }
                return true;
            }, true, true);

            return new JsonObject
            {
                ["ok"] = true,
                ["count"] = nodes.Count,
                ["nodes"] = nodes,
                ["edges"] = edges,
            };
        }
    }
}
