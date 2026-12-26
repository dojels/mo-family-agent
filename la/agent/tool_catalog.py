"""会话的工具目录装配。

从 MemorySession._build_registry 抽出来的职责：只回答"这一轮模型能看到哪些工具"。
会话本身不该知道每个工具的参数 schema 与构造依赖；它只提供时钟、存储和回调。

⚠️ 工具清单必须稳定（不按会话临时增删）—— 变一次就会击穿 KV 前缀缓存。
⚠️ 新增工具时 required / params 必须成对，详见 tests/test_m13_tool_schema.py。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..base.phases import PHASE_ANSWER, PHASE_ARCH, PHASE_QA
from ..base.tools import build_base_tools, build_web_tools
from ..base.web import build_web_backend
from ..domain.receipts import DOMAIN_ARTIFACT
from ..ops import settings_store
from ..tools.archive_tools import build_archive_tools
from ..tools.interval_tools import build_interval_tools
from ..tools.metadata import internal_names
from ..tools.registry import RISK_CONFIRM, RISK_LOW, ToolRegistry, ToolSpec
from ..tools.task_tools import build_task_tools
from ..tools.time_tools import build_time_tools
from .context_trace import read_records, trace_path_for
from .econ_pending import register_econ_pending

INTERNAL_TOOLS = internal_names()


def build_session_registry(host: Any) -> ToolRegistry:
    """按会话宿主装配工具注册表（宿主 = MemorySession）。"""
    from ..tools.insight_tools import build_insight_tools

    # ⭐ D148:联网后端在**注册时**装配一次(只读配置,不碰网络)。
    #    没有 key 时 search 为 None、fetch 回落本机 —— 工具照样注册,
    #    调用时如实说明(工具清单随运行环境变会击穿前缀缓存,见 llm/tools.py)。
    _web = build_web_backend(host.settings)
    # ⭐ D191:OCR 后端同样在**注册时**装配一次(只读配置,不碰网络)。
    #    没 key / 离线模式时它是 None,抽取层会如实降级成"读不出"。
    from ..base.ocr import build_ocr

    _ocr = build_ocr(host.settings)

    def _tool_names() -> tuple[str, ...]:
        """**模型可选**的工具名(延迟求值:建 registry 时它还没赋值)。

        ⚠️ 与使用报表同一口径:去掉框架自己发起的那几个(INTERNAL_TOOLS)。
           否则"从未调用"会把 spawn_sub_agents 这类**一直由系统调用**的工具
           也列进去,让模型以为自己有工具闲置着。
        """
        current = getattr(host, "registry", None)
        if current is None:
            return ()
        return tuple(name for name in current.names() if name not in INTERNAL_TOOLS)

    def _trace_records() -> list[dict[str, Any]]:
        """最近几轮轨迹(由"这一份记忆住在哪"决定路径,不读全局 data/)。"""
        archive = getattr(host.store, "archive_dir", None)
        root = Path(archive).parent if archive else None
        try:
            return read_records(limit=40, path=trace_path_for(root))
        except Exception:  # noqa: BLE001 - 轨迹读不到就不算"丢消息",不编数字
            return []

    # 护栏 G18:只读开关在这里生效 —— 工具层拒绝,而不是提示词里请求它别写。
    registry = ToolRegistry(
        audit_sink=host._audit, risk_approver=host._approve,
        read_only=host.settings.read_only,
        direct_write=host.direct_write,
        on_event=host._on_tool_event,
        guard=host._wake_guard if host.wake_mode else None,
    )
    registry.register_all(
        build_archive_tools(host.store, session_id=host.session_id)
    )
    # ⭐ M12 基础能力层:读 / 看 / 找 / 写。
    #    ⚠️ 视觉模型与素材层都可能是 None(离线模式、没有领域库),
    #       这时工具照样注册、调用时**如实报错**,而不是悄悄少几个工具 ——
    #       工具清单随会话变会击穿 KV 前缀缓存(见 llm/tools.py 的告诫)。
    registry.register_all(
        build_base_tools(
            materials=host.materials,
            artifacts=host.study.artifacts if host.study is not None else None,
            media=host.study.media if host.study is not None else None,
            receipts=host.receipts,
            receipt_domain=DOMAIN_ARTIFACT,
            vision_factory=(None if host.settings.provider == "fake" else (lambda: host.client)),
            vision_model=host.settings.model,
            session_id=host.session_id,
            ocr=_ocr,
        )
    )
    # ⭐ M12 联网:默认关(LA_WEB_ENABLED=0)。工具**照样注册**,调用时如实说明 ——
    #    工具清单随配置变会击穿 KV 前缀缓存,也会让模型"以为不能联网"。
    registry.register_all(
        build_web_tools(
            # ⭐ 传**函数**而不是布尔:聊天页的「联网」按钮点了就生效,
            #    常驻的微信桥接会话不用重启(库里没记录时才回落到 .env 的默认值)。
            enabled=lambda: settings_store.web_enabled(
                host.assistant_conn, default=host.settings.web_enabled,
            ),
            # ⭐ D148:后端换成 DeepSeek 官方 Search / Fetch(同一个 key)。
            provider=_web.search,
            fetcher=_web.fetch,
            provider_name=_web.search_name,
            fetch_name=_web.fetch_name,
            on_usage=host._record_web_usage,
            session_id=host.session_id,
        )
    )
    # ⭐ D196:通用时间算术 + 进行中区间。都挂 ANSWER 阶段(模型主动问),
    #    不占 QA/ARCH 检索预算。工具清单保持稳定(不按会话增删)→ 前缀缓存可命中。
    registry.register_all(build_time_tools(now_provider=host.settings.now))
    registry.register_all(
        build_interval_tools(store=host.intervals, now_provider=host.settings.now)
    )
    registry.register(
        ToolSpec(
            # ⚠️ required= 与 params= 各写一份就是"声明了两遍,只生效一遍"的经典坑:
            #    这个工具曾经只写了 required,模型看到的是没有任何属性的对象(见 D90)。
            #    新增工具时两者必须一起写 —— tests/test_m13_tool_schema.py 会拦。
            name="query_summary_pool",
            description=(
                "检索长期记忆摘要池;回答关于过去的问题时先用它(快路径)。"
                "⭐ query **原样用用户那句话里的关键词**,别改写成书面语 —— "
                "中文检索按停用词切词,改写了反而匹配不上。"
                "未命中就如实说「记忆里没有」,不要用听起来合理的猜测填空;"
                "它没命中时再走 query_archive_search / query_timestamp_range(慢路径)。"
            ),
            phase=PHASE_QA,
            risk=RISK_LOW,
            timeout_ms=3000,
            handler=host._handle_summary_pool,
            output_budget_tokens=1500,
            required=("query",),
            params={
                # 设计深化 §3.1 的参数表:query / tags / since / limit(1..20,默认 10)
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "要检索的关键词(用户原话里的词就行,例如 装修预算)",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "可选:只看带这些标签的摘要。标签由桶里出现过的工具/领域事件"
                            "自动打,取值:ledger(账目)/calendar(日程)/health(健康)/"
                            "study(错题)/task(待办·目标·提醒)/memory(明确记住的事)。"
                            "也接受中文(如 健康/账目/错题)。"
                        ),
                    },
                    "since": {
                        "type": "string",
                        "description": "可选:只看这个时刻之后的摘要(ISO8601,例如 2026-10-01T00:00:00+08:00)",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 20,
                        "description": "最多带回几条,默认 10",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        )
    )
    # ⭐ 统一反馈机制(M9):模型自己也能问用户一句,答案是**工具结果**,
    #    它接着往下做 —— 不需要用户重新说一遍。
    #    超时上限有两条:这里的 timeout_ms(硬上限)与 broker 的等待上限。
    registry.register(
        ToolSpec(
            name="ask_user",
            description=(
                "问用户一个只有他能拍板的问题,拿到回答再继续。"
                "⭐ 只在**真的需要他拍板**时用:新分类该叫什么、两笔账哪笔对、"
                "这一笔算收入还是支出、两个日程冲突了保哪个。"
                "能在账本/日历/健康页里查到的事实**不要问** —— 先查。"
                "options 给 2~5 个「点一下就完事」的说法,用户也可以自己打字。"
                "一次只问一个问题,问完等回答;"
                "拿到 status=answered 就按 selected/text 执行;"
                "status=timeout/cancelled/unavailable 表示**他没回答,不是同意**。"
            ),
            phase=PHASE_ANSWER,
            risk=RISK_LOW,
            timeout_ms=600000,
            handler=host._handle_ask,
            output_budget_tokens=400,
            writes=False,
            required=("prompt",),
            params={
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "要问用户的那句话,直接问,别绕。例:这笔修车费想放哪个分类?",
                    },
                    "options": {
                        "type": "array",
                        "maxItems": 6,
                        "description": "给用户点的选项。每个选项是一句能直接执行的话。",
                        "items": {
                            "type": "object",
                            "properties": {
                                "label": {"type": "string", "description": "按钮上的字,≤16 字"},
                                "description": {
                                    "type": "string",
                                    "description": "这个选项意味着什么,一句话",
                                },
                                "value": {
                                    "type": "string",
                                    "description": "选中后回给你的值;不填就等于 label",
                                },
                            },
                            "required": ["label"],
                            "additionalProperties": False,
                        },
                    },
                    "allow_text": {
                        "type": "boolean",
                        "description": "是否允许用户自己写一段回答,默认 true",
                    },
                    "multi": {"type": "boolean", "description": "是否允许多选,默认 false"},
                    "domain": {
                        "type": "string",
                        "description": "这次提问属于哪个域:ledger/calendar/health/study/task/memory/system",
                    },
                    "context": {
                        "type": "object",
                        "description": "给用户看的上下文(金额、时间、候选分类等),前端原样显示",
                    },
                },
                "required": ["prompt"],
                "additionalProperties": False,
            },
        )
    )
    # ⭐ 2026-11-21:用户主动要求压缩上下文。
    #    确认必须由**工具自己**发起(与 memory_note 同一条口径):
    #    模型只负责听懂"压缩上下文",不能替用户确认;没回答/答得含糊一律不压。
    registry.register(
        ToolSpec(
            name="compact_context",
            description=(
                "用户明确要求压缩上下文 / 压缩记忆 / 整理聊天记录时调用。"
                "调用后会先问用户一句确认;他确认后才把最旧的一段历史压成摘要"
                "(保留最近约 20%),原始事件仍在归档里,摘要以后靠检索使用。"
                "⭐ 不要自己先问一遍,也不要只解释「不能压缩」;"
                "工具结果说没压成,就不要声称已压缩。"
            ),
            phase=PHASE_ANSWER,
            risk=RISK_LOW,
            timeout_ms=600000,
            handler=host._handle_compact_context,
            output_budget_tokens=600,
            # 压缩会新增摘要并改写投影 —— 与写操作同一条只读闸。
            writes=True,
            params={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        )
    )
    registry.register(
        ToolSpec(
            # ⚠️ 同 query_summary_pool:required 与 params 必须成对出现(D90)。
            name="spawn_sub_agents",
            description=(
                "派并行子代理分头挖掘档案的多个时间窗;上下文隔离,返回结构化报告。"
                "⭐ 只在**一个时间窗翻不完**时用它(总步数上限只有 6 步);"
                "每个任务给一个明确的问题 + 一个不重叠的时间窗,最多 4 个。"
                "时间窗给具体时刻(ISO8601),不要写「上个月」这种相对说法。"
            ),
            phase=PHASE_ARCH,
            risk=RISK_CONFIRM,
            timeout_ms=150000,
            handler=host._handle_spawn,
            output_budget_tokens=2500,
            required=("tasks",),
            params={
                "type": "object",
                "properties": {
                    "tasks": {
                        "type": "array",
                        "maxItems": 4,
                        "description": "分派给子代理的时间窗任务;每个代理只看自己那一段,最多 4 个",
                        "items": {
                            "type": "object",
                            "properties": {
                                "query": {
                                    "type": "string",
                                    "description": "要在这个时间窗里找什么(一句话,含关键词)",
                                },
                                "start": {
                                    "type": "string",
                                    "description": "时间窗开始,ISO8601 带时区,例如 2026-09-01T00:00:00+08:00",
                                },
                                "end": {
                                    "type": "string",
                                    "description": "时间窗结束,ISO8601 带时区(不含)",
                                },
                                "label": {
                                    "type": "string",
                                    "description": "这一段叫什么(给用户看的短标签,如 九月的装修讨论)",
                                },
                            },
                            "required": ["query", "start", "end"],
                            "additionalProperties": False,
                        },
                    },
                    "max_agents": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 4,
                        "description": "最多派几个(默认 2,上限 4);任务数与它取小",
                    },
                    "max_tokens_per_agent": {
                        "type": "integer",
                        "minimum": 100,
                        "maximum": 2000,
                        "description": "每个代理返回片段的 token 上限(默认 500);代码会强制截断",
                    },
                },
                "required": ["tasks"],
                "additionalProperties": False,
            },
        )
    )
    from ..tools.finance_agent import make_finance_handler

    registry.register(
        ToolSpec(
            name="finance_agent",
            description=(
                "调用独立经济服务：回答公司财务事实与公告原文问题，并读取个人数据；"
                "用户报成交时可记录并更新流水/持仓。"
                "营收、利润、资产负债、现金流、同比、毛利率、管理层讨论原文依据等。"
                "已入库 600519 贵州茅台、600009 上海机场、002472 双环传动；以服务实际覆盖为准。"
                "question 必须自包含：写明公司、报告期/年份、指标、比较对象或要找的原文，"
                "不能只写‘它’或‘刚才那只’。一般一次调用即可，请把要比较或解释的点一次写全。"
                "返回结论与出处；数字、页码请原样保留，不要改写或编造。"
                "如果库内没有，经济服务会照实说没有；不要替它补答案。"
            ),
            phase=PHASE_ANSWER,
            risk=RISK_LOW,
            timeout_ms=240000,
            handler=make_finance_handler(
                context=host,
                register_pending=lambda job_id, question: register_econ_pending(host, job_id, question),
            ),
            output_budget_tokens=1600,
            required=("question",),
            writes=True,
            params={
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": (
                            "自包含的完整问题，包含公司、报告期/年份、指标、"
                            "比较对象或要找的原文"
                        ),
                    },
                },
                "required": ["question"],
                "additionalProperties": False,
            },
        )
    )
    if host.ledger is not None:
        from ..domain.tools import (
            build_calendar_tools,
            build_health_tools,
            build_ledger_tools,
            build_study_tools,
        )

        registry.register_all(
            build_ledger_tools(
                host.ledger, session_id=host.session_id, direct_write=host.direct_write,
                # 领域层也能提问(新建分类要用户点头)—— 用同一套机制。
                ask=host.ask,
            )
        )
        if host.calendar is not None:
            registry.register_all(
                build_calendar_tools(host.calendar, session_id=host.session_id)
            )
        if host.study is not None:
            registry.register_all(
                build_study_tools(
                    host.study, session_id=host.session_id,
                    # ⭐ 2026-12-01(D189):"这是错题,录一下"的回程 —— 把原图
                    #    送回识别流水线,而不是让模型手工填字段。
                    intake=getattr(host, "intake", None),
                )
            )
        if host.health is not None:
            registry.register_all(
                build_health_tools(host.health, session_id=host.session_id)
            )
    if host.notes is not None:
        # ⚠️ 笔记工具**不在**上面那个 if host.ledger 里:笔记不依赖账本库,
        #    只依赖 assistant.db。装配条件写错会让"只有记忆的会话"里没有笔记。
        from ..domain.tools import build_note_tools

        registry.register_all(
            build_note_tools(host.notes, session_id=host.session_id)
        )
    registry.register_all(
        build_task_tools(
            todos=host.todos,
            goals=host.goals,
            schedules=host.schedules,
            library=host.library,
            # ⭐ 2026-10-22:模型主动记事实前先问用户(微信/网页同一套提问通道)。
            #    没确认就不写;用户说"不记"也不写。
            add_fact=host._confirm_and_add_fact,
            memory_note_marker=host._mark_note,
            # 记忆的"改口/遗忘"要能直接翻库:memory_correct / memory_recall。
            memory=host.store,
            # ⭐ 2026-10-25:待放行的候选要能在**对话里**放行(微信端唯一入口)。
            fact_gate=host.fact_gate,
            # ⭐ 2026-10-25:"关于她自己"的话归人格页,不进事实层。
            persona=host.persona,
            append_persona=host._confirm_and_append_persona,
            session_id=host.session_id,
        )
    )
    # ⭐ D138:自我观察(行为视角)。只在**主人明确要求审视自己**时调,不自动触发。
    #    ⚠️ 三个依赖都**延迟求值** —— 建 registry 的时候 host.registry 还不存在,
    #       而轨迹目录要跟着"这一份记忆住在哪"(与 _record_trace 同一条口径)。
    registry.register_all(
        build_insight_tools(
            host.store,
            assistant_conn=host.assistant_conn,
            catalog=_tool_names,
            trace_loader=_trace_records,
        )
    )
    # 定时唤醒专用:报告工具。**只在唤醒会话注册** —— 普通聊天里它不存在,
    # 模型也就不会误调。工具清单随会话变会击穿一次前缀缓存,但只发生在唤醒
    # 那一轮(罕见),比"普通聊天里多一个永远不用的工具"更划算。
    if host.wake_mode:
        registry.register(
            ToolSpec(
                name="wake_report",
                description=(
                    "只在**定时唤醒**里用:把这次要告诉用户的结果写下来。"
                    "⭐ 没有要用户处理的事、也没写数据时,**不要调用** —— 直接结束,"
                    "系统会记成一次静默成功。只有发现异常、或本次写了数据时才调用。"
                    "报告会由系统发到用户微信;你**不要**说自己已经发送/提醒过了。"
                ),
                phase=PHASE_ANSWER,
                risk=RISK_LOW,
                timeout_ms=1000,
                handler=host._handle_wake_report,
                output_budget_tokens=300,
                required=("text",),
                category="task",
                writes=False,
                params={
                    "type": "object",
                    "properties": {
                        "text": {
                            "type": "string",
                            "description": "给用户看的报告正文:结论先行,短句,不要 Markdown 表格",
                        },
                        "level": {
                            "type": "string",
                            "enum": ["info", "warn"],
                            "description": "info=只是告知;warn=需要用户处理",
                        },
                        "findings": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "一条一条的发现(可选);没有就留空",
                        },
                    },
                    "required": ["text"],
                    "additionalProperties": False,
                },
            )
        )
    return registry

