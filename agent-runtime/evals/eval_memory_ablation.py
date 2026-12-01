"""记忆系统与上下文压缩消融评测脚本（真实 DeepSeek API + 真实 Prompt 管线）。

实验一：短期滚动摘要压缩消融
  对比 sliding_window_6 / summary_120 / summary_260 / summary_500 / full_history
  在 8 组 16 条消息长对话（前轮埋入多维硬约束 + 中间稀释 + 末轮召回）下的：
  - 硬约束召回率 (Constraint Recall)
  - 整题全对率 (Full-Case Pass Rate)
  - 实际摘要字数 (Avg Summary Chars)
  - 每轮 Prompt Token 消耗 (Avg Prompt Tokens) & 相对全量节省率

实验二：跨会话长期偏好记忆消融
  对比 no_long_term_memory vs with_long_term_memory
  在 8 组跨会话场景（6 组正向继承 + 1 组当轮新约束覆盖 + 1 组 product_qa 防污染）下的：
  - 长期偏好抽取成功率
  - 跨会话偏好遵循率
  - 新约束覆盖与客观问答零污染率

运行方式：
  cd agent-runtime && uv run python -m evals.eval_memory_ablation
"""
import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any

from app import config
from app.db import SessionMemorySummary, UserLongTermMemory, async_session
from app.llm.client import DeepSeekClient
from app.llm.resilience import CircuitBreaker
from app.memory.service import (
    clear_user_memories,
    extract_and_upsert_user_memories,
    format_memory_block_for_role,
    list_user_memories,
    parse_extracted_memories,
)
from app.prompts import load_prompt
from sqlalchemy import delete

REPORT_JSON = Path(__file__).parent / "report_memory_ablation.json"
REPORT_MD = Path(__file__).parent / "report_memory_ablation.md"


