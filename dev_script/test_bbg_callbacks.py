"""Offline BBG gameplay callback regressions. Requires lupa with Lua 5.3."""
from pathlib import Path
import re
import unittest

from lupa.lua53 import LuaRuntime


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
GAME = (SCRIPTS / "bbg_script.lua").read_text(encoding="utf-8-sig")
UI = (SCRIPTS / "bbg_uitogameplay.lua").read_text(encoding="utf-8-sig")


def function(source, name):
    start = source.index("function " + name + "(")
    end = source.index("\nend", start)
    return re.sub(r":\s*(?:number|object|table|string)\b", "", source[start:end+4]) + "\n"


class BBGCallbacks(unittest.TestCase):
    def test_one_per_city_uses_assigned_city(self):
        lua = LuaRuntime()
        lua.execute("""
        local limited_ui_table = {[4]="PARK", [5]="MUSEUM"}
        Players={[0]={IsMajor=function() return true end}}
        function city(owner,id)
            return {GetOwner=function() return owner end, GetID=function() return id end}
        end
        local a,b,c = city(0,1),city(0,2),city(1,1)
        CityManager={GetCityAt=function() return a end}
        local assignments={[0]=a,b,c,a,a,nil}
        local types={[0]=4,4,4,4,5,4}
        Map={GetAdjacentPlot=function(x,y,i)
            return {i=i,GetImprovementType=function() return types[i] end}
        end}
        Cities={GetPlotPurchaseCity=function(plot) return assignments[plot.i] end}
        local removed={}
        ImprovementBuilder={SetImprovementType=function(plot,kind)
            assert(kind==-1)
            table.insert(removed,plot.i)
        end}
        """ + function(GAME, "OnCityBuiltExtraUiClean") + """
        OnCityBuiltExtraUiClean(0,1,1,1)
        assert(#removed==1 and removed[1]==3)
        """)


if __name__ == "__main__":
    unittest.main()
