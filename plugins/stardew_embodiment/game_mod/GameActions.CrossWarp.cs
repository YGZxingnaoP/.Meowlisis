using System;
using System.Collections.Generic;
using System.Linq;
using Microsoft.Xna.Framework;
using StardewModdingAPI;
using StardewValley;

namespace StardewEmbodiment
{
    internal sealed partial class GameActions
    {
        /// <summary>
        /// 触发当前地图 (x,y) 这个真实入口换图。
        ///
        /// 【为什么换图必须走游戏自己的入口，而不是手工 warpFarmer】
        /// 1.6 的 `Game1.currentLocation` 只在 `Game1.onFadeToBlackComplete()` 里、且
        /// `!locationRequest.IsRequestFor(Game1.currentLocation)` 时才被赋值；如果手工构造
        /// `new LocationRequest(当前地图名, false, 目标地图)`，请求名和当前地图同名，
        /// 游戏会走“同地图传送”快路径：只挪玩家坐标、`resetForPlayerEntry()`，
        /// **不给 Game1.currentLocation 赋值**，但单机尾段仍会执行
        /// `Game1.player.currentLocation = locationRequest.Location` —— 于是出现
        /// “player.location=目标图、渲染地图=旧图”的错位。这正是旧版手工 warp 的病根。
        ///
        /// 现在的做法和玩家自己踩入口完全等价：
        /// - 地图 warps 表里的格子：`Farmer.warpFarmer(Warp)`。
        ///   （`Farmer.MovePositionImpl` 走到 Warp 格时调的就是它 → `Game1.warpFarmer(名字, x, y, flip)`）
        /// - TouchAction Warp 格：`GameLocation.performTouchAction("Warp 地图 x y", 玩家格)`。
        ///   （IL 证实它解析 action[1]=地图名、action[2..3]=目标格，然后同样调 `Game1.warpFarmer`）
        /// 这样 locationRequest / isWarping / fade / viewport / resetForPlayerEntry 全部由游戏收尾。
        ///
        /// x/y 是地图边缘的负坐标也合法（例如 Town 西边 (-1,53)→BusStop、Farm 北边 (40,-1)→Backwoods），
        /// 所以“只自愈”用单独的 healOnly 参数，不能拿坐标正负当哨兵。
        /// </summary>
        public IEnumerable<object> CrossWarp(int x, int y, string target = null, int targetX = -1, int targetY = -1, bool healOnly = false)
        {
            var loc = Loc;
            if (loc == null)
            {
                yield return ActionResult.Fail("不在任何地图");
                yield break;
            }
            if (Player == null)
            {
                yield return ActionResult.Fail("玩家对象不存在");
                yield break;
            }

            // 0) 上一次切图（淡入淡出 / locationRequest）必须彻底收尾，否则新请求会覆盖旧的，留下半截状态。
            for (int i = 0; i < 900 && SceneBusy(); i++)
                yield return null;
            if (SceneBusy())
            {
                yield return ActionResult.Fail("正在切换场景（isWarping/fade/locationRequest 未清），等它结束再触发入口");
                yield break;
            }
            loc = Loc;

            // 1) 场景错位自愈：玩家地图和渲染地图不是同一张时，先让渲染跟着玩家走。
            string healNote = "";
            var playerLoc = Player.currentLocation;
            if (playerLoc == null)
            {
                Player.currentLocation = loc;
                healNote = "；玩家地图引用为空，已指向渲染地图 " + loc.NameOrUniqueName;
            }
            else if (!ReferenceEquals(playerLoc, loc))
            {
                var heal = new Outcome();
                foreach (var s in ForceConsistentScene(playerLoc, Player.TilePoint, heal))
                    yield return s;
                if (!heal.Ok)
                {
                    yield return ActionResult.Fail("场景错位自愈失败：" + heal.Message);
                    yield break;
                }
                healNote = "；" + heal.Message;
                loc = Loc;
            }

            // 只做自愈（Python 侧检测到 player.location != render_location 时用）
            if (healOnly)
            {
                yield return ActionResult.Success(
                    healNote.Length > 0
                        ? healNote.TrimStart('；')
                        : $"场景一致（{loc.NameOrUniqueName}），无需自愈");
                yield break;
            }

            if (Game1.eventUp)
            {
                yield return ActionResult.Fail("正在播放剧情/节日事件，不能换图");
                yield break;
            }
            if (Game1.activeClickableMenu != null)
            {
                yield return ActionResult.Fail("有界面打开了（" + Game1.activeClickableMenu.GetType().Name + "），请先关闭");
                yield break;
            }

            // 2) 解析 (x,y) 的真实入口定义，并触发。
            string expected = null;
            Warp warp = null;
            try { warp = loc.warps?.FirstOrDefault(w => w.X == x && w.Y == y); }
            catch { warp = null; }

            if (warp != null)
            {
                string toName = warp.TargetName;
                if (string.IsNullOrWhiteSpace(toName))
                {
                    yield return ActionResult.Fail($"({x},{y}) 的 Warp 没有目标地图名");
                    yield break;
                }
                if (warp.npcOnly.Value)
                {
                    yield return ActionResult.Fail($"({x},{y}) 是 NPC 专用入口，玩家走不了");
                    yield break;
                }
                if (!string.IsNullOrWhiteSpace(target)
                    && !toName.Equals(target.Trim(), StringComparison.OrdinalIgnoreCase))
                {
                    // 不静默走错图：世界数据过期时宁可报错
                    yield return ActionResult.Fail(
                        $"入口 ({x},{y}) 实际通往 {toName}，不是请求的 {target}（世界数据可能过期）");
                    yield break;
                }
                if (Game1.getLocationFromName(toName) == null)
                {
                    yield return ActionResult.Fail($"目标地图 {toName} 未加载");
                    yield break;
                }
                expected = toName;
                // 和玩家自己踩上 Warp 格同一条调用路径
                Player.warpFarmer(warp);
            }
            else
            {
                // TouchAction Warp 的真实格式是 "Warp <地图> <x> <y> [需要的邮件]"，不是 "Warp x y 地图 …"。
                string touch = loc.doesTileHaveProperty(x, y, "TouchAction", "Back");
                string action = null;
                if (!string.IsNullOrWhiteSpace(touch)
                    && touch.TrimStart().StartsWith("Warp ", StringComparison.OrdinalIgnoreCase))
                {
                    action = touch.Trim();
                }
                else if (!string.IsNullOrWhiteSpace(target) && targetX >= 0 && targetY >= 0)
                {
                    action = $"Warp {target.Trim()} {targetX} {targetY}";
                }
                if (action == null)
                {
                    // 建筑门（农舍/商店/鸡舍…）：不在 warps 表、也常常没有 TouchAction，
                    // 直接走 checkAction（和玩家对着门按交互键等价），失败再试正下方一格。
                    if (!string.IsNullOrWhiteSpace(target))
                    {
                        string doorErr = null;
                        for (int attempt = 0; attempt < 2; attempt++)
                        {
                            int dx = attempt == 0 ? x : x;
                            int dy = attempt == 0 ? y : y + 1;
                            try
                            {
                                Player.Halt();
                                loc.checkAction(new xTile.Dimensions.Location(dx, dy), Game1.viewport, Player);
                            }
                            catch (Exception ex) { doorErr = ex.Message; }
                            for (int i = 0; i < 600; i++)
                            {
                                if (!SceneBusy() && !ReferenceEquals(Game1.currentLocation, loc)) break;
                                yield return null;
                            }
                            var inside0 = Game1.currentLocation;
                            if (inside0 != null && !ReferenceEquals(inside0, loc))
                            {
                                for (int i = 0; i < 12; i++) yield return null;
                                yield return ActionResult.Success($"已从建筑门 ({dx},{dy}) 进入 {inside0.Name}");
                                yield break;
                            }
                        }
                        yield return ActionResult.Fail(
                            $"建筑门 ({x},{y}) 没能进入 {target}" + (doorErr != null ? $"（{doorErr}）" : ""));
                        yield break;
                    }
                    yield return ActionResult.Fail($"({x},{y}) 不是 Warp 入口：地图 warps 表没有，tile 上也没有 TouchAction Warp");
                    yield break;
                }
                var parts = action.Split(new[] { ' ' }, StringSplitOptions.RemoveEmptyEntries);
                expected = parts.Length >= 2 ? parts[1] : target;
                if (expected != null && Game1.getLocationFromName(expected) == null)
                {
                    yield return ActionResult.Fail($"目标地图 {expected} 未加载");
                    yield break;
                }
                // 和玩家踩上 TouchAction Warp 格同一条调用路径
                loc.performTouchAction(action, new Vector2(x, y));
            }

            // 3) 等游戏把 locationRequest/fade/isWarping 全部收尾，并且渲染地图真的换了。
            for (int i = 0; i < 1800; i++)
            {
                if (!SceneBusy() && !ReferenceEquals(Game1.currentLocation, loc))
                    break;
                yield return null;
            }
            foreach (var s in WaitTicks(8))
                yield return s;

            var now = Game1.currentLocation;
            if (now == null)
            {
                yield return ActionResult.Fail("换图后 Game1.currentLocation 为空");
                yield break;
            }
            if (expected != null && !SameLocation(now, expected))
            {
                yield return ActionResult.Fail(
                    $"渲染地图没有切到 {expected}：当前 {now.NameOrUniqueName}"
                    + $"（isWarping={Game1.isWarping}, fade={Game1.fadeToBlack}, request={Game1.locationRequest != null}）");
                yield break;
            }

            // 4) 玩家地图引用必须和渲染地图一致（这一步专门防旧版那种“人换了、图没换”的脏状态）。
            if (!ReferenceEquals(Player.currentLocation, now))
            {
                var fix = new Outcome();
                foreach (var s in ForceConsistentScene(now, Player.TilePoint, fix))
                    yield return s;
                if (!fix.Ok)
                {
                    yield return ActionResult.Fail(
                        "换图后场景仍不一致：" + fix.Message
                        + "。请重新读档或再触发一次入口");
                    yield break;
                }
                healNote += "；" + fix.Message;
            }

            // 5) 落点若不是可站格（旧脏状态可能把坐标留在图外），就近挪回可站格，
            //    否则下一步 MoveDecision 会从图外开始算，直接判 unreachable。
            var me = Player.TilePoint;
            if (!now.isTileOnMap(me.X, me.Y) || !Pathfinder.IsPassableIgnoringCharacters(now, me.X, me.Y))
            {
                var stands = Pathfinder.NearestStandTiles(now, me, 12);
                if (stands.Count > 0)
                {
                    var stand = stands[0];
                    Player.Position = new Vector2(stand.X * 64, stand.Y * 64);
                    Player.Halt();
                    me = stand;
                    healNote += $"；落点 ({Player.TilePoint.X},{Player.TilePoint.Y}) 不可站，已校正到 ({stand.X},{stand.Y})";
                }
            }

            yield return ActionResult.Success(
                $"已通过真实入口 ({x},{y}) 进入 {now.NameOrUniqueName}"
                + $"（渲染={now.NameOrUniqueName}，玩家={Player.currentLocation?.NameOrUniqueName}，落点=({me.X},{me.Y})）"
                + healNote);
        }