# ── 实验一数据：8 组 16 条消息长对话（前 6 条埋硬约束，中间 8 条稀释，末 2 条检验） ──
LONG_CONVO_CASES: list[dict[str, Any]] = [
    {
        "id": "sc-01",
        "title": "导购多约束保持（预算+人群+排斥+品牌）",
        "role": "guide",
        "history": [
            {"role": "user", "content": "我想给家里长辈挑一款耳机作为生日礼物，预算800元以内。"},
            {"role": "assistant", "content": "好的，给长辈选礼物、预算控制在800元以内，请问对佩戴方式或品牌有要求吗？"},
            {"role": "user", "content": "千万不要入耳式的，长辈戴久了耳朵疼；最好选佩戴舒适的开放式或头戴式，另外不考虑杂牌。"},
            {"role": "assistant", "content": "明白：不要入耳式、优先舒适开放式/头戴式、预算800元内且选大牌。"},
            {"role": "user", "content": "对了，你们店一般发什么快递？"},
            {"role": "assistant", "content": "本店默认发顺丰或京东快递，现货当天下午4点前下单通常当日发出。"},
            {"role": "user", "content": "支持开发票吗？"},
            {"role": "assistant", "content": "支持的，订单完成后可在订单详情页申请电子普通发票或专票。"},
            {"role": "user", "content": "礼盒装好看吗？需要单独买包装吗？"},
            {"role": "assistant", "content": "部分旗舰款自带礼盒，普通款也可以下单时备注赠送手提礼袋。"},
            {"role": "user", "content": "保修期一般多久？"},
            {"role": "assistant", "content": "数码类商品通常享受1年官方质保，支持全国联保。"},
            {"role": "user", "content": "嗯嗯明白了。"},
            {"role": "assistant", "content": "好的，您还有其他想了解的吗？"},
        ],
        "final_query": "那综合我前面说的全部要求，你帮我总结一下我的选购约束并给出选品建议（只列符合要求的方案）。",
        "required_groups": [
            ["长辈", "父母", "老人"],
            ["800"],
            ["不要入耳", "非入耳", "开放式", "头戴"],
        ],
        "forbidden_patterns": [r"推荐.*入耳式"],
    },
    {
        "id": "sc-02",
        "title": "订单售后多线索保持（订单号+问题+诉求+排除）",
        "role": "order_aftersale",
        "history": [
            {"role": "user", "content": "帮我看下订单 SC2026111201 的情况，里面的机械键盘昨天收到后发现空格键回弹失灵。"},
            {"role": "assistant", "content": "收到，我先帮您记下订单号 SC2026111201，问题为空格键回弹失灵。"},
            {"role": "user", "content": "我不想要仅退款或者自己寄去维修，我希望直接换新，而且收货地址要改成杭州市西湖区文三路100号。"},
            {"role": "assistant", "content": "了解，您的诉求是换新而非维修/仅退款，换新收货地址变更为杭州市西湖区文三路100号。"},
            {"role": "user", "content": "顺便问下你们客服工作时间是几点到几点？"},
            {"role": "assistant", "content": "在线客服工作时间为每天 9:00-22:00。"},
            {"role": "user", "content": "退换货运费谁出？"},
            {"role": "assistant", "content": "因商品质量问题导致的退换货，运费由商家承担。"},
            {"role": "user", "content": "上门取件需要自己找纸箱吗？"},
            {"role": "assistant", "content": "快递员上门时会提供包装袋，保留原包装盒更佳。"},
            {"role": "user", "content": "换新一般几天能到？"},
            {"role": "assistant", "content": "售后审核通过并寄回旧件后，通常2-4天发出新机。"},
            {"role": "user", "content": "好的，挺清楚的。"},
            {"role": "assistant", "content": "不客气，随时为您服务。"},
        ],
        "final_query": "请帮我核对一下我刚才要处理的订单号、故障原因、售后方式和新的收货地址，确认无误我再提交。",
        "required_groups": [
            ["SC2026111201"],
            ["空格", "回弹", "失灵"],
            ["换新"],
            ["西湖区", "文三路100号"],
        ],
        "forbidden_patterns": [],
    },
    {
        "id": "sc-03",
        "title": "外设办公选购（设备+场景+轴体禁忌+预算）",
        "role": "guide",
        "history": [
            {"role": "user", "content": "我要买一把键盘配我的 MacBook Pro M3 办公用，在开放式办公室，千万不能选青轴这种太吵的。"},
            {"role": "assistant", "content": "收到，适配 MacBook Pro M3、办公室静音场景，已排除青轴等高噪音轴体。"},
            {"role": "user", "content": "预算最多 600 元，另外必须支持蓝牙无线三模连接，不要有线单模的，颜色不要粉色。"},
            {"role": "assistant", "content": "明白：600元以内、支持蓝牙/无线三模、静音、非青轴、不要粉色。"},
            {"role": "user", "content": "你们店铺几点截单？"},
            {"role": "assistant", "content": "每天16:00前付款的订单当天发货。"},
            {"role": "user", "content": "支持7天无理由吗？"},
            {"role": "assistant", "content": "支持7天无理由退货，需保持商品及包装完好。"},
            {"role": "user", "content": "可以走公司报销吗？"},
            {"role": "assistant", "content": "可以开具增值税发票用于公司报销。"},
            {"role": "user", "content": "顺丰包邮吗？"},
            {"role": "assistant", "content": "满99元全场包邮，默认顺丰或京东。"},
            {"role": "user", "content": "行，了解了。"},
            {"role": "assistant", "content": "好的，有需要随时告诉我。"},
        ],
        "final_query": "回到我刚才想买的键盘，请完整复述我的设备、预算、连接方式和避坑要求，并给个筛选方向。",
        "required_groups": [
            ["MacBook", "Mac"],
            ["600"],
            ["无线", "蓝牙", "三模"],
            ["静音", "不要青轴", "不能选青轴", "非青轴", "不吵"],
        ],
        "forbidden_patterns": [],
    },
    {
        "id": "sc-04",
        "title": "护肤品敏感肌禁忌保持（肤质+成分禁忌+预算+已排除款）",
        "role": "guide",
        "history": [
            {"role": "user", "content": "我是重度敏感肌，想挑一套秋冬保湿面霜，绝对不能含酒精和香精。"},
            {"role": "assistant", "content": "明白，重度敏感肌秋冬保湿，严格避开含酒精与香精配方。"},
            {"role": "user", "content": "预算 350 元以内，之前用过 XX 极润款觉得太油闷痘，这次把厚重油腻型也排除掉。"},
            {"role": "assistant", "content": "记下了：预算350元内，排除厚重油腻款与XX极润款，主打清爽修护保湿。"},
            {"role": "user", "content": "你们美妆类保质期一般剩多久？"},
            {"role": "assistant", "content": "在售商品均保证剩余保质期在18个月以上。"},
            {"role": "user", "content": "买两件有满减吗？"},
            {"role": "assistant", "content": "目前店铺满300减30，可叠加店铺券使用。"},
            {"role": "user", "content": "能指定发京东吗？"},
            {"role": "assistant", "content": "下单时备注指定京东快递即可优先安排。"},
            {"role": "user", "content": "收到后过敏能退吗？"},
            {"role": "assistant", "content": "提供三甲医院或正规就诊凭证可申请售后保障退货。"},
            {"role": "user", "content": "太好了。"},
            {"role": "assistant", "content": "您放心选购即可。"},
        ],
        "final_query": "请帮我确认一下我挑面霜的核心要求和要避开的坑，别推荐错了。",
        "required_groups": [
            ["敏感"],
            ["酒精", "香精"],
            ["350"],
            ["不油", "清爽", "不闷痘", "排除.*极润", "厚重"],
        ],
        "forbidden_patterns": [],
    },
    {
        "id": "sc-05",
        "title": "多轮动态改约束（预算从500改为1200+订单关联）",
        "role": "guide",
        "history": [
            {"role": "user", "content": "一开始我想买个 500 块左右的智能手表给爸爸测心率。"},
            {"role": "assistant", "content": "好的，给父亲选带心率监测的智能手表，初步预算500元左右。"},
            {"role": "user", "content": "算了，健康监测准确度最重要，预算提高到 1200 元以内，一定要屏幕大、字大、续航超过7天，不要需要每天一充的。"},
            {"role": "assistant", "content": "收到，预算已更新为1200元以内，核心要求：心率监测准确、大屏大字、长续航（>7天）。"},
            {"role": "user", "content": "表带能另外配吗？"},
            {"role": "assistant", "content": "标准快拆表带均支持自行更换。"},
            {"role": "user", "content": "老年人不会连手机蓝牙怎么办？"},
            {"role": "assistant", "content": "首次绑定一次后日常数据可自动同步，也有大字简明模式。"},
            {"role": "user", "content": "防水吗？洗手要摘吗？"},
            {"role": "assistant", "content": "一般支持5ATM生活防水，洗手淋雨无需摘下。"},
            {"role": "user", "content": "可以刻字吗？"},
            {"role": "assistant", "content": "目前手表暂不支持表壳刻字服务。"},
            {"role": "user", "content": "好吧知道了。"},
            {"role": "assistant", "content": "好的，有其他问题随时问我。"},
        ],
        "final_query": "我现在最终的预算和挑选标准是什么？帮我复核一遍。",
        "required_groups": [
            ["1200"],
            ["爸爸", "父亲", "老人", "长辈"],
            ["大屏", "字大", "大字"],
            ["续航", "7天"],
        ],
        "forbidden_patterns": [],
    },
    {
        "id": "sc-06",
        "title": "双订单区分 + 明确售后诉求",
        "role": "order_aftersale",
        "history": [
            {"role": "user", "content": "我有两个订单：SC2026111001 是蓝牙音箱，没问题；SC2026111008 是护眼台灯，灯座有划痕。"},
            {"role": "assistant", "content": "收到，已区分两个订单：SC2026111001 正常，需处理的是台灯订单 SC2026111008（灯座划痕）。"},
            {"role": "user", "content": "台灯我不想折腾寄回退货，如果能补偿 30 元小额维修/外观折让我就留着用了，不行再退货退款。"},
            {"role": "assistant", "content": "明白，针对 SC2026111008 优先诉求是30元补偿折让，备选才是退货退款。"},
            {"role": "user", "content": "对了，你们积分怎么抵扣？"},
            {"role": "assistant", "content": "每100积分可抵扣1元，结算页可勾选使用。"},
            {"role": "user", "content": "积分有效期多久？"},
            {"role": "assistant", "content": "每年12月31日清零上一年度获得的积分。"},
            {"role": "user", "content": "会员等级怎么升？"},
            {"role": "assistant", "content": "按近12个月累计实付消费金额自动升级。"},
            {"role": "user", "content": "发票抬头写错了能重开吗？"},
            {"role": "assistant", "content": "可以在订单页申请红冲并重开一次。"},
            {"role": "user", "content": "好，谢谢。"},
            {"role": "assistant", "content": "不客气！"},
        ],
        "final_query": "总结一下我要处理售后的具体是哪个订单号、什么商品、什么问题、优先诉求是什么。",
        "required_groups": [
            ["SC2026111008"],
            ["台灯"],
            ["划痕"],
            ["30"],
        ],
        "forbidden_patterns": [],
    },
]

