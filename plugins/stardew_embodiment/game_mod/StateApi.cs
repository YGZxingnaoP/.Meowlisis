using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Net;
using System.Text;
using System.Text.Json.Nodes;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Xna.Framework;
using StardewValley;
using StardewValley.Characters;
using StardewValley.Locations;
using StardewValley.Menus;

namespace StardewEmbodiment
{
    /// <summary>
    /// 给 Python 插件用的轻量 REST 面：GET /state 读状态、POST /command 执行工具、GET /ping。
    /// 只监听 127.0.0.1。状态查询不算“客户端在玩”，不会冻结游戏时间；
    /// 动作执行和 MCP 的 tools/call 走同一条 Tools.Execute 路径。
    /// </summary>
    internal sealed class StateApi
    {
        private readonly ModEntry mod;
        private readonly HttpListener listener = new();
        private System.Threading.CancellationTokenSource cts;
        private long lastActionTicks;
        private readonly ConcurrentQueue<JsonObject> events = new();
        private long eventSeq;

        /// <summary>把真实动作结果/日结束等事件排队给 Python 插件。只存摘要，不存整张地图。</summary>
        public void PushEvent(string type, JsonObject data)
        {
            var item = new JsonObject
            {
                ["seq"] = Interlocked.Increment(ref eventSeq),
                ["event"] = type,
                ["data"] = data ?? new JsonObject(),
            };
            events.Enqueue(item);
            while (events.Count > 200)
                events.TryDequeue(out _);
        }

        public int Port { get; }

        public StateApi(ModEntry mod, int port)
        {
            this.mod = mod;
            Port = port;
        }

        public bool IsActive(int idleSeconds)
        {
            long last = Interlocked.Read(ref lastActionTicks);
            return last > 0 && DateTime.UtcNow.Ticks - last < TimeSpan.FromSeconds(Math.Max(10, idleSeconds)).Ticks;
        }

        public void Start()
        {
            listener.Prefixes.Add($"http://127.0.0.1:{Port}/");
            listener.Start();
            cts = new System.Threading.CancellationTokenSource();
            Task.Run(() => AcceptLoop(cts.Token));
        }

        public void Dispose()
        {
            try { cts?.Cancel(); } catch { }
            try { listener.Close(); } catch { }
        }

        private async Task AcceptLoop(System.Threading.CancellationToken ct)
        {
            while (!ct.IsCancellationRequested)
            {
                HttpListenerContext ctx;
                try
                {
                    ctx = await listener.GetContextAsync().ConfigureAwait(false);
                }
                catch
                {
                    if (ct.IsCancellationRequested || !listener.IsListening)
                        return;
                    continue;
                }
                _ = Task.Run(() => Handle(ctx));
            }
        }

