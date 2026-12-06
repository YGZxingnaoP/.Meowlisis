using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.Json.Serialization;
using StardewValley;
using StardewValley.GameData;
using StardewValley.GameData.BigCraftables;
using StardewValley.GameData.Buildings;
using StardewValley.GameData.Buffs;
using StardewValley.GameData.Characters;
using StardewValley.GameData.Crops;
using StardewValley.GameData.FarmAnimals;
using StardewValley.GameData.FishPonds;
using StardewValley.GameData.GiantCrops;
using StardewValley.GameData.Locations;
using StardewValley.GameData.Machines;
using StardewValley.GameData.Movies;
using StardewValley.GameData.Objects;
using StardewValley.GameData.Pets;
using StardewValley.GameData.Shops;
using StardewValley.GameData.SpecialOrders;
using StardewValley.GameData.Tools;
using StardewValley.GameData.Weapons;
using StardewValley.GameData.WildTrees;

namespace StardewEmbodiment
{
    /// <summary>
    /// Dump every game content asset with the game's own loaders (equivalent to unpacking XNB,
    /// but we get the objects the game itself uses). Covers all 259 real Map assets and every
    /// Data/* table, including the ones with exotic container types (List&lt;T&gt;, Dictionary&lt;int,T&gt;).
    /// </summary>
    internal static class GameDataExport
    {
        private static readonly JsonSerializerOptions JsonOpts = new()
        {
            MaxDepth = 256,
            ReferenceHandler = ReferenceHandler.IgnoreCycles,
            DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull,
            WriteIndented = false,
            IncludeFields = true,
        };

        private static readonly List<(string Name, Func<object> Load)> Candidates = new()
        {
            ("Dictionary<string,string>", () => Game1.content.Load<Dictionary<string, string>>(CurrentAsset)),
            ("Dictionary<string,CharacterData>", () => Game1.content.Load<Dictionary<string, CharacterData>>(CurrentAsset)),
            ("Dictionary<string,ObjectData>", () => Game1.content.Load<Dictionary<string, ObjectData>>(CurrentAsset)),
            ("Dictionary<string,BigCraftableData>", () => Game1.content.Load<Dictionary<string, BigCraftableData>>(CurrentAsset)),
            ("Dictionary<string,CropData>", () => Game1.content.Load<Dictionary<string, CropData>>(CurrentAsset)),
            ("Dictionary<string,LocationData>", () => Game1.content.Load<Dictionary<string, LocationData>>(CurrentAsset)),
            ("Dictionary<string,ShopData>", () => Game1.content.Load<Dictionary<string, ShopData>>(CurrentAsset)),
            ("Dictionary<string,WeaponData>", () => Game1.content.Load<Dictionary<string, WeaponData>>(CurrentAsset)),
            ("Dictionary<string,ToolData>", () => Game1.content.Load<Dictionary<string, ToolData>>(CurrentAsset)),
            ("Dictionary<string,FarmAnimalData>", () => Game1.content.Load<Dictionary<string, FarmAnimalData>>(CurrentAsset)),
            ("Dictionary<string,BuildingData>", () => Game1.content.Load<Dictionary<string, BuildingData>>(CurrentAsset)),
            ("Dictionary<string,PetData>", () => Game1.content.Load<Dictionary<string, PetData>>(CurrentAsset)),
            ("Dictionary<string,MovieData>", () => Game1.content.Load<Dictionary<string, MovieData>>(CurrentAsset)),
            ("Dictionary<string,FishPondData>", () => Game1.content.Load<Dictionary<string, FishPondData>>(CurrentAsset)),
            ("Dictionary<string,MachineData>", () => Game1.content.Load<Dictionary<string, MachineData>>(CurrentAsset)),
            ("Dictionary<string,SpecialOrderData>", () => Game1.content.Load<Dictionary<string, SpecialOrderData>>(CurrentAsset)),
            ("Dictionary<string,GiantCropData>", () => Game1.content.Load<Dictionary<string, GiantCropData>>(CurrentAsset)),
            ("Dictionary<string,WildTreeData>", () => Game1.content.Load<Dictionary<string, WildTreeData>>(CurrentAsset)),
            ("Dictionary<string,PassiveFestivalData>", () => Game1.content.Load<Dictionary<string, PassiveFestivalData>>(CurrentAsset)),
            ("Dictionary<string,BuffData>", () => Game1.content.Load<Dictionary<string, BuffData>>(CurrentAsset)),
            ("Dictionary<int,string>", () => Game1.content.Load<Dictionary<int, string>>(CurrentAsset)),
            ("Dictionary<string,string[]>", () => Game1.content.Load<Dictionary<string, string[]>>(CurrentAsset)),
            ("List<string>", () => Game1.content.Load<List<string>>(CurrentAsset)),
        };

