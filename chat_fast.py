"""Bounded IRC emote providers using documented public endpoints."""
from concurrent.futures import ThreadPoolExecutor
import json
import re
from urllib.parse import quote
from urllib.request import Request,urlopen

AGENT="TwitchLite/0.6.2"
PROVIDERS={
 "7tv":("https://7tv.io/v3/emote-sets/global","https://7tv.io/v3/users/twitch/"),
 "bttv":("https://api.betterttv.net/3/cached/emotes/global","https://api.betterttv.net/3/cached/users/twitch/"),
 "ffz":("https://api.frankerfacez.com/v1/set/global","https://api.frankerfacez.com/v1/room/"),
}
PRIORITY=("bttv-global","ffz-global","7tv-global","bttv-room","ffz-room","7tv-room")
MAX_IMAGE_PIXELS=48*36
CAP_FETCH=256*1024

def request(url,limit,timeout=5):
    req=Request(url,headers={"User-Agent":AGENT})
    with urlopen(req,timeout=timeout) as r:
        b=r.read(limit+1)
    if len(b)>limit:
        raise ValueError("respuesta demasiado grande")
    return b

def get_json(url):
    # Linked 7TV accounts may carry the full set plus metadata in one response.
    limit=8 if url.startswith(("https://7tv.io/v3/users/twitch/","https://7tv.io/v3/emote-sets/")) else 2
    return json.loads(request(url,limit*1024*1024))

def catalog(provider, scope, identifier=None, *, fetch=get_json):
    urls=PROVIDERS[provider]
    if scope=="room" and not identifier:
        return {},None
    data=fetch(urls[0] if scope=="global" else urls[1]+quote(str(identifier),safe=""))
    room_id=None
    if provider=="7tv":
        block=data if scope=="global" else data.get("emote_set") or {}
        items=block.get("emotes")
        sid=block.get("id") or (data.get("emote_set_id") if scope=="room" else None)
        if items is None and sid:
            items=fetch("https://7tv.io/v3/emote-sets/"+quote(str(sid),safe="")).get("emotes",[])
        name="name"
    elif provider=="bttv":
        items=data if scope=="global" else (data.get("channelEmotes") or [])+(data.get("sharedEmotes") or [])
        name="code"
    else:
        sets=data.get("sets") or {}
        if scope=="global":
            chosen=data.get("default_sets") or []
        else:
            room=data.get("room") or {}
            if str(room.get("id","")).lower() not in ("",str(identifier).lower()):
                return {},None
            chosen=[room.get("set")]
            r=str(room.get("twitch_id") or "")
            room_id=r if r.isdigit() else None
        items=[]
        for sid in chosen:
            if sid is not None:
                block=sets.get(str(sid)) or {}
                items.extend(block.get("emoticons") or [])
        name="name"
    result={}
    for e in (items or [])[:1500]:
        token=str(e.get(name) or "")
        asset=str(e.get("id") or "")
        if token and len(token)<=75 and asset and len(asset)<=100:
            result[token]=(provider,asset)
    return result,room_id

def merged(parts):
    ans={}
    for key in PRIORITY:
        ans.update(parts.get(key,{}))
    return ans

PUNCT=".,!?;:()[]{}\"'"

def token_spans(text,mapping):
    for m in re.finditer(r"\S+",text):
        word=m.group()
        if word in mapping:
            yield m.start(),m.end(),mapping[word]
            continue
        token=word.strip(PUNCT)
        if token and token in mapping:
            lo=len(word)-len(word.lstrip(PUNCT))
            yield m.start()+lo,m.start()+lo+len(token),mapping[token]

def encoded_png(source):
    import io
    from PIL import Image
    with Image.open(io.BytesIO(source)) as raw:
        if raw.width*raw.height>32768:
            raise ValueError("dimensiones de emote demasiado grandes")
        raw.seek(0)
        im=raw.convert("RGBA")
    try:
        im.thumbnail((48,36),Image.Resampling.LANCZOS)
        with io.BytesIO() as out:
            im.save(out,format="PNG")
            return out.getvalue()
    finally:
        im.close()

def image(spec,*,fetch=request):
    source,eid=spec
    eid=quote(str(eid),safe="")
    urls={
        "7tv":(f"https://cdn.7tv.app/emote/{eid}/1x.webp",f"https://cdn.7tv.app/emote/{eid}/1x.gif"),
        "bttv":(f"https://cdn.betterttv.net/emote/{eid}/1x",f"https://cdn.betterttv.net/emote/{eid}/1x.png"),
        "ffz":(f"https://cdn.frankerfacez.com/emoticon/{eid}/1",),
        "twitch":(f"https://static-cdn.jtvnw.net/emoticons/v2/{eid}/default/dark/1.0",),
    }.get(source,())
    for url in urls:
        try:
            return encoded_png(fetch(url,CAP_FETCH))
        except Exception:
            continue
    return None

class Discovery:
    """Per-app bounded pool. Only jobs for newest session may publish."""
    def __init__(self, publish):
        self.publish=publish
        self.pool=ThreadPoolExecutor(max_workers=3,thread_name_prefix="emote-data")
        self.gen=0
        self.futures=[]
        self.sent=set()

    def reset(self,gen):
        for f in self.futures:
            f.cancel()
        self.gen=gen
        self.futures=[]
        self.sent=set()

    def add(self,gen,provider,scope,ident=None):
        key=provider+"-"+scope
        if gen!=self.gen or key in self.sent:
            return
        self.sent.add(key)
        def worker():
            try:
                part,room=catalog(provider,scope,ident)
            except Exception:
                part,room={},None
            if gen==self.gen:
                self.publish(("emote_map",(gen,key,part,room)))
        self.futures.append(self.pool.submit(worker))

    def stop(self):
        self.reset(self.gen+1)
        self.pool.shutdown(wait=False,cancel_futures=True)
