# 星露谷交互总清单（从真实代码/数据生成）
生成脚本：`scripts/tools/inventory_interactions.py`
## 数据规模
- 插件可执行工具：**57** 个（`game_mod/Tools.cs`）
- 导出的游戏 Data 表：**123** 张
- 实际地点地图：**88** 张；原始 Maps 资产：**259** 张
- 地图 Action/TouchAction 条目：**629** 个；唯一动作前缀：**136** 种
- Data/Objects：**807** 个；Data/Shops：**77** 家 / **897** 条商品
- 事件脚本：**258** 段（45 张事件表）；节日数据：**9** 张

## A. 插件真实可执行工具（57）
| 工具 | 说明 |
|---|---|
| `move_to` | 走到当前地点的某一格（自动寻路）。 |
| `cross_warp` | 触发当前地图上 (x,y) 的真实 Warp 入口完成换图（走游戏自己的 Warp/TouchAction，不是寻路；走到入口由 MoveDecision 负责）。heal=tru |
| `walk_path` | 沿给定格子序列一次性连续走完整段（不逐格停顿，MoveDecision v3 批量执行用）。tiles 必须是 [[x,y],...]，从当前位置四邻相接开始，最多 64 格；遇阻 |
| `travel_to` | 自动走到另一个地点（会自动经过多个地图、开门）。地点用英文内部名，如 Farm、FarmHouse、Town、SeedShop(皮埃尔杂货店)、Blacksmith(铁匠)、Sci |
| `use_tool` | 走到目标格旁边并对它使用工具。工具可写：axe/hoe/pickaxe/watering_can/scythe/weapon，或背包序号。可以砍树、敲石头、锄地、浇水、给水壶灌水（ |
| `interact` | 走到目标旁边并按“动作键”：和村民聊天、开门、捡采集品、收获作物、收取机器产物、读邮箱、看告示板。传 npc 名字可以自动追着村民走。传 item 则先拿着该物品再交互（用于送礼、 |
| `place_item` | 把背包里的物品放到某一格（种单颗种子、施肥、放置箱子/稻草人/机器等）。 |
| `till_area` | 用锄头开垦一个矩形区域里所有能开垦的空地（最多80格）。区域里有石头杂草的格子会跳过，先用 clear_area。 |
| `plant_seeds` | 在空耕地上批量播种（或施肥）。不给区域就在本地点所有空耕地上按由近到远播种。 |
| `water_crops` | 给本地点所有需要浇水的作物浇水（水壶空了会自动去最近的水源灌水）。 |
| `harvest_crops` | 收获本地点所有成熟的作物（需要镰刀的会自动用镰刀）。 |
| `clear_area` | 清理一个矩形区域里的杂物：石头用镐、杂草和草用镰刀、树枝/树苗/树桩用斧头、远古斑点用锄头。默认不砍大树。一次最多60处。 |
| `ship_items` | 把物品放进农场的出货箱（每晚自动结算成钱）。不在农场会自动走回农场。 |
| `store_items` | 把背包里的东西存进箱子，腾出背包（工具和武器只存写了全名的，比如“训练用鱼竿”；整理背包更推荐 tidy_backpack）。不传坐标就用本地点最近的箱子。 |
| `festival` | 参加节日：enter 走去节日地点并入场（节日开放时间内）；greet 和在场的村民挨个打招呼（节日上说话也加好感）； |
| `tidy_backpack` | 整理背包：每类工具只留最好的一把（低级鱼竿、多余的武器等存起来），身上留吃的（料理；不够两样时再留回血最多的普通食物）、种子、肥料、鱼饵钓具、炸弹、任务物品、要摆放的机器， |
| `take_items` | 从箱子里取东西回背包。结果会列出箱子里还有什么。 |
| `eat` | 吃掉背包里的食物恢复体力和生命。 |
| `open_shop` | 在商店所在地点打开商店界面（店主要在场、在营业时间）。不传 shop_id 就自动判断：SeedShop→杂货店，Blacksmith→铁匠，ScienceHouse→木匠，Fis |
| `buy` | 在已打开的商店里购买。 |
| `sell` | 在已打开的商店里出售背包物品（立即得钱，价格和出货箱一样）。 |
| `craft` | 用已学会的配方制作物品（如 Chest 箱子、Scarecrow 稻草人、Basic Fertilizer 肥料）。 |
| `dialogue` | 推进当前对话框；如果是选择题，传 choice 选项序号。 |
| `menu_click` | 点击当前界面里的某个可点击元素（序号见“当前界面”）。 |
| `close_menu` | 关闭当前界面/信件/商店，或确认提示。 |
| `force_clear_ui` | 硬兜底：强制关闭任何卡住的界面/对话框（close_menu 清不掉时用）。 |
| `choose_profession` | 升级时选择职业。 |
| `skip_event` | 跳过当前可以跳过的剧情事件。 |
| `leave_festival` | 离开正在参加的节日（复活节、花舞节等）。节日里时间停止、普通的移动/干活工具都不能用；离开后游戏会把你送回去（时间按游戏规则推进）。 |
| `fishing_spots` | 只读：列出玩家附近真实可钓的站位（站得住、面朝水、离岸距离），返回 JSON。不做任何移动——走过去由 MoveDecision 负责。 |
| `fish` | 钓鱼：自动在附近找岸边、抛竿、等咬钩、提竿并完成钓鱼小游戏，连钓多次。需要背包里有鱼竿。每次抛竿约消耗 8 体力、几十分钟游戏时间。也可以指定站立坐标和朝向。 |
| `care_animals` | 照顾所有动物：自动走进每个鸡舍/畜棚，捡蛋和羊毛等地上的产物、清空自动采集器、给食槽放干草（用筒仓里的干草）、摸每只动物、用挤奶桶/剪刀收奶和毛，最后处理农场上在外面的动物。每天做 |
| `gift_info` | 查询村民的送礼喜好（最爱/喜欢/讨厌）、生日、好感和本周送礼次数，以及背包里哪些东西他喜欢。不花游戏时间。 |
| `give_gift` | 给村民送礼：村民不在当前地点会自动找过去。每人每天 1 次、每周 2 次（生日不限）；生日送最爱的礼物效果 8 倍。送之前最好用 gift_info 确认他喜欢。送花束开始恋爱、送 |
| `donate_museum` | 去博物馆（ArchaeologyHouse，8:00-18:00）把背包里所有还没捐过的矿物/古物捐掉，并领取捐赠奖励（种子、配方、家具等）。 |
| `bundle_info` | 查看社区中心收集包：每个包还缺哪些材料、背包里有哪些能交。all=true 时也列出还没解锁的区域。 |
| `donate_bundles` | 去社区中心把背包里能交的材料全部交进收集包，完成的收集包会自动领奖励，整个房间完成时会播放修复过场。 |
| `cook` | 在厨房做菜（农舍升级后才有厨房；不在家会自动回家）。背包和冰箱里的材料都能用。不传 recipe 或写错时会列出已学会的菜谱和材料、标出现在能做的。料理回体力回血多，也是好礼物。 |
| `check_crab_pots` | 收当前地点（或指定地点）所有蟹笼里的东西，并给没鱼饵的蟹笼放鱼饵。蟹笼用 place_item 放在水面上（紧挨岸边）。 |
| `fight` | 打附近的怪物：自动靠近、挥最好的武器，生命低时自动吃回血食物；没有食物会停下让你撤退。最长约 2 分钟。 |
| `explore_mine` | 自动下矿洞：打附近的怪、用镐敲石头找楼梯、下楼，下够 levels 层或体力/生命/时间不够时停下。在矿洞外会先去矿洞入口；start_level 可用电梯直达（5 的倍数且到过） |
| `leave_mine` | 离开矿洞：走到上一层的梯子并确认离开，回到矿洞入口（矿洞里回家/去别处之前必须先调用）。 |
| `upgrade_tool` | 找铁匠 Clint（Blacksmith）升级工具（花钱+矿锭，2 天后取，期间工具不能用），或者领取已经升级好的工具（tool 可省略）。建议在下雨天升级水壶。 |
| `crack_geodes` | 找铁匠 Clint（Blacksmith，9:00-16:00）砸晶球，每个 25g，返回开出了什么。会自己走过去，不用打开界面。 |
| `quest_board` | 去镇上皮埃尔店门口的告示板查看今天的委托任务；accept=true 接受（2 天内完成，有报酬和好感）。 |
| `buy_animal` | 去 Marnie 的牧场（AnimalShop）买动物，自动放进有空位的鸡舍/畜棚并起名。不传 type 会列出能买的动物和价格。 |
| `build` | 找木匠 Robin（ScienceHouse）在农场建造或升级建筑（鸡舍 Coop、畜棚 Barn、筒仓 Silo 等；Big Coop 等是升级）。不传 x,y 会在农舍附近自动 |
| `upgrade_house` | 找 Robin 升级农舍：第一次 10000g+450木材，升级后有厨房（可以 cook）和冰箱。 |
| `sleep` | 回家上床睡觉，结束这一天（会自动走回农舍）。体力恢复，作物生长。必须在凌晨2点前睡觉，否则会晕倒并损失金钱。会等到第二天早上（结算界面确认完）才返回。 |
| `watch_tv` | 回家看电视：走到电视前打开，选频道（默认天气预报），看一会儿再关掉。节目内容会写进结果。 |
| `wait` | 原地等待若干游戏分钟（10~600），比如等商店开门。 |
| `say` | 联机时在游戏聊天里说一句话，其他玩家能看到。只有联机时能用。 |
| `set_name` | 给孩子或者刚出生的动物起名（弹出起名界面时用）。 |
| `set_mode` | 切换联机模式：别的玩家让你换模式时用，会在聊天里说一声。solo 自己玩、command 主要听指令、hybrid 指令做完接着自己玩。别人没要求就不要自己换。只有联机时能用。 |
| `wait_chat` | 联机时等别人说话：有人说话就立刻返回，最多等 seconds 秒（5~300）。闲着等吩咐时用。 |
| `follow` | 联机时跟着别的玩家走，换地图也会跟过去，有人说话、出现剧情或界面就停下。只有联机时能用。 |
| `propose` | 联机时拿结婚戒指向别的玩家求婚：自动走到对方旁边，对方的窗口里会弹问题，等对方回答（最多 2 分钟）。背包里要有结婚戒指。先用 say 说一声。只有联机时能用。 |

