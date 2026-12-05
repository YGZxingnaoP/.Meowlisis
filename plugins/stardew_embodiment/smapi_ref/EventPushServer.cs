// DEPRECATED：早期 WebSocket 8769 参考实现，未编译、未安装。
// 当前真实执行层是 game_mod/StardewEmbodiment（REST 8766），请勿把本文件当运行代码。
using System;
using System.Collections.Concurrent;
using System.Net;
using System.Net.WebSockets;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Xna.Framework;
using StardewModdingAPI;
using StardewModdingAPI.Events;
using StardewValley;
using StardewValley.Menus;

namespace StardewEmbodimentBridge
{
    /// <summary>
    /// SMAPI 无视觉双向事件推送服务端参考实现：
    /// 1. 推送 DayStarted / DayEnding / TimeChanged / Warped / ObjectListChanged / MenuChanged (DialogueBox & ShopMenu) 及跨格防抖。
    /// 2. 收到 Python 指令入队 ConcurrentQueue，由 UpdateTicked 在主线程安全执行，并回推结构化 ActionResult。
    /// </summary>
    public sealed class ModEntry : Mod
    {
        private WebSocket? _client;
        private readonly ConcurrentQueue<string> _mainThreadCmds = new();
        private Point _lastPlayerTile = new(-1, -1);
        private DateTime _lastEntityPushUtc = DateTime.MinValue;

        public override void Entry(IModHelper helper)
        {
            helper.Events.GameLoop.DayStarted += OnDayStarted;
            helper.Events.GameLoop.DayEnding += OnDayEnding;
            helper.Events.GameLoop.TimeChanged += OnTimeChanged;
            helper.Events.GameLoop.UpdateTicked += OnUpdateTicked;
            helper.Events.Display.MenuChanged += OnMenuChanged;
            helper.Events.Player.Warped += OnPlayerWarped;
            helper.Events.World.ObjectListChanged += OnObjectListChanged;
            _ = Task.Run(() => StartLocalWsServerAsync("http://127.0.0.1:8769/ws/"));
        }

        private void OnUpdateTicked(object? sender, UpdateTickedEventArgs e)
        {
            if (!Context.IsWorldReady) return;

            // 1. 在游戏主线程安全消费 Python 下发的底层操作指令
            while (_mainThreadCmds.TryDequeue(out var rawJson))
            {
                HandleCommandOnMainThread(rawJson);
            }

            // 2. 仅在玩家跨整数 Tile 且超过 300ms 节流窗口时推送位置变化
            var curTile = Game1.player.TilePoint;
            if (curTile != _lastPlayerTile && (DateTime.UtcNow - _lastEntityPushUtc).TotalMilliseconds >= 300)
            {
                _lastPlayerTile = curTile;
                _lastEntityPushUtc = DateTime.UtcNow;
                PushEvent(new
                {
                    @event = "PlayerMoved",
                    map = Game1.currentLocation?.Name ?? "Farm",
                    position = new[] { curTile.X, curTile.Y }
                });
            }
        }

        private void OnTimeChanged(object? sender, TimeChangedEventArgs e)
        {
            int hh = e.NewTime / 100;
            int mm = e.NewTime % 100;
            int weekday = Game1.dayOfMonth % 7 == 0 ? 7 : Game1.dayOfMonth % 7;
            PushEvent(new
            {
                @event = "TimeChanged",
                clock = $"{hh:D2}:{mm:D2}",
                weekday,
                energy = (int)Game1.player.Stamina,
                max_energy = Game1.player.MaxStamina,
                health = Game1.player.health,
                max_health = Game1.player.maxHealth
            });
        }

        private void OnMenuChanged(object? sender, MenuChangedEventArgs e)
        {
            if (e.NewMenu is DialogueBox dlg)
            {
                var choices = dlg.responses != null
                    ? System.Linq.Enumerable.Select(dlg.responses, r => r.responseText).ToArray()
                    : Array.Empty<string>();
                PushEvent(new
                {
                    @event = "DialogueOpened",
                    speaker = dlg.characterDialogue?.speaker?.Name ?? "NPC",
                    text = dlg.getCurrentString() ?? "",
                    choices,
                    has_more_pages = dlg.characterDialogue != null && dlg.characterDialogue.dialogues.Count > 1
                });
            }
            else if (e.NewMenu is ShopMenu shop)
            {
                var shopItems = System.Linq.Enumerable.Take(shop.forSale, 20)
                    .Select(it => new { name = it.DisplayName, price = shop.itemPriceAndStock.TryGetValue(it, out var info) ? info.Price : 0 })
                    .ToArray();
                PushEvent(new
                {
                    @event = "MenuOpened",
                    menu_type = "ShopMenu",
                    money = Game1.player.Money,
                    shop_items = shopItems
                });
            }
            else if (e.NewMenu is ItemGrabMenu grab)
            {
                PushEvent(new
                {
                    @event = "MenuOpened",
                    menu_type = grab.shippingBin ? "ShippingMenu" : "ItemGrabMenu",
                    money = Game1.player.Money
                });
            }
        }

