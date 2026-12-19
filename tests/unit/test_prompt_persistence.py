"""系统提示词必须要求：完成前验证、清单翻到底、少转人工、别草草失败。"""
from seetouch.reasoning.prompts import static_system_prompt


def test_completion_requires_verification_not_just_matching_page():
    text = static_system_prompt()
    assert "完成前自检" in text
    assert "不能输出 COMPLETE/ANSWER" in text
    assert "页面看起来相关" in text


def test_enumeration_tasks_must_scroll_to_end_before_answer():
    text = static_system_prompt()
    assert "整理/汇总清单类任务必须完整采集" in text
    assert "滚动列表直到出现“没有更多/到底”" in text


def test_takeover_is_restricted_to_credentials_and_biometrics():
    text = static_system_prompt()
    assert "只有登录、密码、验证码、二次验证、生物识别、支付密码、滑块验证才输出 TAKE_OVER" in text
    assert "普通页面不要转人工" in text


def test_failure_requires_exhausting_alternatives():
    text = static_system_prompt()
    assert "不要草草结束" in text
    assert "不得因“不确定”“看起来不像”就放弃或转人工" in text