## B. 地图 Action/TouchAction 前缀
| 前缀 | 出现次数 | 含义/覆盖 |
|---|---:|---|
| `Message` | 291 | 看板/告示文本 |
| `Door` | 30 | 门 |
| `LockedDoorWarp` | 30 | 上锁门 |
| `Notes` | 21 | 游戏 Action 脚本 |
| `DropBox` | 15 | 游戏 Action 脚本 |
| `Garbage` | 9 | 游戏 Action 脚本 |
| `Letter` | 7 | 信件 |
| `Buy` | 6 | 商店/购买 |
| `Crystal` | 5 | 游戏 Action 脚本 |
| `playSound` | 5 | 游戏 Action 脚本 |
| `NPCMessage` | 4 | NPC 专属对话 |
| `PoolEntrance` | 4 | 游戏 Action 脚本 |
| `ClubCards` | 4 | 游戏 Action 脚本 |
| `ClubSlots` | 4 | 游戏 Action 脚本 |
| `ElliottPiano` | 4 | 游戏 Action 脚本 |
| `Warp` | 4 | 换图/门/楼梯 |
| `EnterSewer` | 4 | 游戏 Action 脚本 |
| `MagicWarp` | 4 | 游戏 Action 脚本 |
| `WomensLocker` | 3 | 游戏 Action 脚本 |
| `MensLocker` | 3 | 游戏 Action 脚本 |
| `FixRaccoonStump` | 3 | 游戏 Action 脚本 |
| `HospitalShop` | 3 | 游戏 Action 脚本 |
| `BananaShrine` | 3 | 游戏 Action 脚本 |
| `Starpoint` | 3 | 游戏 Action 脚本 |
| `Concessions` | 3 | 游戏 Action 脚本 |
| `Saloon` | 3 | 游戏 Action 脚本 |
| `Yoba` | 3 | 游戏 Action 脚本 |
| `TownMailbox` | 3 | 游戏 Action 脚本 |
| `ConditionalDoor` | 2 | 游戏 Action 脚本 |
| `AnimalShop` | 2 | 游戏 Action 脚本 |
| `ChangeOutOfSwimsuit` | 2 | 游戏 Action 脚本 |
| `ChangeIntoSwimsuit` | 2 | 游戏 Action 脚本 |
| `BrokenBeachBridge` | 2 | 游戏 Action 脚本 |
| `ClubComputer` | 2 | 游戏 Action 脚本 |
| `legendarySword` | 2 | 游戏 Action 脚本 |
| `DesertBus` | 2 | 游戏 Action 脚本 |
| `SandDragon` | 2 | 游戏 Action 脚本 |
| `none` | 2 | 游戏 Action 脚本 |
| `DesertFishingBoard` | 2 | 游戏 Action 脚本 |
| `DesertVendor` | 2 | 游戏 Action 脚本 |
| `DesertShadyGuy` | 2 | 游戏 Action 脚本 |
| `DesertCactusMan` | 2 | 游戏 Action 脚本 |
| `FaceDirection` | 2 | 游戏 Action 脚本 |
| `Sleep` | 2 | 游戏 Action 脚本 |
| `MasteryRoom` | 2 | 游戏 Action 脚本 |
| `Tailoring` | 2 | 游戏 Action 脚本 |
| `DyePot` | 2 | 游戏 Action 脚本 |
| `Gourmand` | 2 | 游戏 Action 脚本 |
| `kitchen` | 2 | 游戏 Action 脚本 |
| `FieldOfficeSurvey` | 2 | 游戏 Action 脚本 |
| `FieldOfficeDesk` | 2 | 游戏 Action 脚本 |
| `JojaShop` | 2 | Joja 商店 |
| `Mine` | 2 | 矿洞入口/电梯 |
| `MinecartTransport` | 2 | 游戏 Action 脚本 |
| `Theater_Doors` | 2 | 游戏 Action 脚本 |
| `CraneGame` | 2 | 游戏 Action 脚本 |
| `Theater_Exit` | 2 | 游戏 Action 脚本 |
| `QiChallengeBoard` | 2 | 游戏 Action 脚本 |
| `SummitBoulder` | 2 | 游戏 Action 脚本 |
| `Jukebox` | 2 | 游戏 Action 脚本 |
| `ColaMachine` | 2 | 游戏 Action 脚本 |
| `DogStatue` | 2 | 游戏 Action 脚本 |
| `Shop` | 2 | 商店 |
| `WarpCommunityCenter` | 2 | 游戏 Action 脚本 |
| `Bookseller` | 2 | 游戏 Action 脚本 |
| `Billboard` | 2 | 游戏 Action 脚本 |
| `TunnelSafe` | 2 | 游戏 Action 脚本 |
| `ForestPylon` | 2 | 游戏 Action 脚本 |
| `AdventureShop` | 1 | 游戏 Action 脚本 |
| `Rearrange` | 1 | 游戏 Action 脚本 |
| `Gunther` | 1 | 游戏 Action 脚本 |
| `WarpWomensLocker` | 1 | 游戏 Action 脚本 |
| `WarpMensLocker` | 1 | 游戏 Action 脚本 |
| `Blacksmith` | 1 | 游戏 Action 脚本 |
| `BoatTicket` | 1 | 游戏 Action 脚本 |
| `None` | 1 | 游戏 Action 脚本 |
| `SpecialWaterDroppable` | 1 | 游戏 Action 脚本 |
| `ClubShop` | 1 | 游戏 Action 脚本 |
| `BuyQiCoins` | 1 | 游戏 Action 脚本 |
| `ClubSeller` | 1 | 游戏 Action 脚本 |
| `DesertFestivalMineExplanation` | 1 | 游戏 Action 脚本 |
| `DesertMarlon` | 1 | 游戏 Action 脚本 |
| `DesertScholar` | 1 | 游戏 Action 脚本 |
| `DesertGil` | 1 | 游戏 Action 脚本 |
| `DesertEggShop` | 1 | 游戏 Action 脚本 |
| `DesertFood` | 1 | 游戏 Action 脚本 |
| `DesertRacerMan` | 1 | 游戏 Action 脚本 |
| `MakeoverBox` | 1 | 游戏 Action 脚本 |
| `DesertMakeover` | 1 | 游戏 Action 脚本 |
| `Emote` | 1 | 游戏 Action 脚本 |
| `ElliottBook` | 1 | 游戏 Action 脚本 |
| `WarpBoatTunnel` | 1 | 游戏 Action 脚本 |
| `Bobbers` | 1 | 游戏 Action 脚本 |
| `EmilyRoomObject` | 1 | 游戏 Action 脚本 |
| `Sleep2` | 1 | 游戏 Action 脚本 |
| `Parrot` | 1 | 游戏 Action 脚本 |
| `LeaveIsland` | 1 | 游戏 Action 脚本 |
| `CrystalCaveActivate` | 1 | 游戏 Action 脚本 |
| `JoinJoja` | 1 | 游戏 Action 脚本 |
| `LeoParrot` | 1 | 游戏 Action 脚本 |
| `MayorFridge` | 1 | 游戏 Action 脚本 |
| `PrizeMachine` | 1 | 游戏 Action 脚本 |
| `LedgerBook` | 1 | 游戏 Action 脚本 |
| `DivorceBook` | 1 | 游戏 Action 脚本 |
| `LostAndFound` | 1 | 游戏 Action 脚本 |
| `MasteryCave_Foraging` | 1 | 游戏 Action 脚本 |
| `MasteryCave_Farming` | 1 | 游戏 Action 脚本 |
| `MasteryCave_Fishing` | 1 | 游戏 Action 脚本 |
| `MasteryCave_Combat` | 1 | 游戏 Action 脚本 |
| `MasteryCave_Mining` | 1 | 游戏 Action 脚本 |
| `MasteryCave_Pedestal` | 1 | 游戏 Action 脚本 |
| `GrandpaMasteryNote` | 1 | 游戏 Action 脚本 |
| `MineElevator` | 1 | 游戏 Action 脚本 |
| `Theater_Poster` | 1 | 游戏 Action 脚本 |
| `QiGemShop` | 1 | 游戏 Action 脚本 |
| `QiCat` | 1 | 游戏 Action 脚本 |
| `WitchCaveBlock` | 1 | 游戏 Action 脚本 |
| `RailroadBox` | 1 | 游戏 Action 脚本 |
| `Arcade_Prairie` | 1 | 游戏 Action 脚本 |
| `Arcade_Minecart` | 1 | 游戏 Action 脚本 |
| `Carpenter` | 1 | 游戏 Action 脚本 |
| `'The` | 1 | 游戏 Action 脚本 |
| `Warp_Sunroom_Door` | 1 | 游戏 Action 脚本 |
| `BuyBackpack` | 1 | 背包升级 |
| `MagicalSeal` | 1 | 游戏 Action 脚本 |
| `SkullDoor` | 1 | 游戏 Action 脚本 |
| `HMTGF` | 1 | 游戏 Action 脚本 |
| `DwarfGrave` | 1 | 游戏 Action 脚本 |
| `IceCreamStand` | 1 | 游戏 Action 脚本 |
| `EvilShrineCenter` | 1 | 游戏 Action 脚本 |
| `EvilShrineLeft` | 1 | 游戏 Action 脚本 |
| `EvilShrineRight` | 1 | 游戏 Action 脚本 |
| `MagicInk` | 1 | 游戏 Action 脚本 |
| `WizardHatch` | 1 | 游戏 Action 脚本 |
| `WizardBook` | 1 | 游戏 Action 脚本 |
| `WizardShrine` | 1 | 游戏 Action 脚本 |