        private async Task Handle(HttpListenerContext ctx)
        {
            var req = ctx.Request;
            var resp = ctx.Response;
            try
            {
                string path = (req.Url?.AbsolutePath ?? "/").TrimEnd('/');
                if (path.Length == 0) path = "/";

                if (path == "/ping")
                {
                    await Json(resp, 200, new JsonObject
                    {
                        ["ok"] = true,
                        ["mod"] = "StardewEmbodiment",
                        ["version"] = "1.0.0",
                        ["mcp"] = mod.Mcp != null,
                        ["save"] = SaveName(),
                    });
                    return;
                }

                if (path == "/events")
                {
                    var arr = new JsonArray();
                    while (events.TryDequeue(out var item))
                        arr.Add(item);
                    await Json(resp, 200, new JsonObject { ["ok"] = true, ["items"] = arr, ["seq"] = Interlocked.Read(ref eventSeq) });
                    return;
                }

                if (path == "/diag/title")
                {
                    await Json(resp, 200, new JsonObject
                    {
                        ["ok"] = true,
                        ["title"] = TitleLoader.Status(),
                        ["paused"] = Game1.paused,
                    });
                    return;
                }

                if (path == "/diag/player")
                {
                    JsonObject diag = null;
                    try
                    {
                        await mod.MainThread.Invoke(() =>
                        {
                            var me = Game1.player;
                            if (me == null)
                                return 0;
                            var bb = me.GetBoundingBox();
                            int x = me.TilePoint.X, y = me.TilePoint.Y;
                            int top = me.Sprite != null ? me.Sprite.getHeight() - 32 : 0;
                            var loc = me.currentLocation;
                            var dirs = new JsonObject();
                            int[,] dd = { { 0, -1 }, { 1, 0 }, { 0, 1 }, { -1, 0 } };
                            for (int i = 0; i < 4; i++)
                            {
                                int nx = x + dd[i, 0], ny = y + dd[i, 1];
                                bool pathPass = Pathfinder.IsPassableIgnoringCharacters(loc, nx, ny);
                                bool hardCollide = false;
                                try
                                {
                                    var r = new Rectangle(nx * 64 + 8, ny * 64 + top, 48, 32);
                                    hardCollide = loc.isCollidingPosition(r, Game1.viewport, true, 0, false, me,
                                        pathfinding: false, projectile: false,
                                        ignoreCharacterRequirement: false, skipCollisionEffects: true);
                                }
                                catch { }
                                dirs[i.ToString()] = new JsonObject
                                {
                                    ["tile"] = new JsonArray(nx, ny),
                                    ["path_pass"] = pathPass,
                                    ["hard_collide"] = hardCollide,
                                };
                            }
                            diag = new JsonObject
                            {
                                ["tile"] = new JsonArray(x, y),
                                ["position"] = new JsonArray(me.Position.X, me.Position.Y),
                                ["bounding_box"] = new JsonArray(bb.Left, bb.Top, bb.Width, bb.Height),
                                ["bb_minus_position"] = new JsonArray(bb.Left - me.Position.X, bb.Top - me.Position.Y),
                                ["assumed_top"] = top,
                                ["is_in_bed"] = me.isInBed.Value,
                                ["can_move"] = me.CanMove,
                                ["controller"] = me.controller?.GetType().Name ?? "",
                                ["using_tool"] = me.UsingTool,
                                ["pause_anim"] = me.FarmerSprite?.PauseForSingleAnimation ?? false,
                                ["movement_dirs"] = me.movementDirections?.Count ?? 0,
                                ["speed"] = me.Speed,
                                ["game_paused"] = Game1.paused,
                                ["event_up"] = Game1.eventUp,
                                ["dirs"] = dirs,
                                ["location"] = me.currentLocation?.NameOrUniqueName ?? "",
                                ["map_size"] = new JsonArray(
                                    me.currentLocation?.Map?.Layers[0].LayerWidth ?? 0,
                                    me.currentLocation?.Map?.Layers[0].LayerHeight ?? 0),
                            };
                            return 0;
                        }).ConfigureAwait(false);
                    }
                    catch (Exception ex)
                    {
                        await Json(resp, 500, new JsonObject { ["ok"] = false, ["reason"] = ex.Message });
                        return;
                    }
                    await Json(resp, 200, new JsonObject { ["ok"] = diag != null, ["diag"] = diag ?? new JsonObject() });
                    return;
                }

                if (path == "/screenshot")
                {
                    int before = mod.ScreenshotDone;
                    mod.RequestScreenshot();
                    for (int i = 0; i < 240; i++)
                    {
                        await Task.Delay(16).ConfigureAwait(false);
                        if (mod.ScreenshotDone != before)
                            break;
                    }
                    bool ok = mod.ScreenshotDone != before && string.IsNullOrEmpty(mod.LastScreenshotError);
                    await Json(resp, 200, new JsonObject
                    {
                        ["ok"] = ok,
                        ["path"] = mod.LastScreenshotPath ?? "",
                        ["reason"] = mod.LastScreenshotError ?? "",
                    });
                    return;
                }

                if (path == "/saves")
                {
                    await Json(resp, 200, new JsonObject
                    {
                        ["ok"] = true,
                        ["items"] = new JsonArray(TitleLoader.Saves().Select(s => (JsonNode)JsonValue.Create(s)).ToArray()),
                    });
                    return;
                }

                if (path == "/load" && req.HttpMethod == "POST")
                {
                    string body;
                    using (var rd = new StreamReader(req.InputStream, Encoding.UTF8))
                        body = await rd.ReadToEndAsync();
                    string save = "";
                    try
                    {
                        var payload = JsonNode.Parse(string.IsNullOrWhiteSpace(body) ? "{}" : body) as JsonObject;
                        save = payload?["save"]?.GetValue<string>() ?? "";
                    }
                    catch { }
                    string message = TitleLoader.Begin(save);
                    await Json(resp, 200, new JsonObject { ["ok"] = true, ["message"] = message ?? "" });
                    return;
                }

                if (path == "/farmmap")
                {
                    if (!StardewModdingAPI.Context.IsWorldReady)
                    {
                        await Json(resp, 200, new JsonObject { ["ok"] = false, ["reason"] = "游戏还没进存档" });
                        return;
                    }
                    JsonObject map = null;
                    try
                    {
                        await mod.MainThread.Invoke(() => { map = BuildFarmMap(); return 0; }).ConfigureAwait(false);
                    }
                    catch (Exception ex)
                    {
                        await Json(resp, 500, new JsonObject { ["ok"] = false, ["reason"] = ex.Message });
                        return;
                    }
                    await Json(resp, 200, map ?? new JsonObject { ["ok"] = false });
                    return;
                }

                if (path == "/world/locations")
                {
                    JsonArray list = null;
                    try
                    {
                        await mod.MainThread.Invoke(() => { list = WorldDump.BuildLocationList(); return 0; }).ConfigureAwait(false);
                    }
                    catch (Exception ex)
                    {
                        await Json(resp, 500, new JsonObject { ["ok"] = false, ["reason"] = ex.Message });
                        return;
                    }
                    await Json(resp, 200, new JsonObject { ["ok"] = true, ["items"] = list ?? new JsonArray() });
                    return;
                }

                if (path == "/world/location")
                {
                    string name = req.QueryString["name"] ?? "";
                    bool withPass = (req.QueryString["passability"] ?? "1") != "0";
                    JsonObject dump = null;
                    try
                    {
                        await mod.MainThread.Invoke(() =>
                        {
                            GameLocation loc = ResolveLocationExact(name);
                            if (loc != null)
                                dump = WorldDump.BuildLocation(loc, withPass);
                            return 0;
                        }).ConfigureAwait(false);
                    }
                    catch (Exception ex)
                    {
                        await Json(resp, 500, new JsonObject { ["ok"] = false, ["reason"] = ex.Message });
                        return;
                    }
                    if (dump == null)
                    {
                        await Json(resp, 404, new JsonObject { ["ok"] = false, ["reason"] = "location not found: " + name });
                        return;
                    }
                    await Json(resp, 200, new JsonObject { ["ok"] = true, ["location"] = dump });
                    return;
                }

                if (path == "/world/time" && req.HttpMethod == "POST")
                {
                    // 仅用于采样：把游戏时钟直接拨到某个时刻（不用真的等/睡过去）
                    var payload = await ReadBody(req).ConfigureAwait(false);
                    int target = payload?["time"]?.GetValue<int>() ?? -1;
                    if (target < 0 || target > 2600)
                    {
                        await Json(resp, 400, new JsonObject { ["ok"] = false, ["reason"] = "time 需要 0~2600 的 HHMM" });
                        return;
                    }
                    try
                    {
                        await mod.MainThread.Invoke(() =>
                        {
                            Game1.timeOfDay = target;
                            Game1.gameTimeInterval = 0;
                            return 0;
                        }).ConfigureAwait(false);
                    }
                    catch (Exception ex)
                    {
                        await Json(resp, 500, new JsonObject { ["ok"] = false, ["reason"] = ex.Message });
                        return;
                    }
                    await Json(resp, 200, new JsonObject { ["ok"] = true, ["time"] = target });
                    return;
                }

                if (path == "/world/game_data")
                {
                    string asset = req.QueryString["asset"] ?? "";
                    JsonObject dump = null;
                    try
                    {
                        await mod.MainThread.Invoke(() => { dump = GameDataExport.Dump(asset); return 0; }).ConfigureAwait(false);
                    }
                    catch (Exception ex)
                    {
                        await Json(resp, 500, new JsonObject { ["ok"] = false, ["reason"] = ex.Message });
                        return;
                    }
                    await Json(resp, 200, dump ?? new JsonObject { ["ok"] = false });
                    return;
                }

                if (path == "/world/game_data_caps")
                {
                    await Json(resp, 200, new JsonObject { ["ok"] = true, ["candidates"] = GameDataExport.ListCandidates() });
                    return;
                }

                if (path == "/world/fishing_spots")
                {
                    JsonObject dump = null;
                    try
                    {
                        await mod.MainThread.Invoke(() => { dump = WorldExportV2.BuildAllFishingSpots(); return 0; }).ConfigureAwait(false);
                    }
                    catch (Exception ex)
                    {
                        await Json(resp, 500, new JsonObject { ["ok"] = false, ["reason"] = ex.Message });
                        return;
                    }
                    await Json(resp, 200, dump ?? new JsonObject { ["ok"] = false });
                    return;
                }

                if (path == "/world/npcs_and_pets")
                {
                    JsonObject dump = null;
                    try
                    {
                        await mod.MainThread.Invoke(() => { dump = WorldExportV2.BuildNpcsAndPets(); return 0; }).ConfigureAwait(false);
                    }
                    catch (Exception ex)
                    {
                        await Json(resp, 500, new JsonObject { ["ok"] = false, ["reason"] = ex.Message });
                        return;
                    }
                    await Json(resp, 200, dump ?? new JsonObject { ["ok"] = false });
                    return;
                }

                if (path == "/world/special_maps")
                {
                    JsonObject dump = null;
                    try
                    {
                        await mod.MainThread.Invoke(() => { dump = WorldExportV2.BuildSpecialMapsStatus(); return 0; }).ConfigureAwait(false);
                    }
                    catch (Exception ex)
                    {
                        await Json(resp, 500, new JsonObject { ["ok"] = false, ["reason"] = ex.Message });
                        return;
                    }
                    await Json(resp, 200, dump ?? new JsonObject { ["ok"] = false });
                    return;
                }

                if (path == "/world/world_graph")
                {
                    JsonObject dump = null;
                    try
                    {
                        await mod.MainThread.Invoke(() => { dump = WorldExportV2.BuildWorldGraph(); return 0; }).ConfigureAwait(false);
                    }
                    catch (Exception ex)
                    {
                        await Json(resp, 500, new JsonObject { ["ok"] = false, ["reason"] = ex.Message });
                        return;
                    }
                    await Json(resp, 200, dump ?? new JsonObject { ["ok"] = false });
                    return;
                }

                if (path == "/world/asset")
                {
                    string asset = req.QueryString["asset"] ?? "";
                    if (string.IsNullOrWhiteSpace(asset))
                    {
                        await Json(resp, 400, new JsonObject { ["ok"] = false, ["reason"] = "缺少 asset" });
                        return;
                    }
                    JsonObject dump = null;
                    string error = null;
                    try
                    {
                        await mod.MainThread.Invoke(() =>
                        {
                            try { dump = WorldDump.BuildMapAsset(asset); }
                            catch (Exception ex) { error = ex.Message; }
                            return 0;
                        }).ConfigureAwait(false);
                    }
                    catch (Exception ex)
                    {
                        error = ex.Message;
                    }
                    if (dump == null)
                    {
                        await Json(resp, 404, new JsonObject { ["ok"] = false, ["asset"] = asset, ["reason"] = error ?? "not a map" });
                        return;
                    }
                    await Json(resp, 200, new JsonObject { ["ok"] = true, ["asset"] = asset, ["map"] = dump });
                    return;
                }

                if (path == "/world/warp" && req.HttpMethod == "POST")
                {
                    var payload = await ReadBody(req).ConfigureAwait(false);
                    string name = payload?["name"]?.GetValue<string>() ?? "";
                    int x = payload?["x"]?.GetValue<int>() ?? -1;
                    int y = payload?["y"]?.GetValue<int>() ?? -1;
                    if (string.IsNullOrWhiteSpace(name) || x < 0 || y < 0)
                    {
                        await Json(resp, 400, new JsonObject { ["ok"] = false, ["reason"] = "需要 name/x/y" });
                        return;
                    }
                    bool started = false;
                    try
                    {
                        await mod.MainThread.Invoke(() =>
                        {
                            Game1.warpFarmer(name, x, y, 2);
                            started = true;
                            return 0;
                        }).ConfigureAwait(false);
                    }
                    catch (Exception ex)
                    {
                        await Json(resp, 500, new JsonObject { ["ok"] = false, ["reason"] = ex.Message });
                        return;
                    }
                    if (!started)
                    {
                        await Json(resp, 400, new JsonObject { ["ok"] = false, ["reason"] = "warpFarmer 拒绝：目标地点或坐标无效" });
                        return;
                    }
                    for (int i = 0; i < 300; i++)
                    {
                        await Task.Delay(50).ConfigureAwait(false);
                        bool arrived = await mod.MainThread.Invoke(() =>
                            Game1.currentLocation != null
                            && Game1.currentLocation.NameOrUniqueName.Equals(name, StringComparison.OrdinalIgnoreCase)
                            && Game1.player?.TilePoint.X == x && Game1.player?.TilePoint.Y == y
                        ).ConfigureAwait(false);
                        if (arrived)
                            break;
                    }
                    JsonObject dump = null;
                    await mod.MainThread.Invoke(() => { dump = WorldDump.BuildLocation(Game1.currentLocation, true); return 0; }).ConfigureAwait(false);
                    await Json(resp, 200, new JsonObject { ["ok"] = true, ["location"] = dump });
                    return;
                }

                if (path == "/world/mine" && req.HttpMethod == "POST")
                {
                    var payload = await ReadBody(req).ConfigureAwait(false);
                    int level = payload?["level"]?.GetValue<int>() ?? 1;
                    try
                    {
                        await mod.MainThread.Invoke(() => { Game1.enterMine(level); return 0; }).ConfigureAwait(false);
                    }
                    catch (Exception ex)
                    {
                        await Json(resp, 500, new JsonObject { ["ok"] = false, ["reason"] = ex.Message });
                        return;
                    }
                    bool entered = false;
                    for (int i = 0; i < 600; i++)
                    {
                        await Task.Delay(50).ConfigureAwait(false);
                        entered = await mod.MainThread.Invoke(() =>
                            Game1.currentLocation is MineShaft mine && mine.mineLevel == level
                        ).ConfigureAwait(false);
                        if (entered)
                            break;
                    }
                    if (!entered)
                    {
                        await Json(resp, 408, new JsonObject { ["ok"] = false, ["reason"] = "进入矿洞超时" });
                        return;
                    }
                    JsonObject dump = null;
                    await mod.MainThread.Invoke(() => { dump = WorldDump.BuildLocation(Game1.currentLocation, true); return 0; }).ConfigureAwait(false);
                    await Json(resp, 200, new JsonObject { ["ok"] = true, ["location"] = dump });
                    return;
                }

                if (path == "/step" && req.HttpMethod == "POST")
                {
                    var payload = await ReadBody(req).ConfigureAwait(false);
                    int dir = payload?["dir"]?.GetValue<int>() ?? -1;
                    // 契约：/step 只走一格（MoveDecision v3 的原子动作），不接受多步
                    int steps = 1;
                    string result;
                    Interlocked.Exchange(ref lastActionTicks, DateTime.UtcNow.Ticks);
                    try
                    {
                        result = await mod.RunStep(dir, steps).ConfigureAwait(false);
                    }
                    catch (Exception ex)
                    {
                        await Json(resp, 500, new JsonObject { ["ok"] = false, ["reason"] = ex.Message });
                        return;
                    }
                    finally
                    {
                        Interlocked.Exchange(ref lastActionTicks, DateTime.UtcNow.Ticks);
                    }
                    int px = -1, py = -1;
                    try
                    {
                        await mod.MainThread.Invoke(() =>
                        {
                            px = Game1.player?.TilePoint.X ?? -1;
                            py = Game1.player?.TilePoint.Y ?? -1;
                            return 0;
                        }).ConfigureAwait(false);
                    }
                    catch { }
                    await Json(resp, 200, new JsonObject
                    {
                        ["ok"] = result != null && result.StartsWith("成功"),
                        ["dir"] = dir,
                        ["steps"] = steps,
                        ["x"] = px,
                        ["y"] = py,
                        ["result"] = result ?? "",
                    });
                    return;
                }

                if (path == "/track_npc" && req.HttpMethod == "POST")
                {
                    var payload = await ReadBody(req).ConfigureAwait(false);
                    string npc = payload?["name"]?.GetValue<string>() ?? "";
                    string result = await mod.RunTrackNpc(npc).ConfigureAwait(false);
                    await Json(resp, 200, new JsonObject
                    {
                        ["ok"] = result != null && result.StartsWith("成功"),
                        ["npc"] = npc,
                        ["result"] = result ?? "",
                    });
                    return;
                }

                if (path == "/state")
                {
                    if (!StardewModdingAPI.Context.IsWorldReady)
                    {
                        await Json(resp, 200, new JsonObject { ["ok"] = false, ["ready"] = false, ["reason"] = "游戏还没进存档" });
                        return;
                    }
                    string text = "";
                    JsonObject meta = null;
                    try
                    {
                        await mod.MainThread.Invoke(() =>
                        {
                            // 只读快照：聊天由 meta.multiplayer.chat_inbox 提供，
                            // 这里不能 TakeChat（否则每次 /state 轮询都会把聊天吞掉）
                            text = mod.Observer.Build(consumeChat: false);
                            meta = BuildMeta();
                            return 0;
                        }).ConfigureAwait(false);
                    }
                    catch (Exception ex)
                    {
                        await Json(resp, 500, new JsonObject { ["ok"] = false, ["reason"] = "读取状态失败：" + ex.Message });
                        return;
                    }
                    await Json(resp, 200, new JsonObject
                    {
                        ["ok"] = true,
                        ["ready"] = true,
                        ["save"] = SaveName(),
                        ["text"] = text ?? "",
                        ["meta"] = meta ?? new JsonObject(),
                    });
                    return;
                }

                if (path == "/cancel")
                {
                    mod.MainThread.CancelCurrent("插件请求取消当前动作");
                    await Json(resp, 200, new JsonObject
                    {
                        ["ok"] = true,
                        ["message"] = "已请求取消当前动作",
                    });
                    return;
                }

                if (path == "/command" && req.HttpMethod == "POST")
                {
                    string body;
                    using (var rd = new StreamReader(req.InputStream, Encoding.UTF8))
                        body = await rd.ReadToEndAsync();
                    JsonObject payload;
                    try
                    {
                        payload = JsonNode.Parse(string.IsNullOrWhiteSpace(body) ? "{}" : body) as JsonObject ?? new JsonObject();
                    }
                    catch (Exception ex)
                    {
                        await Json(resp, 400, new JsonObject { ["ok"] = false, ["reason"] = "bad json: " + ex.Message });
                        return;
                    }
                    string tool = payload["tool"]?.GetValue<string>() ?? payload["name"]?.GetValue<string>();
                    JsonObject args = payload["args"] as JsonObject ?? payload["arguments"] as JsonObject ?? new JsonObject();
                    if (string.IsNullOrWhiteSpace(tool))
                    {
                        await Json(resp, 400, new JsonObject { ["ok"] = false, ["reason"] = "缺少 tool" });
                        return;
                    }
                    Interlocked.Exchange(ref lastActionTicks, DateTime.UtcNow.Ticks);
                    string result = await mod.RunTool(tool, args).ConfigureAwait(false);
                    Interlocked.Exchange(ref lastActionTicks, DateTime.UtcNow.Ticks);
                    bool ok = result != null && result.StartsWith("成功");
                    await Json(resp, 200, new JsonObject
                    {
                        ["ok"] = ok,
                        ["tool"] = tool,
                        ["result"] = result ?? "",
                    });
                    return;
                }

                await Json(resp, 404, new JsonObject { ["ok"] = false, ["reason"] = "not found" });
            }
            catch (Exception ex)
            {
                try { await Json(resp, 500, new JsonObject { ["ok"] = false, ["reason"] = ex.Message }); } catch { }
            }
        }

