using System.Collections.Generic;
using StardewValley;
using StardewValley.Locations;

namespace StardewEmbodiment
{
    internal sealed partial class GameActions
    {
        /// <summary>离开矿洞：走到上一层梯子、确认"离开大井"，回到矿洞入口。</summary>
        public IEnumerable<object> LeaveMineNow()
        {
            if (Loc is not MineShaft mine)
            {
                yield return ActionResult.Fail($"当前不在矿洞里（{Loc.NameOrUniqueName}），不用离开");
                yield break;
            }
            if (mine.mineLevel <= 0)
            {
                yield return ActionResult.Fail("当前已经是矿洞入口层");
                yield break;
            }
            var o = new Outcome();
            foreach (var s in LeaveMine(mine, o))
                yield return s;
            if (!o.Ok)
                yield return ActionResult.Fail($"离开矿洞失败：{o.Message}");
            else
                yield return ActionResult.Success($"成功：离开矿洞（原第 {mine.mineLevel} 层），现在在 {Game1.currentLocation.NameOrUniqueName}");
        }
    }
}