        /// <summary>淡入淡出 / 跨图请求 / 场景切换是否还在进行。</summary>
        private static bool SceneBusy()
            => Game1.isWarping || Game1.fadeToBlack || Game1.globalFade || Game1.locationRequest != null;

        private static bool SameLocation(GameLocation loc, string name)
            => loc != null && name != null
               && (loc.NameOrUniqueName.Equals(name, StringComparison.OrdinalIgnoreCase)
                   || loc.Name.Equals(name, StringComparison.OrdinalIgnoreCase));

        /// <summary>
        /// 把“玩家地图”和“渲染地图”强行对齐到 want：用字符串重载 `Game1.warpFarmer(名字,x,y,facing)`，
        /// 它会自己 `getLocationRequest(名字)`（请求名=目标名），因此不会踩中“同地图传送”快路径，
        /// 会在 onFadeToBlackComplete 里同时设置 Game1.currentLocation 和 player.currentLocation。
        /// </summary>
        private static IEnumerable<object> ForceConsistentScene(GameLocation want, Point tile, Outcome o)
        {
            if (want == null)
            {
                o.Fail("目标地图为空");
                yield break;
            }
            if (ReferenceEquals(Game1.currentLocation, want))
            {
                // 渲染已经对了，只差玩家引用：游戏 onFadeToBlackComplete 的单机尾段也是这一句赋值。
                Player.currentLocation = want;
                o.Succeed($"渲染地图 {want.NameOrUniqueName} 已正确，玩家地图引用已对齐");
                yield break;
            }

            // 落点必须在 want 这张图上；旧脏状态会把坐标留在别的图（例如 Farm 的 (64,15) 留在 12x12 的农舍里）。
            if (!want.isTileOnMap(tile.X, tile.Y) || !Pathfinder.IsPassableIgnoringCharacters(want, tile.X, tile.Y))
            {
                var stands = Pathfinder.NearestStandTiles(want, tile, 12);
                if (stands.Count > 0)
                    tile = stands[0];
            }
            string before = Game1.currentLocation?.NameOrUniqueName ?? "(null)";
            try
            {
                Game1.warpFarmer(want.NameOrUniqueName, tile.X, tile.Y, Player.FacingDirection);
            }
            catch (Exception ex)
            {
                o.Fail("重新触发换图失败：" + ex.Message);
                yield break;
            }
            for (int i = 0; i < 1800 && SceneBusy(); i++)
                yield return null;
            foreach (var s in WaitTicks(8))
                yield return s;
            if (!ReferenceEquals(Game1.currentLocation, want) || !ReferenceEquals(Player.currentLocation, want))
            {
                o.Fail($"仍不一致（玩家={Player.currentLocation?.NameOrUniqueName}"
                       + $"，渲染={Game1.currentLocation?.NameOrUniqueName}，期望={want.NameOrUniqueName}）");
                yield break;
            }
            o.Succeed($"场景错位已自愈（渲染 {before} → {want.NameOrUniqueName}，落点 ({tile.X},{tile.Y})）");
        }
    }
}
