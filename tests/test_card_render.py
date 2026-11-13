from __future__ import annotations

import json

from hermes_lark_streaming.card.model import (
    Block,
    BlockKind,
    Footer,
    Metric,
    Phase,
    RenderOptions,
    Section,
    Step,
    StepStatus,
    TurnView,
)
from hermes_lark_streaming.card.render import (
    STATUS_ID,
    count_elements,
    partial_for,
    render_final,
    render_streaming,
    streaming_elements,
)

OK = StepStatus.OK
FAIL = StepStatus.FAILED
RUN = StepStatus.RUNNING


def dumps(node):
    return json.dumps(node, ensure_ascii=False).replace("\xa0", " ")


def zh(element):
    """The zh text with no-break spaces read as plain spaces (they only steer where lines wrap)."""
    return (element.get("i18n_content", {}).get("zh_cn") or element.get("content", "")).replace("\xa0", " ")


def title(panel):
    return zh(panel["header"]["title"])


def panels(card):
    return [e for e in card["body"]["elements"] if e["tag"] == "collapsible_panel"]


QUOTA = Section("accounts", "OpenCode Go · 订阅与额度", (
    Metric("5小时", "12%", 0.12, "4h 后重置"), Metric("每月", "86%", 0.86, "10-20 14:26"),
), layout="bars")


def timeline(*, failed=False, open_last=False):
    steps = (Step("Terminal", "git status", OK, 297, icon="setting_outlined"),)
    later = (Step("Terminal", "exit 7", FAIL if failed else OK, 801, "Exit code 7\nline two"),)
    return (
        Block(BlockKind.THOUGHT, "b0", "先看看状态", elapsed_s=1.6),
        Block(BlockKind.TOOLS, "b1", steps=steps, elapsed_s=1.2),
        Block(BlockKind.ANSWER, "b2", "第一步已完成。"),
        Block(BlockKind.TOOLS, "b3", steps=later, elapsed_s=0.9, open=open_last),
        Block(BlockKind.ANSWER, "b4", "结论如下。"),
    )


def done_view(**kw):
    failed = kw.pop("failed", False)
    base = dict(
        phase=Phase.DONE, elapsed_s=10.4, card_key="abc123",
        steps=timeline(failed=failed)[1].steps + timeline(failed=failed)[3].steps,
        blocks=timeline(failed=failed),
        answers=("第一步已完成。", "结论如下。"),
        footer=Footer(model="deepseek-v4-flash", context_used=20000, context_max=1_000_000, cache_hit=0.83),
    )
    base.update(kw)
    return TurnView(**base)


# ---------------------------------------------------------------- the timeline


def test_final_card_keeps_arrival_order_with_no_header():
    card = render_final(done_view())
    assert "header" not in card
    kinds = [e["tag"] for e in card["body"]["elements"]]
    assert kinds[:5] == ["collapsible_panel", "collapsible_panel", "markdown", "collapsible_panel", "markdown"]
    assert kinds[5] == "hr"
    assert "思考了 1.6s" in title(panels(card)[0]) and "工具执行 · 1 步 · (1.2s)" in title(panels(card)[1])


def test_tool_rows_match_the_original_look():
    tools = panels(render_final(done_view()))[1]
    head, detail = tools["elements"][0], tools["elements"][1]
    assert head["tag"] == "div"
    assert head["icon"] == {"tag": "standard_icon", "token": "setting_outlined", "color": "grey"}
    expected = "**Terminal (297 ms)** · <font color='green'>成功</font>"
    assert zh(head["text"]) == expected
    assert head["text"]["content"].endswith("Succeeded</font>")
    assert detail["text"]["content"] == "git status" and detail["text"]["text_color"] == "grey"


def test_finished_panels_collapse_except_failures():
    ok = panels(render_final(done_view()))
    assert all(p["expanded"] is False for p in ok)
    failed = panels(render_final(done_view(failed=True)))
    tools = [p for p in failed if "工具执行" in title(p)]
    assert [p["expanded"] for p in tools] == [False, True]
    assert "1 失败" in title(tools[1]) and "Exit code 7" in dumps(tools[1]) and "```" in dumps(tools[1])


def test_process_option_overrides_auto():
    assert all(p["expanded"] for p in panels(render_final(done_view(), RenderOptions(process="open")))
               if "详情" not in title(p))
    closed = panels(render_final(done_view(failed=True), RenderOptions(process="closed")))
    assert not any(p["expanded"] for p in closed)
    off = render_final(done_view(failed=True), RenderOptions(process="off", show_process=False))
    assert "工具执行" not in dumps(off) and "思考了" not in dumps(off) and "结论如下" in dumps(off)


