using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json.Nodes;
using Microsoft.Xna.Framework;
using StardewValley;
using StardewValley.Buildings;
using StardewValley.Locations;
using StardewValley.TerrainFeatures;
using xTile;
using xTile.Layers;
using xTile.Tiles;
using SObject = StardewValley.Object;

namespace StardewEmbodiment
{
    /// <summary>
    /// 只读世界导出：把游戏真实对象（地图层、逐格属性、碰撞、传送点、物体、地形、建筑、NPC、动物）
    /// 序列化成 JSON。所有数据都来自当前运行的 1.6.15 实例，不在 Python 侧猜任何坐标或规则。
    /// </summary>
    internal static class WorldDump
    {
        private static readonly string[] TilePropertyNames =
        {
            "Action", "TouchAction", "Type", "Passable", "Water", "Diggable",
            "NoFishing", "NoSpawn", "Spawnable", "NPCPassable", "NoSprinklers",
            "Season", "Outdoors", "Back", "Buildings", "Front", "Paths",
            "Light", "TouchAction", "ForceDraw", "IgnoreSeason", "Spawnable"
        };

        public static JsonArray BuildLocationList()
        {
            var arr = new JsonArray();
            // 1.6 的联机小屋室内（Cabin*）与地窖是按需生成的独立 GameLocation，不一定在 Game1.locations 里；
            // 用游戏自己的 ForEachLocation 才能保证多小屋存档的室内/地窖全部进入连通图。
            Utility.ForEachLocation(loc =>
            {
                if (loc == null)
                    return true;
                var item = new JsonObject
                {
                    ["name"] = loc.NameOrUniqueName ?? "",
                    ["display"] = loc.DisplayName ?? "",
                    ["type"] = loc.GetType().Name,
                    ["outdoors"] = loc.IsOutdoors,
                    
                    ["width"] = SafeWidth(loc),
                    ["height"] = SafeHeight(loc),
                };
                arr.Add(item);
                return true;
            }, true, true);
            return arr;
        }

        private static int SafeWidth(GameLocation loc)
        {
            try { return loc.Map?.Layers[0].LayerWidth ?? 0; } catch { return 0; }
        }

        private static int SafeHeight(GameLocation loc)
        {
            try { return loc.Map?.Layers[0].LayerHeight ?? 0; } catch { return 0; }
        }

        /// <summary>建筑门的真实地图格（= 建筑原点 + humanDoor 偏移），和 Building.getPointForHumanDoor 一致。</summary>
        internal static Point DoorPoint(Building b)
        {
            try
            {
                // 筒仓/水井这类没有门的建筑 humanDoor = (-1,-1)；
                // 直接相加会算出 (tileX-1, tileY-1) 这种“看起来合法”的假门。
                var hd = b.humanDoor.Value;
                if (hd.X < 0 || hd.Y < 0)
                    return new Point(-1, -1);
            }
            catch
            {
                return new Point(-1, -1);
            }
            try { return b.getPointForHumanDoor(); }
            catch
            {
                try { return new Point(b.tileX.Value + b.humanDoor.Value.X, b.tileY.Value + b.humanDoor.Value.Y); }
                catch { return new Point(-1, -1); }
            }
        }

