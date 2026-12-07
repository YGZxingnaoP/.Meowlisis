using System;
using System.Collections.Generic;
using StardewValley;
using StardewValley.Menus;

namespace StardewEmbodiment
{
    internal sealed partial class GameActions
    {
        /// <summary>硬兜底：强关任何卡住的界面/对话框（不挑类型）。</summary>
        public IEnumerable<object> ForceClearUi()
        {
            string before = Game1.activeClickableMenu?.GetType().Name ?? "无界面";
            string error = null;
            try
            {
                Game1.activeClickableMenu = null;
                Game1.dialogueUp = false;
                Game1.player?.Halt();
                if (Game1.player != null)
                {
                    Game1.player.CanMove = true;
                    Game1.player.controller = null;
                }
            }
            catch (Exception ex)
            {
                error = ex.Message;
            }
            if (error != null)
            {
                yield return ActionResult.Fail($"强关界面失败：{error}");
                yield break;
            }
            yield return ActionResult.Success($"已强制清除界面（原界面：{before}）");
        }
    }
}
