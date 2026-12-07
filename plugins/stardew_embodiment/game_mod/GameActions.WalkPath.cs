using System;
using System.Collections.Generic;
using Microsoft.Xna.Framework;

namespace StardewEmbodiment
{
    internal sealed partial class GameActions
    {
        /// <summary>
        /// 执行模型给出的格子序列：模型已经**前置**决定整条路线，
        /// 这里把路线交给 WalkTilesModel 用 PathFindController(Stack) 连续走完。
        /// 中途被真实障碍挡住/出现界面/切图就停在真实位置并返回，交给上层重规划。
        /// 旧版"借用游戏 A* 的 16 格分段"实现已删除：模组内部寻路是硬禁止项。
        /// </summary>
        public IEnumerable<object> WalkPath(IReadOnlyList<Point> tiles, int segment = 16)
        {
            foreach (var s in WalkTilesModel(tiles))
                yield return s;
        }
    }
}
