"""An allowlisted one-property control channel for an owned mpv, not a general IPC server."""
import os
from pathlib import Path
import re
import shlex
import tempfile

SPEED_TO_CODE = {1.0:"1",1.25:"125",1.5:"150",2.0:"200"}
CODE_TO_SPEED = {v:k for k,v in SPEED_TO_CODE.items()}

SCRIPT=r'''
local mp = require("mp")
local command_path = root_dir .. "/speed.in"
local state_path = root_dir .. "/speed.out"
local rates = {["1"]=1,["125"]=1.25,["150"]=1.5,["200"]=2}
local serial, requested = 0, "1"
local started = mp.get_time()
local loaded, first, verified, presented = false, nil, false, false
mp.register_event("file-loaded", function() loaded=true; first=nil end)
local armed = false

local function report(reason)
    local actual = mp.get_property_number("speed", 1)
    local code = "1"
    for k,v in pairs(rates) do
        if math.abs(v-actual)<0.0001 then code=k; break end
    end
    local f=io.open(state_path,"wb")
    if f then
        f:write(tostring(serial) .. " " .. code .. " " .. reason .. "\n")
        f:close()
    end
end

local function tick()
    local action=io.open(root_dir .. "/action.in","rb")
    if action then
        local op=action:read(16)
        action:close()
        if op=="quit" then mp.commandv("quit");return end
        if op=="present" and candidate_playback and verified and not presented then
            presented=true
            mp.set_property_bool("window-minimized",false)
            mp.set_property_bool("mute",false)
            mp.set_property_bool("pause",false)
        end
    end
    if candidate_playback and loaded and not verified then
        local p=mp.get_property_number("time-pos",nil)
        if p and not mp.get_property_bool("paused-for-cache",false) then
            if first==nil then
                first=p
            elseif p-first>=0.14 then
                verified=true
                mp.set_property_bool("pause",true)
                local ready=io.open(root_dir .. "/playable","wb")
                if ready then ready:write("ready");ready:close() end
            end
        end
    end
    local f=io.open(command_path,"rb")
    if f then
        local raw=f:read(48) or ""
        f:close()
        local n,code=raw:match("^(%d+) ([0-9]+)%s*$")
        n=tonumber(n)
        if n and n>serial and rates[code] then
            serial,requested=n,code
            mp.set_property_number("speed",rates[code])
            report("ok")
        end
    end
    if not live_playback or mp.get_property_number("speed",1)<=1.001 then return end
    local pos=mp.get_property_number("time-pos",0) or 0
    if not armed then
        if mp.get_time()-started>=3 and pos>0 then armed=true end
        return
    end
    local dur=mp.get_property_number("duration",0) or 0
    if (dur==0 or dur-pos<30) and mp.get_property_bool("paused-for-cache",false) then
        mp.set_property_number("speed",1)
        report("edge")
    end
end
mp.add_periodic_timer(0.24,tick)
'''

def _lua_string(path):
    # Delimited literal, with an uncommon terminator so spaces stay literal.
    text=Path(path).as_posix()
    if "]====]" in text:
        raise ValueError("ruta de perfil no compatible")
    return "[====["+text+"]====]"

class PlayerSpeed:
    def __init__(self,live=False,candidate=False):
        self._temp=tempfile.TemporaryDirectory(prefix="twitchlite-speed-")
        self.root=Path(self._temp.name)
        self.candidate=bool(candidate)
        self.script=self.root/"speed.lua"
        self.script.write_text("local root_dir="+_lua_string(self.root)+"\n"+
            "local live_playback="+("true" if live else "false")+"\n"+
            "local candidate_playback="+("true" if self.candidate else "false")+"\n"+SCRIPT,encoding="utf-8")
        self.serial=0
        self.closed=False

    def decorate(self,args):
        dest=list(args)
        options=["--script="+self.script.as_posix()]
        if self.candidate:
            options += ["--window-minimized=yes","--focus-on=never","--mute=yes","--pause=no"]
        if "--player-args" in dest:
            i=dest.index("--player-args")+1
            dest[i]+=" "+" ".join(shlex.quote(x) for x in options)
        else:
            dest[1:1]=options
        return dest

    def request(self,speed):
        if self.closed:
            return False
        code=SPEED_TO_CODE.get(float(speed))
        if code is None:
            raise ValueError("velocidad no permitida")
        n=self.serial+1
        tmp=self.root/"speed.new"
        tmp.write_text(f"{n} {code}\n",encoding="ascii")
        os.replace(tmp,self.root/"speed.in")
        self.serial=n
        return True

    def playable(self):
        if self.closed or not self.candidate:
            return False
        try:
            return (self.root/"playable").read_bytes()==b"ready"
        except OSError:
            return False

    def action(self,name):
        if name not in ("present","quit") or self.closed:
            return False
        tmp=self.root/"action.new"
        tmp.write_text(name,encoding="ascii")
        os.replace(tmp,self.root/"action.in")
        return True

    def readback(self):
        if self.closed:
            return None
        try:
            with (self.root/"speed.out").open("r",encoding="ascii") as f:
                raw=f.read(48)
        except (OSError,UnicodeError):
            return None
        m=re.fullmatch(r"(\d+) (1|125|150|200) (ok|edge)\s*",raw)
        if m and int(m[1])==self.serial:
            return int(m[1]),CODE_TO_SPEED[m[2]],m[3]
        return None

    def close(self):
        if not self.closed:
            self.closed=True
            try:
                self._temp.cleanup()
            except OSError:
                pass