def test_footer_line_is_one_status_row():
    card = render_final(done_view(failed=True))
    elements = card["body"]["elements"]
    hr = next(i for i, e in enumerate(elements) if e["tag"] == "hr")
    footer = zh(elements[hr + 1])
    assert footer == "✅ **已完成** · ⏱️ 10.4s · 🛠️ 2 步 · ❗ <font color='red'>1 步失败</font>"
    chips = elements[hr + 2]
    assert chips["tag"] == "column_set" and chips["flex_mode"] == "flow"  # whole chips wrap, words never split
    assert [zh(c["elements"][0]) for c in chips["columns"]] == [
        "<font color='grey'>🤖 deepseek-v4-flash</font>", "<font color='grey'>📑 20k/1M (2%)</font>",
        "<font color='grey'>⚡ 缓存 83%</font>"]
    assert chips["columns"][2]["elements"][0]["content"] == "<font color='grey'>⚡ cache 83%</font>"
    assert zh(render_final(done_view(phase=Phase.STOPPED))["body"]["elements"][hr + 1]).startswith("🛑 **已停止**")
    error = render_final(done_view(phase=Phase.FAILED))["body"]["elements"][hr + 1]
    assert "❌ **出错**" in zh(error) and zh(error).startswith("<font color='red'>")


def test_details_panel_after_the_footer():
    view = done_view(notices=("已保存记忆",), sections=(
        Section("usage", "用量", (Metric("输入", "70.3k"), Metric("输出", "1.2k")), notes=("统计不完整",)),
        QUOTA,
    ))
    card = render_final(view)
    details = card["body"]["elements"][-1]
    assert details["tag"] == "collapsible_panel" and details["expanded"] is False
    assert details["element_id"] == "details_abc123"
    assert title(details).endswith("详情 · 用量 · 额度 · 后台复盘</font>")
    text = dumps(details)
    needles = ("📊 **用量**", "**70.3k**", "统计不完整", "<font color='red'>86%</font>", "🗓️ **每月**", "已保存记忆")
    for needle in needles:
        assert needle in text


def test_quota_status_remains_visible_without_fabricating_a_window():
    section = Section("accounts", "Go · 订阅与额度", (Metric("5小时", "未知"),),
                      notes=("a2212", "查询失败 · HTTP 403"), layout="bars")
    details = render_final(done_view(sections=(section,)))["body"]["elements"][-1]
    assert details["tag"] == "collapsible_panel" and "额度" in title(details)
    text = dumps(details)
    assert "a2212" in text and "HTTP 403" in text
    assert "未知" not in text and "5小时" not in text and "0%" not in text


def test_unknown_values_are_not_shown():
    section = Section(
        "accounts", "订阅",
        (Metric("账户余额", "未知", hint="API 未返回"), Metric("5小时", "38%", 0.38, "重置时间未知")),
        notes=("订阅到期:未知(API 未返回)", "API 快照 · 22:37"),
    )
    empty = Section("resources", "资源", (Metric("CPU", "未知"),), notes=("采样未就绪",))
    text = dumps(render_final(done_view(sections=(section, empty)))["body"]["elements"][-1])
    assert "未知" not in text and "账户余额" not in text and "CPU" not in text and "资源" not in text
    assert "5小时" in text and "API 快照" in text
    assert render_final(done_view(sections=(empty,)))["body"]["elements"][-1]["tag"] != "collapsible_panel"


# ---------------------------------------------------------------- streaming


def test_streaming_card_is_blocks_then_live_line():
    running = (Step("Terminal", "pytest -q", RUN, icon="setting_outlined"),)
    view = TurnView(elapsed_s=42.7, card_key="k1", steps=running, blocks=(
        Block(BlockKind.THOUGHT, "b0", "想", open=False, elapsed_s=1.0),
        Block(BlockKind.TOOLS, "b1", steps=running, open=True),
    ))
    card = render_streaming(view)
    assert card["config"]["streaming_mode"] is True and "header" not in card
    elements = card["body"]["elements"]
    assert [e["element_id"] for e in elements] == ["b0_k1", "b1_k1", STATUS_ID, "stop"]
    assert all(e["expanded"] for e in elements[:2])  # the reader follows along while running
    assert "运行中" in dumps(elements[1]) and "(" not in title(elements[1])  # open batch: no duration yet
    live = zh(elements[-2])
    assert "正在执行 Terminal" in live and "步骤 0/1" in live and "42s" in live and "42.7" not in live


def test_streaming_answer_is_one_element_per_block():
    view = TurnView(card_key="k1", answers=("先看",), blocks=(Block(BlockKind.ANSWER, "b0", "先看", open=True),))
    elements = streaming_elements(view, RenderOptions())
    assert elements[0] == {"tag": "markdown", "content": "先看", "text_size": "normal_v2", "element_id": "b0_k1"}
    thinking = TurnView(blocks=(Block(BlockKind.THOUGHT, "b0", "嗯", open=True),))
    assert "思考中" in title(streaming_elements(thinking, RenderOptions())[0])


