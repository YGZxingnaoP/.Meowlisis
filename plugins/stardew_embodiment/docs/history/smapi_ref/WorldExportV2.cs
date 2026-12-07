// -*- coding: utf-8 -*-
// 供合入 D:\.Meowlisis\plugins\stardew_embodiment\game_mod\WorldExportV2.cs
// 目标：零编造、零单存档写死，从星露谷真实游戏对象导出：
// 1) GET /world/fishing_spots  -> 真实可抛竿站立格、朝向与水域开阔度
// 2) GET /world/npcs_and_pets  -> 全镇 NPC 与宠物实时所在图 + 当天真实 NPC.Schedule
// 3) GET /world/special_maps   -> 节日 Temp 地图与危险矿洞层级状态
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
    internal static class WorldExportV2
    {
        private static readonly Point[] DirVec =
        {
            new(0, -1), // 0 Up
            new(1, 0),  // 1 Right
            new(0, 1),  // 2 Down
            new(-1, 0), // 3 Left
        };

        /// <summary>
        /// 遍历全部真实 GameLocation，导出真实可钓鱼站立岸边格（绝不手工硬编码坐标）。
        /// 需在主线程 (mod.MainThread.Invoke) 中调用。
        /// </summary>
        public static JsonObject BuildAllFishingSpots(int maxSpotsPerLocation = 24)
        {
            var byLocation = new JsonObject();
            foreach (var loc in Game1.locations)
            {
                if (loc?.Map == null) continue;
                int w = loc.Map.Layers[0].LayerWidth;
                int h = loc.Map.Layers[0].LayerHeight;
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

                            // 计算落点离岸开阔度（与游戏真实鱼品质公式一致）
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

                if (spots.Count == 0) continue;

                // 按开阔度降序并做空间网格抽样（步长 3 格），避免相邻重复岸边淹没上下文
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
            }

            return new JsonObject
            {
                ["ok"] = true,
                ["season"] = Game1.currentSeason ?? "",
                ["day"] = Game1.dayOfMonth,
                ["locations"] = byLocation,
            };
        }

        /// <summary>
        /// 导出全图 NPC 与宠物实时所在地图、网格坐标及当日真实 Schedule 候选节点。
        /// 支持“去找到小猫摸摸”和“跨图找 Penny / 找不到回退真实日程地点”。
        /// </summary>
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
                        ["pet_type"] = pet.petType.Value ?? "Cat",
                        ["map"] = locName,
                        ["position"] = new JsonArray(tile.X, tile.Y),
                        ["petted_today"] = pet.lastPetDay.TryGetValue(Game1.player.UniqueMultiplayerID, out int d) && d == Game1.Date.TotalDays,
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
                        });
                    }
                }

                npcs.Add(new JsonObject
                {
                    ["id"] = "npc:" + ch.Name,
                    ["name"] = ch.Name,
                    ["display"] = ch.displayName ?? ch.Name,
                    ["map"] = locName,
                    ["position"] = new JsonArray(tile.X, tile.Y),
                    ["schedule"] = scheduleArr,
                });
            }

            return new JsonObject
            {
                ["ok"] = true,
                ["time"] = Game1.timeOfDay,
                ["weather"] = Game1.isRaining ? "rain" : "sun",
                ["festival"] = Game1.isFestival(),
                ["npcs"] = npcs,
                ["pets"] = pets,
            };
        }

        /// <summary>
        /// 导出当前特殊地图状态（节日 Temp 地图、危险矿洞标志、当前矿洞层级）。
        /// </summary>
        public static JsonObject BuildSpecialMapsStatus()
        {
            var cur = Game1.currentLocation;
            bool isFestival = Game1.isFestival();
            bool isDangerousMine = Game1.netWorldState?.Value?.MinesDifficulty > 0;
            int mineLevel = cur is MineShaft ms ? ms.mineLevel : 0;

            return new JsonObject
            {
                ["ok"] = true,
                ["current_map"] = cur?.NameOrUniqueName ?? "",
                ["is_festival"] = isFestival,
                ["festival_id"] = isFestival ? (Game1.CurrentEvent?.FestivalName ?? "festival") : "",
                ["is_dangerous_mine"] = isDangerousMine,
                ["mine_level"] = mineLevel,
            };
        }
    }
}
