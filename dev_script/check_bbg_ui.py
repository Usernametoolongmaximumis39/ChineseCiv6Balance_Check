"""Exercise the loaded BBG UI scripts with Lua 5.3 and minimal UI stand-ins."""
import re
from pathlib import Path

from lupa.lua53 import LuaRuntime


UI = Path(__file__).resolve().parents[1] / "ui" / "replacements"


def source(path):
    text = (UI / path).read_text(encoding="utf-8-sig")
    return re.sub(r":\s*(?:ifunction|number|table|boolean|string)\b(?!\s*\()", "", text)


def check_routes():
    lua = LuaRuntime()
    lua.execute(source("tradesupport.lua"))
    lua.execute("""
        local trade = setmetatable({}, {__index=function()
            return function() return {0, 0, 0} end
        end})
        trade.CalculateOriginYieldsFromPotentialRoute = function() return {4, 0, 2} end
        local function getTrade()
            return {GetInternationalYieldModifier=function() return 1.5 end}
        end
        Game = {GetTradeManager=function() return trade end, GetLocalPlayer=function() return 0 end}
        Locale = {Lookup=function(k) return k end}
        local minor, owner, established, govType = true, 0, true, 1
        Players = {[0]={GetTrade=getTrade}, [1]={GetTrade=getTrade},
                   [7]={GetTrade=getTrade, IsMinor=function() return minor end}}
        GameInfo = {
            Yields={[0]={YieldType="YIELD_FOOD"}, [1]={YieldType="YIELD_PRODUCTION"},
                    [2]={YieldType="YIELD_GOLD"}},
            Modifiers={CS_AMANI_GIVES_2_FOOD_MODIFIER_BBG={}},
            Governors={GOVERNOR_THE_AMBASSADOR={Index=1}}
        }
        local gov = {GetType=function() return govType end, GetOwner=function() return owner end,
                     IsEstablished=function() return established end}
        local origin = {GetOwner=function() return 0 end, GetID=function() return 1 end,
                        GetReligion=function() return {GetMajorityReligion=function() return -1 end} end}
        local dest = {GetOwner=function() return 7 end, GetID=function() return 2 end,
                      GetAllAssignedGovernors=function() return {gov} end, GetName=function() return "CS" end}
        local function check(isDest, food, production, gold)
            local info = GetYieldsForRoute(origin, dest, isDest)
            local y = info.kYieldValues
            assert(y[1]==food and y[2]==production and y[3]==gold, table.concat(y,","))
            return info.TooltipText
        end
        assert(check(false,8,2,3):find("LOC_ROUTECHOOSER_YIELD_SOURCE_BONUSES"))
        check(true,0,0,0)
        minor=false check(false,6,0,3)
        minor=true owner=1 check(false,6,0,3)
        owner=0 established=false check(false,6,0,3)
        established=true govType=2 check(false,6,0,3)
        govType=1 GameInfo.Modifiers={} check(false,6,0,3)
    """)
    # Exercise the chooser up to SetSelected, without loading the entire Firaxis UI.
    chooser = source("compatibility/traderoutechooser.lua")
    start = chooser.index("function AddCityToDestinationStack(")
    stop = chooser.index("-- Setup city banner", start)
    lua.execute(chooser[start:stop] + "end")
    lua.execute("""
        UI = {GetColorValue=function() end}
        local selected
        m_RouteChoiceIM = {GetInstance=function() return {SelectorBrace={SetColor=function() end},
            Button={SetSelected=function(_,x) selected=x end}} end}
        local function city(player, id)
            return {GetID=function() return id end, GetOwner=function() return player end,
                    GetName=function() return "Same Name" end}
        end
        GetDestinationCity=function() return city(1,2) end
        GetOriginCity=function() return city(0,1) end
        AddCityToDestinationStack(city(1,2)) assert(selected==true)
        AddCityToDestinationStack(city(2,2)) assert(selected==false)
        AddCityToDestinationStack(city(1,3)) assert(selected==false)
        GetOriginCity=function() return nil end
        AddCityToDestinationStack(city(1,2)) assert(selected==false)
    """)


if __name__ == "__main__":
    check_routes()
    print("BBG UI checks passed")