## C. 游戏数据覆盖的交互面
| 表 | 数量 | 对应交互 |
|---|---:|---|
| `Data/Objects` | 807 | 物品：吃/送/种/放置/加工/出货 |
| `Data/BigCraftables` | 182 | 大型可放置物/机器 |
| `Data/Machines` | 39 | 机器加工规则 |
| `Data/Crops` | 50 | 作物：播种/浇水/收获 |
| `Data/FruitTrees` | 8 | 果树 |
| `Data/WildTrees` | 11 | 野生树：砍伐/树液 |
| `Data/Shops` | 77 | 商店买卖 |
| `Data/Characters` | 48 | NPC 对话/送礼/日程 |
| `Data/NPCGiftTastes` | 39 | NPC 礼物偏好 |
| `Data/Quests` | 66 | 任务接取/完成 |
| `Data/SpecialOrders` | 33 | 特殊订单 |
| `Data/mail` | 179 | 邮件/信件 |
| `Data/CraftingRecipes` | 150 | 制作 |
| `Data/CookingRecipes` | 81 | 烹饪 |
| `Data/Fish` | 74 | 钓鱼 |
| `Data/Monsters` | 51 | 战斗 |
| `Data/Tools` | 37 | 工具使用 |
| `Data/Weapons` | 67 | 武器 |
| `Data/Buildings` | 25 | 建造/升级建筑 |
| `Data/HomeRenovations` | 18 | 农舍改造 |
| `Data/Festivals__FestivalDates` | 8 | 节日日期 |
| `Data/Minecarts` | 1 | 矿车 |
| `Data/TriggerActions` | 31 | 进入地点触发动作 |
| `Data/RandomBundles` | 5 | 随机收集包 |
| `Data/Bundles` | 31 | 社区中心收集包 |
| `Data/Pets` | 3 | 宠物 |
| `Data/FarmAnimals` | 14 | 动物：抚摸/喂/收 |
| `Data/SecretNotes` | 38 | 秘密纸条 |
| `Data/Movies` | 8 | 电影院 |
| `Data/TV__CookingChannel` | 32 | 电视烹饪 |
| `Data/TV__TipChannel` | 64 | 电视提示 |

## D. 对象类型分布（Data/Objects）
| Type | 数量 |
|---|---:|
| Basic | 248 |
| Litter | 92 |
| Cooking | 85 |
| Fish | 83 |
| Crafting | 69 |
| Minerals | 53 |
| Seeds | 52 |
| Arch | 42 |
| asdf | 33 |
| Ring | 31 |
| Quest | 18 |
| interactive | 1 |

## E. 目前执行层没有覆盖的交互
- `Data/Objects` 里 807 个物品的“具体使用效果”没有统一原语；现在只有 eat/place/ship/gift/seed 等少数。
- `upgrade_tool` / `upgrade_house` 在 Mod 里有工具，但 `PRIMITIVE_TO_TOOL` 没映射，WT 输出也执行不了。
- `BuyBackpack` 只是柜台 Action，没有 `buy_backpack` 原语；NPC 不会主动升级背包。
- 机器（Data/Machines、BigCraftables）没有通用“放原料→取产物”任务。
- 家具/墙纸/地板/帽子/衣服/鱼缸/电影院等装饰交互没有任务层。
- 任务板、信箱、电视、矿车、垃圾桶等地图 Action 只有零散工具覆盖。
- 节日/事件脚本里的分支选择只靠 UI LLM，缺事件命令级建模。
