"""密码强度策略（统一入口）。

被三处调用，保证「网页注册 / Bot 注册 / Bot 改密」规则一致：
- app/routers/auth.py:api_register
- app/services/bot_user.py:cmd_register
- app/services/bot_user.py:cmd_passwd

规则（任一不满足即拒绝）：
1. 长度 8–64，且不含空格
2. 字母 / 数字 / 符号，至少占 2 类（大小写不算两类）
3. 不能包含用户名（用户名 ≥3 字符时）
4. 不能命中常见弱密码
5. 不能有 4 个及以上相同字符连续出现
6. 不能有 4 位以上连续升序或降序（1234 / abcd / 4321）
"""

from __future__ import annotations

import re
from typing import Optional, Tuple

MIN_LEN = 8
MAX_LEN = 64

# 常见弱密码（小写比较）。不追求穷举，拦掉最高频的撞库用词即可。
_COMMON_WEAK = {
    "12345678", "123456789", "1234567890", "password", "passw0rd", "pa55word",
    "qwertyui", "qwerty123", "abc12345", "abcd1234", "a1234567", "11111111",
    "88888888", "admin123", "administrator", "iloveyou", "1qaz2wsx", "qazwsxedc",
    "zxcvbnm1", "asdfghjk", "emby1234", "embypulse", "woaini1314", "5201314520",
}

_SEQ = "abcdefghijklmnopqrstuvwxyz0123456789"


def _char_classes(pw: str) -> int:
    """统计类别数：字母（不分大小写）/ 数字 / 符号，共 3 类。"""
    n = 0
    if re.search(r"[A-Za-z]", pw):
        n += 1
    if re.search(r"\d", pw):
        n += 1
    if re.search(r"[^A-Za-z0-9]", pw):
        n += 1
    return n


def _has_run(pw: str, run: int = 4) -> bool:
    """同一字符连续出现 run 次及以上。"""
    return re.search(r"(.)\1{%d,}" % (run - 1), pw) is not None


def _has_sequence(pw: str, run: int = 4) -> bool:
    """连续 run 位的单调递增或递减序列。"""
    low = pw.lower()
    for i in range(len(low) - run + 1):
        seg = low[i:i + run]
        if all(c in _SEQ for c in seg):
            idx = [_SEQ.index(c) for c in seg]
            steps = {idx[j + 1] - idx[j] for j in range(len(idx) - 1)}
            if steps == {1} or steps == {-1}:
                return True
    return False


def check_password(pw: str, username: Optional[str] = None) -> Tuple[bool, str]:
    """校验密码强度。返回 (是否通过, 不通过原因)。"""
    pw = pw or ""
    if not pw.strip():
        return False, "密码不能为空"
    if re.search(r"\s", pw):
        return False, "密码不能包含空格"
    if len(pw) < MIN_LEN:
        return False, f"密码至少 {MIN_LEN} 位（当前 {len(pw)} 位）"
    if len(pw) > MAX_LEN:
        return False, f"密码最多 {MAX_LEN} 位"

    if _char_classes(pw) < 2:
        return False, "密码需在字母、数字、符号中至少包含 2 类（例如 pulse2026、pulse2026!）"

    low = pw.lower()
    if low in _COMMON_WEAK:
        return False, "这是常见弱密码，换个别人猜不到的"
    # 弱密码词作为子串出现也拦（如 Passw0rd!、qwerty123!）
    for w in _COMMON_WEAK:
        if len(w) >= 6 and w in low:
            return False, "密码里包含常见弱密码片段，换个别人猜不到的"

    if username:
        u = str(username).strip().lower()
        if len(u) >= 3 and (u in low or low in u):
            return False, "密码不能包含用户名"

    if _has_run(pw, 4):
        return False, "密码不能有 4 个相同字符连续出现"
    if _has_sequence(pw, 4):
        return False, "密码不能是 1234、abcd 这类连续序列"

    return True, ""


def describe_rules() -> str:
    """给用户看的规则说明（Telegram HTML）。"""
    return (
        "• 至少 8 位，不含空格\n"
        "• 字母 / 数字 / 符号，至少占 2 类（如 pulse2026、pulse2026!）\n"
        "• 不能包含用户名\n"
        "• 不能是 12345678、abcd1234 这类常见弱密码\n"
        "• 不能有 4 个相同字符或连续序列"
    )


def validate_new_password(pw: str, username: Optional[str] = None):
    """命令层统一入口：返回 (通过, 失败时的整段提示文案)。

    与面板 /app/core/password_policy.py 同一套规则，本文件由主仓库复制而来，
    改规则时两边同步（emby-admin-bot/password_policy.py）。
    """
    ok, why = check_password(pw, username)
    if ok:
        return True, ""
    return False, "❌ 密码强度不足：" + why + "\n\n" + describe_rules()