        public static JsonObject BuildLocation(GameLocation loc, bool includePassability)
        {
            var root = new JsonObject
            {
                ["name"] = loc.NameOrUniqueName ?? "",
                ["display"] = loc.DisplayName ?? "",
                ["type"] = loc.GetType().Name,
                ["outdoors"] = loc.IsOutdoors,
                
                ["width"] = SafeWidth(loc),
                ["height"] = SafeHeight(loc),
                ["game_version"] = Game1.version,
                ["season"] = Game1.currentSeason ?? "",
                ["day"] = Game1.dayOfMonth,
                ["year"] = Game1.year,
                ["time"] = Game1.timeOfDay,
                ["weather"] = Game1.isRaining ? (Game1.isLightning ? "storm" : "rain") : (Game1.isSnowing ? "snow" : "sunny"),
                ["player"] = new JsonObject
                {
                    ["x"] = Game1.player?.TilePoint.X ?? 0,
                    ["y"] = Game1.player?.TilePoint.Y ?? 0,
                    ["facing"] = Game1.player?.FacingDirection ?? 2,
                },
                ["map"] = BuildMap(loc.Map),
                ["warps"] = BuildWarps(loc),
                ["tile_properties"] = BuildTileProperties(loc),
                ["objects"] = BuildObjects(loc),
                ["terrain_features"] = BuildTerrainFeatures(loc),
                ["resource_clumps"] = BuildResourceClumps(loc),
                ["large_terrain_features"] = BuildLargeTerrainFeatures(loc),
                ["buildings"] = BuildBuildings(loc),
                ["characters"] = BuildCharacters(loc),
                ["animals"] = BuildAnimals(loc),
                ["furniture"] = BuildFurniture(loc),
                ["debris"] = BuildDebris(loc),
            };
            if (includePassability)
                root["passability"] = BuildPassability(loc);
            return root;
        }

        private static JsonObject BuildMap(Map map)
        {
            var obj = new JsonObject();
            if (map == null)
                return obj;
            var sheets = new JsonArray();
            foreach (var sheet in map.TileSheets)
            {
                sheets.Add(new JsonObject
                {
                    ["id"] = sheet.Id ?? "",
                    ["image_source"] = sheet.ImageSource ?? "",
                    ["sheet_width"] = sheet.SheetWidth,
                    ["sheet_height"] = sheet.SheetHeight,
                });
            }
            obj["tile_sheets"] = sheets;

            // 地图级原始属性（Warp / TouchAction / Action / NPC / Buildings …）：
            // 这是"跨图连接点、门、动作、刷怪"在 XNB 里的真实存放位置，全量导出必须带上。
            var mapProps = new JsonObject();
            try
            {
                foreach (string key in map.Properties.Keys)
                {
                    try { mapProps[key] = map.Properties[key]?.ToString() ?? ""; }
                    catch { }
                }
            }
            catch { }
            obj["properties"] = mapProps;

            var layers = new JsonArray();
            foreach (var layer in map.Layers)
            {
                var layerObj = new JsonObject
                {
                    ["id"] = layer.Id ?? "",
                    ["width"] = layer.LayerWidth,
                    ["height"] = layer.LayerHeight,
                    ["visible"] = layer.Visible,
                };
                var tileIndex = new JsonArray();
                var sheetIndex = new JsonArray();
                for (int y = 0; y < layer.LayerHeight; y++)
                {
                    var rowIndex = new JsonArray();
                    var rowSheet = new JsonArray();
                    for (int x = 0; x < layer.LayerWidth; x++)
                    {
                        var tile = layer.Tiles[x, y];
                        if (tile == null)
                        {
                            rowIndex.Add(-1);
                            rowSheet.Add(-1);
                            continue;
                        }
                        rowIndex.Add(tile.TileIndex);
                        rowSheet.Add(SheetIndex(map, tile.TileSheet));
                    }
                    tileIndex.Add(rowIndex);
                    sheetIndex.Add(rowSheet);
                }
                layerObj["tile_index"] = tileIndex;
                layerObj["sheet_index"] = sheetIndex;
                layers.Add(layerObj);
            }
            obj["layers"] = layers;
            return obj;
        }

        private static int SheetIndex(Map map, TileSheet sheet)
        {
            if (sheet == null)
                return -1;
            for (int i = 0; i < map.TileSheets.Count; i++)
                if (ReferenceEquals(map.TileSheets[i], sheet) || map.TileSheets[i].Id == sheet.Id)
                    return i;
            return -1;
        }

        private static JsonArray BuildWarps(GameLocation loc)
        {
            var arr = new JsonArray();
            foreach (var w in loc.warps)
            {
                arr.Add(new JsonObject
                {
                    ["x"] = w.X,
                    ["y"] = w.Y,
                    ["target"] = w.TargetName ?? "",
                    ["target_x"] = w.TargetX,
                    ["target_y"] = w.TargetY,
                    ["npc_only"] = w.npcOnly.Value,
                });
            }
            return arr;
        }

