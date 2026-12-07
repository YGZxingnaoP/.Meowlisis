using System;
using System.Collections.Generic;
using System.Linq;
using System.Text;
using StardewValley;

namespace StardewEmbodiment
{
    internal sealed partial class GameActions
    {
        /// <summary>
        /// 只读查询：返回玩家附近真实可钓的站位（站得住、面朝水、落点离岸距离）。
        /// 不做任何移动——移动交给 MoveDecision 的 walk_path；结果以紧凑 JSON 放在消息里。
        /// </summary>
        public IEnumerable<object> FishingSpots(int radius)
        {
            if (Blocked(out string why))
            {
                yield return ActionResult.Fail(why);
                yield break;
            }
            var loc = Loc;
            if (!loc.canFishHere())
            {
                yield return ActionResult.Fail("这里不能钓鱼");
                yield break;
            }
            radius = Math.Clamp(radius <= 0 ? 30 : radius, 4, 60);
            var spots = FindFishingSpots(loc, Player.TilePoint, radius);
            var rows = spots
                .OrderByDescending(s => s.Clear)
                .ThenBy(s => ShoreGap(loc, s))
                .ThenBy(s => Math.Abs(s.Stand.X - Player.TilePoint.X) + Math.Abs(s.Stand.Y - Player.TilePoint.Y))
                .Take(24)
                .ToList();
            if (rows.Count == 0)
            {
                yield return ActionResult.Fail("附近没有可钓的岸边");
                yield break;
            }
            var sb = new StringBuilder("[");
            for (int i = 0; i < rows.Count; i++)
            {
                var s = rows[i];
                if (i > 0)
                {
                    sb.Append(',');
                }
                sb.Append("{\"x\":").Append(s.Stand.X)
                  .Append(",\"y\":").Append(s.Stand.Y)
                  .Append(",\"dir\":").Append(s.Dir)
                  .Append(",\"clear\":").Append(s.Clear)
                  .Append(",\"gap\":").Append(ShoreGap(loc, s))
                  .Append('}');
            }
            sb.Append(']');
            yield return ActionResult.Success("附近可钓站位 " + sb);
        }
    }
}
