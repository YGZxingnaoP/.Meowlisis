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

namespace StardewEmbodimentBridge
{
    /// <summary>
    /// SMAPI 无视觉双向事件推送服务端参考实现：
    /// 1. 仅在 DayStarted / Warped / ObjectListChanged / 跨整数格且超过节流间隔时主动推送 JSON（彻底避免轮询与事件风暴）。
    /// 2. 收到 Python 下发的底层命令后入队 ConcurrentQueue，由 UpdateTicked 在游戏主线程安全执行，避免跨线程崩溃。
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
            helper.Events.GameLoop.UpdateTicked += OnUpdateTicked;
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

        private void HandleCommandOnMainThread(string rawJson)
        {
            // 在此处解析 {"cmd": "...", "payload": {...}} 并调用安全的 SMAPI/Game1 输入或工具执行逻辑
            Monitor.Log($"[MainThread] Executing command: {rawJson}", LogLevel.Trace);
        }

        private void OnDayStarted(object? sender, DayStartedEventArgs e)
        {
            PushEvent(new
            {
                @event = "DayStarted",
                day_stamp = $"Y{Game1.year}-{Game1.currentSeason}-{Game1.dayOfMonth:D2}",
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