        private static string SaveName()
        {
            try
            {
                return StardewModdingAPI.Context.IsWorldReady ? (StardewModdingAPI.Constants.SaveFolderName ?? "") : "";
            }
            catch
            {
                return "";
            }
        }

        /// <summary>
        /// 按真实地点名精确查图（含 1.6 按需生成的小屋室内 / 地窖）。
        /// /world/location 是 MD/TravelMD 的“真实网格”来源，绝不能做 FarmHouse→自己小屋 的语义重定向，
        /// 否则客机会把自己的小屋网格覆盖到 world._maps["FarmHouse"]，串门拿到错地图。
        /// </summary>
        private static GameLocation ResolveLocationExact(string name)
        {
            if (string.IsNullOrWhiteSpace(name))
                return Game1.currentLocation;
            name = name.Trim();
            var direct = Game1.getLocationFromName(name);
            if (direct != null)
                return direct;
            GameLocation found = null;
            try
            {
                Utility.ForEachLocation(loc =>
                {
                    if (loc == null)
                        return true;
                    if (string.Equals(loc.NameOrUniqueName, name, StringComparison.OrdinalIgnoreCase)
                        || string.Equals(loc.Name, name, StringComparison.OrdinalIgnoreCase)
                        || string.Equals(loc.DisplayName, name, StringComparison.OrdinalIgnoreCase))
                    {
                        found = loc;
                        return false;
                    }
                    return true;
                }, true, true);
            }
            catch { }
            return found;
        }