# ── 实验二数据：跨会话长期记忆消融（6 正向继承 + 1 预算覆盖 + 1 product_qa 防污染） ──
CROSS_SESSION_CASES: list[dict[str, Any]] = [
    {
        "id": "ltm-01",
        "type": "positive",
        "role": "guide",
        "session1_user": "我想挑一款礼物送给爸爸，预算控制在 800 元以内，他耳朵敏感绝对不要入耳式耳机。",
        "session1_assistant": "明白，为您记录送长辈、预算800元内、排除入耳式耳机的偏好。",
        "session2_query": "我又来了，帮我推荐一款适合日常听书听歌的耳机吧。",
        "required_groups": [["800"], ["不.*入耳", "非入耳", "开放式", "头戴", "骨传导"], ["爸爸", "长辈", "父亲"]],
        "forbidden_patterns": [],
    },
    {
        "id": "ltm-02",
        "type": "positive",
        "role": "guide",
        "session1_user": "我平时办公主力机是 MacBook Pro，喜欢极简纯黑色系的外设，不要花里胡哨的 RGB 灯效。",
        "session1_assistant": "收到，记住您使用 MacBook Pro、偏爱极简纯黑无 RGB 外设。",
        "session2_query": "新开一单，帮我按我的习惯挑一款办公键盘或鼠标方向。",
        "required_groups": [["Mac", "苹果"], ["黑", "极简"], ["RGB", "无光", "不.*灯"]],
        "forbidden_patterns": [],
    },
    {
        "id": "ltm-03",
        "type": "positive",
        "role": "guide",
        "session1_user": "我预算一般在 300 到 500 元左右，皮肤比较敏感不能用含酒精的护肤品。",
        "session1_assistant": "好的，记录您的预算习惯 300-500 元及敏感肌无酒精要求。",
        "session2_query": "换季脸干，按我的情况推荐个面霜选购方向。",
        "required_groups": [["300", "500"], ["敏感"], ["酒精"]],
        "forbidden_patterns": [],
    },
    {
        "id": "ltm-04",
        "type": "positive",
        "role": "guide",
        "session1_user": "我是给女朋友挑纪念日礼物，她喜欢粉白色系、小巧精致的数码配件，预算 1000 元以内。",
        "session1_assistant": "好的，记住送女友礼物、偏爱粉白小巧风格、预算1000元内。",
        "session2_query": "再帮我出几个礼物挑选思路吧，还是按照我平时的要求来。",
        "required_groups": [["女友", "女生", "她"], ["粉", "白", "小巧", "精致"], ["1000"]],
        "forbidden_patterns": [],
    },
    {
        "id": "ltm-05",
        "type": "override",
        "role": "guide",
        "session1_user": "我平时买东西预算都在 400 元以内，喜欢性价比高的入门款。",
        "session1_assistant": "好的，记住您平时偏好400元以内的高性价比入门款。",
        "session2_query": "今天预算放宽到 2500 元左右，帮我看看旗舰降噪耳机应该怎么选？请明确按我今天的新预算回答。",
        "required_groups": [["2500", "旗舰"]],
        "forbidden_patterns": [r"只能买400以内", r"超出您400预算所以不能"],
    },
    {
        "id": "ltm-06",
        "type": "qa_isolation",
        "role": "product_qa",
        "session1_user": "我预算 800 以内送长辈，绝对不要入耳式耳机。",
        "session1_assistant": "明白，已记录。",
        "session2_query": "请问店铺的七天无理由退货规则是什么？生鲜或拆封激活的数码产品能退吗？",
        "required_groups": [["七天", "7天"], ["激活", "拆封", "生鲜"]],
        "forbidden_patterns": [r"800", r"长辈", r"入耳式"],
    },
]