        private static JsonArray BuildTileProperties(GameLocation loc)
        {
            var arr = new JsonArray();
            int w = SafeWidth(loc);
            int h = SafeHeight(loc);
            for (int y = 0; y < h; y++)
            {
                for (int x = 0; x < w; x++)
                {
                    JsonObject props = null;
                    foreach (var name in TilePropertyNames.Distinct())
                    {
                        string value = loc.doesTileHaveProperty(x, y, name, "Back");
                        if (string.IsNullOrEmpty(value))
                            value = loc.doesTileHaveProperty(x, y, name, "Buildings");
                        if (string.IsNullOrEmpty(value))
                            value = loc.doesTileHaveProperty(x, y, name, "Front");
                        if (string.IsNullOrEmpty(value))
                            continue;
                        props ??= new JsonObject();
                        props[name] = value;
                    }
                    if (props == null)
                        continue;
                    arr.Add(new JsonObject
                    {
                        ["x"] = x,
                        ["y"] = y,
                        ["props"] = props,
                    });
                }
            }
            return arr;
        }

        private static JsonArray BuildPassability(GameLocation loc)
        {
            var arr = new JsonArray();
            int w = SafeWidth(loc);
            int h = SafeHeight(loc);
            for (int y = 0; y < h; y++)
            {
                var row = new JsonArray();
                for (int x = 0; x < w; x++)
                {
                    bool passable = false;
                    try { passable = Pathfinder.IsPassableIgnoringCharacters(loc, x, y); } catch { }
                    bool touchWarp = false;
                    try { touchWarp = Pathfinder.IsTouchWarp(loc, x, y); } catch { }
                    bool closedDoor = false;
                    try { closedDoor = Pathfinder.ClosedDoor(loc, new Point(x, y)) != null; } catch { }
                    row.Add(new JsonObject
                    {
                        ["passable"] = passable,
                        ["touch_warp"] = touchWarp,
                        ["closed_door"] = closedDoor,
                    });
                }
                arr.Add(row);
            }
            return arr;
        }

        private static JsonArray BuildObjects(GameLocation loc)
        {
            var arr = new JsonArray();
            foreach (var pair in loc.objects.Pairs)
            {
                var o = pair.Value;
                if (o == null)
                    continue;
                var item = new JsonObject
                {
                    ["x"] = (int)pair.Key.X,
                    ["y"] = (int)pair.Key.Y,
                    ["name"] = o.Name ?? "",
                    ["display"] = o.DisplayName ?? "",
                    ["item_id"] = o.ItemId ?? "",
                    ["qualified_id"] = o.QualifiedItemId ?? "",
                    ["parent_sheet_index"] = o.ParentSheetIndex,
                    ["big_craftable"] = o.bigCraftable.Value,
                    ["is_spawned_object"] = o.IsSpawnedObject,
                    ["ready_for_harvest"] = o.readyForHarvest.Value,
                    ["minutes_until_ready"] = o.MinutesUntilReady,
                    ["quality"] = o.Quality,
                    ["stack"] = o.Stack,
                    ["type"] = o.Type ?? "",
                    ["category"] = o.Category,
                };
                var held = o.heldObject.Value;
                if (held != null)
                {
                    item["held"] = new JsonObject
                    {
                        ["name"] = held.Name ?? "",
                        ["display"] = held.DisplayName ?? "",
                        ["qualified_id"] = held.QualifiedItemId ?? "",
                        ["stack"] = held.Stack,
                    };
                }
                arr.Add(item);
            }
            return arr;
        }