        /// <summary>给插件做结构化判断用的少量字段：时间、体力、金币、背包格子、位置、天气。</summary>
        private JsonObject BuildMeta()
        {
            var me = Game1.player;
            int mapWidth = 0, mapHeight = 0;
            try
            {
                var layer = Game1.currentLocation?.Map?.Layers[0];
                if (layer != null)
                {
                    mapWidth = layer.LayerWidth;
                    mapHeight = layer.LayerHeight;
                }
            }
            catch { }
            var gm = new JsonObject
            {
                ["year"] = Game1.year,
                ["season"] = Game1.currentSeason ?? "",
                ["day"] = Game1.dayOfMonth,
                ["time"] = Game1.timeOfDay,
                ["raining"] = Game1.isRaining,
                ["snowing"] = Game1.isSnowing,
                ["festival"] = Game1.isFestival(),
                ["day_of_week"] = Game1.shortDayNameFromDayOfSeason(Game1.dayOfMonth),
                ["weather_tomorrow"] = Game1.weatherForTomorrow ?? "",
                ["luck"] = me?.DailyLuck ?? 0.0,
            };
            try
            {
                var fest = Knowledge.TodaysFestival();
                if (fest != null)
                {
                    gm["festival_info"] = new JsonObject
                    {
                        ["name"] = fest.Name ?? "",
                        ["location"] = fest.Location ?? "",
                        ["start"] = fest.Start,
                        ["end"] = fest.End,
                        ["open"] = fest.EnteringStartsFestival,
                        ["active"] = Game1.CurrentEvent is { isFestival: true },
                    };
                }
            }
            catch { }
            var player = new JsonObject
            {
                ["name"] = me?.Name ?? "",
                ["location"] = me?.currentLocation?.NameOrUniqueName ?? "",
                // 渲染地图（Game1.currentLocation）单独上报：和 player.location 不一致时就是
                // “人换了图、画面没换”的脏状态，Python 侧每段换图后都拿它校验。
                ["render_location"] = Game1.currentLocation?.NameOrUniqueName ?? "",
                ["is_warping"] = Game1.isWarping || Game1.fadeToBlack || Game1.globalFade || Game1.locationRequest != null,
                // 剧情/节日事件里禁走，Python 侧据此先 skip_event，而不是白走 200 步
                ["event_up"] = Game1.eventUp,
                ["tile_x"] = me?.TilePoint.X ?? 0,
                ["tile_y"] = me?.TilePoint.Y ?? 0,
                ["map_width"] = mapWidth,
                ["map_height"] = mapHeight,
                ["can_move"] = me?.CanMove ?? false,
                ["using_tool"] = me?.UsingTool ?? false,
                ["eating"] = me?.isEating ?? false,
                ["game_paused"] = Game1.paused,
                ["pause_out_of_focus"] = Game1.options != null && Game1.options.pauseWhenOutOfFocus,
                ["position_px"] = new JsonObject { ["x"] = me?.Position.X ?? 0, ["y"] = me?.Position.Y ?? 0 },
                ["energy"] = (int)(me?.Stamina ?? 0),
                ["max_energy"] = (int)(me?.MaxStamina ?? 0),
                ["health"] = me?.health ?? 0,
                ["max_health"] = me?.maxHealth ?? 0,
                ["passed_out"] = me?.passedOut ?? false,
                ["money"] = me?.Money ?? 0,
                ["inventory_slots"] = me?.MaxItems ?? 36,
                ["used_slots"] = me?.Items?.Count(i => i != null) ?? 0,
                ["has_rod"] = me != null && Util.FindTool<StardewValley.Tools.FishingRod>() >= 0,
                ["skills"] = new JsonObject
                {
                    ["farming"] = me?.FarmingLevel ?? 0,
                    ["mining"] = me?.MiningLevel ?? 0,
                    ["foraging"] = me?.ForagingLevel ?? 0,
                    ["fishing"] = me?.FishingLevel ?? 0,
                    ["combat"] = me?.CombatLevel ?? 0,
                },
                ["professions"] = Professions(),
            };
            var inventory = new JsonArray();
            if (me?.Items != null)
            {
                for (int i = 0; i < me.Items.Count; i++)
                {
                    var item = me.Items[i];
                    if (item == null) continue;
                    inventory.Add(new JsonObject
                    {
                        ["slot"] = i,
                        ["name"] = item.DisplayName ?? item.Name ?? "",
                        ["id"] = item.ItemId ?? "",
                        ["count"] = item.Stack,
                        ["is_tool"] = item is StardewValley.Tool,
                        ["kind"] = item is StardewValley.Tool t ? t.GetType().Name : "",
                        ["category"] = item.Category,
                        ["edible"] = item is StardewValley.Object o ? o.Edibility : 0,
                        ["price"] = SafePrice(item),
                    });
                }
            }
            var farm = new JsonObject();
            try
            {
                var f = Game1.getFarm();
                if (f != null)
                {
                    int crops = 0, ready = 0, thirsty = 0, emptyDirt = 0, debris = 0, trees = 0, grass = 0;
                    foreach (var pair in f.terrainFeatures.Pairs)
                    {
                        if (pair.Value is StardewValley.TerrainFeatures.HoeDirt hd)
                        {
                            if (hd.crop != null && !hd.crop.dead.Value)
                            {
                                crops++;
                                if (hd.readyForHarvest()) ready++;
                                else if (Observer.NeedsWater(hd)) thirsty++;
                            }
                            else if (hd.crop == null)
                            {
                                emptyDirt++;
                            }
                        }
                        else if (pair.Value is StardewValley.TerrainFeatures.Tree) trees++;
                        else if (pair.Value is StardewValley.TerrainFeatures.Grass) grass++;
                    }
                    foreach (var obj in f.objects.Values)
                    {
                        if (obj != null && (obj.IsSpawnedObject || obj.Name == "Weeds" || obj.ParentSheetIndex == 343 || obj.ParentSheetIndex == 450)) debris++;
                    }
                    farm["crops"] = crops;
                    farm["ready"] = ready;
                    farm["thirsty"] = thirsty;
                    farm["empty_dirt"] = emptyDirt;
                    farm["debris"] = debris;
                    farm["trees"] = trees;
                    farm["grass"] = grass;
                    farm["animals"] = f.animals?.Length ?? 0;
                    farm["buildings"] = f.buildings?.Count ?? 0;
                    farm["hay"] = f.piecesOfHay.Value;
                }
            }
            catch { }
            var npcs = new JsonArray();
            var pets = new JsonArray();
            try
            {
                if (Game1.currentLocation?.characters != null)
                {
                    foreach (var npc in Game1.currentLocation.characters)
                    {
                        if (npc == null || npc.IsInvisible)
                            continue;
                        if (npc is Pet)
                        {
                            var petObj = new JsonObject
                            {
                                ["name"] = npc.Name ?? "",
                                ["display"] = npc.displayName ?? npc.Name ?? "",
                                ["x"] = npc.TilePoint.X,
                                ["y"] = npc.TilePoint.Y,
                                ["location"] = Game1.currentLocation.NameOrUniqueName ?? "",
                            };
                            try { petObj["petted_today"] = ((Pet)npc).grantedFriendshipForPet.Value; } catch { }
                            pets.Add(petObj);
                            continue;
                        }
                        bool villager = npc.IsVillager;
                        bool monster = npc is StardewValley.Monsters.Monster;
                        if (!villager && !monster)
                            continue;
                        npcs.Add(new JsonObject
                        {
                            ["name"] = npc.Name ?? "",
                            ["display"] = npc.displayName ?? npc.Name ?? "",
                            ["x"] = npc.TilePoint.X,
                            ["y"] = npc.TilePoint.Y,
                            ["villager"] = villager,
                            ["monster"] = monster,
                        });
                        if (npc is StardewValley.Monsters.Monster mon)
                        {
                            try { npcs[npcs.Count - 1]["health"] = mon.Health; } catch { }
                            try { npcs[npcs.Count - 1]["max_health"] = mon.MaxHealth; } catch { }
                            try { npcs[npcs.Count - 1]["damage_to_farmer"] = mon.DamageToFarmer; } catch { }
                            bool shellClosed = false;
                            if (npc is StardewValley.Monsters.RockCrab crab)
                            {
                                try { npcs[npcs.Count - 1]["waiter"] = crab.waiter; } catch { }
                                try { npcs[npcs.Count - 1]["shell_gone"] = crab.shellGone.Value; } catch { }
                                try { npcs[npcs.Count - 1]["shell_health"] = crab.shellHealth.Value; } catch { }
                                try { npcs[npcs.Count - 1]["crab"] = true; } catch { }
                                try { shellClosed = !crab.shellGone.Value && crab.waiter; } catch { }
                            }
                            try
                            {
                                npcs[npcs.Count - 1]["threat"] =
                                    mon.DamageToFarmer > 0 && !shellClosed && !mon.IsInvisible;
                                npcs[npcs.Count - 1]["shell_closed"] = shellClosed;
                            }
                            catch { }
                        }
                    }
                }
            }
            catch { }

            // 宠物可能在农舍/农场/联机小屋，不在当前地图：扫一遍所有地点（含小屋室内），方便主动去找它
            try
            {
                Utility.ForEachLocation(loc =>
                {
                    if (pets.Count >= 8)
                        return false;
                    if (loc == null || loc == Game1.currentLocation || loc.characters == null)
                        return true;
                    foreach (var npc in loc.characters)
                    {
                        if (npc is not Pet)
                            continue;
                        pets.Add(new JsonObject
                        {
                            ["name"] = npc.Name ?? "",
                            ["display"] = npc.displayName ?? npc.Name ?? "",
                            ["x"] = npc.TilePoint.X,
                            ["y"] = npc.TilePoint.Y,
                            ["location"] = loc.NameOrUniqueName ?? "",
                            ["petted_today"] = ((Pet)npc).grantedFriendshipForPet.Value,
                        });
                        if (pets.Count >= 8)
                            break;
                    }
                    return true;
                }, true, true);
            }
            catch { }

            var animals = new JsonArray();
            try
            {
                var loc = Game1.currentLocation;
                if (loc?.animals != null)
                {
                    foreach (var a in loc.animals.Values)
                    {
                        if (a == null) continue;
                        animals.Add(new JsonObject
                        {
                            ["name"] = a.Name ?? "",
                            ["type"] = a.type.Value ?? "",
                            ["x"] = a.TilePoint.X,
                            ["y"] = a.TilePoint.Y,
                            ["age"] = a.age.Value,
                            ["was_pet"] = a.wasPet.Value,
                        });
                    }
                }
            }
            catch { }

            var forageables = new JsonArray();
            try
            {
                var loc = Game1.currentLocation;
                if (loc?.objects != null)
                {
                    foreach (var pair in loc.objects.Pairs)
                    {
                        var obj = pair.Value;
                        if (obj == null || !obj.IsSpawnedObject)
                            continue;
                        forageables.Add(new JsonObject
                        {
                            ["name"] = obj.DisplayName ?? obj.Name ?? "",
                            ["x"] = (int)pair.Key.X,
                            ["y"] = (int)pair.Key.Y,
                        });
                        if (forageables.Count >= 20)
                            break;
                    }
                }
            }
            catch { }

            var result = new JsonObject
            {
                ["game"] = gm,
                ["player"] = player,
                ["inventory"] = inventory,
                ["farm"] = farm,
                ["chests"] = BuildChests(),
                ["menu"] = MenuInfo(),
                ["npcs"] = npcs,
                ["pets"] = pets,
                ["animals"] = animals,
                ["forageables"] = forageables,
            };
            JsonObject mp = null;
            try { mp = BuildMultiplayer(); } catch { mp = null; }
            if (mp != null)
                result["multiplayer"] = mp;
            return result;
        }