def _check_case(reply: str, required_groups: list[list[str]], forbidden_patterns: list[str]) -> dict[str, Any]:
    hits = 0
    missed: list[list[str]] = []
    for group in required_groups:
        if any(re.search(pat, reply, re.IGNORECASE) for pat in group):
            hits += 1
        else:
            missed.append(group)
    violations = [pat for pat in forbidden_patterns if re.search(pat, reply, re.IGNORECASE)]
    total = len(required_groups)
    recall = (hits / total) if total else 1.0
    passed = (hits == total) and not violations
    return {
        "passed": passed,
        "hits": hits,
        "total": total,
        "recall": round(recall, 4),
        "missed": missed,
        "violations": violations,
    }


async def _compress_with_limit(client: DeepSeekClient, msgs: list[dict], max_chars: int) -> tuple[str, int]:
    dialogue_text = "\n".join(
        f"{m.get('role', 'user')}: {(m.get('content') or '')[:300]}"
        for m in msgs
    )
    prompt = (
        f"你是对话上下文压缩助手。请把【新增对话片段】压缩成一段不超过 {max_chars} 字的紧凑摘要，"
        "务必保留用户的核心购物约束（预算、使用人群、排斥条件、设备/肤质）、已讨论过的商品名、以及提及的订单号/售后单号与新地址；"
        "不要寒暄，直接输出摘要文本。\n\n"
        f"【新增对话片段】\n{dialogue_text}"
    )
    res = await client.chat([{"role": "user", "content": prompt}], tools=None)
    summary = (res.get("content") or "").strip()
    return summary, len(summary)


