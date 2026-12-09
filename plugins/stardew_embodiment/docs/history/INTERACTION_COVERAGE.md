# 交互覆盖表（冻结版 v1）
生成：`scripts/tools/build_interaction_registry.py`；每个条目必须有 status/handler。

## 总览
- 工具：57；{'motion': 4, 'executor': 31, 'task': 9, 'ui_control': 8, 'multiplayer_only': 5}
- Action 前缀：136；{'ui_handler': 43, 'travel_handler': 25, 'shop_handler': 21, 'generic_interact': 47}
- Data 表：123；{'data_handler': 116, 'non_interactive': 7}

## 工具缺口（Mod 已注册、Python 未接）


## Action 通用交互（无专门分支，统一走 interact）
47 个：`playSound`、`EnterSewer`、`FixRaccoonStump`、`BananaShrine`、`Starpoint`、`Yoba`、`BrokenBeachBridge`、`legendarySword`、`SandDragon`、`none`、`DesertFishingBoard`、`DesertShadyGuy`、`DesertCactusMan`、`FaceDirection`、`Sleep`、`MasteryRoom`、`QiChallengeBoard`、`SummitBoulder`、`ColaMachine`、`DogStatue`、`TunnelSafe`、`Gunther`、`None`、`SpecialWaterDroppable`、`DesertFestivalMineExplanation`、`DesertMarlon`、`DesertScholar`、`DesertGil`、`DesertRacerMan`、`Sleep2`、`Parrot`、`JoinJoja`、`LeoParrot`、`GrandpaMasteryNote`、`WitchCaveBlock`、`RailroadBox`、`'The`、`MagicalSeal`、`HMTGF`、`DwarfGrave`、`EvilShrineCenter`、`EvilShrineLeft`、`EvilShrineRight`、`MagicInk`、`WizardHatch`、`WizardBook`、`WizardShrine`

## Data 未分类表


## 全部工具状态
| 工具 | 状态 | 执行层 |
|---|---|---|
| `move_to` | motion | MoveDecision/TravelMD |
| `cross_warp` | motion | MoveDecision/TravelMD |
| `walk_path` | motion | MoveDecision/TravelMD |
| `travel_to` | motion | MoveDecision/TravelMD |
| `use_tool` | executor | StardewExecutorV2 primitive |
| `interact` | executor | StardewExecutorV2 primitive |
| `place_item` | executor | StardewExecutorV2 primitive |
| `till_area` | task | MineTask/FarmTask/Fishing |
| `plant_seeds` | task | MineTask/FarmTask/Fishing |
| `water_crops` | task | MineTask/FarmTask/Fishing |
| `harvest_crops` | task | MineTask/FarmTask/Fishing |
| `clear_area` | task | MineTask/FarmTask/Fishing |
| `ship_items` | executor | StardewExecutorV2 primitive |
| `store_items` | executor | StardewExecutorV2 primitive |
| `festival` | executor | StardewExecutorV2 primitive |
| `tidy_backpack` | executor | StardewExecutorV2 primitive |
| `take_items` | executor | StardewExecutorV2 primitive |
| `eat` | executor | StardewExecutorV2 primitive |
| `open_shop` | executor | StardewExecutorV2 primitive |
| `buy` | executor | StardewExecutorV2 primitive |
| `sell` | executor | StardewExecutorV2 primitive |
| `craft` | executor | StardewExecutorV2 primitive |
| `dialogue` | executor | StardewExecutorV2 primitive |
| `menu_click` | ui_control | controller/UI 直连 |
| `close_menu` | ui_control | controller/UI 直连 |
| `force_clear_ui` | ui_control | controller/UI 直连 |
| `choose_profession` | ui_control | controller/UI 直连 |
| `skip_event` | ui_control | controller/UI 直连 |
| `leave_festival` | ui_control | controller/UI 直连 |
| `fishing_spots` | task | MineTask/FarmTask/Fishing |
| `fish` | task | MineTask/FarmTask/Fishing |
| `care_animals` | executor | StardewExecutorV2 primitive |
| `gift_info` | executor | StardewExecutorV2 primitive |
| `give_gift` | executor | StardewExecutorV2 primitive |
| `donate_museum` | executor | StardewExecutorV2 primitive |
| `bundle_info` | executor | StardewExecutorV2 primitive |
| `donate_bundles` | executor | StardewExecutorV2 primitive |
| `cook` | executor | StardewExecutorV2 primitive |
| `check_crab_pots` | executor | StardewExecutorV2 primitive |
| `fight` | executor | StardewExecutorV2 primitive |
| `explore_mine` | task | MineTask/FarmTask/Fishing |
| `leave_mine` | task | MineTask/FarmTask/Fishing |
| `upgrade_tool` | executor | StardewExecutorV2 primitive |
| `crack_geodes` | executor | StardewExecutorV2 primitive |
| `quest_board` | executor | StardewExecutorV2 primitive |
| `buy_animal` | executor | StardewExecutorV2 primitive |
| `build` | executor | StardewExecutorV2 primitive |
| `upgrade_house` | executor | StardewExecutorV2 primitive |
| `sleep` | executor | StardewExecutorV2 primitive |
| `watch_tv` | executor | StardewExecutorV2 primitive |
| `wait` | ui_control | controller/UI 直连 |
| `say` | multiplayer_only | 联机，未接入 |
| `set_name` | ui_control | controller/UI 直连 |
| `set_mode` | multiplayer_only | 联机，未接入 |
| `wait_chat` | multiplayer_only | 联机，未接入 |
| `follow` | multiplayer_only | 联机，未接入 |
| `propose` | multiplayer_only | 联机，未接入 |