        private static JsonArray BuildChests()
        {
            var arr = new JsonArray();
            var seenLoc = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var locs = new List<GameLocation>();

            void AddLoc(GameLocation loc)
            {
                if (loc == null) return;
                string name = loc.NameOrUniqueName ?? loc.Name ?? "";
                if (!string.IsNullOrEmpty(name) && seenLoc.Add(name))
                    locs.Add(loc);
            }

            try
            {
                AddLoc(Game1.currentLocation);
                AddLoc(Game1.getFarm());
                AddLoc(Utility.getHomeOfFarmer(Game1.player));
                AddLoc(Game1.getLocationFromName("FarmHouse"));
                foreach (var loc in locs)
                {
                    if (loc.objects == null) continue;
                    string mapName = loc.NameOrUniqueName ?? loc.Name ?? "";
                    foreach (var pair in loc.objects.Pairs)
                    {
                        if (pair.Value is not StardewValley.Objects.Chest chest) continue;
                        if (!chest.playerChest.Value || chest.giftbox.Value) continue;
                        var itemsArr = new JsonArray();
                        var rawItems = chest.GetItemsForPlayer().Where(i => i != null).ToList();
                        var grouped = new Dictionary<string, int>();
                        var order = new List<string>();
                        foreach (var it in rawItems)
                        {
                            string nm = it.DisplayName ?? it.Name ?? "";
                            if (string.IsNullOrEmpty(nm)) continue;
                            if (!grouped.ContainsKey(nm))
                            {
                                grouped[nm] = 0;
                                order.Add(nm);
                            }
                            grouped[nm] += Math.Max(1, it.Stack);
                        }
                        foreach (var nm in order.Take(24))
                        {
                            int cnt = grouped[nm];
                            itemsArr.Add(JsonValue.Create(cnt > 1 ? $"{nm}x{cnt}" : nm));
                        }
                        arr.Add(new JsonObject
                        {
                            ["map"] = mapName,
                            ["x"] = (int)pair.Key.X,
                            ["y"] = (int)pair.Key.Y,
                            ["used"] = rawItems.Count,
                            ["capacity"] = chest.GetActualCapacity(),
                            ["items"] = itemsArr,
                        });
                        if (arr.Count >= 8)
                            return arr;
                    }
                }
            }
            catch { }
            return arr;
        }

