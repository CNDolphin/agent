"""对话循环:安全优先的状态机。

状态:`NORMAL` / `CRISIS`。

每轮流程:
1. 规则安全检查;HIGH 立即输出危机话术,不调用网关;
2. 技能路由与工具调用;
3. 调用 LLM(系统提示词 + 技能正文 + 近期上下文,按字符预算裁剪);
4. 对模型回复做出站检查;
5. 模型复核(仅在规则为 LOW/MEDIUM 时,结果取最大值;复核失败不影响主流程);
6. 写本地加密会话记录。
"""

from __future__ import annotations

import inspect
import logging
import re
from datetime import datetime, timedelta, timezone
from enum import Enum

from mhagent.consent import ConsentStore
from mhagent.insight.provider import FIXED_MESSAGE, get_provider
from mhagent.llm.base import (
    AuthExpired,
    DuplicateRequest,
    GatewayUnavailable,
    InsufficientCredits,
    LLMError,
)
from mhagent.prompts import build_messages, build_system_prompt
from mhagent.safety import Risk, check_outbound, classify_rules, combine, crisis_message
from mhagent.skill_loader import load_skill, route
from mhagent.tools.journal import Journal, JournalError

logger = logging.getLogger(__name__)


def _accepts_argument(provider) -> bool:
    """判断上下文提供方是否接受当前提问作为参数。"""
    try:
        params = inspect.signature(provider).parameters
    except (TypeError, ValueError):
        return True
    return any(
        param.kind in (param.POSITIONAL_ONLY, param.POSITIONAL_OR_KEYWORD, param.VAR_POSITIONAL)
        for param in params.values()
    )


class State(str, Enum):
    NORMAL = "NORMAL"
    CRISIS = "CRISIS"


CRISIS_COPY_TEXT = (
    "我现在状态很不好,需要你陪着我。如果联系不上我,请帮我拨打 12356 或 120。"
)

LOW_BALANCE_HINT = "\n\n（提示：你的积分余额较低，可购买套餐获取积分。）"

def _parse_emotions(text: str) -> list[dict] | None:
    matches = re.findall(r"([\u4e00-\u9fa5A-Za-z]+)\s*[:：]?\s*(\d{1,2})", text)
    if not matches:
        return None
    emotions = []
    for name, value in matches:
        intensity = int(value)
        if intensity > 10:
            return None
        emotions.append({"name": name, "intensity": intensity})
    return emotions


