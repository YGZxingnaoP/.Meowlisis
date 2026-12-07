# -*- coding: utf-8 -*-
"""地图 Action/TouchAction 的本地路由。

不按 136 个前缀写 136 个分支：只把前缀分成 4 类，真正落地统一走
`interact`（由 Mod 调游戏自己的 checkAction）或 travel/UI 后处理。
未知前缀也走 generic_interact，不会静默丢弃。
"""
from __future__ import annotations

TRAVEL_PREFIXES = {
    "Warp", "Door", "LockedDoorWarp", "MagicWarp", "ConditionalDoor", "Mine",
    "MineElevator", "Elevator", "MinecartTransport", "DesertBus", "BoatTicket",
    "BoatTunnel", "WarpBoatTunnel", "LeaveIsland", "Theater_Doors", "Theater_Exit",
    "Taxi", "Warp_Sunroom_Door", "WarpCommunityCenter", "WarpWomensLocker",
    "WarpMensLocker", "SkullDoor", "ForestPylon", "ChangeOutOfSwimsuit",
    "ChangeIntoSwimsuit", "PoolEntrance", "WomensLocker", "MensLocker",
}

SHOP_PREFIXES = {
    "Buy", "Shop", "JojaShop", "BuyBackpack", "Buy Animal", "Buy Random Furniture",
    "HospitalShop", "AdventureShop", "Blacksmith", "Carpenter", "AnimalShop",
    "Bookseller", "DesertEggShop", "DesertVendor", "DesertFood", "IceCreamStand",
    "Saloon", "Concessions", "TravelingMerchant", "ClubShop", "ClubSeller",
    "BuyQiCoins", "QiGemShop", "LostAndFound", "Carpenter",
}

UI_PREFIXES = {
    "Message", "Notes", "Letter", "NPCMessage", "Billboard", "TownMailbox", "Mailbox",
    "DropBox", "Garbage", "Trash", "Dialogue", "Jukebox", "TV", "Arcade_Prairie",
    "Arcade_Minecart", "CraneGame", "ClubSlots", "ClubCards", "ClubComputer",
    "Tailoring", "DyePot", "kitchen", "Gourmand", "MakeoverBox", "DesertMakeover",
    "Crystal", "CrystalCaveActivate", "PrizeMachine", "Rearrange", "Emote",
    "ElliottPiano", "ElliottBook", "Bobbers", "EmilyRoomObject", "MayorFridge",
    "LedgerBook", "DivorceBook", "LostAndFound", "Theater_Poster", "QiCat",
}


def classify_action(prefix: str) -> str:
    """返回 travel|shop|ui|generic_interact。"""
    p = str(prefix or "").strip()
    if not p or p in ("none", "None", "Action"):
        return "generic_interact"
    if p in TRAVEL_PREFIXES or p.startswith(("Warp", "Door", "LockedDoor", "MagicWarp")):
        return "travel"
    if p in SHOP_PREFIXES or p.startswith(("Buy", "Shop", "JojaShop")):
        return "shop"
    if p in UI_PREFIXES or p.startswith(("Arcade", "Club", "MasteryCave", "FieldOffice")):
        return "ui"
    return "generic_interact"
