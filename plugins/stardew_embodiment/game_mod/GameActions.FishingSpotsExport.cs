using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json.Nodes;
using Microsoft.Xna.Framework;
using StardewValley;

namespace StardewEmbodiment
{
    /// <summary>
    /// 真实可抛竿岸边导出：复用 GameActions 里同一套 BestCast/Fishable 判定（和 fish 动作完全一致），
    /// 保证"WT 说这里能钓"和"游戏真的能抛竿"永不脱节。
    /// </summary>
    internal sealed partial class GameActions
    {
        public static JsonObject DumpRealFishingSpots(int maxSpotsPerLocation = 24)
        {
            var byLocation = new JsonObject();
            foreach (var loc in Game1.locations)
            {
                if (loc?.Map == null) continue;
                int w = Pathfinder.MapWidth(loc);
                int h = Pathfinder.MapHeight(loc);
                if (!SafeCanFish(loc)) continue;

                var from = new Point(w / 2, h / 2);
                int radius = Math.Max(w, h);
                List<FishingSpot> raw;
                try { raw = FindFishingSpots(loc, from, radius); }
                catch { continue; }
                if (raw == null || raw.Count == 0) continue;

                // 每个站立格只保留最好的朝向；再按落点开阔度降序做 3 格空间抽样
                var byStand = raw
                    .GroupBy(s => s.Stand)
                    .Select(g => g.OrderByDescending(s => s.Clear).First())
                    .OrderByDescending(s => s.Clear)
                    .ToList();

                var picked = new List<FishingSpot>();
                foreach (var s in byStand)
                {
                    if (picked.Any(p => Math.Abs(p.Stand.X - s.Stand.X) + Math.Abs(p.Stand.Y - s.Stand.Y) < 3))
                        continue;
                    picked.Add(s);
                    if (picked.Count >= maxSpotsPerLocation) break;
                }

                var arr = new JsonArray();
                foreach (var s in picked)
                {
                    arr.Add(new JsonObject
                    {
                        ["stand"] = new JsonArray(s.Stand.X, s.Stand.Y),
                        ["dir"] = s.Dir,
                        ["distance"] = s.Distance,
                        ["clear"] = s.Clear,
                    });
                }
                byLocation[loc.NameOrUniqueName] = arr;
            }

            return new JsonObject
            {
                ["ok"] = true,
                ["source"] = "gameactions_bestcast",
                ["season"] = Game1.currentSeason ?? "",
                ["day"] = Game1.dayOfMonth,
                ["year"] = Game1.year,
                ["weather"] = Game1.isRaining ? "rain" : (Game1.isSnowing ? "snow" : "sun"),
                ["locations"] = byLocation,
            };
        }

        private static bool SafeCanFish(GameLocation loc)
        {
            try { return loc.canFishHere(); }
            catch { return false; }
        }
    }
}
