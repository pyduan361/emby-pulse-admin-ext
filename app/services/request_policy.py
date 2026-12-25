"""求片内容合规规则（单一口径）。

用户求片时不得请求 18+、三级片、肉番、里番、AV/JAV 及其他成人色情向资源，
也不接受短剧（竖屏微短剧、小程序短剧等）。
搜索词、TMDB 候选标题/简介、bot 提交、网页面板提交与人工审核动作共用这里的判定，
避免各入口各写一套规则。

判定只按用户输入的文本与 TMDB 返回的标题/简介进行；命中即拦截，不建单、不扣额度。
"""

from __future__ import annotations

import re

REQUEST_POLICY_REVISION = "2026-12-16"
REQUEST_POLICY_REJECT_REASON = "18+/成人色情内容"
SHORT_DRAMA_REJECT_REASON = "不接受短剧"

# 规则说明里展示的违规范围与常见表述示例（不针对具体作品）。
REQUEST_POLICY_CATEGORIES = (
    ("18+ / 限制级标识", "18+、18禁、十八禁、R18、NSFW、Adult、Porn、Hentai 等"),
    ("三级片 / 限制级影片", "三级片、三级电影、香港三级、风月片、限制级影片等"),
    ("肉番 / 里番 / 成人动漫", "肉番、里番、无修正、成人动漫、色情动漫、里番动画等"),
    ("AV / JAV / 番号与无码", "JAV、AV、女优、优女、无码、无码版、步兵版、骑兵版、番号等"),
    ("其他成人色情向描述", "成人片、成人电影、色情片、情色资源、裸戏、床戏、露点、情欲、OnlyFans 等"),
    ("短剧（不接受短剧）", "短剧、短劇、微短剧、竖屏短剧、抖音短剧、快手短剧、小程序短剧、红果短剧等"),
)

# 短剧判定：规则明确「不接受短剧」，搜索词/片名/简介命中即按短剧拒收。
_SHORT_DRAMA_RE = re.compile(
    r"(?:短剧|短劇|微短剧|微短劇|竖屏短剧|豎屏短劇|抖音短剧|快手短剧|小程序短剧|红果短剧|短劇集)"
)

# 判定用的正则：同一类在原文和去掉分隔符后的紧凑文本上各跑一次，防止「三 级 片」这类拆字绕过。
_RULES = (
    ("18+ / 限制级标识", (
        r"(?:^|[^a-z0-9])(?:18\s*\+|18\s*禁|十八\s*禁|r\s*-?\s*18|nsfw|adult|porn|hentai)(?:$|[^a-z0-9])",
        r"(?:^|[^a-z0-9])(?:xxx|x-rated|onlyfans|fansonly|erotic|erotica|nudity)(?:$|[^a-z0-9])",
    )),
    ("三级片 / 限制级影片", (
        r"(?:三级(?:片|电影|片源|video)|三級(?:片|電影|片源)|香港三级|香港三級|港产三级|风月片|風月片|限制级影片|限制級影片)",
        r"^(?:三级|三級)$",
    )),
    ("肉番 / 里番 / 成人动漫", (
        r"(?:肉番|里番|裏番|裡番|无修正|無修正|成人动漫|成人動漫|色情动漫|情色动漫|里番动画|里模特|肉片动画)",
    )),
    ("AV / JAV / 番号与无码", (
        r"(?:^|[^\x00-\x7f])(?:jav|av)(?:$|[^\x00-\x7f])",
        r"(?:(?:^|[^a-z0-9])(?:ssis|ssni|abp|abw|mide|ipx|ipz|jul|jux|sone|sniss|madonna|moodyz|dass|dandy|hunta|huntb|huntc)\s*-?\s*\d{2,5}(?:$|[^a-z0-9]))",
        r"(?:女优|优女|女優|優女|番号|番號|工口|无码(?:版|片|视频|流出|资源|作品)|無碼(?:版|片|視頻|流出|資源|作品)|步兵版|骑兵版|騎兵版|步兵片|骑兵片|騎兵片)",
        r"^(?:无码|無碼)$",
    )),
    ("其他成人色情向描述", (
        r"(?:色情|情色|成人片|成人电影|成人電影|成人视频|成人視頻|成人动漫|成人動漫|成人内容|成人向|成人资源|裸片|裸戏|裸戲|露点|露點|露胸|脱衣|脫衣|床戏|床戲|肉戏|肉戲|情欲|肉欲|无衣|無衣)",
    )),
)