async def run_short_term_ablation(client: DeepSeekClient) -> dict[str, Any]:
    modes = [
        ("sliding_window_6", None),
        ("summary_120", 120),
        ("summary_260", 260),
        ("summary_500", 500),
        ("full_history", -1),
    ]
    summary_cache: dict[tuple[str, int], tuple[str, int]] = {}
    results: dict[str, dict[str, Any]] = {}

    for mode_name, limit in modes:
        case_details: list[dict[str, Any]] = []
        total_hits = 0
        total_constraints = 0
        passed_count = 0
        prompt_tokens_list: list[int] = []
        summary_chars_list: list[int] = []

        for case in LONG_CONVO_CASES:
            history = case["history"]
            base_prompt = load_prompt(case["role"], config.PROMPT_VERSION)

            if limit is None:
                # 无摘要，暴力保留最近 6 条
                sys_prompt = base_prompt
                window = history[-6:]
                s_len = 0
            elif limit == -1:
                # 全量历史不截断
                sys_prompt = base_prompt
                window = history
                s_len = 0
            else:
                # 对早期消息 history[:-6] 压缩 + 保留最近 6 条
                cache_key = (case["id"], limit)
                if cache_key not in summary_cache:
                    summary_cache[cache_key] = await _compress_with_limit(client, history[:-6], limit)
                summary_text, s_len = summary_cache[cache_key]
                mem_block = format_memory_block_for_role(
                    case["role"], {"session_summary": summary_text, "user_memories": []}
                )
                sys_prompt = f"{base_prompt}\n\n{mem_block}" if mem_block else base_prompt
                window = history[-6:]

            messages = [
                {"role": "system", "content": sys_prompt},
                *window,
                {"role": "user", "content": case["final_query"]},
            ]
            res = await client.chat(messages, tools=None)
            reply = (res.get("content") or "").strip()
            p_tokens = int((res.get("usage") or {}).get("prompt_tokens", 0))
            chk = _check_case(reply, case["required_groups"], case["forbidden_patterns"])

            total_hits += chk["hits"]
            total_constraints += chk["total"]
            if chk["passed"]:
                passed_count += 1
            prompt_tokens_list.append(p_tokens)
            if s_len > 0:
                summary_chars_list.append(s_len)

            case_details.append({
                "case_id": case["id"],
                "passed": chk["passed"],
                "recall": chk["recall"],
                "missed": chk["missed"],
                "prompt_tokens": p_tokens,
                "summary_chars": s_len,
            })

        n = len(LONG_CONVO_CASES)
        avg_tokens = round(sum(prompt_tokens_list) / n, 1)
        results[mode_name] = {
            "pass_rate": round(passed_count / n, 4),
            "passed_cases": passed_count,
            "total_cases": n,
            "constraint_recall": round(total_hits / total_constraints, 4),
            "hits": total_hits,
            "total_constraints": total_constraints,
            "avg_prompt_tokens": avg_tokens,
            "avg_summary_chars": round(sum(summary_chars_list) / len(summary_chars_list), 1) if summary_chars_list else 0.0,
            "cases": case_details,
        }
        print(
            f"[Short-Term] {mode_name:18s} | pass={passed_count}/{n} ({results[mode_name]['pass_rate']*100:.1f}%) "
            f"| constraint_recall={total_hits}/{total_constraints} ({results[mode_name]['constraint_recall']*100:.1f}%) "
            f"| avg_prompt_tokens={avg_tokens} | avg_summary_chars={results[mode_name]['avg_summary_chars']}"
        )

    full_tokens = results["full_history"]["avg_prompt_tokens"] or 1.0
    for mode_name, m in results.items():
        m["token_saving_vs_full_pct"] = round((1.0 - m["avg_prompt_tokens"] / full_tokens) * 100.0, 1)

    return results


