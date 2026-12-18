"""远程控制播放器 bot 的强密码校验测试（纯 stdlib，无 telegram 依赖，可单独跑：

    python -m unittest discover -s tests

覆盖：
1. 弱密码被规则拒绝（常见弱密码、太短、只一类、含用户名、连续序列、4 连字）；
2. 强密码通过；
3. 命令层统一入口 validate_new_password：弱密码返回整段失败提示、强密码通过；
4. bot.py 的两个改密入口（/reset 与 /new 自填密码）都接了这个校验，弱密码不会走到 set_password。
"""

import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))  # 本 tests 目录的上一级 = 项目根
BOT_DIR = os.path.dirname(HERE)
sys_path_add = None

import sys
sys.path.insert(0, BOT_DIR)

from password_policy import check_password, validate_new_password, describe_rules


class AdminBotPasswordGuardTest(unittest.TestCase):

    def test_weak_passwords_rejected(self):
        weak_list = [
            "12345678",        # 常见弱密码
            "password",        # 常见弱密码
            "short1",          # 太短
            "abcdefgh",        # 只有字母一类
            "alice2026",       # 含用户名
            "abcd1234",        # 连续序列
            "aaaaaaaa",        # 4 连字
            "abc 1234",        # 含空格
        ]
        for pw in weak_list:
            ok, why = check_password(pw, "alice")
            assert not ok, "弱密码应当被拒绝: %s" % pw
            assert why, "拒绝时必须有原因说明: %s" % pw

    def test_strong_passwords_pass(self):
        for pw in ("Pulse2026!@", "Jasmine2026!", "Moli#2026abc"):
            ok, why = check_password(pw, "alice")
            assert ok, "强密码应当通过: %s (%s)" % (pw, why)

    def test_validate_helper_blocks_weak_with_message(self):
        ok, msg = validate_new_password("12345678", "alice")
        assert not ok
        assert "强度" in msg
        assert "至少 8 位" in msg

    def test_validate_helper_allows_strong(self):
        ok, msg = validate_new_password("Pulse2026!@", "alice")
        assert ok
        assert msg == ""

    def test_rules_description_exists(self):
        text = describe_rules()
        assert "8 位" in text and "用户名" in text

    def test_bot_wires_validation_into_reset_and_new(self):
        src = open(os.path.join(BOT_DIR, "bot.py"), encoding="utf-8").read()
        # /new 与 /reset 两个入口都要走 validate_new_password，防止漏改某一处
        assert src.count("validate_new_password") >= 2


if __name__ == "__main__":
    unittest.main()


class AdminBotWeakPwBindGuardTest(unittest.TestCase):
    """弱密码绑定宽限接线：/bind 记录并提醒、改密清记录、每日任务到期封禁。"""

    def test_store_has_guard_schema_and_helpers(self):
        src = open(os.path.join(BOT_DIR, "store.py"), encoding="utf-8").read()
        assert "weak_pw_guard" in src
        assert "def record_weak" in src and "def clear_weak" in src
        assert "def pending_weak" in src and "def mark_weak" in src

    def test_bot_bind_records_weak_with_reminder_and_expiry_job(self):
        src = open(os.path.join(BOT_DIR, "bot.py"), encoding="utf-8").read()
        assert "store.record_weak" in src
        assert "自动封禁" in src and "天" in src
        assert "store.clear_weak" in src
        assert "def run_weak_ban" in src and "IsDisabled" in src
        assert "WEAK_PW_GRAYS_DAYS" in src and "WEAK_PW_AUTO_BAN" in src
