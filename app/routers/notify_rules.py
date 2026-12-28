from fastapi import APIRouter, Request
from app.core.database import query_db
from app.core.config import cfg
import sqlite3
from app.core.database import DB_PATH
import requests

import time
import concurrent.futures

router = APIRouter(prefix="/api/notify_rules", tags=["Notification Rules"])

_USERS_CACHE = {"ts": 0.0, "key": "", "data": None, "lock": __import__("threading").Lock()}


@router.get("/users")
def get_emby_users():
    key = cfg.get("emby_api_key"); host = cfg.get("emby_host")
    if not key or not host: return {"success": False, "data": []}
    cache_key = f"{host}|{key}"
    now = time.time()
    with _USERS_CACHE["lock"]:
        if _USERS_CACHE["data"] is not None and _USERS_CACHE["key"] == cache_key and now - _USERS_CACHE["ts"] < 60:
            return {"success": True, "data": _USERS_CACHE["data"], "cached": True}
    try:
        res = requests.get(f"{host}/emby/Users?api_key={key}", timeout=3)
        if res.status_code == 200:
            data = [{"id": u["Id"], "name": u["Name"]} for u in res.json()]
            with _USERS_CACHE["lock"]:
                _USERS_CACHE.update({"ts": time.time(), "key": cache_key, "data": data})
            return {"success": True, "data": data}
    except Exception:
        pass
    with _USERS_CACHE["lock"]:
        if _USERS_CACHE["data"] is not None and _USERS_CACHE["key"] == cache_key:
            return {"success": True, "data": _USERS_CACHE["data"], "stale": True}
    return {"success": False, "data": []}

@router.get("/mutes")
async def get_mutes():
    try:
        rows = query_db("SELECT user_id, event_type FROM notify_mutes")
        mutes = {"playback": [], "login": []}
        if rows:
            for r in rows:
                if r['event_type'] in mutes:
                    mutes[r['event_type']].append(r['user_id'])
        return {"success": True, "data": mutes}
    except Exception as e:
        return {"success": False, "msg": str(e)}

@router.post("/mutes")
async def save_mutes(req: Request):
    data = await req.json()
    playback_users = data.get("playback", [])
    login_users = data.get("login", [])
    
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        c = conn.cursor()
        c.execute("DELETE FROM notify_mutes")
        
        for uid in playback_users:
            c.execute("INSERT INTO notify_mutes (user_id, event_type) VALUES (?, ?)", (uid, "playback"))
        for uid in login_users:
            c.execute("INSERT INTO notify_mutes (user_id, event_type) VALUES (?, ?)", (uid, "login"))
            
        conn.commit()
        conn.close()
        return {"success": True, "msg": "降噪规则保存成功！新规即刻生效。"}
    except Exception as e:
        return {"success": False, "msg": str(e)}