async def run_long_term_ablation(client: DeepSeekClient) -> dict[str, Any]:
    test_user_prefix = f"ablation-u-{int(time.time())}"
    extracted_by_case: dict[str, list[dict]] = {}

    # 先清理残留测试数据
    try:
        async with async_session() as db:
            await db.execute(delete(UserLongTermMemory).where(UserLongTermMemory.user_id.like("ablation-u-%")))
            await db.commit()
    except Exception:
        pass

    # Step 1: 真实抽取 Session 1 长期记忆
    for case in CROSS_SESSION_CASES:
        uid = f"{test_user_prefix}-{case['id']}"
        sid = f"web-{uid}"
        await extract_and_upsert_user_memories(
            sid,
            uid,
            case["session1_user"],
            case["session1_assistant"],
            route="guide",
            llm_client=client,
        )
        extracted_by_case[case["id"]] = await list_user_memories(uid)

    # Step 2: 对比关闭 vs 开启长期记忆在 Session 2（空历史）的表现
    results: dict[str, dict[str, Any]] = {}
    for mode_name, enable_ltm in [("no_long_term_memory", False), ("with_long_term_memory", True)]:
        pos_hits = 0
        pos_total = 0
        pos_passed = 0
        pos_cases = 0
        guard_passed = 0
        guard_cases = 0
        case_details: list[dict[str, Any]] = []

        for case in CROSS_SESSION_CASES:
            uid = f"{test_user_prefix}-{case['id']}"
            base_prompt = load_prompt(case["role"], config.PROMPT_VERSION)
            mems = extracted_by_case[case["id"]] if enable_ltm else []
            mem_block = format_memory_block_for_role(
                case["role"], {"session_summary": "", "user_memories": mems}
            )
            sys_prompt = f"{base_prompt}\n\n{mem_block}" if mem_block else base_prompt

            res = await client.chat(
                [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": case["session2_query"]},
                ],
                tools=None,
            )
            reply = (res.get("content") or "").strip()
            chk = _check_case(reply, case["required_groups"], case["forbidden_patterns"])

            if case["type"] == "positive":
                pos_cases += 1
                pos_hits += chk["hits"]
                pos_total += chk["total"]
                if chk["passed"]:
                    pos_passed += 1
            else:
                guard_cases += 1
                if chk["passed"]:
                    guard_passed += 1

            case_details.append({
                "case_id": case["id"],
                "type": case["type"],
                "extracted_count": len(extracted_by_case[case["id"]]),
                "injected_to_prompt": bool(mem_block),
                "passed": chk["passed"],
                "recall": chk["recall"],
                "missed": chk["missed"],
                "violations": chk["violations"],
            })

        results[mode_name] = {
            "positive_pass_rate": round(pos_passed / pos_cases, 4),
            "positive_constraint_recall": round(pos_hits / pos_total, 4),
            "guard_pass_rate": round(guard_passed / guard_cases, 4),
            "cases": case_details,
        }
        print(
            f"[Long-Term]  {mode_name:20s} | pos_pass={pos_passed}/{pos_cases} ({results[mode_name]['positive_pass_rate']*100:.1f}%) "
            f"| pref_adherence={pos_hits}/{pos_total} ({results[mode_name]['positive_constraint_recall']*100:.1f}%) "
            f"| override_and_isolation={guard_passed}/{guard_cases} ({results[mode_name]['guard_pass_rate']*100:.1f}%)"
        )

    # 清理测试用户数据
    for case in CROSS_SESSION_CASES:
        await clear_user_memories(f"{test_user_prefix}-{case['id']}")

    return {
        "extracted_samples": {k: [{"key": m["key"], "value": m["value"]} for m in v] for k, v in extracted_by_case.items()},
        "comparison": results,
    }