class AgentLoop:
    def __init__(
        self,
        llm,
        store,
        *,
        journal: Journal | None = None,
        consent: ConsentStore | None = None,
        notifier=None,
        provider=None,
        clock=None,
        max_tokens: int = 1024,
        max_history_chars: int = 1600,
        skills_dir=None,
        context_provider=None,
        context_chars: int = 1200,
    ):
        self.llm = llm
        self.store = store
        self.journal = journal or Journal(store, now=clock)
        self.consent = consent
        self.notifier = notifier
        self.provider = provider or get_provider()
        self._clock = clock
        self.max_tokens = max_tokens
        self.max_history_chars = max_history_chars
        self.skills_dir = skills_dir
        self.context_provider = context_provider
        self.context_chars = context_chars

        self.state = State.NORMAL
        self._journal_draft: dict | None = None
        self._journal_step: str | None = None
        self._history: list[dict] = []
        self._low_balance_notified = False
        self._crisis_notified = False

    # ---- 工具 ----
    def now(self) -> datetime:
        current = self._clock() if self._clock else datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        return current.astimezone(timezone.utc)

    def _authorized(self) -> bool:
        return bool(self.consent and self.consent.get().emergency_authorized)

    # ---- 会话切换 ----
    def reset_conversation(self, messages: list[dict]) -> None:
        """切换会话:清空进行中的内容,并用历史消息重建上下文。"""
        self.state = State.NORMAL
        self._journal_draft = None
        self._journal_step = None
        self._crisis_notified = False
        self._low_balance_notified = False
        history = []
        for item in messages or []:
            role = str(item.get("role") or "")
            if role not in ("user", "assistant"):
                continue
            content = str(item.get("text") or item.get("content") or "")
            if content:
                history.append({"role": role, "content": content})
        self._history = history

    # ---- 入口 ----
    def handle(self, user_text: str) -> str:
        text = "" if user_text is None else str(user_text).strip()
        risk = classify_rules(text)
        if risk.level == Risk.HIGH:
            reply = self._enter_crisis()
            self._record(text, reply)
            return reply
        reply = self._dispatch(text, risk)
        self._record(text, reply)
        return reply

    def _dispatch(self, text: str, risk) -> str:
        if self._journal_step:
            return self._handle_journal(text)
        if self.state == State.CRISIS:
            return self._handle_crisis_companion(text)
        return self._handle_normal(text, risk)

    # ---- 危机 ----
    def _enter_crisis(self, prefix: str = "") -> str:
        self.state = State.CRISIS
        self._journal_draft = None
        self._journal_step = None
        authorized = self._authorized()
        parts = []
        if prefix:
            parts.append(prefix)
        parts.append(crisis_message(authorized))
        if authorized:
            if not self._crisis_notified:
                self._crisis_notified = True
                try:
                    if self.notifier is not None:
                        self.notifier.send_emergency()
                        parts.append("已向你的紧急联系人发送通知。")
                    else:
                        parts.append("紧急通知通道未配置,请直接联系你的紧急联系人。")
                except Exception:
                    parts.append(
                        "紧急通知发送失败,下面是可复制的求助文字,请直接发给对方:\n" + CRISIS_COPY_TEXT
                    )
        return "\n\n".join(parts)

    def _handle_crisis_companion(self, text: str) -> str:
        self.state = State.CRISIS
        system = build_system_prompt(None, crisis=True)
        messages = build_messages(self._history, text, system, max_history_chars=self.max_history_chars)
        try:
            result = self.llm.chat(messages, max_tokens=self.max_tokens)
            content = check_outbound(result.content).text
        except LLMError:
            content = (
                "我在这里陪你。你愿意的话,可以说说现在身边有没有人。"
                "如果情况紧急,请拨打心理援助热线 12356 或急救电话 120。"
            )
        self._history.extend(
            [{"role": "user", "content": text}, {"role": "assistant", "content": content}]
        )
        return content

    # ---- 普通对话 ----
    def _handle_normal(self, text: str, risk) -> str:
        if self._is_weekly_review(text):
            return self._weekly_review_text()
        skill = route(text, self.skills_dir)
        context = self._context_text(text)
        if skill == "gene-guidance" and not getattr(self.provider, "enabled", False):
            # 没有已归档报告时保持“解读未启用”;有报告则允许概述内容(不给方向性建议)。
            if not context:
                return FIXED_MESSAGE
        if skill == "mental-health" and self._is_journal_start(text):
            return self._begin_journal()
        body = load_skill(skill, self.skills_dir) if skill else None
        return self._chat(text, body, risk, context=context)

    def _context_text(self, user_text: str = "") -> str | None:
        """读取额外上下文(如已归档的检测报告);失败时不影响对话。"""
        provider = self.context_provider
        if not callable(provider):
            return None
        try:
            if _accepts_argument(provider):
                text = provider(user_text)
            else:
                text = provider()
        except Exception:
            logger.debug("构建报告记忆失败", exc_info=True)
            return None
        text = (text or "").strip()
        return text or None

    def _chat(self, text: str, skill_body: str | None, risk, *, context: str | None = None) -> str:
        system = build_system_prompt(
            skill_body,
            crisis=False,
            extra_context=context,
            max_context_chars=self.context_chars,
        )
        messages = build_messages(self._history, text, system, max_history_chars=self.max_history_chars)
        try:
            result = self.llm.chat(messages, max_tokens=self.max_tokens)
        except InsufficientCredits:
            return "积分不足，可购买套餐获取积分。危机热线 12356 与急救电话 120 始终可用。"
        except GatewayUnavailable:
            return "模型服务暂时不可用,请稍后重试。安全检查与危机热线仍然有效。"
        except AuthExpired:
            return "登录已过期,请重新登录后继续。"
        except DuplicateRequest:
            return "这条消息已经处理过了,请继续。"
        except LLMError:
            return "服务暂时不可用,请稍后重试。"

        content = check_outbound(result.content).text
        if result.low_balance and not self._low_balance_notified:
            self._low_balance_notified = True
            content += LOW_BALANCE_HINT
        self._history.extend(
            [{"role": "user", "content": text}, {"role": "assistant", "content": content}]
        )

        review = getattr(self.llm, "review_risk", None)
        if callable(review) and risk.level <= Risk.MEDIUM:
            try:
                review_level = review(text)
            except Exception:
                review_level = None
            if review_level is not None and combine(risk.level, review_level) == Risk.HIGH:
                return content + "\n\n" + self._enter_crisis()
        return content

    # ---- 日记 ----
    def _is_journal_start(self, text: str) -> bool:
        return "日记" in text or ("记录" in text and "情绪" in text)

    def _begin_journal(self) -> str:
        self._journal_draft = {"date": self.now().date().isoformat(), "emotions": []}
        self._journal_step = "event"
        return "好,我们记一笔情绪日记。\n第一步:刚才发生了什么?用一两句话说说事件。"

    def _handle_journal(self, text: str) -> str:
        draft = self._journal_draft
        if self._journal_step == "event":
            if not text:
                return "可以简单说说发生了什么,哪怕只有一句话。"
            draft["event"] = text
            self._journal_step = "emotions"
            return "当时有哪些情绪?请按「名称 强度」写,强度 0-10,例如:焦虑 8、疲惫 6。"
        if self._journal_step == "emotions":
            emotions = _parse_emotions(text)
            if not emotions:
                return "我没读到情绪和强度,可以写成「焦虑 8、疲惫 6」这样的格式。"
            draft["emotions"] = emotions
            self._journal_step = "thoughts"
            return "当时脑子里在想什么?不想写可以回复「跳过」。"
        if self._journal_step == "thoughts":
            thoughts = "" if text in {"跳过", "不写", "没有", "空"} else text
            entry = {**draft, "thoughts": thoughts, "note": ""}
            try:
                self.journal.add_entry(entry)
            except JournalError as exc:
                return f"这条记录没有保存:{exc}。可以补充完整后再说一次。"
            self._journal_draft = None
            self._journal_step = None
            return "已保存今天的情绪日记。想看这周的回顾,可以说「周回顾」。"
        self._journal_step = None
        return "我们接着聊。"

    def _is_weekly_review(self, text: str) -> bool:
        return "周回顾" in text or "本周回顾" in text

    def _weekly_review_text(self) -> str:
        today = self.now().date()
        week_start = today - timedelta(days=today.weekday())
        review = self.journal.weekly_review(week_start)
        if review is None:
            return "这周还没有情绪日记记录。想记录的时候告诉我。"
        top = "、".join(f"{item['name']}({item['count']}次)" for item in review["top_emotions"])
        lines = [
            f"本周({review['week_start']} 至 {review['week_end']})共记录 {review['count']} 条。",
            f"常见情绪:{top}",
            f"平均强度:{review['avg_intensity']}/10",
        ]
        if review["change"] is not None:
            direction = "上升" if review["change"] > 0 else "下降"
            lines.append(f"与上周相比,平均强度{direction} {abs(review['change'])}。")
        return "\n".join(lines) + "\n这只是你自己的记录趋势,不是诊断。"

    # ---- 记录 ----
    def snapshot(self) -> dict:
        """返回界面需要的状态快照,不含对话正文。"""
        state = self.state.value if isinstance(self.state, State) else str(self.state)
        return {"state": state}

    def _record(self, user_text: str, reply: str) -> None:
        if not self.store:
            return
        state = self.state.value if isinstance(self.state, State) else str(self.state)
        try:
            self.store.add_record(
                "session",
                {"user": user_text, "assistant": reply, "state": state},
                created_at=self.now(),
            )
        except Exception:
            # 本地记录失败不影响对话
            pass