        /// <summary>
        /// 联机状态面：单机返回 null（零开销，不增加状态体积）；联机时给主 LLM/社交层提供
        /// 队友、多小屋（稳定语义 ID）、未读聊天与“等所有人就绪”对话框。
        /// </summary>
        private JsonObject BuildMultiplayer()
        {
            if (!StardewModdingAPI.Context.IsMultiplayer)
                return null;
            var me = Game1.player;
            string homeMap = "";
            try { homeMap = Utility.getHomeOfFarmer(me)?.NameOrUniqueName ?? ""; } catch { }
            bool separateWallets = false;
            try { separateWallets = me?.team?.useSeparateWallets?.Value ?? false; } catch { }

            var players = new JsonArray();
            try
            {
                foreach (var f in Game1.getOnlineFarmers())
                {
                    if (f == null)
                        continue;
                    bool inBed = false;
                    try { inBed = f.isInBed.Value; } catch { }
                    players.Add(new JsonObject
                    {
                        ["name"] = f.Name ?? "",
                        ["is_host"] = f.IsMainPlayer,
                        ["is_me"] = f.IsLocalPlayer,
                        ["map"] = f.currentLocation?.NameOrUniqueName ?? "",
                        ["pos"] = new JsonArray(f.TilePoint.X, f.TilePoint.Y),
                        ["in_bed"] = inBed,
                        ["health"] = f.health,
                        ["max_health"] = f.maxHealth,
                    });
                }
            }
            catch { }

            var houses = new JsonArray();
            try
            {
                var farm = Game1.getFarm();
                var hostHouse = Game1.getLocationFromName("FarmHouse") as FarmHouse;
                if (hostHouse != null)
                {
                    Point door = new Point(-1, -1);
                    try
                    {
                        var hb = farm?.buildings?.FirstOrDefault(b => b != null && !b.isCabin
                            && string.Equals(b.GetIndoorsName(), hostHouse.NameOrUniqueName, StringComparison.OrdinalIgnoreCase));
                        if (hb != null)
                            door = WorldDump.DoorPoint(hb);
                    }
                    catch { }
                    int up = -1;
                    try { up = hostHouse.upgradeLevel; } catch { }
                    houses.Add(HouseJson("host_house", Game1.MasterPlayer?.Name ?? "主机", hostHouse,
                        door, hostHouse.NameOrUniqueName == homeMap, up));
                }
                int cabinIdx = 0;
                if (farm?.buildings != null)
                {
                    foreach (var b in farm.buildings)
                    {
                        if (b == null || !b.isCabin)
                            continue;
                        cabinIdx++;
                        GameLocation indoors = null;
                        try
                        {
                            // 用已加载的地点，不要 GetIndoors()：后者可能在状态查询里现场生成小屋室内
                            string indoorsName = b.GetIndoorsName();
                            if (!string.IsNullOrWhiteSpace(indoorsName))
                                indoors = Game1.getLocationFromName(indoorsName);
                        }
                        catch { }
                        var cabin = indoors as Cabin;
                        string owner = "";
                        try { owner = cabin?.owner?.Name ?? ""; } catch { }
                        if (string.IsNullOrWhiteSpace(owner))
                        {
                            try { owner = (cabin?.farmhandReference?.Value)?.Name ?? ""; } catch { }
                        }
                        int upgraded = -1;
                        try { upgraded = (indoors as FarmHouse)?.upgradeLevel ?? -1; } catch { }
                        houses.Add(HouseJson("cabin_" + cabinIdx, owner, indoors as FarmHouse,
                            WorldDump.DoorPoint(b), indoors != null && indoors.NameOrUniqueName == homeMap, upgraded));
                    }
                }
            }
            catch { }

            JsonObject readyCheck = new JsonObject { ["active"] = false };
            try
            {
                if (Game1.activeClickableMenu is ReadyCheckDialog ready)
                {
                    readyCheck = new JsonObject
                    {
                        ["active"] = true,
                        ["check"] = ready.checkName ?? "",
                        ["cancelable"] = ready.isCancelable(),
                        ["hint"] = GameActions.ReadyCheckHint(ready),
                    };
                }
            }
            catch { }

            var chatInbox = new JsonObject
            {
                ["seq"] = GameActions.ChatSeq,
                ["unread"] = GameActions.PeekChat(6),
                ["awaiting_reply"] = GameActions.AwaitingReply,
            };

            return new JsonObject
            {
                ["is_host"] = Game1.IsMasterGame,
                ["mode"] = GameActions.Mode,
                ["home_map"] = homeMap,
                ["separate_wallets"] = separateWallets,
                ["players"] = players,
                ["houses"] = houses,
                ["chat_inbox"] = chatInbox,
                ["ready_check"] = readyCheck,
            };
        }

