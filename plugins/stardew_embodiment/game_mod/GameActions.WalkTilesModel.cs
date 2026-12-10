using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Linq;
using Microsoft.Xna.Framework;
using StardewModdingAPI;
using StardewValley;
using StardewValley.Pathfinding;

namespace StardewEmbodiment
{
    internal sealed partial class GameActions
    {
        /// <summary>
        /// 【模型驱动 · 引擎执行】严格按模型给的格子序列走。
        ///
        /// 用 `PathFindController(Stack&lt;Point&gt;, loc, Player, end)` 这个构造器：
        /// 它**只接收现成路径、绝不调用 findPath/A***，然后由引擎每帧
        /// `moveCharacter → MovePosition` 推进（原生走路动画、碰撞、贴墙滑行、Warp）。
        /// 路线 100% 来自模型；不使用任何寻路。
        /// </summary>
        public IEnumerable<object> WalkTilesModel(IReadOnlyList<Point> tiles)
        {
            if (tiles == null || tiles.Count == 0)
            {
                yield return ActionResult.Fail("缺少 tiles");
                yield break;
            }
            if (Blocked(out string why))
            {
                yield return ActionResult.Fail(why);
                yield break;
            }
            if (Player.UsingTool || (Player.CurrentTool is StardewValley.Tools.FishingRod fr && (fr.isFishing || fr.inUse())))
            {
                CleanupToolLock();
                foreach (var s in WaitTicks(4))
                    yield return s;
                if (Player.UsingTool || !Player.CanMove)
                {
                    yield return ActionResult.Fail("角色仍在工具/钓鱼状态，拒绝移动");
                    yield break;
                }
            }
            var loc = Loc;
            if (Player.isInBed.Value)
            {
                Player.isInBed.Value = false;
                var stands = Pathfinder.AdjacentStandTiles(loc, Player.TilePoint);
                if (stands.Count > 0)
                    Player.Position = new Vector2(stands[0].X * 64, stands[0].Y * 64);
                Player.Halt();
                foreach (var s in WaitTicks(8))
                    yield return s;
            }
            // 残留 controller 会让 Update 走 controller 分支，先清掉
            if (Player.controller != null)
                Player.controller = null;

            // 校验连续前缀：四邻相接 + 可通行。
            // **门/连接点当终点**：不让 controller 穿门（穿门会触发游戏内部切图，
            // 而 controller 被我们打断后渲染地图会停在旧图），由上层 cross_warp 显式触发。
            var prev = Player.TilePoint;
            var path = new List<Point>();
            bool stoppedAtPortal = false;
            foreach (var p in tiles)
            {
                if (path.Count >= 240) break;
                // 第一格可能正是"当前站着的格"（模型规划起点包含起点），跳过而不是判死
                if (p.X == prev.X && p.Y == prev.Y)
                {
                    continue;
                }
                if (Math.Abs(p.X - prev.X) + Math.Abs(p.Y - prev.Y) != 1) break;
                if (!loc.isTileOnMap(p.X, p.Y)) break;
                bool door = false, touchWarp = false;
                try
                {
                    door = Pathfinder.ClosedDoor(loc, p) != null;
                    touchWarp = Pathfinder.IsTouchWarp(loc, p.X, p.Y);
                }
                catch { }
                if (door || touchWarp)
                {
                    stoppedAtPortal = true;
                    break;
                }
                if (!Pathfinder.IsPassableIgnoringCharacters(loc, p.X, p.Y)) break;
                path.Add(p);
                prev = p;
            }
            if (path.Count == 0)
            {
                if (stoppedAtPortal)
                {
                    // 已经站在门口：交给上层 cross_warp
                    yield return ActionResult.Success("已到入口前，等待换图");
                    yield break;
                }
                yield return ActionResult.Fail($"第一格 ({tiles[0].X},{tiles[0].Y}) 不可走");
                yield break;
            }

            var sw = Stopwatch.StartNew();
            var marks = new List<string>();
            // Stack：Peek() = 下一格（构造器要求倒序压栈）
            var stack = new Stack<Point>();
            for (int i = path.Count - 1; i >= 0; i--)
                stack.Push(path[i]);
            PathFindController controller = null;
            string ctrlError = null;
            try
            {
                controller = new PathFindController(stack, loc, Player, path[path.Count - 1]);
                controller.finalFacingDirection = -1;
            }
            catch (Exception ex)
            {
                ctrlError = ex.Message;
            }
            if (controller == null)
            {
                yield return ActionResult.Fail("创建逐格控制器失败：" + (ctrlError ?? "未知"));
                yield break;
            }
            Player.controller = controller;
            var lastPos = Player.Position;
            int guard = 0;
            int maxTicks = 120 + 90 * path.Count;
            try
            {
                while (Player.controller != null && guard++ < maxTicks)
                {
                    if (Game1.activeClickableMenu != null) break;
                    if (Game1.currentLocation != loc) break;
                    // 卡住判定：连续 4 帧零位移
                    if (guard % 4 == 0)
                    {
                        if ((Player.Position - lastPos).Length() < 0.01f)
                        {
                            if (Player.TilePoint != path[path.Count - 1])
                            {
                                // 等一等再判（推 NPC/被冻住）
                                for (int w = 0; w < 4; w++) yield return null;
                                if ((Player.Position - lastPos).Length() < 0.01f)
                                {
                                    Player.controller = null;
                                    Player.Halt();
                                    yield return ActionResult.Fail($"只走到 ({Player.TilePoint.X},{Player.TilePoint.Y})，卡在 ({path[path.Count - 1].X},{path[path.Count - 1].Y}) 前");
                                    yield break;
                                }
                            }
                        }
                        lastPos = Player.Position;
                    }
                    yield return null;
                    if (Player.TilePoint.X % 8 == 0 && marks.Count < 40)
                        marks.Add($"{sw.Elapsed.TotalSeconds:F2}s@{Player.TilePoint.X},{Player.TilePoint.Y}");
                }
            }
            finally
            {
                // 被掉血/怪物逼近/取消强行 Dispose 时也必须撤掉逐格控制器并停住，
                // 否则角色会顶着受伤继续把剩余路径走完（往怪堆里撞）。
                if (Player != null)
                {
                    if (Player.controller == controller)
                        Player.controller = null;
                    Player.Halt();
                }
            }
            var me = Player.TilePoint;
            var end = path[path.Count - 1];
            // 收尾到格心，避免停在格边界
            if (me.X == end.X && me.Y == end.Y)
            {
                var center = new Vector2(end.X * 64, end.Y * 64);
                if ((Player.Position - center).Length() > 1f) Player.Position = center;
                yield return ActionResult.Success($"模型逐格走到 ({me.X},{me.Y})，{path.Count} 格，总耗时 {sw.Elapsed.TotalSeconds:F2}s");
                yield break;
            }
            if (Game1.currentLocation != loc)
            {
                yield return ActionResult.Success($"模型走到 ({me.X},{me.Y})（场景切换）");
                yield break;
            }
            yield return ActionResult.Fail($"只走到 ({me.X},{me.Y})，目标 ({end.X},{end.Y})");
        }
    }
}
