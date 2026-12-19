"""产品 prompt 模板与历史摘要构造。

设计要点(相对比赛 prompt 的差异):
  - 去掉"评测系统已自动纠正"措辞(产品没有 ground-truth ref)
  - 增加真实场景提示:登录/验证码、网络异常、应用崩溃、需要授权弹窗
  - OPEN 输出应用显示名(桌面图标名);系统按应用索引精确/模糊匹配,未命中时反馈候选让模型重选
  - 保留 screen_summary / action_summary 作为上下文延续机制
  - 保留 JSON Schema + 参数规则 + few-shot 三段式
"""

from __future__ import annotations

import ast
import json
import re
from typing import Any

from ..harness.context import SOURCE_TEXT_PREFIX, render_screen_summary
from .base import StepRecord


# 静态前缀：变量全部移到末尾，保证每一步发给模型的这段字节完全相同，
# provider 的 prefix cache（OpenAI/DeepSeek 自动缓存、Gemini 隐式缓存）才能命中。
SYSTEM_PROMPT_STATIC = """\
你是手机 GUI Agent。根据任务、当前截图和历史，只决定下一步的一个动作。

规则:
1. 一步一动作；坐标用 0-1000 归一化，点控件中心。
2. 先看“当前界面控件”：用 text/desc 找目标，center 可直接用；空输入框看 hint；checked/selected 表示已开关；disabled 不可点。
3. 搜索要完整输入：CLICK 输入框 → TYPE 关键词 → ENTER；不要点历史词、推荐词或分类标签。
4. 打开应用用 OPEN，参数是应用显示名（不是包名）；OPEN 失败按备注换关键词，不要重复同一个失败动作。
5. 广告、弹窗、优惠券、权限提示、加载失败：自己关闭、允许、WAIT、重试或 BACK。只有登录、密码、验证码、二次验证、生物识别、支付密码、滑块验证才输出 TAKE_OVER，并在 reason 写清原因；普通页面不要转人工。
6. 页面不对就 BACK；回桌面用 HOME；加载中或刚切换页面用 WAIT；不要反复点同一控件。
7. 只有用户偏好或目标本身有歧义（选哪个联系人/日期/两种做法）才 ASK_USER；看不清界面、找不到控件不许问用户，继续观察、滚动、搜索或尝试。
8. 不要草草结束：先尝试替代路径（换入口、换搜索词、滚动、返回重进、重试）；实在无法完成才 FAIL，并写明已尝试的步骤。不得因“不确定”“看起来不像”就放弃或转人工。
9. 完成前自检：任务要求的每个动作/对象都做了吗？结果在界面上确认了吗？清单类是否滚动到底、没有漏项？任何一项没确认就继续下一步，不能输出 COMPLETE/ANSWER；仅仅“页面看起来相关”不算完成。
10. 整理/汇总清单类任务必须完整采集后再回答：滚动列表直到出现“没有更多/到底”，或连续两次滚动内容不变；不要只看首屏就总结。
11. 发送、删除、支付、下单、授权等敏感操作照常执行，系统会在执行前请用户确认；risk 只描述本步，填 low/medium/high。
12. 跨应用传递信息时以历史里读到的真实内容为准，不要编造；回到旧应用用 OPEN。
13. 答案只来自当前或历史截图、控件，查不到就如实说明，不编造。

14. 跨应用发送/保存：目标文本以“待发原文：”为准，保留大小写、空格和全角／半角标点；“标题、名称或编号发给某人”要求发送纯文字。核对收件人，再用 TYPE 在消息输入框填入完整原文；只有看到本次新发出的相符消息或发送成功回执，才能 COMPLETE。用户明确要求分享视频、卡片或链接时，按用户指定的内容形式分享。
15. 新建一条笔记：先点击空标题栏；用户指定写正文时，使用正文框；核对字段中实际显示的全文并退出编辑，从笔记列表核实新增条目，才可 COMPLETE；已有相符草稿时继续保存同一条。

action_summary 写清本步点的是什么，例如“点击‘确认删除’按钮”。

只输出一个 JSON，不要 Markdown 或解释:
{
  "screen_summary": "<当前界面与任务进度>",
  "action_summary": "<本步动作，如：点击‘确认删除’按钮>",
  "risk": "<low|medium|high>",
  "risk_reason": "<本步风险理由>",
  "action": "<CLICK|LONG_PRESS|TYPE|ENTER|SCROLL|OPEN|BACK|HOME|WAIT|COMPLETE|FAIL|ASK_USER|TAKE_OVER|ANSWER>",
  "parameters": {}
}

参数:
- CLICK: {"point":[x,y]}
- LONG_PRESS: {"point":[x,y]}
- TYPE: {"text":"..."}
- ENTER: {}
- SCROLL: {"start_point":[x1,y1],"end_point":[x2,y2]}
- OPEN: {"app_name":"应用显示名"}
- BACK: {}
- HOME: {}
- WAIT: {} 或 {"seconds":1.5}
- COMPLETE: {} 或 {"answer":"...","source_step":N}
- ANSWER: {"answer":"...","source_step":N}
- FAIL: {"reason":"..."}
- ASK_USER: {"question":"...","options":[]}
- TAKE_OVER: {"reason":"..."}

不要输出 JSON 以外的内容。
"""
# 静态串里原来用 {{ }} 转义，现在改为字面大括号
SYSTEM_PROMPT_STATIC = SYSTEM_PROMPT_STATIC.replace("{{", "{").replace("}}", "}")