def test_every_streaming_element_has_an_id():
    elements = streaming_elements(done_view(phase=Phase.RUNNING), RenderOptions())
    assert all(e.get("element_id") for e in elements)
    assert len({e["element_id"] for e in elements}) == len(elements)


# ---------------------------------------------------------------- safety and edges


def test_untrusted_text_is_escaped_and_redacted():
    step = Step("Term<b>", "curl -H 'Authorization: Bearer sekrit9xyz' <x>", FAIL, 1, "<e> token=hunter2")
    view = done_view(steps=(step,), blocks=(Block(BlockKind.TOOLS, "b0", steps=(step,)),))
    text = dumps(render_final(view))
    assert "sekrit9xyz" not in text and "hunter2" not in text and "<b>" not in text and "&lt;b&gt;" in text


def test_empty_answer_never_leaves_blank_card():
    for phase, needle in ((Phase.DONE, "完成"), (Phase.FAILED, "失败"), (Phase.STOPPED, "停止")):
        assert needle in dumps(render_final(TurnView(phase=phase))["body"])


def test_continued_card_points_to_the_next_card_without_footer():
    card = render_final(done_view(continued=True))
    text = dumps(card)
    assert "内容见下一张卡片" in text and "✅" not in text
    assert not any(e["tag"] == "hr" for e in card["body"]["elements"])


def test_partial_update_keeps_panel_state():
    panel = panels(render_final(done_view()))[0]
    assert "expanded" not in partial_for(panel)
    assert partial_for(panel, reset_state=True)["expanded"] is False
    live = render_streaming(TurnView())["body"]["elements"][-1]
    assert set(partial_for(live)) <= {"content", "i18n_content"}


def test_card_stays_small():
    card = render_final(done_view(failed=True, sections=(
        Section("usage", "用量", tuple(Metric(f"k{i}", "1") for i in range(8))),
        Section("resources", "资源", tuple(Metric(f"r{i}", "1") for i in range(5))),
        QUOTA,
    )))
    assert len(json.dumps(card, ensure_ascii=False).encode()) < 11000
    assert count_elements(card) < 90


def test_footer_shows_reasoning_effort_and_cost_needs_a_price():
    view = done_view(footer=Footer(model="m", reasoning="max"))
    elements = render_final(view)["body"]["elements"]
    hr = next(i for i, e in enumerate(elements) if e["tag"] == "hr")
    assert "🧠 max" in dumps(elements[hr + 2])


def test_details_grid_reflows_instead_of_squeezing():
    usage = Section("usage", "用量", tuple(Metric(n, "1", group="本轮") for n in ("输入", "输出", "缓存", "首响应")))
    details = render_final(done_view(sections=(usage, QUOTA)))["body"]["elements"][-1]
    grids = [e for e in details["elements"] if e["tag"] == "column_set"]
    assert len(grids) == 1 and grids[0]["flex_mode"] == "trisect"  # narrow screens: three cells per row
    cells = [zh(c["elements"][0]) for c in grids[0]["columns"]]
    assert cells[0] == "<font color='grey'>输入</font>\n**1**" and {c["weight"] for c in grids[0]["columns"]} == {1}
    assert not any(e["tag"] == "column_set" for e in details["elements"][2:])  # quota stays one bar line per window


def test_reasoning_sits_next_to_the_model():
    view = done_view(footer=Footer(model="m", reasoning="max", context_used=5, context_max=10))
    elements = render_final(view)["body"]["elements"]
    hr = next(i for i, e in enumerate(elements) if e["tag"] == "hr")
    chips = [zh(c["elements"][0]) for c in elements[hr + 2]["columns"]]
    assert [c[len("<font color='grey'>"):][:1] for c in chips] == ["🤖", "🧠", "📑"]


def test_footer_cache_matches_the_details_value():
    view = done_view(footer=Footer(model="m", cache_hit=807_552 / 807_910))
    elements = render_final(view)["body"]["elements"]
    hr = next(i for i, e in enumerate(elements) if e["tag"] == "hr")
    assert "⚡ 缓存 99.9%" in dumps(elements[hr + 2])


def test_grids_share_a_column_count_without_an_empty_narrow_row():
    five = Section("resources", "资源", tuple(Metric(f"r{i}", "1") for i in range(5)))
    four = Section("usage", "用量", tuple(Metric(f"u{i}", "1", group="本轮") for i in range(4)))
    three = Section("usage", "用量", tuple(Metric(f"c{i}", "1", group="累计") for i in range(3)))
    details = render_final(done_view(sections=(four, five)))["body"]["elements"][-1]
    assert [len(g["columns"]) for g in details["elements"] if g["tag"] == "column_set"] == [5, 5]  # 4 → padded
    details = render_final(done_view(sections=(three, five)))["body"]["elements"][-1]
    assert [len(g["columns"]) for g in details["elements"] if g["tag"] == "column_set"] == [3, 5]  # would add a row