## 全部 Action 状态
| 前缀 | 次数 | 状态 |
|---|---:|---|
| `Message` | 291 | ui_handler |
| `Door` | 30 | travel_handler |
| `LockedDoorWarp` | 30 | travel_handler |
| `Notes` | 21 | ui_handler |
| `DropBox` | 15 | ui_handler |
| `Garbage` | 9 | ui_handler |
| `Letter` | 7 | ui_handler |
| `Buy` | 6 | shop_handler |
| `Crystal` | 5 | ui_handler |
| `playSound` | 5 | generic_interact |
| `NPCMessage` | 4 | ui_handler |
| `PoolEntrance` | 4 | travel_handler |
| `ClubCards` | 4 | ui_handler |
| `ClubSlots` | 4 | ui_handler |
| `ElliottPiano` | 4 | ui_handler |
| `Warp` | 4 | travel_handler |
| `EnterSewer` | 4 | generic_interact |
| `MagicWarp` | 4 | travel_handler |
| `WomensLocker` | 3 | travel_handler |
| `MensLocker` | 3 | travel_handler |
| `FixRaccoonStump` | 3 | generic_interact |
| `HospitalShop` | 3 | shop_handler |
| `BananaShrine` | 3 | generic_interact |
| `Starpoint` | 3 | generic_interact |
| `Concessions` | 3 | shop_handler |
| `Saloon` | 3 | shop_handler |
| `Yoba` | 3 | generic_interact |
| `TownMailbox` | 3 | ui_handler |
| `ConditionalDoor` | 2 | travel_handler |
| `AnimalShop` | 2 | shop_handler |
| `ChangeOutOfSwimsuit` | 2 | travel_handler |
| `ChangeIntoSwimsuit` | 2 | travel_handler |
| `BrokenBeachBridge` | 2 | generic_interact |
| `ClubComputer` | 2 | ui_handler |
| `legendarySword` | 2 | generic_interact |
| `DesertBus` | 2 | travel_handler |
| `SandDragon` | 2 | generic_interact |
| `none` | 2 | generic_interact |
| `DesertFishingBoard` | 2 | generic_interact |
| `DesertVendor` | 2 | shop_handler |
| `DesertShadyGuy` | 2 | generic_interact |
| `DesertCactusMan` | 2 | generic_interact |
| `FaceDirection` | 2 | generic_interact |
| `Sleep` | 2 | generic_interact |
| `MasteryRoom` | 2 | generic_interact |
| `Tailoring` | 2 | ui_handler |
| `DyePot` | 2 | ui_handler |
| `Gourmand` | 2 | ui_handler |
| `kitchen` | 2 | ui_handler |
| `FieldOfficeSurvey` | 2 | ui_handler |
| `FieldOfficeDesk` | 2 | ui_handler |
| `JojaShop` | 2 | shop_handler |
| `Mine` | 2 | travel_handler |
| `MinecartTransport` | 2 | travel_handler |
| `Theater_Doors` | 2 | travel_handler |
| `CraneGame` | 2 | ui_handler |
| `Theater_Exit` | 2 | travel_handler |
| `QiChallengeBoard` | 2 | generic_interact |
| `SummitBoulder` | 2 | generic_interact |
| `Jukebox` | 2 | ui_handler |
| `ColaMachine` | 2 | generic_interact |
| `DogStatue` | 2 | generic_interact |
| `Shop` | 2 | shop_handler |
| `WarpCommunityCenter` | 2 | travel_handler |
| `Bookseller` | 2 | shop_handler |
| `Billboard` | 2 | ui_handler |
| `TunnelSafe` | 2 | generic_interact |
| `ForestPylon` | 2 | travel_handler |
| `AdventureShop` | 1 | shop_handler |
| `Rearrange` | 1 | ui_handler |
| `Gunther` | 1 | generic_interact |
| `WarpWomensLocker` | 1 | travel_handler |
| `WarpMensLocker` | 1 | travel_handler |
| `Blacksmith` | 1 | shop_handler |
| `BoatTicket` | 1 | travel_handler |
| `None` | 1 | generic_interact |
| `SpecialWaterDroppable` | 1 | generic_interact |
| `ClubShop` | 1 | shop_handler |
| `BuyQiCoins` | 1 | shop_handler |
| `ClubSeller` | 1 | shop_handler |
| `DesertFestivalMineExplanation` | 1 | generic_interact |
| `DesertMarlon` | 1 | generic_interact |
| `DesertScholar` | 1 | generic_interact |
| `DesertGil` | 1 | generic_interact |
| `DesertEggShop` | 1 | shop_handler |
| `DesertFood` | 1 | shop_handler |
| `DesertRacerMan` | 1 | generic_interact |
| `MakeoverBox` | 1 | ui_handler |
| `DesertMakeover` | 1 | ui_handler |
| `Emote` | 1 | ui_handler |
| `ElliottBook` | 1 | ui_handler |
| `WarpBoatTunnel` | 1 | travel_handler |
| `Bobbers` | 1 | ui_handler |
| `EmilyRoomObject` | 1 | ui_handler |
| `Sleep2` | 1 | generic_interact |
| `Parrot` | 1 | generic_interact |
| `LeaveIsland` | 1 | travel_handler |
| `CrystalCaveActivate` | 1 | ui_handler |
| `JoinJoja` | 1 | generic_interact |
| `LeoParrot` | 1 | generic_interact |
| `MayorFridge` | 1 | ui_handler |
| `PrizeMachine` | 1 | ui_handler |
| `LedgerBook` | 1 | ui_handler |
| `DivorceBook` | 1 | ui_handler |
| `LostAndFound` | 1 | shop_handler |
| `MasteryCave_Foraging` | 1 | ui_handler |
| `MasteryCave_Farming` | 1 | ui_handler |
| `MasteryCave_Fishing` | 1 | ui_handler |
| `MasteryCave_Combat` | 1 | ui_handler |
| `MasteryCave_Mining` | 1 | ui_handler |
| `MasteryCave_Pedestal` | 1 | ui_handler |
| `GrandpaMasteryNote` | 1 | generic_interact |
| `MineElevator` | 1 | travel_handler |
| `Theater_Poster` | 1 | ui_handler |
| `QiGemShop` | 1 | shop_handler |
| `QiCat` | 1 | ui_handler |
| `WitchCaveBlock` | 1 | generic_interact |
| `RailroadBox` | 1 | generic_interact |
| `Arcade_Prairie` | 1 | ui_handler |
| `Arcade_Minecart` | 1 | ui_handler |
| `Carpenter` | 1 | shop_handler |
| `'The` | 1 | generic_interact |
| `Warp_Sunroom_Door` | 1 | travel_handler |
| `BuyBackpack` | 1 | shop_handler |
| `MagicalSeal` | 1 | generic_interact |
| `SkullDoor` | 1 | travel_handler |
| `HMTGF` | 1 | generic_interact |
| `DwarfGrave` | 1 | generic_interact |
| `IceCreamStand` | 1 | shop_handler |
| `EvilShrineCenter` | 1 | generic_interact |
| `EvilShrineLeft` | 1 | generic_interact |
| `EvilShrineRight` | 1 | generic_interact |
| `MagicInk` | 1 | generic_interact |
| `WizardHatch` | 1 | generic_interact |
| `WizardBook` | 1 | generic_interact |
| `WizardShrine` | 1 | generic_interact |

