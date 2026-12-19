"""Native window overlay: opt-in, restricted to TwitchLite-owned mpv."""
import ctypes as C
import ctypes.wintypes as W
import os
import time
import math
import re
import zlib
import tkinter as tk
from tkinter import font as tkfont

U=C.WinDLL("user32",use_last_error=True)
K=C.WinDLL("kernel32",use_last_error=True)
ENUM=C.WINFUNCTYPE(W.BOOL,W.HWND,W.LPARAM)
LONGPTR=C.c_ssize_t
INVALID=C.c_void_p(-1).value
KEY="#010203"
GRIP_MARGIN=16
GRIP_HIDE_SEC=1.0

class Entry(C.Structure):
    _fields_=[("size",W.DWORD),("usage",W.DWORD),("pid",W.DWORD),("heap",C.c_size_t),
              ("module",W.DWORD),("threads",W.DWORD),("parent",W.DWORD),("priority",W.LONG),
              ("flags",W.DWORD),("exe",W.WCHAR*260)]

def bind(lib,name,args,res):
    f=getattr(lib,name)
    f.argtypes=args
    f.restype=res
    return f

snap=bind(K,"CreateToolhelp32Snapshot",[W.DWORD,W.DWORD],W.HANDLE)
first=bind(K,"Process32FirstW",[W.HANDLE,C.POINTER(Entry)],W.BOOL)
next_entry=bind(K,"Process32NextW",[W.HANDLE,C.POINTER(Entry)],W.BOOL)
close=bind(K,"CloseHandle",[W.HANDLE],W.BOOL)
enum=bind(U,"EnumWindows",[ENUM,W.LPARAM],W.BOOL)
visible=bind(U,"IsWindowVisible",[W.HWND],W.BOOL)
is_window=bind(U,"IsWindow",[W.HWND],W.BOOL)
minimized=bind(U,"IsIconic",[W.HWND],W.BOOL)
get_pid=bind(U,"GetWindowThreadProcessId",[W.HWND,C.POINTER(W.DWORD)],W.DWORD)
client=bind(U,"GetClientRect",[W.HWND,C.POINTER(W.RECT)],W.BOOL)
origin=bind(U,"ClientToScreen",[W.HWND,C.POINTER(W.POINT)],W.BOOL)
foreground=bind(U,"GetForegroundWindow",[],W.HWND)
ancestor=bind(U,"GetAncestor",[W.HWND,W.UINT],W.HWND)
get_style=bind(U,"GetWindowLongPtrW",[W.HWND,C.c_int],LONGPTR)
set_style=bind(U,"SetWindowLongPtrW",[W.HWND,c_int:=C.c_int,LONGPTR],LONGPTR)
layer=bind(U,"SetLayeredWindowAttributes",[W.HWND,W.DWORD,W.BYTE,W.DWORD],W.BOOL)
set_pos=bind(U,"SetWindowPos",[W.HWND,W.HWND,c_int,c_int,c_int,c_int,W.UINT],W.BOOL)
show=bind(U,"ShowWindow",[W.HWND,c_int],W.BOOL)
get_rect=bind(U,"GetWindowRect",[W.HWND,C.POINTER(W.RECT)],W.BOOL)
get_owner=bind(U,"GetWindow",[W.HWND,W.UINT],W.HWND)
monitor_from_window=bind(U,"MonitorFromWindow",[W.HWND,W.DWORD],W.HANDLE)

class MonitorInfo(C.Structure):
    _fields_=[("cbSize",W.DWORD),("rcMonitor",W.RECT),("rcWork",W.RECT),("flags",W.DWORD)]

monitor_info=bind(U,"GetMonitorInfoW",[W.HANDLE,C.POINTER(MonitorInfo)],W.BOOL)
set_fg=bind(U,"SetForegroundWindow",[W.HWND],W.BOOL)
cursor_pos=bind(U,"GetCursorPos",[C.POINTER(W.POINT)],W.BOOL)
async_key=bind(U,"GetAsyncKeyState",[c_int],C.c_short)

LAYERED, TRANSPARENT, NOACTIVATE, TOOLWINDOW = 0x80000,0x20,0x8000000,0x80
SWP_NOACTIVATE,SWP_SHOWWINDOW=0x10,0x40
SWP_NOOWNERZORDER=0x0200
SWP_NOSIZE=0x0001
SWP_NOMOVE=0x0002
SWP_NOZORDER=0x0004