def _fold_width(s: str) -> str:
    out = []
    for ch in str(s or ""):
        o = ord(ch)
        if o == 0x3000:
            out.append(" ")
        elif 0xFF01 <= o <= 0xFF5E:
            out.append(chr(o - 0xFEE0))
        else:
            out.append(ch)
    return "".join(out)


def _compact(s: str) -> str:
    return re.sub(r"[\s\-_:：·,，.。!！?？'\"()（）\[\]【】/\\|~•_]+", "", s)


def check_request_policy(*texts) -> dict:
    """判定文本是否命中求片内容限制。返回 {blocked, category}。"""
    for raw in texts:
        if not raw:
            continue
        low = _fold_width(str(raw)).lower().strip()
        if not low:
            continue
        small = _compact(low)
        for category, patterns in _RULES:
            for pat in patterns:
                try:
                    if re.search(pat, low) or re.search(pat, small):
                        return {"blocked": True, "category": category,
                                "reason": REQUEST_POLICY_REJECT_REASON}
                except Exception:
                    continue
        if _SHORT_DRAMA_RE.search(low) or _SHORT_DRAMA_RE.search(small):
            return {"blocked": True, "category": "短剧",
                    "reason": SHORT_DRAMA_REJECT_REASON}
    return {"blocked": False, "category": "", "reason": ""}


def block_message(full: bool = True) -> str:
    """给用户的拦截提示：说明原因、后果与合规改法。"""
    if not full:
        return (
            "🚫 该求片无法受理：命中求片内容限制（18+、三级片、肉番、里番及其他成人色情向资源，以及不接受短剧）。"
            "请改求正常影视作品；可发 /reqrules 查看完整规则。"
        )
    return (
        "🚫 <b>该求片无法受理</b>\n\n"
        "命中求片内容限制：这里不受理 <b>18+、三级片、肉番、里番、AV/JAV、无码及其他成人色情向资源</b>，"
        "同时明确 <b>不接受短剧</b>（含竖屏微短剧、小程序短剧等）。\n\n"
        "<b>本次处理</b>\n"
        "• 已拦截，不建单、不通知管理员\n"
        "• 不扣求片额度，也不扣茉莉币\n\n"
        "<b>合规引导</b>\n"
        "• 请改求正常上映的电影、电视剧、纪录片、动画剧集（不含短剧）\n"
        "• 片名记错时换成准确的中文名/原名，或补上年份再搜\n"
        "• 不确定是否合规，先联系管理员确认\n"
        "• 审核阶段命中同样会被拒绝（理由：18+/成人色情内容 / 不接受短剧）\n\n"
        "常见示例与完整判定范围：发 <code>/reqrules</code> 或点下方「求片规则」。"
    )


def policy_text() -> str:
    """完整规则文本：/reqrules、规则按钮与面板说明共用。"""
    lines = [
        "📜 <b>求片内容合规规则</b>",
        "━━━━━━━━━━━━━━",
        "<b>不受理范围</b>",
    ]
    for name, _examples in REQUEST_POLICY_CATEGORIES:
        lines.append(f"• {name}")
    lines.append("")
    lines.append("<b>特别说明</b>")
    lines.append("• <b>不接受短剧</b>：短剧、微短剧、竖屏短剧、小程序短剧等一律不受理")
    lines.append("")
    lines.append("<b>常见表述示例（不限于此）</b>")
    examples = []
    for _name, _ex in REQUEST_POLICY_CATEGORIES:
        examples.append(_ex)
    lines.append("；".join(examples))
    lines += [
        "",
        "<b>判定范围</b>",
        "搜索词、求片片名、TMDB 候选标题/简介、bot 提交、网页面板提交与人工审核动作均按同一规则判定。",
        "",
        "<b>命中后的处理</b>",
        "• 用户提交：直接拦截，不建单、不通知管理员、不扣求片额度、不扣茉莉币",
        "• 搜索候选：命中条目不展示，全部命中则提示限制",
        f"• 审核工单：不得通过/接单，只能拒绝，拒绝理由「{REQUEST_POLICY_REJECT_REASON}」或「{SHORT_DRAMA_REJECT_REASON}」",
        "",
        "<b>合规引导</b>",
        "• 请改求正常上映的电影、电视剧、纪录片、动画剧集（不含短剧）",
        "• 片名记错时用准确的中文名/原名或加年份再搜",
        "• 不确定是否合规，先联系管理员确认，不要反复提交敏感词",
    ]
    return "\n".join(lines)