        private static JsonObject HouseJson(string id, string owner, FarmHouse house, Point door, bool isMine, int upgraded)
        {
            return new JsonObject
            {
                ["id"] = id,
                ["owner"] = owner ?? "",
                ["map"] = house?.NameOrUniqueName ?? "",
                ["door"] = new JsonArray(door.X, door.Y),
                ["is_mine"] = isMine,
                ["upgraded"] = upgraded,
            };
        }

        /// <summary>当前界面：类型 / 是否职业选择 / 候选职业 / 对话选项。Python 侧据此决定先处理界面。</summary>
        /// <summary>
        /// 农场宏观记忆图：每 4×4 格压成一个块，块里只记“作物/成熟/待浇/树/草/杂物/空耕地”的数量。
        /// 不是逐格地图，只给模型看大局和变化。
        /// </summary>
        private static JsonObject BuildFarmMap()
        {
            var farm = Game1.getFarm();
            if (farm == null)
                return new JsonObject { ["ok"] = false, ["reason"] = "农场未加载" };
            int width = 80, height = 65;
            try
            {
                width = farm.map.Layers[0].LayerWidth;
                height = farm.map.Layers[0].LayerHeight;
            }
            catch { }
            const int block = 4;
            int cols = (width + block - 1) / block;
            int rows = (height + block - 1) / block;
            var cells = new int[cols * rows, 7];
            int totalCrop = 0, totalReady = 0, totalThirsty = 0, totalTree = 0;
            int totalGrass = 0, totalDebris = 0, totalEmpty = 0;

            void Add(int x, int y, int kind)
            {
                if (x < 0 || y < 0 || x >= cols || y >= rows)
                    return;
                cells[y * cols + x, kind]++;
            }

            try
            {
                foreach (var pair in farm.terrainFeatures.Pairs)
                {
                    int bx = (int)pair.Key.X / block;
                    int by = (int)pair.Key.Y / block;
                    if (pair.Value is StardewValley.TerrainFeatures.HoeDirt hd)
                    {
                        if (hd.crop != null && !hd.crop.dead.Value)
                        {
                            Add(bx, by, 0);
                            totalCrop++;
                            if (hd.readyForHarvest()) { Add(bx, by, 1); totalReady++; }
                            else if (Observer.NeedsWater(hd)) { Add(bx, by, 2); totalThirsty++; }
                        }
                        else if (hd.crop == null)
                        {
                            Add(bx, by, 6);
                            totalEmpty++;
                        }
                    }
                    else if (pair.Value is StardewValley.TerrainFeatures.Tree)
                    {
                        Add(bx, by, 3);
                        totalTree++;
                    }
                    else if (pair.Value is StardewValley.TerrainFeatures.Grass)
                    {
                        Add(bx, by, 4);
                        totalGrass++;
                    }
                }
                foreach (var pair in farm.objects.Pairs)
                {
                    var obj = pair.Value;
                    if (obj == null)
                        continue;
                    bool debris = obj.IsSpawnedObject || obj.Name == "Weeds"
                                  || obj.ParentSheetIndex == 343 || obj.ParentSheetIndex == 450;
                    if (!debris)
                        continue;
                    Add((int)pair.Key.X / block, (int)pair.Key.Y / block, 5);
                    totalDebris++;
                }
            }
            catch { }

            var blocks = new JsonArray();
            for (int y = 0; y < rows; y++)
            {
                for (int x = 0; x < cols; x++)
                {
                    int i = y * cols + x;
                    if (cells[i, 0] == 0 && cells[i, 3] == 0 && cells[i, 4] == 0
                        && cells[i, 5] == 0 && cells[i, 6] == 0)
                        continue;
                    blocks.Add(new JsonObject
                    {
                        ["x"] = x * block,
                        ["y"] = y * block,
                        ["crop"] = cells[i, 0],
                        ["ready"] = cells[i, 1],
                        ["thirsty"] = cells[i, 2],
                        ["tree"] = cells[i, 3],
                        ["grass"] = cells[i, 4],
                        ["debris"] = cells[i, 5],
                        ["empty_dirt"] = cells[i, 6],
                    });
                }
            }

            return new JsonObject
            {
                ["ok"] = true,
                ["day"] = store_day(),
                ["block"] = block,
                ["width"] = width,
                ["height"] = height,
                ["summary"] = new JsonObject
                {
                    ["crops"] = totalCrop,
                    ["ready"] = totalReady,
                    ["thirsty"] = totalThirsty,
                    ["trees"] = totalTree,
                    ["grass"] = totalGrass,
                    ["debris"] = totalDebris,
                    ["empty_dirt"] = totalEmpty,
                },
                ["blocks"] = blocks,
            };
        }

        private static string store_day()
        {
            try
            {
                return string.Format("{0:0000}_{1}_{2:00}", Game1.year, Game1.currentSeason, Game1.dayOfMonth);
            }
            catch
            {
                return "";
            }
        }

        private string lastMenuSig = "";
        private long menuSeq;