def root_hwnd(widget):
    return ancestor(widget.winfo_id(),2) or widget.winfo_id()

def pid_for(hwnd):
    value=W.DWORD()
    get_pid(hwnd,C.byref(value))
    return int(value.value)

def descendant_mpv(parent):
    shot=snap(2,0)
    if shot is None or shot==INVALID:
        return set()
    try:
        data=Entry()
        data.size=C.sizeof(data)
        ok=first(shot,C.byref(data))
        rows=[]
        while ok:
            rows.append((data.pid,data.parent,data.exe.lower()))
            ok=next_entry(shot,C.byref(data))
    finally:
        close(shot)
    owned={parent}
    for _ in range(len(rows)):
        expanded=owned.union(pid for pid,ppid,name in rows if ppid in owned)
        if expanded==owned:
            break
        owned=expanded
    return {pid for pid,ppid,name in rows if name=="mpv.exe" and pid in owned}

def client_screen(hwnd):
    r=W.RECT()
    p=W.POINT()
    if not client(hwnd,C.byref(r)) or not origin(hwnd,C.byref(p)):
        return None
    return p.x,p.y,r.right-r.left,r.bottom-r.top

def within_dialog(hwnd,dialog):
    if not hwnd or not dialog or not is_window(dialog) or not visible(dialog) or minimized(dialog):
        return False
    own=pid_for(dialog)
    cur=ancestor(hwnd,2) or hwnd
    for _ in range(8):
        if not cur or pid_for(cur)!=own:
            return False
        if cur==dialog:
            return True
        cur=get_owner(cur,4)  # GW_OWNER includes transient dropdowns only for this dialog.
    return False