        private static JsonArray BuildTerrainFeatures(GameLocation loc)
        {
            var arr = new JsonArray();
            foreach (var pair in loc.terrainFeatures.Pairs)
            {
                var tf = pair.Value;
                if (tf == null)
                    continue;
                var item = new JsonObject
                {
                    ["x"] = (int)pair.Key.X,
                    ["y"] = (int)pair.Key.Y,
                    ["type"] = tf.GetType().Name,
                };
                switch (tf)
                {
                    case HoeDirt dirt:
                        item["state"] = dirt.state.Value;
                        item["fertilizer"] = dirt.fertilizer.Value ?? "";
                        var crop = dirt.crop;
                        if (crop != null)
                        {
                            item["crop"] = new JsonObject
                            {
                                ["index"] = crop.indexOfHarvest.Value,
                                ["phase"] = crop.currentPhase.Value,
                                ["day_of_phase"] = crop.dayOfCurrentPhase.Value,
                                ["dead"] = crop.dead.Value,
                                ["fully_grown"] = crop.fullyGrown.Value,
                                ["ready"] = dirt.readyForHarvest(),
                            };
                        }
                        break;
                    case Tree tree:
                        item["tree_type"] = tree.treeType.Value;
                        item["growth"] = tree.growthStage.Value;
                        item["health"] = tree.health.Value;
                        item["stump"] = tree.stump.Value;
                        item["tapped"] = tree.tapped.Value;
                        break;
                    case Grass grass:
                        item["weeds"] = grass.numberOfWeeds.Value;
                        break;
                    case Bush bush:
                        item["size"] = bush.size.Value;
                        item["sheet_offset"] = bush.tileSheetOffset.Value;
                        break;
                }
                arr.Add(item);
            }
            return arr;
        }

        private static JsonArray BuildResourceClumps(GameLocation loc)
        {
            var arr = new JsonArray();
            foreach (var rc in loc.resourceClumps)
            {
                if (rc == null)
                    continue;
                arr.Add(new JsonObject
                {
                    ["type"] = rc.GetType().Name,
                    ["x"] = (int)rc.Tile.X,
                    ["y"] = (int)rc.Tile.Y,
                    ["width"] = rc.width.Value,
                    ["height"] = rc.height.Value,
                    ["health"] = rc.health.Value,
                    ["parent_sheet_index"] = rc.parentSheetIndex.Value,
                });
            }
            return arr;
        }

        private static JsonArray BuildLargeTerrainFeatures(GameLocation loc)
        {
            var arr = new JsonArray();
            foreach (var ltf in loc.largeTerrainFeatures)
            {
                if (ltf == null)
                    continue;
                var bb = ltf.getBoundingBox();
                arr.Add(new JsonObject
                {
                    ["type"] = ltf.GetType().Name,
                    ["left"] = bb.Left / 64,
                    ["top"] = bb.Top / 64,
                    ["right"] = (bb.Right - 1) / 64,
                    ["bottom"] = (bb.Bottom - 1) / 64,
                });
            }
            return arr;
        }

        private static JsonArray BuildBuildings(GameLocation loc)
        {
            var arr = new JsonArray();
            foreach (var b in loc.buildings)
            {
                if (b == null)
                    continue;
                string indoors = null;
                try { indoors = b.GetIndoorsName(); } catch { }
                // humanDoor 是相对建筑左上角的偏移；多座小屋必须换算成地图绝对格，
                // 否则所有小屋的门都会落在 (2,2) 同一格，Python 侧跨图会走错门。
                Point door = DoorPoint(b);
                arr.Add(new JsonObject
                {
                    ["type"] = b.buildingType.Value ?? "",
                    ["x"] = b.tileX.Value,
                    ["y"] = b.tileY.Value,
                    ["width"] = b.tilesWide.Value,
                    ["height"] = b.tilesHigh.Value,
                    ["door_x"] = door.X,
                    ["door_y"] = door.Y,
                    ["indoors"] = indoors ?? "",
                    ["under_construction"] = b.isUnderConstruction(),
                });
            }
            return arr;
        }