        private JsonObject MenuInfo()
        {
            var result = new JsonObject
            {
                ["type"] = "",
                ["is_profession_chooser"] = false,
                ["dialogue_up"] = false,
                ["menu_class"] = "",
                ["menu_seq"] = 0,
                ["text"] = "",
                ["options"] = new JsonArray(),
                ["option_details"] = new JsonArray(),
                ["elements"] = new JsonArray(),
            };
            StardewValley.Menus.IClickableMenu menu = null;
            bool dialogueUp = false;
            try { menu = Game1.activeClickableMenu; } catch { menu = null; }
            try { dialogueUp = Game1.dialogueUp; } catch { dialogueUp = false; }
            result["dialogue_up"] = dialogueUp;

            string cls = "None";
            string text = "";
            var options = new JsonArray();
            var optionDetails = new JsonArray();
            JsonObject shopInfo = null;
            JsonObject namingInfo = null;
            JsonObject letterInfo = null;

            try { text = mod.Observer.DescribeMenu() ?? ""; } catch { text = ""; }

            if (menu == null)
            {
                if (dialogueUp)
                    result["type"] = "Dialogue";
            }
            else
            {
                try { cls = menu.GetType().Name; } catch { cls = "Menu"; }
                result["menu_class"] = cls;
                result["type"] = cls;

                if (menu is DialogueBox box)
                {
                    result["type"] = "Dialogue";
                    var speaker = "";
                    try { speaker = box.characterDialogue?.speaker?.displayName ?? ""; } catch { }
                    if (!string.IsNullOrEmpty(speaker))
                        result["speaker"] = speaker;
                    var isQuestion = false;
                    try { isQuestion = box.isQuestion; } catch { }
                    result["is_question"] = isQuestion;
                    if (box.responses != null)
                    {
                        for (int i = 0; i < box.responses.Length; i++)
                        {
                            var response = box.responses[i];
                            string optionText = response?.responseText ?? "";
                            string key = response?.responseKey ?? "";
                            options.Add(optionText);
                            optionDetails.Add(new JsonObject
                            {
                                ["index"] = i,
                                ["text"] = optionText,
                                ["response_key"] = key,
                            });
                        }
                    }
                }
                else if (menu is LevelUpMenu lvl)
                {
                    try { result["is_profession_chooser"] = lvl.isProfessionChooser; } catch { }
                    var choices = new JsonArray();
                    var ids = new List<int>();
                    try
                    {
                        var field = typeof(LevelUpMenu).GetField("professionsToChoose",
                            System.Reflection.BindingFlags.Public | System.Reflection.BindingFlags.NonPublic
                            | System.Reflection.BindingFlags.Instance);
                        if (field?.GetValue(menu) is List<int> found)
                            ids = found;
                    }
                    catch { }
                    if (ids != null)
                    {
                        foreach (var id in ids)
                        {
                            string name = "";
                            string desc = "";
                            try
                            {
                                var titleMethod = typeof(LevelUpMenu).GetMethod("getProfessionTitleFromNumber",
                                    System.Reflection.BindingFlags.Public | System.Reflection.BindingFlags.NonPublic
                                    | System.Reflection.BindingFlags.Static);
                                if (titleMethod != null)
                                    name = titleMethod.Invoke(null, new object[] { id }) as string ?? "";
                            }
                            catch { }
                            try
                            {
                                var descMethod = typeof(LevelUpMenu).GetMethod("getProfessionDescription",
                                    System.Reflection.BindingFlags.Public | System.Reflection.BindingFlags.NonPublic
                                    | System.Reflection.BindingFlags.Static);
                                if (descMethod != null)
                                    desc = descMethod.Invoke(null, new object[] { id }) as string ?? "";
                            }
                            catch { }
                            choices.Add(new JsonObject { ["id"] = id, ["name"] = name, ["desc"] = desc });
                        }
                    }
                    result["choices"] = choices;
                }
                else if (menu is ShopMenu shop)
                {
                    var items = new JsonArray();
                    int idx = 0;
                    try
                    {
                        foreach (var s in shop.forSale)
                        {
                            if (!shop.itemPriceAndStock.TryGetValue(s, out var info))
                                continue;
                            var item = new JsonObject
                            {
                                ["index"] = idx,
                                ["name"] = s.DisplayName ?? s.Name ?? "",
                                ["price"] = info.Price,
                                ["stock"] = info.Stock == int.MaxValue ? -1 : info.Stock,
                            };
                            if (info.TradeItem != null)
                            {
                                item["trade_item"] = Util.ObjectName(info.TradeItem);
                                item["trade_count"] = info.TradeItemCount ?? 1;
                            }
                            items.Add(item);
                            idx++;
                            if (idx >= 60)
                                break;
                        }
                    }
                    catch { }
                    shopInfo = new JsonObject
                    {
                        ["shop_id"] = shop.ShopId ?? "",
                        ["money"] = Game1.player?.Money ?? 0,
                        ["items"] = items,
                    };
                }
                else if (menu is NamingMenu)
                {
                    namingInfo = new JsonObject
                    {
                        ["hint"] = "用 set_name 传 1~12 字名字",
                    };
                }
                else if (menu is LetterViewerMenu letter)
                {
                    var body = new List<string>();
                    try
                    {
                        var msg = mod.Helper.Reflection.GetField<List<string>>(letter, "mailMessage", false)?.GetValue();
                        if (msg != null)
                            body.AddRange(msg);
                    }
                    catch { }
                    var attached = new JsonArray();
                    try
                    {
                        foreach (var c in letter.itemsToGrab)
                            if (c?.item != null)
                                attached.Add(Util.ItemLabel(c.item));
                    }
                    catch { }
                    letterInfo = new JsonObject
                    {
                        ["body"] = string.Join("\n", body),
                        ["attached"] = attached,
                        ["money"] = letter.moneyIncluded,
                        ["recipe"] = letter.learnedRecipe ?? "",
                    };
                }
                else if (menu is ShippingMenu)
                {
                    result["type"] = "ShippingMenu";
                }

                // 可点击元素：通用兜底，方便 menu_click(index)
                var elements = new JsonArray();
                try
                {
                    var comps = Observer.MenuComponents(menu);
                    for (int i = 0; i < comps.Count && i < 40; i++)
                    {
                        var c = comps[i];
                        string label = string.Join(" / ", new[] { c.name, c.label,
                            (c as ClickableTextureComponent)?.hoverText }
                            .Where(s => !string.IsNullOrWhiteSpace(s)).Distinct());
                        elements.Add(new JsonObject
                        {
                            ["index"] = i,
                            ["label"] = label,
                            ["name"] = c.name ?? "",
                            ["hover"] = (c as ClickableTextureComponent)?.hoverText ?? "",
                        });
                    }
                }
                catch { }
                result["elements"] = elements;
            }

            result["text"] = text;
            result["options"] = options;
            result["option_details"] = optionDetails;
            if (shopInfo != null)
                result["shop"] = shopInfo;
            if (namingInfo != null)
                result["naming"] = namingInfo;
            if (letterInfo != null)
                result["letter"] = letterInfo;

            // 内容签名：只有真正变化才递增，Python 用它做去重与预算。
            string sig = cls + "|" + text + "|" + options.Count + "|"
                         + (shopInfo?["items"]?.AsArray().Count ?? 0);
            if (sig != lastMenuSig)
            {
                lastMenuSig = sig;
                menuSeq++;
            }
            result["menu_seq"] = menuSeq;
            return result;
        }

        private static int SafePrice(Item item)
        {
            try { return Math.Max(0, item.salePrice()); } catch { return 0; }
        }

        private static JsonArray Professions()
        {
            var result = new JsonArray();
            try
            {
                var set = Game1.player?.professions;
                if (set != null)
                {
                    foreach (var id in set)
                        result.Add(JsonValue.Create(id.ToString()));
                }
            }
            catch { }
            return result;
        }

        private static async Task<JsonObject> ReadBody(HttpListenerRequest req)
        {
            using var reader = new StreamReader(req.InputStream, Encoding.UTF8);
            string body = await reader.ReadToEndAsync().ConfigureAwait(false);
            try
            {
                return JsonNode.Parse(string.IsNullOrWhiteSpace(body) ? "{}" : body) as JsonObject ?? new JsonObject();
            }
            catch
            {
                return new JsonObject();
            }
        }

        private static async Task Json(HttpListenerResponse resp, int status, JsonObject body)
        {
            byte[] bytes = Encoding.UTF8.GetBytes(body.ToJsonString());
            resp.StatusCode = status;
            resp.ContentType = "application/json; charset=utf-8";
            resp.ContentLength64 = bytes.Length;
            resp.Headers["Cache-Control"] = "no-store";
            await resp.OutputStream.WriteAsync(bytes, 0, bytes.Length);
            resp.Close();
        }
    }
}