# 动态段：任务 + 记忆/用户补充 + 历史 + 观测。顺序固定，越靠前越稳定。
USER_PROMPT_TEMPLATE = """\
用户任务:
{instruction}
{extra}
历史动作摘要:
{history}
"""


def static_system_prompt() -> str:
    """每一步都完全相同的系统前缀（用于前缀缓存）。"""
    return SYSTEM_PROMPT_STATIC


def build_user_block(
    instruction: str,
    history_text: str,
    *,
    extra: str = "",
    pinned_inputs: str = "",
) -> str:
    """拼动态段。``pinned_inputs`` 是用户明确给出的补充，永远放在历史之前。"""
    blocks: list[str] = []
    if extra.strip():
        blocks.append(extra.strip())
    if pinned_inputs.strip():
        blocks.append(pinned_inputs.strip())
    return USER_PROMPT_TEMPLATE.format(
        instruction=instruction.strip(),
        extra=("\n" + "\n".join(blocks) + "\n") if blocks else "",
        history=history_text.strip() if history_text.strip() else "无",
    )


def build_system_prompt(instruction: str, history_text: str) -> str:
    """兼容旧接口：静态前缀 + 动态段拼成一段文本。"""
    return static_system_prompt() + "\n" + build_user_block(instruction, history_text)


def build_history_summary(history: list[StepRecord], n_recent: int = 8) -> str:
    """把最近 n 步的记录转成给模型读的紧凑文本。"""
    if not history:
        return "无"

    lines: list[str] = []
    for rec in history[-n_recent:]:
        step_lines = [f"Step {rec.step}:"]
        if rec.app:
            step_lines.append(f"- 应用: {rec.app}")
        if rec.screen_summary:
            step_lines.append(f"- 界面描述: {render_screen_summary(rec.screen_summary)}")
        if rec.action_summary:
            step_lines.append(f"- 操作描述: {rec.action_summary}")
        params_text = json.dumps(rec.action.parameters, ensure_ascii=False, separators=(",", ":"))
        step_lines.append(f"- 实际动作: {rec.action.type} {params_text}")
        if rec.execution_success is False:
            step_lines.append("- 执行状态: 失败")
        elif rec.execution_success is True:
            step_lines.append("- 执行状态: 成功")
        for note in rec.notes:
            step_lines.append(f"- 备注: {note}")
        lines.append("\n".join(step_lines))
    return "\n".join(lines)


# -------------------- 历史摘要文本中可能用到的辅助 --------------------

def extract_summary_fields(raw_output: str) -> dict[str, str]:
    """从模型 raw_output 里抽取 screen_summary / action_summary。

    给 Runner 在记录历史时用。兼容多种 JSON 写法和字段别名。
    """
    text = (raw_output or "").strip()
    if not text:
        return {}

    candidates: list[str] = [text]
    fenced = _extract_first_code_block(text)
    if fenced:
        candidates.insert(0, fenced.strip())
    json_fragment = _extract_first_json_object(text)
    if json_fragment:
        candidates.append(json_fragment)

    for cand in candidates:
        parsed = _try_parse_json(cand)
        if isinstance(parsed, dict):
            risk = str(parsed.get("risk") or parsed.get("risk_level") or "medium").strip().lower()
            if risk not in {"low", "medium", "high"}:
                risk = "medium"
            return {
                "risk": risk,
                "risk_reason": _clean(parsed.get("risk_reason") or parsed.get("riskReason") or ""),
                "screen_summary": _screen_summary(parsed.get("screen_summary")
                                        or parsed.get("current_screen")
                                        or parsed.get("screen")
                                        or parsed.get("observation")
                                        or parsed.get("界面总结")
                                        or parsed.get("当前界面")),
                "action_summary": _clean(parsed.get("action_summary")
                                         or parsed.get("next_action")
                                         or parsed.get("action_intent")
                                         or parsed.get("操作总结")
                                         or parsed.get("本步操作")),
            }
    return {}


def _screen_summary(value: Any) -> str:
    # An explicitly transcribed field is task data. Ordinary summaries stay short.
    if isinstance(value, str) and value.startswith(SOURCE_TEXT_PREFIX):
        return value
    return _clean(value)


def _clean(value: Any, max_chars: int = 120) -> str:
    if value is None:
        return ""
    text = str(value).strip().replace("\r", " ").replace("\n", " ")
    text = re.sub(r"\s+", " ", text)
    if len(text) > max_chars:
        return text[:max_chars] + "..."
    return text


def _extract_first_code_block(text: str) -> str | None:
    match = re.search(r"```(?:json)?\s*(.*?)```", text, re.IGNORECASE | re.DOTALL)
    return match.group(1) if match else None


def _extract_first_json_object(text: str) -> str | None:
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escape = False
    quote = ""
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                in_string = False
            continue
        if ch in ('"', "'"):
            in_string = True
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return None


def _try_parse_json(text: str) -> Any:
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        pass
    try:
        return ast.literal_eval(text)
    except Exception:
        return None