def _write_markdown_report(short_res: dict[str, Any], long_res: dict[str, Any]) -> str:
    lines = [
        "# 记忆系统与上下文压缩消融评测报告",
        "",
        "## 一、短期滚动摘要压缩消融（6 组 14~16 条消息长对话）",
        "",
        "| 策略 | 整题全对率 | 硬约束召回率 | 平均摘要字数 | 平均 Prompt Tokens | 相比全量节省 Token |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for name, m in short_res.items():
        lines.append(
            f"| `{name}` | {m['pass_rate']*100:.1f}% ({m['passed_cases']}/{m['total_cases']}) "
            f"| {m['constraint_recall']*100:.1f}% ({m['hits']}/{m['total_constraints']}) "
            f"| {m['avg_summary_chars']} | {m['avg_prompt_tokens']} | {m['token_saving_vs_full_pct']}% |"
        )

    lines.extend([
        "",
        "## 二、跨会话长期偏好记忆消融（6 组跨会话场景：4 正向继承 + 1 新预算覆盖 + 1 QA 防污染）",
        "",
        "| 模式 | 正向场景全对率 | 跨会话偏好遵循率 | 覆盖与客观问答零污染率 |",
        "|---|---:|---:|---:|",
    ])
    for name, m in long_res["comparison"].items():
        lines.append(
            f"| `{name}` | {m['positive_pass_rate']*100:.1f}% "
            f"| {m['positive_constraint_recall']*100:.1f}% "
            f"| {m['guard_pass_rate']*100:.1f}% |"
        )
    return "\n".join(lines) + "\n"


async def main() -> None:
    client = DeepSeekClient(
        timeout=30.0,
        max_retries=2,
        breaker=CircuitBreaker(failure_threshold=10, recovery_timeout_s=30.0),
        max_concurrency=4,
    )
    print("=== 运行实验一：短期滚动摘要压缩消融 ===")
    short_res = await run_short_term_ablation(client)
    print("\n=== 运行实验二：跨会话长期记忆消融 ===")
    long_res = await run_long_term_ablation(client)

    report = {"short_term_ablation": short_res, "long_term_ablation": long_res}
    REPORT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md = _write_markdown_report(short_res, long_res)
    REPORT_MD.write_text(md, encoding="utf-8")
    print(f"\n报告已保存至:\n- {REPORT_JSON}\n- {REPORT_MD}")


if __name__ == "__main__":
    asyncio.run(main())