        private void HandleCommandOnMainThread(string rawJson)
        {
            // 在主线程解析 {"cmd": "...", "payload": {...}} 执行操作，并回推 ActionResult 闭环校验
            Monitor.Log($"[MainThread] Executing command: {rawJson}", LogLevel.Trace);
            try
            {
                using var doc = JsonDocument.Parse(rawJson);
                var cmd = doc.RootElement.GetProperty("cmd").GetString() ?? "unknown";
                if (cmd == "advance_dialogue" && Game1.activeClickableMenu is DialogueBox dlg)
                {
                    dlg.receiveLeftClick(0, 0);
                }
                else if (cmd == "close_menu" && Game1.activeClickableMenu != null)
                {
                    Game1.activeClickableMenu.exitThisMenu();
                }
                PushEvent(new
                {
                    @event = "ActionResult",
                    cmd,
                    ok = true,
                    energy = (int)Game1.player.Stamina,
                    health = Game1.player.health
                });
            }
            catch (Exception ex)
            {
                PushEvent(new { @event = "ActionResult", cmd = "parse_error", ok = false, error_reason = ex.Message });
            }
        }

        private void OnDayStarted(object? sender, DayStartedEventArgs e)
        {
            int weekday = Game1.dayOfMonth % 7 == 0 ? 7 : Game1.dayOfMonth % 7;
            PushEvent(new
            {
                @event = "DayStarted",
                day_stamp = $"Y{Game1.year}-{Game1.currentSeason}-{Game1.dayOfMonth:D2}",
                weekday,
                weather = Game1.isRaining ? "雨天" : "晴天",
                map = Game1.currentLocation?.Name ?? "Farm"
            });
        }

        private void OnDayEnding(object? sender, DayEndingEventArgs e)
        {
            PushEvent(new
            {
                @event = "DayEnding",
                day_stamp = $"Y{Game1.year}-{Game1.currentSeason}-{Game1.dayOfMonth:D2}",
                money = Game1.player.Money
            });
        }

        private void OnPlayerWarped(object? sender, WarpedEventArgs e)
        {
            PushEvent(new
            {
                @event = "MapChanged",
                map = e.NewLocation.Name,
                width = e.NewLocation.Map.Layers[0].LayerWidth,
                height = e.NewLocation.Map.Layers[0].LayerHeight,
                player = new[] { (int)Game1.player.Tile.X, (int)Game1.player.Tile.Y }
            });
        }

        private void OnObjectListChanged(object? sender, ObjectListChangedEventArgs e)
        {
            PushEvent(new
            {
                @event = "MapDelta",
                map = e.Location.Name,
                added_count = System.Linq.Enumerable.Count(e.Added),
                removed_count = System.Linq.Enumerable.Count(e.Removed)
            });
        }

        private void PushEvent(object payload)
        {
            if (_client == null || _client.State != WebSocketState.Open) return;
            var bytes = Encoding.UTF8.GetBytes(JsonSerializer.Serialize(payload));
            _ = _client.SendAsync(bytes, WebSocketMessageType.Text, true, CancellationToken.None);
        }

        private async Task StartLocalWsServerAsync(string prefix)
        {
            using var listener = new HttpListener();
            listener.Prefixes.Add(prefix);
            listener.Start();
            var buf = new byte[16 * 1024];
            while (true)
            {
                var ctx = await listener.GetContextAsync();
                if (!ctx.Request.IsWebSocketRequest) { ctx.Response.StatusCode = 400; ctx.Response.Close(); continue; }
                var wsCtx = await ctx.AcceptWebSocketAsync(null);
                _client = wsCtx.WebSocket;
                _ = Task.Run(async () =>
                {
                    while (_client.State == WebSocketState.Open)
                    {
                        var res = await _client.ReceiveAsync(buf, CancellationToken.None);
                        if (res.MessageType == WebSocketMessageType.Close) break;
                        _mainThreadCmds.Enqueue(Encoding.UTF8.GetString(buf, 0, res.Count));
                    }
                });
            }
        }
    }
}