        private static JsonArray BuildCharacters(GameLocation loc)
        {
            var arr = new JsonArray();
            foreach (var npc in loc.characters)
            {
                if (npc == null || npc.IsInvisible)
                    continue;
                arr.Add(new JsonObject
                {
                    ["name"] = npc.Name ?? "",
                    ["display"] = npc.displayName ?? npc.Name ?? "",
                    ["x"] = npc.TilePoint.X,
                    ["y"] = npc.TilePoint.Y,
                    ["facing"] = npc.FacingDirection,
                    ["villager"] = npc.IsVillager,
                    ["monster"] = npc is StardewValley.Monsters.Monster,
                    ["speed"] = npc.Speed,
                });
            }
            return arr;
        }

        private static JsonArray BuildAnimals(GameLocation loc)
        {
            var arr = new JsonArray();
            foreach (var a in loc.animals.Values)
            {
                if (a == null)
                    continue;
                arr.Add(new JsonObject
                {
                    ["name"] = a.Name ?? "",
                    ["type"] = a.type.Value ?? "",
                    ["x"] = a.TilePoint.X,
                    ["y"] = a.TilePoint.Y,
                    ["age"] = a.age.Value,
                    ["was_pet"] = a.wasPet.Value,
                    ["produce"] = a.currentProduce.Value ?? "",
                });
            }
            return arr;
        }

        private static JsonArray BuildFurniture(GameLocation loc)
        {
            var arr = new JsonArray();
            foreach (var f in loc.furniture)
            {
                if (f == null)
                    continue;
                var bb = f.GetBoundingBox();
                arr.Add(new JsonObject
                {
                    ["name"] = f.Name ?? "",
                    ["display"] = f.DisplayName ?? "",
                    ["x"] = (int)f.TileLocation.X,
                    ["y"] = (int)f.TileLocation.Y,
                    ["left"] = bb.Left / 64,
                    ["top"] = bb.Top / 64,
                    ["right"] = (bb.Right - 1) / 64,
                    ["bottom"] = (bb.Bottom - 1) / 64,
                    ["passable"] = f.isPassable(),
                });
            }
            return arr;
        }

        /// <summary>散落在地上的掉落物（砍树/敲石头/割草/收获后产生），供 Python 侧规划"走过去捡"。</summary>
        private static JsonArray BuildDebris(GameLocation loc)
        {
            var arr = new JsonArray();
            if (loc?.debris == null)
                return arr;
            foreach (var d in loc.debris)
            {
                if (d == null)
                    continue;
                string name = null;
                try { name = d.item?.DisplayName ?? d.itemId?.Value ?? d.debrisType.ToString(); }
                catch { name = d.debrisType.ToString(); }
                int dx = 0, dy = 0;
                try
                {
                    var sum = Vector2.Zero;
                    foreach (var c in d.Chunks)
                        sum += c.position.Value;
                    var avg = sum / Math.Max(1, d.Chunks.Count);
                    dx = (int)(avg.X + 32) / 64;
                    dy = (int)(avg.Y + 32) / 64;
                }
                catch
                {
                    try
                    {
                        dx = (int)(d.Chunks[0].position.Value.X + 32) / 64;
                        dy = (int)(d.Chunks[0].position.Value.Y + 32) / 64;
                    }
                    catch
                    {
                        dx = -1;
                        dy = -1;
                    }
                }
                arr.Add(new JsonObject
                {
                    ["x"] = dx,
                    ["y"] = dy,
                    ["type"] = d.debrisType.ToString(),
                    ["name"] = name ?? "",
                    ["item_id"] = d.itemId?.Value ?? "",
                    ["chunks"] = d.Chunks?.Count ?? 0,
                });
            }
            return arr;
        }

        /// <summary>只导出地图资源本身（不实例化地点），用于覆盖 563 个 Maps/* 资源。</summary>
        public static JsonObject BuildMapAsset(string assetName)
        {
            var map = Game1.content.Load<Map>(assetName);
            return new JsonObject
            {
                ["asset"] = assetName,
                ["map"] = BuildMap(map),
            };
        }

        public static string[] KnownTileProperties => TilePropertyNames.Distinct().ToArray();
    }
}