## 全部 Data 表状态
| 表 | 状态 | domain |
|---|---|---|
| `Data/Achievements` | data_handler | meta |
| `Data/AdditionalFarms` | data_handler | meta |
| `Data/AdditionalLanguages` | non_interactive | non_interactive |
| `Data/AdditionalWallpaperFlooring` | data_handler | place |
| `Data/animationDescriptions` | non_interactive | non_interactive |
| `Data/AquariumFish` | data_handler | fish |
| `Data/AudioChanges` | non_interactive | non_interactive |
| `Data/BigCraftables` | data_handler | machines |
| `Data/Boots` | data_handler | equip |
| `Data/Buffs` | data_handler | meta |
| `Data/Buildings` | data_handler | build |
| `Data/Bundles` | data_handler | bundle |
| `Data/ChairTiles` | non_interactive | non_interactive |
| `Data/Characters` | data_handler | npc |
| `Data/Concessions` | data_handler | shop |
| `Data/ConcessionTastes` | data_handler | npc |
| `Data/CookingRecipes` | data_handler | cook |
| `Data/CraftingRecipes` | data_handler | craft |
| `Data/Crops` | data_handler | farming |
| `Data/EngagementDialogue` | data_handler | npc |
| `Data/Events__AbandonedJojaMart` | data_handler | event |
| `Data/Events__AnimalShop` | data_handler | event |
| `Data/Events__ArchaeologyHouse` | data_handler | event |
| `Data/Events__Backwoods` | data_handler | event |
| `Data/Events__BathHouse_Pool` | data_handler | event |
| `Data/Events__Beach` | data_handler | event |
| `Data/Events__BoatTunnel` | data_handler | event |
| `Data/Events__BusStop` | data_handler | event |
| `Data/Events__CommunityCenter` | data_handler | event |
| `Data/Events__DesertFestival` | data_handler | event |
| `Data/Events__ElliottHouse` | data_handler | event |
| `Data/Events__Farm` | data_handler | event |
| `Data/Events__FarmHouse` | data_handler | event |
| `Data/Events__FishShop` | data_handler | event |
| `Data/Events__Forest` | data_handler | event |
| `Data/Events__HaleyHouse` | data_handler | event |
| `Data/Events__HarveyRoom` | data_handler | event |
| `Data/Events__Hospital` | data_handler | event |
| `Data/Events__IslandFarmHouse` | data_handler | event |
| `Data/Events__IslandHut` | data_handler | event |
| `Data/Events__IslandNorth` | data_handler | event |
| `Data/Events__IslandSouth` | data_handler | event |
| `Data/Events__IslandWest` | data_handler | event |
| `Data/Events__JoshHouse` | data_handler | event |
| `Data/Events__LeahHouse` | data_handler | event |
| `Data/Events__ManorHouse` | data_handler | event |
| `Data/Events__Mine` | data_handler | event |
| `Data/Events__Mountain` | data_handler | event |
| `Data/Events__QiNutRoom` | data_handler | event |
| `Data/Events__Railroad` | data_handler | event |
| `Data/Events__Saloon` | data_handler | event |
| `Data/Events__SamHouse` | data_handler | event |
| `Data/Events__SandyHouse` | data_handler | event |
| `Data/Events__ScienceHouse` | data_handler | event |
| `Data/Events__SebastianRoom` | data_handler | event |
| `Data/Events__SeedShop` | data_handler | event |
| `Data/Events__Sewer` | data_handler | event |
| `Data/Events__Sunroom` | data_handler | event |
| `Data/Events__Temp` | data_handler | event |
| `Data/Events__Tent` | data_handler | event |
| `Data/Events__Town` | data_handler | event |
| `Data/Events__Trailer` | data_handler | event |
| `Data/Events__Trailer_Big` | data_handler | event |
| `Data/Events__WizardHouse` | data_handler | event |
| `Data/Events__Woods` | data_handler | event |
| `Data/ExtraDialogue` | data_handler | npc |
| `Data/FarmAnimals` | data_handler | animal |
| `Data/Fences` | data_handler | place |
| `Data/Festivals__fall16` | data_handler | festival |
| `Data/Festivals__fall27` | data_handler | festival |
| `Data/Festivals__FestivalDates` | data_handler | festival |
| `Data/Festivals__spring13` | data_handler | festival |
| `Data/Festivals__spring24` | data_handler | festival |
| `Data/Festivals__summer11` | data_handler | festival |
| `Data/Festivals__summer28` | data_handler | festival |
| `Data/Festivals__winter25` | data_handler | festival |
| `Data/Festivals__winter8` | data_handler | festival |
| `Data/Fish` | data_handler | fishing |
| `Data/FishPondData` | data_handler | animal |
| `Data/FloorsAndPaths` | data_handler | place |
| `Data/FruitTrees` | data_handler | farming |
| `Data/Furniture` | data_handler | place |
| `Data/GiantCrops` | data_handler | farming |
| `Data/HairData` | non_interactive | non_interactive |
| `Data/hats` | data_handler | equip |
| `Data/HomeRenovations` | data_handler | build |
| `Data/IncomingPhoneCalls` | data_handler | phone |
| `Data/JukeboxTracks` | non_interactive | non_interactive |
| `Data/LocationContexts` | data_handler | meta |
| `Data/Locations` | data_handler | meta |
| `Data/LostItemsShop` | data_handler | shop |
| `Data/Machines` | data_handler | machines |
| `Data/mail` | data_handler | mail |
| `Data/MakeoverOutfits` | data_handler | character |
| `Data/Mannequins` | data_handler | place |
| `Data/Minecarts` | data_handler | travel |
| `Data/Monsters` | data_handler | combat |
| `Data/MonsterSlayerQuests` | data_handler | quest |
| `Data/Movies` | data_handler | movie |
| `Data/MoviesReactions` | data_handler | movie |
| `Data/MuseumRewards` | data_handler | museum |
| `Data/NPCGiftTastes` | data_handler | npc |
| `Data/Objects` | data_handler | items |
| `Data/PaintData` | non_interactive | non_interactive |
| `Data/Pants` | data_handler | equip |
| `Data/PassiveFestivals` | data_handler | festival |
| `Data/Pets` | data_handler | animal |
| `Data/Powers` | data_handler | meta |
| `Data/Quests` | data_handler | quest |
| `Data/RandomBundles` | data_handler | bundle |
| `Data/SecretNotes` | data_handler | quest |
| `Data/Shirts` | data_handler | equip |
| `Data/Shops` | data_handler | shop |
| `Data/SpecialOrders` | data_handler | quest |
| `Data/TailoringRecipes` | data_handler | craft |
| `Data/Tools` | data_handler | tool |
| `Data/TriggerActions` | data_handler | trigger |
| `Data/Trinkets` | data_handler | equip |
| `Data/TV__CookingChannel` | data_handler | tv |
| `Data/TV__TipChannel` | data_handler | tv |
| `Data/Weapons` | data_handler | combat |
| `Data/WildTrees` | data_handler | farming |
| `Data/WorldMap` | data_handler | meta |