def near_preview(dialog,video,overlay_box=None):
    """Place the new, movable settings window once; never chase the player's mouse."""
    if not dialog or not video:
        return
    source=client_screen(video)
    if not source:
        return
    mi=MonitorInfo()
    mi.cbSize=C.sizeof(mi)
    monitor=monitor_from_window(video,2)
    dst=W.RECT()
    if not monitor or not monitor_info(monitor,C.byref(mi)) or not get_rect(dialog,C.byref(dst)):
        return
    dwidth,dheight=dst.right-dst.left,dst.bottom-dst.top
    work=mi.rcWork
    x,y,w,h=source
    box=overlay_box or (x+w*2//3,y+h//3,w//3,h*2//3)
    def clamp(a,b):
        return max(work.left,min(work.right-dwidth,a)),max(work.top,min(work.bottom-dheight,b))
    def overlap(a,b,region):
        ax,ay,aw,ah=region
        return max(0,min(a+dwidth,ax+aw)-max(a,ax))*max(0,min(b+dheight,ay+ah)-max(b,ay))
    candidates=[clamp(x+w+14,y+30),clamp(x-dwidth-14,y+30),
                clamp(x+20,y+40),clamp(x+w-dwidth-20,y+40),
                clamp(x+20,y+h-dheight-20),clamp(x+w-dwidth-20,y+h-dheight-20)]
    px,py=min(candidates,key=lambda pos:(overlap(*pos,box),overlap(*pos,source)))
    set_pos(dialog,0,px,py,0,0,SWP_NOSIZE|SWP_NOACTIVATE|SWP_NOZORDER|SWP_NOOWNERZORDER)

def find_video(parent):
    owned=descendant_mpv(parent)
    matches=[]
    if not owned:
        return None
    @ENUM
    def visit(hwnd,_):
        if visible(hwnd) and not minimized(hwnd) and pid_for(hwnd) in owned:
            r=client_screen(hwnd)
            if r and r[2]>120 and r[3]>100:
                matches.append((r[2]*r[3],hwnd))
        return True
    enum(visit,0)
    return max(matches)[1] if matches else None

NAME_PALETTE=("#90e4fa","#b5a5ff","#ffd18b","#9af0b8","#ff9eaa","#a4bbff",
              "#ffc0e9","#eac399","#a7eddf","#ffee93","#b7e79b","#ffac75",
              "#d0a1e9","#76dce8","#f9b9cd","#cac6ff","#e5df9e","#abcdef")

def stable_name_color(username):
    key=str(username).casefold().encode("utf-8",errors="replace")
    return NAME_PALETTE[zlib.crc32(key)%len(NAME_PALETTE)]

def name_color(username,native):
    if not isinstance(native,str) or not re.fullmatch(r"#[0-9a-fA-F]{6}",native):
        return stable_name_color(username)
    rgb=[int(native[i:i+2],16) for i in (1,3,5)]
    def linear(n):
        c=n/255.0
        return c/12.92 if c<=.04045 else ((c+.055)/1.055)**2.4
    def luminance(xs):
        return sum(w*linear(x) for w,x in zip((.2126,.7152,.0722),xs))
    # Preserve qualifying native colors, lift dark channels instead of changing hue.
    for step in range(11):
        frac=step/10
        mix=[round(r+(255-r)*frac) for r in rgb]
        if luminance(mix)>=.30:
            return "#"+"".join(f"{r:02x}" for r in mix)
    return "#ffffff"

def bounded(value,minimum,maximum,default):
    try:
        f=float(value)
        if math.isfinite(f):
            return min(maximum,max(minimum,f))
    except (ValueError,TypeError,OverflowError):
        pass
    return default

def box_for(video,opt):
    x,y,w,h=video
    aw,ah=w-24,h-24
    width=min(aw,max(170,round(w*bounded(opt.get("width"),1,100,32)/100)))
    height=min(ah,max(145,round(h*bounded(opt.get("height"),1,100,66)/100)))
    dx=bounded(opt.get("x"),0,1,0 if opt.get("side")=="left" else 1)
    dy=bounded(opt.get("y"),0,1,1)
    return x+12+round((aw-width)*dx),y+12+round((ah-height)*dy),width,height

def box_options(video,box):
    x,y,w,h=video
    bx,by,bw,bh=box
    aw,ah=w-24,h-24
    return {"x":round(bounded((bx-x-12)/max(1,aw-bw),0,1,0),5),
            "y":round(bounded((by-y-12)/max(1,ah-bh),0,1,0),5),
            "width":round(100*bw/w,3),"height":round(100*bh/h,3)}

def drag_box(video,start,pointer,offset,mode,corner=(1,1)):
    x,y,w,h=video
    lo_x,lo_y,hi_x,hi_y=x+12,y+12,x+w-12,y+h-12
    bx,by,bw,bh=start
    # Resize anchors are clamped too if the player moved/resized during the gesture.
    bw=min(w-24,max(170,bw)); bh=min(h-24,max(145,bh))
    bx=max(lo_x,min(hi_x-bw,bx)); by=max(lo_y,min(hi_y-bh,by))
    cx,cy=pointer
    ox,oy=offset
    if mode=="move":
        return max(lo_x,min(hi_x-bw,cx-ox)),max(lo_y,min(hi_y-bh,cy-oy)),bw,bh
    sx,sy=corner
    if sx>0:
        right=max(bx+170,min(hi_x,cx-ox)); left=bx
    else:
        right=bx+bw; left=min(right-170,max(lo_x,cx-ox))
    if sy>0:
        bottom=max(by+145,min(hi_y,cy-oy)); top=by
    else:
        bottom=by+bh; top=min(bottom-145,max(lo_y,cy-oy))
    return left,top,right-left,bottom-top

def get_pointer():
    p=W.POINT()
    return (p.x,p.y) if cursor_pos(C.byref(p)) else None

class Overlay:
    """Separate alpha background/color-key text surfaces; never takes focus."""
    def __init__(self,root,state,options,*,focus_query=foreground,topmost=True,on_error=None,on_save=None,preview_window=None):
        self.root,self.get_state,self.options=root,state,options
        self.focus_query,self.topmost,self.on_error=focus_query,topmost,on_error
        self.on_save=on_save
        self.preview_window=preview_window or (lambda:None)
        self.preview_above=None
        self.panel=self.ink=self.body=self.title=None
        self.panel_hwnd=self.ink_hwnd=None
        self.move_handle=self.resize_handle=None
        self.move_hwnd=self.resize_hwnd=None
        self.grips_shown=False
        self.last_grip_at=None
        self.drag=None
        self.drag_after=None
        self.corner=(1,1)
        self.visible_box=None
        self.video=self.video_pid=self.parent=None
        self.next_find=0
        self.layout=None
        self.appearance_key=None
        self.channel=None
        self.shown=False
        self.can_draw=False
        self.image_refs={}
        self.name_colors=set()
        self.bold_font=None
        self.message_font=None
        self.after_id=None
        self.failure=None
        self.closed=False

    def _make(self):
        self.panel=tk.Toplevel(self.root,bg="#161c26",takefocus=False)
        self.ink=tk.Toplevel(self.root,bg=KEY,takefocus=False)
        self.move_handle,self.move_label = self._handle("⠿","fleur","move")
        self.resize_handle,self.resize_label = self._handle("◥","size_nw_se","resize")
        for w in (self.panel,self.ink,self.move_handle,self.resize_handle):
            w.withdraw()
            w.overrideredirect(True)
            w.geometry("1x1-1-1")
            w.attributes("-topmost",self.topmost)
        self.title=tk.Label(self.ink,text="",fg="#bfe6ff",bg=KEY,font=("Segoe UI",11,"bold"),anchor="w")
        self.title.pack(fill="x",padx=11,pady=(7,3))
        self.bold_font=tkfont.Font(root=self.root,family="Segoe UI",size=11,weight="bold")
        self.message_font=tkfont.Font(root=self.root,family="Segoe UI",size=11,
                                      weight="bold" if self.options().get("bold_messages",True) else "normal")
        self.body=tk.Text(self.ink,bg=KEY,fg="white",relief="flat",highlightthickness=0,
                          bd=0,wrap="word",takefocus=False,state="disabled",
                          cursor="arrow",font=self.message_font,padx=0,pady=0)
        self.body.pack(fill="both",expand=True,padx=11,pady=(0,8))
        for color in NAME_PALETTE:
            self.body.tag_configure("nick_"+color[1:],foreground=color,font=self.bold_font)
            self.name_colors.add(color)
        self.root.update_idletasks()
        self.panel_hwnd=root_hwnd(self.panel)
        self.ink_hwnd=root_hwnd(self.ink)
        self.move_hwnd=root_hwnd(self.move_handle)
        self.resize_hwnd=root_hwnd(self.resize_handle)
        for hwnd in (self.move_hwnd,self.resize_hwnd):
            set_style(hwnd,-20,(get_style(hwnd,-20)|NOACTIVATE|TOOLWINDOW)&~TRANSPARENT)
        self._appearance()
        self.can_draw=True

    def set_message_weight(self,bold):
        if self.message_font is not None:
            weight="bold" if bold else "normal"
            if self.message_font.cget("weight")!=weight:
                self.message_font.configure(weight=weight)

    def user_tag(self,username,native):
        color=name_color(username,native)
        if color not in self.name_colors and len(self.name_colors)>=96:
            color=stable_name_color(username)
        tag="nick_"+color[1:]
        if color not in self.name_colors:
            self.body.tag_configure(tag,foreground=color,font=self.bold_font)
            self.name_colors.add(color)
        return tag

    def _handle(self,glyph,cursor,action):
        t=tk.Toplevel(self.root,bg="#243044",takefocus=False)
        t.withdraw()
        label=tk.Label(t,text=glyph,fg="#d6e6fd",bg="#243044",cursor=cursor,
                       font=("Segoe UI",11,"bold"),borderwidth=0,padx=0,pady=0)
        label.pack(fill="both",expand=True)
        label.bind("<ButtonPress-1>",lambda e:self._begin_gesture(action))
        label.bind("<ButtonRelease-1>",lambda e:self._finish_gesture())
        return t,label

    def _focus_scope(self):
        fg=self.focus_query()
        allowed={self.video,self.panel_hwnd,self.ink_hwnd,self.move_hwnd,self.resize_hwnd}
        if fg and fg in allowed:
            return True,None
        dialog=self.preview_window()
        return (True,dialog) if within_dialog(fg,dialog) else (False,None)

    def _order_preview(self,dialog,layout_changed=False):
        if self.preview_above and self.preview_above!=dialog:
            was=self.preview_above
            self.preview_above=None
            if is_window(was) and pid_for(was)==os.getpid():
                set_pos(was,-2,0,0,0,0,SWP_NOSIZE|SWP_NOMOVE|SWP_NOACTIVATE|SWP_NOOWNERZORDER)
        if dialog and self.topmost and (layout_changed or self.preview_above!=dialog):
            set_pos(dialog,-1,0,0,0,0,SWP_NOSIZE|SWP_NOMOVE|SWP_NOACTIVATE|SWP_NOOWNERZORDER)
            self.preview_above=dialog

    def _begin_gesture(self,action):
        if not self.shown or not self.grips_shown or not self._focus_scope()[0] or self.drag is not None:
            return "break"
        p=get_pointer()
        box=self.visible_box
        if p is None or box is None:
            return "break"
        x,y,w,h=box
        sx,sy=self.corner
        bx=x if action=="move" or sx<0 else x+w
        by=y if action=="move" or sy<0 else y+h
        self.drag={"kind":action,"initial":box,"offset":(p[0]-bx,p[1]-by),
                   "corner":self.corner,"origin":p,"changed":False}
        self.drag_after=self.root.after(16,self._poll_gesture)
        return "break"

    def _poll_gesture(self):
        self.drag_after=None
        if self.drag is None:
            return
        if not (async_key(1)&0x8000) or not self._focus_scope()[0]:
            self._finish_gesture()
            return
        p=get_pointer()
        if p:
            self._move_gesture(p)
        if self.drag is not None:
            self.drag_after=self.root.after(16,self._poll_gesture)

    def _move_gesture(self,pointer):
        if self.drag is None or not self.video:
            return
        r=client_screen(self.video)
        if not r or r[2]<350 or r[3]<200:
            return
        d=self.drag
        if not d["changed"] and abs(pointer[0]-d["origin"][0])+abs(pointer[1]-d["origin"][1])<3:
            return
        d["changed"]=True
        box=drag_box(r,d["initial"],pointer,d["offset"],d["kind"],d["corner"])
        opt=self.options()
        placement=box_options(r,box)
        if d["kind"]=="move":
            opt.update(x=placement["x"],y=placement["y"])
        else:
            opt.update(placement)
        self.update()

    def _finish_gesture(self):
        d=self.drag
        self.drag=None
        if self.drag_after is not None:
            self.root.after_cancel(self.drag_after)
            self.drag_after=None
        if d and d["changed"] and self.on_save:
            self.on_save()
        return "break"

    def _appearance(self):
        clicks=bool(self.options().get("pass_clicks",True))
        opacity=max(20,min(90,int(self.options().get("opacity",58))))
        key=(clicks,opacity)
        if key==self.appearance_key:
            return
        for hwnd in (self.panel_hwnd,self.ink_hwnd):
            style=get_style(hwnd,-20) | LAYERED | NOACTIVATE | TOOLWINDOW
            desired=(style | TRANSPARENT) if clicks else (style & ~TRANSPARENT)
            if desired!=get_style(hwnd,-20):
                set_style(hwnd,-20,desired)
        if not layer(self.panel_hwnd,0,round(opacity*255/100),2):
            raise OSError("no se pudo configurar el fondo de chat")
        if not layer(self.ink_hwnd,0x030201,255,1):
            raise OSError("no se pudo configurar el texto de chat")
        self.appearance_key=key

    def start(self):
        if self.after_id is None and not self.closed:
            self.after_id=self.root.after(0,self._tick)

    def _tick(self):
        self.after_id=None
        try:
            self.update()
        except (OSError,tk.TclError) as exc:
            self.failure=str(exc)
            self._hide()
            if self.on_error:
                self.on_error(self.failure)
        if not self.closed and self.failure is None:
            self.after_id=self.root.after(150,self._tick)

    def update(self):
        proc,channel=self.get_state()
        if channel!=self.channel:
            self.channel=channel
            if self.body is not None:
                self.body.configure(state="normal")
                self.body.delete("1.0","end")
                self.image_refs.clear()
                self.body.configure(state="disabled")
        if not proc or not channel or proc.poll() is not None:
            self.parent=self.video=None
            self._hide()
            return
        if self.parent!=proc.pid:
            self.video=None
            self.parent=proc.pid
            self.next_find=0
        if self.video and (not is_window(self.video) or pid_for(self.video)!=self.video_pid):
            self.video=None
            self.next_find=0
        if not self.video and time.monotonic()>=self.next_find:
            self.video=find_video(proc.pid)
            self.video_pid=pid_for(self.video) if self.video else None
            self.next_find=time.monotonic()+0.7
        eligible,dialog=self._focus_scope()
        if (not self.video or not eligible or minimized(self.video) or not visible(self.video)):
            self._hide()
            return
        r=client_screen(self.video)
        if not r or r[2]<350 or r[3]<200:
            self._hide()
            return
        opt=self.options()
        lx,ly,width_px,height_px=box_for(r,opt)
        self.visible_box=(lx,ly,width_px,height_px)
        x,y,w,h=r
        if self.drag is None:
            self.corner=(-1 if lx+width_px/2>x+w/2 else 1,
                         -1 if ly+height_px/2>y+h/2 else 1)
        if not self.can_draw:
            self._make()
        self._appearance()
        bold_messages=bool(opt.get("bold_messages",True))
        style=(lx,ly,width_px,height_px,channel,opt.get("size",11),bold_messages,self.corner)
        layout_changed=style!=self.layout or not self.shown
        if layout_changed:
            self.layout=style
            fs=max(9,min(20,int(opt.get("size",11))))
            self.title.configure(text=f"CHAT  ·  #{channel}",font=("Segoe UI",fs,"bold"))
            self.bold_font.configure(size=fs)
            self.message_font.configure(size=fs)
            self.set_message_weight(bold_messages)
            if not self.shown:
                for window in (self.panel,self.ink):
                    window.deiconify()
            for hwnd in (self.panel_hwnd,self.ink_hwnd):
                set_pos(hwnd,-1 if self.topmost else -2,lx,ly,width_px,height_px,
                        SWP_NOACTIVATE|SWP_SHOWWINDOW|SWP_NOOWNERZORDER)
            self.shown=True
        pointer=get_pointer()
        now=time.monotonic()
        if self.drag is not None or pointer and (lx-GRIP_MARGIN<=pointer[0]<=lx+width_px+GRIP_MARGIN
                and ly-GRIP_MARGIN<=pointer[1]<=ly+height_px+GRIP_MARGIN):
            self.last_grip_at=now
        want_grips=(self.last_grip_at is not None and now-self.last_grip_at<=GRIP_HIDE_SEC)
        grips_changed=want_grips!=self.grips_shown
        if grips_changed:
            for window in (self.move_handle,self.resize_handle):
                (window.deiconify if want_grips else window.withdraw)()
            self.grips_shown=want_grips
        if want_grips and (grips_changed or layout_changed):
            sx,sy=self.corner
            left=lx+3 if sx<0 else lx+width_px-25
            top=ly+3 if sy<0 else ly+height_px-25
            corner_icon={(-1,-1):"◤",(1,-1):"◥",(-1,1):"◣",(1,1):"◢"}[(sx,sy)]
            self.resize_label.configure(text=corner_icon,
                    cursor="size_nw_se" if sx==sy else "size_ne_sw")
            for hwnd,hx,hy,hw,hh in (
                 (self.move_hwnd,lx+width_px-56,ly+3,26,22),
                 (self.resize_hwnd,left,top,22,22)):
                set_pos(hwnd,-1 if self.topmost else -2,hx,hy,hw,hh,
                        SWP_NOACTIVATE|SWP_SHOWWINDOW|SWP_NOOWNERZORDER)
        self._order_preview(dialog,layout_changed or grips_changed)

    def _hide(self):
        self._order_preview(None)
        if self.drag is not None:
            self._finish_gesture()
        if self.shown:
            for window in (self.ink,self.panel,self.move_handle,self.resize_handle):
                window.withdraw()
            self.shown=False
        self.grips_shown=False
        self.last_grip_at=None

    def append(self,user,msg):
        if self.body is None:
            return
        if not user or not msg:
            return
        self.body.configure(state="normal")
        u=" ".join(str(user).split())[:36]
        m=" ".join(str(msg).split())[:330]
        self.body.insert("end",f"{u}: {m}\n")
        last=int(self.body.index("end-1c").split(".")[0])
        if last>61:
            self.body.delete("1.0",f"{last-60}.0")
        self.body.see("end")
        self.body.configure(state="disabled")

    def stop(self):
        self._order_preview(None)
        self.closed=True
        self._finish_gesture()
        if self.after_id is not None:
            self.root.after_cancel(self.after_id)
            self.after_id=None
        for w in (self.ink,self.panel,self.move_handle,self.resize_handle):
            if w is not None:
                w.destroy()
        self.ink=self.panel=self.body=None
        self.image_refs.clear()
        self.shown=self.can_draw=False