def test_long_tool_batches_fold_early_successes_but_never_failures():
    steps = tuple(Step("Terminal" if i % 2 else "Read", f"cmd {i}", FAIL if i == 3 else OK, 10) for i in range(20))
    tools = panels(render_final(done_view(blocks=(Block(BlockKind.TOOLS, "b0", steps=steps),))))[0]
    text = dumps(tools)
    assert "… 前 11 步已完成" in text and "Read 6 次" in text and "Terminal 5 次" in text  # 12 early, one failed
    assert "cmd 3" in text and "cmd 19" in text and "cmd 5" not in text  # the failure stays visible
    assert "工具执行 · 20 步" in title(tools)  # the title still counts every step


def test_live_line_shows_how_long_the_running_tool_has_run():
    running = (Step("Terminal", "make", RUN, icon="setting_outlined"),)
    view = TurnView(elapsed_s=200.0, card_key="k", steps=running, running_s=192.4,
                    blocks=(Block(BlockKind.TOOLS, "b0", steps=running, open=True),))
    live = zh(render_streaming(view)["body"]["elements"][-2])
    assert "正在执行 Terminal · 已 3m 12s" in live and "步骤 0/1" in live
    quick = TurnView(steps=running, running_s=2.0, blocks=(Block(BlockKind.TOOLS, "b0", steps=running, open=True),))
    assert "已" not in zh(render_streaming(quick)["body"]["elements"][-2])  # not for quick ones


def test_quota_warning_counts_the_account_with_the_most_headroom():
    def accounts(*rows):
        return Section("accounts", "OpenCode Go · 订阅与额度", tuple(
            Metric(f"{name} · {window}", f"{int(r * 100)}%", r) for name, window, r in rows), layout="bars")

    def chips(section):
        elements = render_final(done_view(sections=(section,)))["body"]["elements"]
        hr = next(i for i, e in enumerate(elements) if e["tag"] == "hr")
        return dumps(elements[hr + 2])

    fresh = accounts(("Go a22", "每月", 0.97), ("Go a22", "5小时", 0.1), ("Go 221", "每月", 0.02))
    assert "额度" not in chips(fresh)  # the pool moves on to Go 221: nothing to worry about
    both = accounts(("Go a22", "每月", 0.97), ("Go 221", "每周", 0.93))
    assert "<font color='orange'>⚠️ 额度 93%</font>" in chips(both)
    opendesign = Section("accounts", "OpenDesign · 订阅与额度", (Metric("订阅期", "剩 2 天", 0.93, "11-12 到期"),),
                         layout="bars")
    assert "⏳ 订阅剩 2 天" in chips(opendesign)
    calm = Section("accounts", "OpenDesign", (Metric("订阅期", "剩 20 天", 0.3),), layout="bars")
    assert "订阅剩" not in chips(calm)


def test_stop_button_only_while_the_turn_runs():
    live = render_streaming(TurnView())["body"]["elements"]
    button = live[-1]
    assert button["tag"] == "button" and button["behaviors"][0]["value"] == {"lark_card": "stop"}
    assert "stop" not in dumps(render_final(done_view())).split('"element_id": ')[-1][:10]
    assert not any(e.get("tag") == "button" for e in render_final(done_view())["body"]["elements"])


def test_the_serving_keys_five_hour_window_sits_beside_the_model() -> None:
    from hermes_lark_streaming.card.model import Footer, Metric, Section, TurnView
    from hermes_lark_streaming.card.render import footer_chips, footer_text

    accounts = Section("accounts", "额度", (
        Metric("Go a22 · 5小时", "100%", ratio=1.0), Metric("Go 221 · 5小时", "85%", ratio=0.85),
    ))
    view = TurnView(footer=Footer(model="DeepSeek V4.1 Flash", route="Go a22 → Go 221", memories=2),
                    sections=(accounts,))
    chips = [c.zh for c in footer_chips(view)]
    assert chips[0] == "🤖 DeepSeek V4.1 Flash · Go a22 → Go 221"
    assert chips[1] == "<font color='orange'>⏳ 5小时 85%</font>"  # the key now serving, not the exhausted one
    assert all("记忆" not in c for c in chips) and "📚 2 条记忆" in footer_text(view).zh
    calm = TurnView(footer=Footer(model="m", route="Go 221"), sections=(Section("accounts", "额度", (
        Metric("Go 221 · 5小时", "12%", ratio=0.12),)),))
    assert "⏳ 5小时 12%" in [c.zh for c in footer_chips(calm)]
    assert all("5小时" not in c.zh for c in footer_chips(TurnView(footer=Footer(model="m", route="OpenDesign"))))
