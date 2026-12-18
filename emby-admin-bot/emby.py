"""Emby REST API 的最小封装，只覆盖管理动作需要的接口。"""

import httpx


class EmbyError(Exception):
    pass


class Emby:
    def __init__(self, base: str, api_key: str):
        self.base = base.rstrip("/")
        self.api_key = api_key
        self._prefix = None
        self._client = httpx.AsyncClient(timeout=20, verify=False)

    def _headers(self) -> dict:
        return {
            "X-Emby-Token": self.api_key,
            "Accept": "application/json",
        }

    async def _detect_prefix(self):
        """Emby 的 API 同时在根路径和 /emby 前缀下可达，探测一次并缓存。"""
        for prefix in ("/emby", ""):
            try:
                r = await self._client.get(
                    f"{self.base}{prefix}/System/Info",
                    headers=self._headers(),
                    params={"api_key": self.api_key},
                )
                if r.status_code == 200:
                    self._prefix = prefix
                    return
            except Exception:
                continue
        raise EmbyError(f"连不上 Emby：{self.base}，检查 EMBY_BASE / EMBY_API_KEY")

    async def req(self, method: str, path: str, **kwargs):
        if self._prefix is None:
            await self._detect_prefix()
        params = kwargs.pop("params", {}) or {}
        params.setdefault("api_key", self.api_key)
        r = await self._client.request(
            method,
            f"{self.base}{self._prefix}{path}",
            headers=self._headers(),
            params=params,
            **kwargs,
        )
        if r.status_code >= 400:
            raise EmbyError(f"{method} {path} -> {r.status_code} {r.text[:200]}")
        if r.status_code == 204 or not r.content:
            return None
        try:
            return r.json()
        except ValueError:
            return None

    async def info(self):
        return await self.req("GET", "/System/Info")

    async def users(self):
        return await self.req("GET", "/Users") or []

    async def user(self, user_id: str):
        return await self.req("GET", f"/Users/{user_id}")

    async def create_user(self, name: str):
        return await self.req("POST", "/Users/New", json={"Name": name})

    async def delete_user(self, user_id: str):
        return await self.req("DELETE", f"/Users/{user_id}")

    async def set_password(self, user_id: str, new_pw: str):
        """管理员重置密码。不同版本接受的提交形式不一样，依次尝试。"""
        full = {"CurrentPw": "", "NewPw": new_pw, "ResetPassword": True}
        attempts = [
            (f"/Users/{user_id}/Password", full, {}),
            ("/Users/Password", full, {"userId": user_id}),
            (f"/Users/{user_id}/Password", {"CurrentPw": "", "NewPw": new_pw}, {}),
        ]
        last = None
        for path, body, params in attempts:
            try:
                return await self.req("POST", path, json=body, params=dict(params))
            except EmbyError as e:
                last = e
        raise last

    async def authenticate(self, username: str, pw: str):
        """用用户名密码校验身份，返回用户对象；失败抛 EmbyError。"""
        if self._prefix is None:
            await self._detect_prefix()
        auth_header = (
            'MediaBrowser Client="EmbyAdminBot", Device="Bot", '
            'DeviceId="emby-admin-bot", Version="1.0"'
        )
        r = await self._client.post(
            f"{self.base}{self._prefix}/Users/AuthenticateByName",
            headers={"X-Emby-Authorization": auth_header, "Content-Type": "application/json"},
            json={"Username": username, "Pw": pw},
        )
        if r.status_code >= 400:
            raise EmbyError("用户名或密码不正确")
        return r.json().get("User")

    async def policy(self, user_id: str):
        return await self.req("GET", f"/Users/{user_id}/Policy")

    async def set_policy(self, user_id: str, policy: dict):
        return await self.req("POST", f"/Users/{user_id}/Policy", json=policy)

    async def devices(self):
        return await self.req("GET", "/Devices") or []

    async def delete_device(self, device_id: str):
        return await self.req("DELETE", "/Devices", params={"Id": device_id})

    async def sessions(self):
        return await self.req("GET", "/Sessions") or []

    async def stop_session(self, session_id: str):
        return await self.req(
            "POST",
            f"/Sessions/{session_id}/Playing/Stop",
            params={"SessionId": session_id, "Command": "Stop"},
        )