        [ThreadStatic] private static string CurrentAsset;

        public static JsonArray ListCandidates()
        {
            var arr = new JsonArray();
            foreach (var c in Candidates) arr.Add(c.Name);
            return arr;
        }

        public static JsonObject Dump(string asset)
        {
            if (string.IsNullOrWhiteSpace(asset))
                return new JsonObject { ["ok"] = false, ["reason"] = "missing asset" };
            var errors = new JsonArray();
            CurrentAsset = asset;
            foreach (var (name, load) in Candidates)
            {
                try
                {
                    object data = load();
                    var node = Serialize(data, name, errors);
                    if (node == null) continue;
                    return Success(asset, name, data, node);
                }
                catch (Exception ex)
                {
                    errors.Add($"{name}: {ex.GetType().Name}: {Trim(ex.Message)}");
                }
            }

            // Fallback: try every public GameData type as Dictionary<string,T> / Dictionary<int,T> / List<T>.
            foreach (var t in DataTypes)
            {
                foreach (var containerFactory in ContainerFactories)
                {
                    Type container;
                    try { container = containerFactory(t); }
                    catch { continue; }
                    try
                    {
                        object data = LoadViaReflection(container, asset);
                        if (data == null) continue;
                        var node = Serialize(data, container.Name, errors);
                        if (node == null) continue;
                        return Success(asset, container.Name, data, node);
                    }
                    catch { }
                }
            }
            return new JsonObject { ["ok"] = false, ["asset"] = asset, ["reason"] = "no candidate type matched", ["errors"] = errors };
        }

        private static readonly Func<Type, Type>[] ContainerFactories =
        {
            t => typeof(Dictionary<,>).MakeGenericType(typeof(string), t),
            t => typeof(Dictionary<,>).MakeGenericType(typeof(int), t),
            t => typeof(List<>).MakeGenericType(t),
        };

        private static JsonNode Serialize(object data, string name, JsonArray errors)
        {
            try
            {
                return JsonSerializer.SerializeToNode(data, JsonOpts);
            }
            catch (Exception ex)
            {
                errors.Add($"{name}: serialize failed {ex.Message}");
                return null;
            }
        }

        private static JsonObject Success(string asset, string loadedAs, object data, JsonNode node) => new()
        {
            ["ok"] = true,
            ["asset"] = asset,
            ["loaded_as"] = loadedAs,
            ["count"] = CountOf(data),
            ["data"] = node ?? new JsonObject(),
        };

        private static readonly Type[] DataTypes = BuildDataTypes();

        private static Type[] BuildDataTypes()
        {
            try
            {
                return typeof(CharacterData).Assembly.GetTypes()
                    .Where(t => t.IsPublic && !t.IsAbstract && !t.IsGenericTypeDefinition
                                && t.Namespace != null && t.Namespace.StartsWith("StardewValley.GameData")
                                && t.GetConstructor(Type.EmptyTypes) != null)
                    .OrderBy(t => t.FullName, StringComparer.Ordinal)
                    .ToArray();
            }
            catch
            {
                return Array.Empty<Type>();
            }
        }

        private static object LoadViaReflection(Type container, string asset)
        {
            var content = Game1.content;
            var method = content.GetType().GetMethods()
                .FirstOrDefault(m => m.Name == "Load" && m.IsGenericMethodDefinition && m.GetParameters().Length == 1);
            if (method == null) return null;
            var generic = method.MakeGenericMethod(container);
            return generic.Invoke(content, new object[] { asset });
        }

        private static string Trim(string s) => s != null && s.Length > 180 ? s.Substring(0, 180) : (s ?? "");

        private static int CountOf(object data) => data switch
        {
            System.Collections.ICollection c => c.Count,
            _ => 0,
        };
    }
}
