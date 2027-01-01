"""Render three independent messages. Only the fixed template has system authority."""

from pathlib import Path

from fly.add_guard import FRACTION, WINDOW_MS
from fly.market.model import canonical, digest
from fly.market.reviews import STRATEGY_WATCH_METRICS, WATCH_METRICS
from fly.model import check, integer, supports_policy
from .ranges import offered
from .wire import BASIS_PERIODS, TREND_PERIODS


ROOT_PROMPT_HEADER = "root prompt（核心交易记忆）\n"
LEGACY_STYLE_HEADER = "本轮风格（参考）\n"
MAX_ROOT_BYTES = 8 * 1024


def tokenizer(path):
    """Local tokenizer.json only. Never download or execute model code."""
    from tokenizers import Tokenizer

    encoder = Tokenizer.from_file(str(Path(path)))
    if hasattr(encoder, "compile"):
        encoder = encoder.compile()

    def count(text):
        return len(encoder.encode(text, add_special_tokens=False).ids)

    return count


def _cancel_refs(frame):
    refs = frame["protocol"]["cancel"]
    groups = frame["ledger"].get("order_groups")
    if not groups:
        return "/".join(refs)
    # Only the individual ID is valid for CANCEL. Don't enumerate every ID
    # a second time, or turn a group into a single-order cancellation.
    runs = {members[0]: members for members in groups.values()}
    others = {ref for members in groups.values() for ref in members[1:]}
    return "/".join(
        f"{ref}–{runs[ref][-1]}" if ref in runs else ref
        for ref in sorted(refs, key=lambda r: int(r[1:])) if ref not in others
    ) + "中一个o编号"


def _range_contract(f, kinds):
    actions = f["ledger"]["actions"]
    persistent = f["protocol"].get("position_targets") == 1
    slots = []
    if "TP" in kinds:
        if persistent:
            return ("plan.take_profits可改用区间对象{lo,hi,qty总量,count整数≥2}。"
                    "含两端等距均量，近到远依实成量激活，零头按步长优先前档")
        return ("plan.take_profits可改用区间对象{lo,hi,qty总量,count整数≥2,rest_ttl_ms}。"
                "含两端等距均量，近到远依实成量激活，零头按步长优先前档")
    if "ADD" in kinds:
        if "ADD" in actions and not f["protocol"]["add_replacement_only"]:
            slots.append("ADD.legs")
        if "MANAGE" in actions and f["protocol"].get("can_increase"):
            slots.append("MANAGE.add")
    if "REDUCE" in kinds:
        if "REDUCE" in actions:
            slots.append("REDUCE.legs")
        if "MANAGE" in actions:
            slots.append("MANAGE.reduce(可覆盖全仓)")
    spec = ("/".join(slots) + "可用单个区间对象代替数组"
            "{lo,hi,qty总量,count整数≥2,execution=GTC或ALO"
            + ("}" if f["protocol"].get("management") else
               "}，仅增仓另加rest_ttl_ms" if persistent else ",rest_ttl_ms}")
            + "。含两端等距均量，买高到低卖低到高，零头按步长优先前档，一次全挂"
            + ("" if persistent else "，到期撤余"))
    if f["held"] and f["order_ids"]:
        spec += "。有同类单时区间内必给mode=APPEND追加"
        if "MANAGE" in actions or f["protocol"].get("position_policy") == 2:
            spec += "或REPLACE整组重建(仅MANAGE，附targets编号数组，撤中成交则中止重建)"
            if f["ledger"].get("order_groups"):
                spec += "，targets可用g组或o单"
    return spec


def _management_terms(f):
    p, actions = f["protocol"], f["ledger"]["actions"]
    parts = ["MANAGE按需组合，未涉及单保留，撤换等回执再验"]
    if p["cancel"]:
        parts.append("cancel用o编号数组")
    if not f["held"]:
        return "。".join(parts)
    if f["alo"] and p["cancel"]:
        ttl = ("}仅可替换减仓挂单，" if p.get("management")
               else "}仅替换增仓须补rest_ttl_ms，" if p.get("position_targets") else ",rest_ttl_ms}")
        parts.append("replace数组{order_id,execution(ALO/GTC),limit_px" + ttl +
                     "仅改实撤余量，首仓自动补差中只可撤，ID勿重复")
    parts.append("reduce数组按REDUCE，含挂单或改价时连同保留单≤实仓")
    if p.get("can_increase"):
        if supports_policy(p, 10):
            independent = "ADD" in actions and not p["add_replacement_only"]
            parts.append("add数组按ADD逐次核算，减后再加须说明新证据" if independent
                         else "禁独立加仓，add须同时撤增仓单且重验")
        else:
            parts.append("add数组按加仓授权")
        if p.get("restore_room"):
            parts.append(f"减后有新证据可随add给restore_qty≤{p['restore_room']}BTC且≤新增量，"
                         "说明依据变化，单次反弹不足，不重置次数和损费")
    else:
        parts.append("禁增仓及改增仓单")
    if not p.get("management"):
        parts.append("每档仅qty,limit_px,execution及" +
                     ("增仓挂单的" if p.get("position_targets") else "挂单") + "rest_ttl_ms")
    if "PROTECT" in actions:
        parts.append("可同步收紧stop_mark_px")
    if p.get("defensive_trim") == 1:
        if "PROTECT" in actions:
            parts.append("trim{mark_px,qty}设一档防御减仓，严格介于标记与新止损之间，量<余仓。"
                         "触及时市价减一次，其他减仓抵扣，不随加仓放大，止损优先")
        parts.append("trim省略保留，null取消")
    return "。".join(parts)


def _entry_terms(f, *, gtc):
    """An executable offer and a question for later review have different authority."""
    if f.get("entry_timing") != 1:
        return _legacy_entry_terms(f)
    can_open = "OPEN" in f["ledger"]["actions"]
    precise = f["idle_wait"].get("path_rules") == 1
    setup = f["idle_wait"].get("setup_rules") == 1
    direct = f["idle_wait"].get("timer_only")
    terms = []
    if can_open:
        terms.append("现在入场用OPEN单笔IOC，不带trigger")
        if direct:
            terms.append(
                "即时IOC试算仅为当前深度参考。按推理和下单期间可能的位移、点差、波幅与扣费后空间定最差可成交限价，"
                "勿机械贴买卖一。若仅愿等回落或反弹则挂限价。抵达时深度被消耗或限内无量，"
                "原有效期内最多等一张新盘口(≤1.5秒)，不改价，部分成交不重试"
            )
        elif supports_policy(f["protocol"], 7):
            terms.append(
                "即时IOC试算是当前深度参考。按净优势自定可接受限价，不必贴买卖一。"
                "立即首仓抵达若限内无量，原有效期内最多等一张新盘口(≤1.5秒)，不改价，部分成交不重试"
            )
        if f["alo"]:
            terms.append("只差成交价用OPEN挂" + ("GTC或ALO" if gtc else "ALO"))
        if direct and f["protocol"].get("entry_trigger") == 1:
            terms.append(
                "只差HL成交价路径则预授权OPEN单笔IOC，顶层trigger二选一。"
                "区间用zone=[低价串,高价串]，登记后有新成交落在区间内(含边界)才触发，跳过不算。"
                "单点或路径用operator(>=或<=)、value首价串，首价须尚未满足。"
                "回踩收回用<=再以then接更高价，突破回测反之。then只放1～2个依次反向的价格串，单点省略。"
                "两种都必填trigger.ttl_ms(登记起60000～3600000整数毫秒)，可加min_flow_pct(整数1～100)，"
                "要求同一笔达价且完整5m主动成交量同向占比≥该值(多买空卖)，证据未齐继续等。"
                "多单limit_px≥区间上界或末价，止损低于全路径，空单相反。勿带watch、legs、replaces_order_id、rest_ttl_ms或on_expiry。"
                "只选一个可执行方案。授权期间不定时重问，命中过风控执行一次，不再询问。成交后按实仓管理"
            )
        elif f["protocol"].get("entry_trigger") == 1:
            terms.append(
                "只差HL成交价路径则预授权OPEN单笔IOC，顶层trigger只含operator、value、ttl_ms，可选then"
                + ("和min_flow_pct。若仅需价位及同向成交确认，直接用此授权。min_flow_pct为1～100整数，"
                   "末价条件和完整5m主动BTC占比(多买空卖)≥该值须在同一新逐笔上成立，未满足继续等至到期。"
                   "不要求成交占比则省略。其他文字条件程序不执行" if setup else "")
                + "。首价须尚未满足。trigger.ttl_ms自登记起60000～3600000整数毫秒，覆盖预期触价及执行延迟。"
                "多单limit_px≥末价且止损低于整条路径，空单相反。触发前可撤，命中过风控执行一次，不再询问。"
                "勿带watch、legs、replaces_order_id、rest_ttl_ms或on_expiry"
                + ("" if precise else "。条件单next_min优先15")
            )
        else:
            terms.append("本轮不可用trigger")
    if direct:
        terms.append("空仓无单WAIT只定时，review写无法授权的具体缺口。空仓无单禁用watch，文字条件不执行")
        return "。".join(terms)
    terms.append(
        "WAIT默认只定时。到价还需新证据才给顶层watch数组，仅复核。每项仅含metric(HL的price成交/mark标记/mid中价)、"
        "operator、value、可选then，以及必填的direction(LONG/SHORT)和check(flow主动成交/depth盘口深度/oi持仓量)。"
        + ("交易候选每项必须另含setup对象，内含limit_px最差入场、target_px目标、stop_mark_px止损(价格串)，"
           "confirm核对标准及invalid_if失效条件(各≤80字)。程序按原价试算成本。" if setup else "")
        + ("各项勿填id。" if precise else "勿填id。")
        + "顶层review写各候选核对的指标、窗口和通过标准"
    )
    if precise:
        terms.append(
            "watch全程同一metric。首步operator用<=或>=，value为价格串。回踩收回必须<=再用then接更高价，"
            "突破回测反之。then数组填1～2个反向交替的价格串，勿拆项、另挂首步或只写进review。单点省略then。"
            + ("watch≤64项。定时重报原路径沿用进度。触价后WAIT保留未复核的另一方向，另报该方向则替换，"
               "要撤掉给顶层cancel_other=true并说明。" if setup else "watch≤64项，旧提醒不自动续订。")
            + "同向同源同check的相反单点会忽略。起点已满足须先离开。路径完成且证据可用才提前复核。flow核对5m主动成交，15m可用时参考。"
            "触价仍WAIT后15分钟内不再触价唤醒"
        )
    else:
        terms.append(
            "价格路径首步operator只用<=或>=，value为价格字符串。多步用then数组续接1～2个反向交替的价格字符串，"
            "勿拆项，单点省略then。watch最多64项，已满足的起点须先离开，任一路径完成即复核。"
            "同方向同metric同check的相反单点会忽略。触价仍WAIT后15分钟内不再触价唤醒"
        )
    if can_open:
        terms.append(
            "普通开仓附watch去掉direction、check和then，仅复核，"
            f"距本轮答复至少{f['policy']['min_minutes']}分钟，不能代替止损或撤单"
        )
    return "。".join(terms)


def _legacy_entry_terms(f):
    """Preserve the exact contract for previously frozen decision frames."""
    terms = ""
    if f["protocol"].get("entry_trigger") == 1:
        terms = (
            "只等买卖价可直接挂OPEN。若只差突破或按序确认，优先预授权OPEN单笔IOC，另给顶层"
            'trigger={"operator":"<=","value":"100","then":["102"],"ttl_ms":900000}。'
            "按HL最新成交，首价须尚未满足。trigger.ttl_ms自登记起60000～3600000毫秒。"
            "多单limit_px≥末价且止损低于整条路径，空单相反。触发前可撤，完整命中过风控执行一次，不再询问。"
            "勿带legs、watch、replaces_order_id或补单。无trigger的IOC立即执行。条件单next_min优先15。"
        )
    return terms + (
        "WAIT默认只定时。仅当到价后还差一项可改变决定的新证据，才加提前复核提醒，不下单。"
        'WAIT格式示例（勿照搬条件）："review":"探100收回102，5m主买占比高于15m且过半则做多，看106，失守99作废","watch":[{"direction":"LONG","metric":"price","operator":"<=","value":"100","then":["102"],"check":"flow"}]。'
        "review只写在顶层。watch每项严格照例，勿加id、说明或其他字段。direction选LONG/SHORT，metric选HL的price成交/mark标记/mid中价，"
        "check选flow主动成交/depth盘口深度/oi持仓量。operator只用<=或>=。回踩收回用<=再>=，冲高回落反之。价格用字符串，then只填1～2个依次反向的价格，不填对象。单触价省略then。"
        "最多64项独立候选，任一完整命中即复核，连续条件勿拆项。同方向同metric同check的相反单点会忽略。"
        "已满足的起点须先离开。仍WAIT后15分钟内不再触价唤醒。"
        f"普通开仓附watch去掉direction、check和then，仅复核，距本轮答复至少{f['policy']['min_minutes']}分钟，不能代替止损或撤单"
    )


def _contract(f):
    p, actions = f["protocol"], f["ledger"]["actions"]
    protected = bool(p.get("strategy"))
    # Frozen requests before this revision retain their original instructions.
    plan = p.get("order_plan") == 1
    gtc = protected and p.get("execution_plan") == 1
    flexible = supports_policy(p, 2)
    single = plan and gtc and supports_policy(p, 3)
    persistent = single and p.get("position_targets") == 1
    ranges = offered(p)
    action_label = "顶层action只选一个" if flexible else "仅一动作"
    completion = plan and p.get("entry_completion") == 1
    focus = f.get("market_focus")
    # Older frozen frames still render their original text for audit.
    compact = f.get("compact_guidance") == 1
    if focus and (f.get("idle_wait") or {}).get("price_path") == 2:
        watch = _entry_terms(f, gtc=gtc)
    elif p.get("entry_trigger") == 1:
        watch = (
            "只差价格确认且风险收益合适，优先预授权，不反复WAIT。用OPEN单笔IOC，加顶层"
            'trigger={"operator":"<=","value":"100","then":["102"],"ttl_ms":900000}。'
            "例为回踩收回。看HL最新成交，首价(>=或<=)须尚未满足。then可省或依次反向触达1～2个价格串。"
            "trigger.ttl_ms独立，自接纳起60000～3600000毫秒。触发前可撤，完整命中后过风控执行一次，不再询问。"
            "多单limit_px≥末价、止损低于整条路径，空单相反。勿带legs、watch、replaces_order_id或到期补单。"
            "无trigger的IOC立即执行。条件单独立监听，若无提前撤单依据，next_min优先15。"
            "仍需新证据可WAIT给watch数组(≤64项)仅复核。每项同上路径但去掉ttl_ms，加metric(price/mark/mid)"
            "和候选direction(LONG/SHORT)。已满足的起点须先离开，任一命中即复核，仍WAIT后15分钟内不再触价唤醒。"
            f"普通开仓附watch仅复核，距本轮答复至少{f['policy']['min_minutes']}分钟，不能代替止损或撤单"
        )
    elif focus and (f.get("idle_wait") or {}).get("price_path") == 1:
        watch = (
            "空仓无单WAIT可给watch数组(≤64项，任一完整命中才提前复核，不下单)。"
            '仅HL，例{"metric":"price","operator":">=","value":"100","then":["98"],"direction":"SHORT"}。'
            "metric选price最新成交/mark标记/mid中价，direction为候选LONG/SHORT。"
            "触价即可决断省略then。需冲高回落(>=再<=)或回踩收回(<=再>=)用then，1～2个价格串依次反向触达，勿拆项。"
            "已满足的起点须先离开。首次满足立即复核，触价仍WAIT后15分钟内换价换向也不再唤醒。next_min为最晚复查。"
            "开仓后关键条件命中仅提前复核，"
            f"距本轮答复至少{f['policy']['min_minutes']}分钟，不能代替止损或撤单"
        )
    elif focus:
        watch = ("可选watch数组(≤64项)每项{metric,operator(>=或<=),value(十进制串),可选venue(hl默认/binance)}。"
                 "仅支持" + "/".join(sorted(STRATEGY_WATCH_METRICS))
                 + "。price为最新成交，venue_spread_bps=(HL中价/币安中价-1)×10000。")
        if f.get("idle_wait"):
            watch += (
                "空仓无单WAIT优先按条件复核，next_min仅为最晚复查。"
                "观察区间从下方接近用>=下沿，从上方接近用<=上沿，多个条件任一即触发。"
                "price最新成交、mark标记、mid中价首次触及立即复核，同一价位反复触碰合并。"
                "用对应现价校验方向，进入观察区只重评，不自动下单。其他条件或已有委托时"
            )
        watch += f"关键条件命中仅提前复核，距本轮答复至少{f['policy']['min_minutes']}分钟，不能代替止损或撤单"
    else:
        watch = (
            "可选watch数组(≤64项)每项{metric,operator(>=或<=),value(十进制串),可选venue(hl默认/binance)}，仅唤醒。metric="
            + "/".join(sorted(WATCH_METRICS))
            + "。price为最新成交，volume和quote为美元，cvd为BTC，pct为百分数，venue_spread_bps=(HL中价/币安中价-1)×10000。任一命中可提前复核，受最短间隔约束"
        )
    parts = [
        f"{action_label}{'/'.join(actions)}，勿加字段。{p['deadline_ms'] - f['now']}ms内答复",
        watch,
    ]
    if len(actions) > 1 and "default_ttl_ms" in p and compact and persistent:
        parts.append(
            f"顶层ttl_ms默认省略，自快照起{p['default_ttl_ms']}ms含思考与下单，"
            "仅可用正整数缩短，不影响挂单存续"
        )
    elif len(actions) > 1 and "default_ttl_ms" in p:
        parts.append(
            f"省略顶层ttl_ms，程序从本轮快照起给指令最多{p['default_ttl_ms']}ms有效期，包含思考和下单延迟。"
            "仅需主动缩短时填更短的正整数。"
            + ("指令时限不影响已挂委托" if persistent else "挂单存续用rest_ttl_ms，时间均为整数")
        )
    elif len(actions) > 1:
        parts.append(f"非WAIT必给ttl_ms(从快照{f['now']}算，交易须长于推理及下单延迟)，时间均整数")
    if p.get("book_stop"):
        parts.append("标记失联时，HL可成交侧持续越过原止损也会触发程序退出")
    if f.get("shock"):
        parts.append(
            "急涨急跌无需猜消息原因。"
            + (
                "复核原判断和退出可成交性，权衡浮盈回吐与剩余机会"
                if f["held"]
                else "比较延续、修复与等待，勿预设反转"
            )
        )
    guard = p.get("plan_guard")
    if guard:
        parts.append(
            f"当前计划{guard}。每次持仓必给plan_state。仅valid可申请增仓，unknown冻结，invalid本回合禁止再增仓。"
            "后两者即使WAIT也撤增仓及首仓余量，保留止盈止损，不自动平仓。"
            + ("有新证据时可用valid申请新加仓，获批才解冻，WAIT不解冻" if guard == "unknown" else
               "当前仅可管理退出和保护，改判不能恢复增仓" if guard == "invalid" else
               "在why说明依据变化或缺失")
        )
    if compact and f["held"] and plan and "default_ttl_ms" in p:
        parts.append(
            "按实际均价和余仓复核原依据、挂单与止损。比较多周期量能、主动成交与价格反应，参考趋势、深度、波动和OI。"
            "挂墙非成交，深度减少未必撤单。结合权益、已平累计、即平净和压力退出净评估回吐，勿仅因回吐离场。"
            "逆势可一次不加，依据失效退出无需等止损。原basis_tf和horizon_min只读，勿填开仓字段。"
            + ("why写证据与反证。仅WAIT给review写改判条件" if guard else
               "why写证据与反证，plan_state仅记录判断。仅WAIT给review写改判条件，WAIT不撤单")
        )
    elif f["held"] and plan:
        holding = (
            "你自主判断提前止损。成交后按实际均价和余仓复核原依据、挂单与止损。"
            "比较多周期量能、主动买卖与价格反应，参考深度、波动、趋势和OI。挂墙不等于成交，深度下降未必是撤单，缺数据勿推断买卖消失。"
            "结合权益、已平累计、即平净和压力退出净评估回吐，回吐本身不足以离场。"
            "逆势次数是上限，可一次不加。"
        )
        if "CLOSE" in actions:
            holding += "依据失效可立即" + ("减仓或" if "REDUCE" in actions else "") + "全平，无需等止损。"
        parts.append(
            holding + ("" if guard else "plan_state仅记录判断，WAIT不主动撤单。")
            + "why写关键证据与反证，WAIT用review说明改变判断的条件"
        )
        if "default_ttl_ms" in p:
            parts.append(
                "所有持仓动作都给plan_state，值为valid、invalid或unknown。仅WAIT给review。"
                "原basis_tf和horizon_min只读，勿输出开仓字段或因到时、缩量就离场，勿借长周期扛单"
            )
        elif p.get("entry_reference"):
            parts.append(
                "basis_tf为开仓依据周期，horizon_min为首成起预计持有分钟。勿仅因缩量或到时离场，勿借长周期扛单"
            )
    elif f["held"]:
        parts.append(
            "你自主判断提前止损。用当前证据复核入场依据和失效条件。区分挂单深度与实际成交，比较短时和较长窗口的量能、主动买卖、价格反应，参考趋势、波动与OI。"
            "挂墙或浮盈回吐本身不足以下结论，深度下降未必是撤单，缺数据勿推断买卖消失。比较获准动作的净收益空间和总风险。"
            "why点明关键数据和反证。WAIT用review说明何种新证据会改变判断。"
            + ("" if protected else "程序硬线独立且不随加仓放宽。")
            + "plan_state仅记录判断"
        )
        if p.get("entry_reference"):
            parts.append(
                "basis_tf为开仓依据周期，horizon_min为首笔成交起预计持有分钟，缺项未知，仅供参考。"
                "勿仅因缩量或到时离场，勿借长周期扛单。可提前减仓或全平，why说明新证据或保护利润的依据"
            )
    if "CANCEL" in actions:
        pending_entry = "，未触发的条件开仓可撤，不能改价或追加。WAIT保留原单，无新反证勿反复撤改，next_min优先15"
        if f.get("entry_timing") == 1 and p.get("awaiting_trigger"):
            pending_entry = (
                "，原条件单仍有效就WAIT保留，勿重复批准。仅有新证据表明计划失效才撤并在why说明。"
                "不能改价或追加，next_min优先15"
            )
        parts.append(
            "CANCEL给order_id="
            + _cancel_refs(f)
            + (
                pending_entry if p.get("awaiting_trigger") else
                "，分步改价先撤活动ALO/GTC，可附review_after_cancel=true等撤妥后另判" if gtc else
                "，改价先撤活动ALO并给review_after_cancel=true，撤妥后按实撤余量重新决策"
                if plan else "，撤活动ALO可加review_after_cancel=true等确认再决策"
            )
        )
    if single and "MANAGE" in actions:
        parts.append(_management_terms(f))
    elif "MANAGE" in actions:
        spec = "MANAGE一次组合，按需给字段，未涉及单保留"
        if p["cancel"]:
            spec += "。cancel为活动挂单ID数组"
        if f["held"]:
            if f["alo"] and p["cancel"]:
                spec += "；replace数组每项{order_id,execution(ALO/GTC),limit_px,rest_ttl_ms}仅改实撤余量，首成自动补齐档只可撤，ID勿重复"
            if flexible:
                spec += "。reduce为减仓委托数组，纯IOC同REDUCE；含挂单或replace时，新旧保留减仓合计≤实仓"
            else:
                spec += "。reduce为减仓委托数组，含保留减仓不超实仓"
            if p.get("can_increase"):
                spec += "。add为加仓委托数组，遵守原授权及风控"
                if p.get("restore_room"):
                    spec += (f"。有新依据可随add给restore_qty重新授权已减量≤{p['restore_room']}BTC且≤本次新增量，"
                             "不重置逆势次数、亏损或费用")
                    if supports_policy(p):
                        spec += "。减仓后可据新盘口重新加仓，说明哪些证据改变了减仓判断，单次反弹不足为据"
            else:
                spec += "。禁增仓及改增仓单"
            spec += "。各档只给qty,limit_px,execution及挂单rest_ttl_ms"
            if "PROTECT" in actions:
                spec += "，可同步给顶层stop_mark_px收紧"
            if p.get("defensive_trim") == 1:
                if "PROTECT" in actions:
                    spec += ('。可选trim={"mark_px":"触发价","qty":"BTC量"}覆盖一档防御减仓，价格严格在当前标记与更新后止损之间，'
                             '量小于实仓。标记触及即按市价减一次，其他减仓抵扣，不随加仓放大，硬止损优先')
                spec += "。trim省略保留，null取消"
            spec += ("。整体验证，显式撤换等回执再验，逐单撮合" if flexible
                     else "。先整体验证，撤妥再验，逐单成交")
        parts.append(spec)
    if "OPEN" in actions:
        if supports_policy(p, 10):
            opening = "OPEN给direction=LONG或SHORT、plan{stop_mark_px(止损触发价)}"
        else:
            protection = ""
            if protected:
                protection = "stop_mark_px(止损触发价),"
                if p.get("program_budget") != 1:
                    protection += "risk_usd(回合预算，正数且不超上限),"
            opening = (
                "OPEN给direction=LONG或SHORT、plan{" + protection
                + 'allow_adverse_add(布尔),max_added_qty(累计加仓上限BTC字符串，不加填"0")}'
            )
        if supports_policy(p, 6):
            conditional = "（含条件开仓）" if p.get("entry_trigger") == 1 else ""
            if retry := (f.get("idle_wait") or {}).get("retry"):
                opening += (f"。本轮{retry['direction']}重试锁定原杠杆{retry['leverage']}×，"
                            f"省略leverage，填写也沿用原值。反向新开必填leverage，整数1～{p['max_leverage']}。")
            else:
                opening += f"。仅OPEN{conditional}顶层必填leverage，无引号整数1～{p['max_leverage']}（合约上限）。"
            if compact:
                opening += (
                    "按止损定量后按首仓及加仓保证金选杠杆，勿默认取上限。初始保证金≈名义÷杠杆，不放大qty、敞口或预算。"
                    "全仓强平看权益和分档维持保证金，勿按杠杆倒数定止损"
                )
            else:
                opening += (
                    "先按止损风险定量，再按首仓与计划加仓的保证金需求选回合杠杆，勿默认取上限。"
                    "初始保证金≈名义金额÷杠杆，倍数不放大qty、敞口或亏损额度。全仓强平看权益和分档维持保证金，勿用杠杆倒数当止损距离"
                )
        if supports_policy(p, 10):
            opening += "。程序锁定回合亏损上限，勿填预算或加仓许可、额度。成交后按新证据决策，程序逐次核算可加量"
        elif p.get("program_budget") == 1:
            opening += "。程序锁定回合亏损上限，勿填预算。max_added_qty只授权数量，不预留风险额度"
        if compact and plan:
            opening += (
                "。多单止损低于标记及所有入场限价含补单，空单相反。结合权益、已平累计、双边费、压力滑点和预留定量。"
                "首笔成交即保护，重挂不扩预算，加仓量与次数均可不用"
            )
        elif plan:
            opening += (
                "。开仓前据盘口、结构和波动定失效价，多头低于标记和各入场限价含补单，空头相反。"
                "结合权益、已平累计、双边费、压力滑点及预留定量，超预算缩量或等待，勿挤止损。"
                "首笔成交即保护，重挂不扩预算。加仓额度和次数均为上限，可不用"
            )
        elif protected:
            opening += (
                "。结合结构和波动先定失效价，做多低于标记及全部入场限价含补单，做空反之。"
                "计入双边费、压力滑点及预留再算量，超预算缩量或等待，勿硬挤止损。重挂不扩预算"
            )
        if f["alo"]:
            if persistent:
                opening += (
                    "。止盈可不预挂，单笔或分档自选。plan.take_profit{limit_px}全仓或"
                    "plan.take_profits数组每档{qty,limit_px}合计≤开仓量。目标须优于所有开仓限价含补单。"
                    "首成起按实成量依序挂GTC，随仓有效，止盈勿填rest_ttl_ms"
                )
            else:
                opening += ("。" if plan else "，") + (
                    "可附plan.take_profit{limit_px,rest_ttl_ms}首成后挂全仓，目标须优于所有开仓限价含补单，时长须大于下单延迟"
                )
            if gtc and not persistent:
                opening += ("。或plan.take_profits数组，每档{qty,limit_px,rest_ttl_ms}，"
                            "合计≤开仓量，首成起按实成量依序挂GTC，"
                            + ("止盈可不预挂，单笔或分档自选" if single else
                               "止盈可不预挂，至多选一种" if flexible else "二选一"))
            elif plan and not persistent:
                opening += "。分档止盈可不附此项，成交后另行提交"
            if completion:
                opening += (
                    ("。挂单首仓达90%" if p.get("entry_trigger") == 1 else
                     "。首仓达90%" if single else "。首成档达90%")
                    + "撤余不补，否则首成30秒撤妥尝试一次IOC补差，原到期更早则按原约定。结束即复核"
                )
                if "slippage_pct" in p:
                    opening += (
                        f"。30秒补差按taker，买可高于原限价、卖可低于原限价最多{p['slippage_pct']}%，"
                        "有更严补单限价则从严。按最差成本评估"
                    )
        if compact and persistent:
            opening += (
                "。仅OPEN顶层给basis_tf(1h/4h/8h/12h，日线仅背景)、horizon_min(首成起预计持有分钟，正整数)。"
                "invalid_if写结构失效位，数小时计划若窄于1h ATR须在why解释为何小幅逆行就会破坏结构"
            )
        elif persistent:
            opening += (
                "。仅OPEN在顶层给basis_tf(主依据1h/4h/8h/12h，日线仅背景)、horizon_min"
                "(首成起预计持有分钟，正整数，独立于next_min)。invalid_if写结构失效位。"
                "用预期入场至止损的价差对照同期限振幅，数小时计划若窄于1h ATR须在why解释具体失效依据"
            )
        elif p.get("entry_reference") and f.get("idle_wait"):
            opening += (
                "。1h/4h/12h/1d中，12h和1d仅作背景。仅OPEN有据时在顶层给basis_tf(主依据选1h或4h)"
                "、horizon_min(自首笔成交起预计持有分钟，正整数，几十分钟至几小时)。未知省略，不影响唤醒"
            )
        elif p.get("entry_reference"):
            opening += (
                "。仅OPEN可在顶层给basis_tf(主要依据周期，选"
                + "/".join(TREND_PERIODS if focus else BASIS_PERIODS)
                + ")、horizon_min(自首笔成交起预计持有分钟，正整数)。有据则填，未知省略，不影响唤醒"
            )
        if supports_policy(p):
            opening += ("。OPEN仅一笔首仓，实成后加仓用ADD。逆势增量" if single else "。首成档外的逆势增量")
            opening += (f"含待成，滚动{WINDOW_MS // 60000}分钟≤"
                        f"扣除同期逆势增量后的实仓×{FRACTION:.0%}，成交前复核")
        parts.append(opening)
    if single and ("OPEN" in actions or p.get("can_increase")):
        if compact and persistent:
            parts.append("各档需独立依据，勿在同一波动区密集补仓。盈利也是本金")
        else:
            scale = "按持有周期校验波幅和往返费" if persistent else "按依据周期对照短线ATR、盘口及往返费"
            parts.append("各档需独立依据。" + scale + "，止损留正常波动空间。"
                         "勿在同一波动区密集补仓或止损后照旧重开。盈利也是本金")
        if f["held"]:
            parts.append("逆势用why说明新增证据，比较均价改善、费用及止损增损。小波动或重复信号不足，可用watch只唤醒。"
                         "逆向放量或深度骤降先评估撤单或退出")
    elif supports_policy(p) and ("OPEN" in actions or p.get("can_increase")):
        watch = "可用watch只唤醒" if flexible else "通常只预挂最近1~2档，远端用watch只唤醒"
        parts.append(
            "逆势须有独立新证据，why简述。对比均价改善、费用和止损净损失增量，改善微弱勿堆仓。"
            f"{watch}。逆向放量、深度骤降先评估撤单、减仓或退出。"
            "加仓次数是上限"
        )
    elif gtc and p["strategy"] == "aggressive" and ("OPEN" in actions or p.get("can_increase")):
        parts.append(
            "逆势按证据分批，通常只预挂最近1~2档，也可不挂。预留次数和风险，远端用watch只唤醒，复核时按需续设。"
            "历史波动仅供参考。逆向放量加速、深度下降或价差扩大时先评估撤单、减仓或退出，勿机械补满。"
            "新增前看止损距离、待增全成压力损益和剩余预算，须有承接或反向成交等新证据"
        )
    if completion and not single and ("OPEN" in actions or "ADD" in actions):
        parts.append(
            "按依据周期对照短线ATR、盘口和往返成本。止损留正常波动空间，勿机械套倍数。"
            "各档需独立依据，勿在同一波动区密集补仓或止损后照旧重开。历史盈利也是本金，勿因盈亏放大风险"
        )
    if single and "ADD" in actions and not p["add_replacement_only"]:
        parts.append("ADD同向，可附stop_mark_px收紧。逆势逐档预占，分次成交或原余量改价不重复计次。"
                     "顺势须回合与余仓立即平仓均净赚，增后压力退出回合净利>0且不低于原保护和已锁底线，"
                     "未成止盈不计，可用min_profit_usd提高底线")
    elif "ADD" in actions:
        parts.append(
            "ADD仅补原单余量，须给replaces_order_id"
            if p["add_replacement_only"]
            else "ADD同向加仓。逆势加仓用why说明新增证据，结合近期波动、费用和剩余风险。小幅波动、重复信号或再次唤醒本身不算"
        )
        if protected and p["add_replacement_only"]:
            parts.append("补单可在顶层附stop_mark_px同步收紧")
        elif protected:
            parts.append(
                "ADD可在顶层附stop_mark_px同步收紧，整体审批。逆势按独立意图计次，挂单预占，分次成交与原余量撤换不重复计。"
                "顺势滚仓须回合与余仓立即平仓均净赚，增仓后整回合压力退出净利须为正且不低于原保护及已锁底线，未成止盈不计。"
                "可加顶层min_profit_usd指定更高正数底线"
            )
    if "PROTECT" in actions:
        parts.append("PROTECT在通用字段外只给顶层stop_mark_px收紧现有保护，不下单")
    if protected and ("PROTECT" in actions or "ADD" in actions):
        parts.append("收紧时多头须高于原保护且低于现标记，空头相反" +
                     ("，越过均价未必保本" if supports_policy(p, 10) else "，可越成本锁利"))
    if "REDUCE" in actions:
        if supports_policy(p):
            parts.append("立即减仓先撤全部增仓及补单，不得同时增仓。被动止盈每次成交也撤增仓，再加须重新决策")
        if single:
            parts.append("REDUCE总量<绝对仓位，浮亏也可。即使挂满，非替换纯IOC单笔或整批可立即减，"
                         "在途止盈抵扣，实成后撤超量止盈，止损保余仓。其余≤可挂减仓量")
        elif flexible:
            parts.append(
                "REDUCE总量小于净仓绝对值，浮亏也可。即使挂满，非替换的纯IOC单笔或整批都可立即减，"
                "在途止盈抵扣，按实成撤超量止盈，原止损保余仓。其余减仓合计≤可挂减仓量"
            )
        elif p.get("market_reduce") and "multiple" not in f:
            parts.append(
                "REDUCE总量小于净仓绝对值，浮亏也可。分档止盈合计≤可挂减仓量，止损独立。"
                "即使挂满，单笔非替换IOC仍可立即减，成交后撤超量止盈，原止损保余仓"
            )
        elif p.get("market_reduce"):
            parts.append(
                "REDUCE部分减仓须小于净仓绝对值，浮亏也可。单笔非替换IOC可立即减，成交后撤冲突止盈，原止损保余仓。其余减仓合计≤可减量"
            )
        else:
            parts.append("REDUCE部分减仓≤可减量")
    if p.get("market_close") == 1:
        parts.append(
            "盈亏均可立即全平。CLOSE市价在通用字段外只给execution=MARKET，勿填qty或limit_px。"
            f"程序按最新HL对手一档滑点≤{p['slippage_pct']}%发一次只减IOC。"
            "坚持限价则用CLOSE加execution=IOC、qty全仓量、limit_px。"
            "两种单笔即时全平均按抵达实仓执行，撤增仓及补单，可能未全成，余仓保留止损和不超量的减平挂单。"
            "部分减仓用REDUCE"
        )
    elif "CLOSE" in actions:
        parts.append(
            "CLOSE总量须等于净仓绝对值，盈亏均可。仅单笔非替换CLOSE IOC同时撤冲突单并按抵达时实仓只减，可能未全成"
        )
        if "default_ttl_ms" in p:
            parts.append(
                "立即全平在通用字段外只加execution=IOC、qty、limit_px，减仓改用REDUCE并减少qty。"
                "不传方向、plan、杠杆、止损或rest_ttl_ms。用十进制字符串填价格和数量"
            )
    if any(a in ("OPEN", "ADD", "REDUCE", "CLOSE") for a in actions):
        parts.append(
            ("除上述MARKET外买卖" if p.get("market_close") else "买卖" if protected else "交易")
            + "给qty(本次数量BTC)、limit_px(买最高卖最低)、execution=IOC(即吃撤余)"
            + ("或ALO(只挂)" if f["alo"] else "")
            + ("或GTC(限价内先吃、余量挂)" if gtc and f["alo"] else "")
        )
        if persistent and f["alo"]:
            terms = ("单笔或分档自选。减平挂单随仓有效，省略rest_ttl_ms和on_expiry，"
                     "趋势延续可主动撤换止盈，止损独立。" if f["held"] else "")
            terms += "吃单taker，挂成maker，未成交不收费。"
            if "OPEN" in actions or "ADD" in actions or p.get("can_increase"):
                terms += ("开仓、加仓的ALO/GTC须rest_ttl_ms(从挂入算，正整数毫秒)，到期撤余。"
                          "精确单可附on_expiry{action:IOC_REMAINDER,limit_px,until_ms(绝对Unix毫秒)}"
                          "授权撤妥吃余，须覆盖撤单及补单延迟")
            parts.append(terms)
        elif single and f["alo"]:
            parts.append(("单笔或分档自选。" if f["held"] else "")
                         + "吃单taker，挂成maker，未成交不收费。ALO/GTC须rest_ttl_ms(挂起算)，到期撤余。"
                         "精确单可附on_expiry{action:IOC_REMAINDER,limit_px,until_ms(绝对Unix毫秒)}"
                         "授权撤妥吃余，须覆盖撤单及补单延迟")
        elif f["alo"]:
            mode = "ALO"
            if gtc:
                mode = ("单笔或分档自选，按时效、深度和成本选执行方式。" if flexible else "兼顾时效和价格优先考虑GTC，")
                mode += "立即吃单按taker、挂余成交按maker计费，未成交不收费。"
                mode += "ALO/GTC" if flexible else "紧急退出用IOC。ALO/GTC"
            parts.append(
                mode + "须rest_ttl_ms(挂入起算)，到期撤余。可附on_expiry{action:IOC_REMAINDER,limit_px,until_ms(绝对Unix毫秒)}授权撤妥后吃余，期限须覆盖撤单及补单延迟"
            )
        if single and f["held"]:
            parts.append("多档用legs数组代顶层委托字段，勿给编号。同一动作各档一次授权，等新证据用watch仅唤醒")
        elif not single and f.get("multiple", True):
            ladder = "多档用legs数组替代顶层价量执行及到期字段，不给编号"
            if plan and f["alo"]:
                ladder += "，同一动作各档一次授权，过审后逐档执行，无需再确认。须等新证据时用watch仅唤醒"
            if "OPEN" in actions:
                ladder += "。多档OPEN须允许逆势加仓且额度覆盖总量减最小档"
                if plan:
                    ladder += "，整组计入首仓上限"
            parts.append(ladder)
    if ranges:
        parts.append(_range_contract(f, ranges["kinds"]))
    if p.get("order_workspace") and any(a in actions for a in ("OPEN", "ADD", "REDUCE", "MANAGE")):
        parts.append(f"含首仓、保留委托和预设止盈，展开后合计≤{p['order_workspace']}笔，单笔IOC减平不受限")
    for short, old in p["replacements"].items():
        side = "买" if old["side"] > 0 else "卖"
        change = f"改单用单笔{'/'.join(old['actions'])}附replaces_order_id={short} {side}≤{old['qty']}BTC"
        if supports_policy(p, 6) and "leverage" in old:
            change += f"，leverage须沿用{old['leverage']}"
        if "entry_risk" in old:
            change += f"，原保护{old['entry_stop']}不得放宽，"
            if p.get("program_budget") == 1:
                change += f"程序取当前上限与原上限{old['entry_risk']} USD中较小值"
            else:
                change += f"risk_usd≤{old['entry_risk']}"
        parts.append(change)
    return "。".join(parts)


def _mandate_contract(f):
    p = f["protocol"]
    info = p["management"]
    if info["reason"] == "CLOSE":
        return "人工平仓结果通知。仅回id、action=WAIT、why、review，确认净额与仓位。不可重开或预约。"
    actions = f["ledger"]["actions"]
    parts = [
        "限" + "/".join(actions) + "。必填id,action,why,plan_state=valid/unknown/invalid，"
        "不明或失效会撤销所有未成增量，止损保留。WAIT另给review，说明余仓管理依据。勿预约提醒"
    ]
    if info.get("wave_refs"):
        parts.append("仅当本轮波浪影响管理，另填wave{ref,impact,why}，ref照抄本轮引用，"
                     "impact按动作选HOLD持有、PROTECT提保、REDUCE减仓或EXIT退出，why简述变化及反证≤120字")
    if info["reason"] == "HORIZON":
        parts.append("预计兑现时点仍有仓。续持须在why解释新证据，另给continuation对象，"
                     "evidence引用首成后HL已收盘编号" + _note(info["evidence"]) +
                     "，invalidation照抄原失效引用" + _note(info["invalidation"]) +
                     f"，minutes为下次程序检查间隔1～{info['checkpoint_max']}整数分钟。"
                     "证据不足则unknown保留保护，勿循环延期")
    if "PROTECT" in actions:
        parts.append("PROTECT给stop_mark_px，只能收紧")
    if "CANCEL" in actions:
        parts.append("CANCEL给order_id，限" + _cancel_refs(f))
    if "CLOSE" in actions or "REDUCE" in actions:
        executions = "IOC/GTC/ALO" if f["alo"] else "IOC"
        parts.append("减平给qty,limit_px,execution=" + executions +
                     "。IOC可释放冲突挂单，挂单随仓")
        if "CLOSE" in actions:
            parts.append("CLOSE全平也可只给execution=MARKET")
    if "MANAGE" in actions:
        parts.append(_management_terms(f))
    if ranges := offered(p):
        parts.append(_range_contract(f, ranges["kinds"]))
    return "。".join(parts)


def _instructions(f):
    if f.get("protocol", {}).get("management"):
        return _mandate_contract(f)
    if "protocol" in f:
        return _contract(f)
    actions = f["ledger"]["actions"]
    parts = ["动作" + "/".join(actions)]
    if "OPEN" in actions:
        parts.append(
            "OPEN给direction=LONG或SHORT、plan{allow_adverse_add,max_added_qty}，可附plan.take_profit{limit_px,rest_ttl_ms}"
        )
    if "CANCEL" in actions:
        parts.append("CANCEL给order_id，可选review_after_cancel=true")
    if "CLOSE" in actions:
        parts.append("主动全平受当前引擎净亏损限制")
    if any(a not in ("WAIT", "CANCEL") for a in actions):
        execution = "IOC或ALO" if f["alo"] else "仅IOC"
        parts.append("交易给qty、limit_px、execution=" + execution)
        if f["alo"]:
            parts.append(
                "ALO给rest_ttl_ms，默认到期撤余量，可附on_expiry{action:IOC_REMAINDER,limit_px,until_ms}"
            )
            if f.get("multiple", True):
                parts.append(
                    "多档用legs替代顶层交易字段，每档另给intent_id，plan_id与batch_id由程序绑定"
                )
    if len(actions) > 1:
        parts.append("非WAIT给ttl_ms")
    return "。".join(parts)


def _note(value):
    return canonical(value).replace("<", "\\u003c").replace(">", "\\u003e")


def _body(f, short_id, mode):
    p = f["policy"]
    ledger = f["ledger"]
    delay = f"next_min={p['min_minutes']}..{p['max_minutes']}"
    managed = f.get("protocol", {}).get("management")
    idle = f.get("idle_wait")
    if managed:
        delay = ""
    elif idle:
        delay = (f"WAIT的next_min={idle['min_minutes']}..{idle['max_minutes']}，"
                 f"其他动作{delay}（分钟）")
        if idle.get("cadence_hint") == 1:
            delay += "。空仓无单WAIT通常30分钟，判断不变依次延至45、60分钟。"
        if floor := idle.get("repeat_floor"):
            delay += f" 本轮若仍等待，定时至少{floor}分钟" + ("。" if idle.get("timer_only") else "，已登记路径仍可提前触发。")
    elif f.get("protocol", {}).get("held_wait_timer") == 1:
        delay += (f' 整数分钟，稳定持有可用"next_min":{p["max_minutes"]}。持仓WAIT表示继续持有，'
                  '只预约下次复核，与预期持仓时长无关。定时复核时决定是否调整止盈。'
                  '止盈附近勿设顺向价格watch，距挂单价≤5基点的同向提醒会忽略，实成另行通知。')
        if floor := f["protocol"].get("repeat_hold_min"):
            delay += f" 本轮若仍WAIT且valid，定时至少{floor}分钟。"
    if floor := f.get("protocol", {}).get("trigger_review_min"):
        delay += f" 条件开仓定时至少{floor}分钟，授权到期不续期，成交另行通知。"
    lines = [
        f"id={short_id} {f['utc']} {delay} "
        + "唤醒="
        + "、".join(f["wake"])
    ]
    lines.extend(ledger["lines"])
    if f["prior"]:
        lines.append("上次已处理 " + _note(f["prior"]))
    elif not managed and not ledger["changes"]:
        lines.append("无上轮")
    if "stop_review" in f:
        lines.append("已止损回合原开仓依据（仅供对照）" + (_note(f["stop_review"]) if f["stop_review"] else "未记录"))
        lines.append(
            "旧仓及授权已结束。对照原失效条件和当前行情，区分结构破坏与短暂越界。"
            "同向须见关键位收复、出现新支撑或阻力等新证据，反向须有独立依据。勿为追回损失重开。"
            + ("净优势成立可立即OPEN，重定失效价、止损与数量。仍WAIT写具体缺口。"
               if "OPEN" in ledger["actions"] else "本轮不可开仓。")
        )
    elif f.get("entry_timing") == 1 and idle:
        if f.get("recheck_entry"):
            lines.append(
                "先裁决原候选。价格路径已完成，按上轮review核对指定指标实值与原标准，不增加条件或挪价。"
                + ("触价以登记的metric为准，勿换价源否认命中。区分触发时和当前同源价，成交可行性看最新买卖盘。"
                   if idle.get("path_rules") == 1 else "")
                + ("达标且净优势仍在就直接OPEN，无需再等确认。" if "OPEN" in ledger["actions"] else "")
                + ("按命中候选原约定优先，勿用其他候选或最近小时边界替换原目标。仍WAIT必给顶层change字符串≤120字，"
                   "写原标准、现值与导致放弃的具体变化，费用和止损压力已计勿重复扣。" if idle.get("review_setup") else "")
                + "仍WAIT须在why指出未达项、缺失项或具体新反证，缺数据写未知。本轮不续订已复核方向的提醒。"
            )
        elif (f.get("prior") or {}).get("action") == "WAIT" and "OPEN" in ledger["actions"]:
            lines.append(
                "对照上轮review判断变化。定时到期不代表已触价。若现价已有净优势可直接入场，"
                "只差价格优先委托。改判说明新依据，原判断未变勿反复缩短间隔。"
            )
    elif f.get("recheck_entry") and (f.get("idle_wait") or {}).get("price_path") == 2:
        lines.append(
            "先裁决原候选。价格路径已完成，why对照上轮review写明指定指标实值与标准，未提供写未知。"
            "达标且仍有净优势就OPEN。放弃须指出未达项、缺失项或新反证，勿追加确认或再次等同一价格。"
            "仍WAIT本轮不续订已复核方向的提醒。"
        )
    elif f.get("recheck_entry"):
        lines.append("先裁决命中方向与上轮review：已满足且净空间足够就OPEN；仍WAIT须在why写原方向及具体反证或缺口，勿只分析反向、无故挪价或追加确认。")
    elif (idle and f["protocol"].get("program_budget") == 1
          and (f.get("prior") or {}).get("action") == "WAIT" and "OPEN" in ledger["actions"]):
        lines.append("对照上轮review判断变化。只差价格且能预授权时优先委托。无新证据且原判断不变，按预期变化时间安排复核，勿反复缩短间隔。")
    if f["opening"]:
        lines.append("原开仓依据 " + _note(f["opening"]["notes"]))
    elif f["held"] and not managed:
        lines.append("原依据及失效条件未记录")
    lines.extend(ledger["changes"])
    # A longer account history must not change which market features the model sees.
    # Point to the already transmitted lines. No additional order book is persisted.
    market_span = [len(lines), len(lines) + len(f["market"])]
    lines.extend(f["market"])
    # Calendar advice belongs to the current cut even in brief-news mode.
    lines.extend((f.get("calendar") or {}).get("lines", ()))
    lines.extend(f["news" if mode == "full" else "news_short"])
    if "review_gate" in f:
        lines.append(f["review_gate"]["line"])
    lines.append(_instructions(f))
    if (f.get("idle_wait") or {}).get("field_rules") == 1:
        # The same frozen capability controls the gateway and the one-shot gate.
        optional = "" if f["idle_wait"].get("timer_only") else "可选watch，"
        fields = f"空仓顶层必填id,action,why,next_min，勿填plan_state。WAIT另填review，{optional}勿带委托字段。"
        if f["idle_wait"].get("review_setup"):
            fields += "本轮WAIT另须change，写具体变化或未达项。"
        if "OPEN" in ledger["actions"]:
            leverage = "leverage," if supports_policy(f.get("protocol", {}), 6) else ""
            if f["idle_wait"].get("retry"):
                leverage = "反向新开才填leverage,"
            fields += f"OPEN另填direction,{leverage}execution,qty,limit_px,invalid_if,plan，勿填review。"
            if f["alo"]:
                fields += "止盈放plan内，不填execution，单档take_profit不带qty。"
        lines.append(fields)
    if f.get("market_focus"):
        lines.append(f'只回一个JSON对象，顶层必须原样包含 "id":"{short_id}"。不要附解释或代码块。')
    return "\n".join(lines), market_span


def style_message(style, count):
    """Same text and token validation during scenario preflight and dispatch."""
    message = ROOT_PROMPT_HEADER + style
    size = integer(count(message), minimum=1) if count else None
    return message, size


def render(frozen, *, count=None, max_input=None, reserve=64):
    """Targets are diagnostic only. Only an explicit ceiling can drop ordinary news."""
    integer(reserve)
    if max_input is not None:
        integer(max_input, minimum=1)
        check(count is not None, "TOKENIZER_REQUIRED_FOR_LIMIT")
    f = frozen.facts
    full_id = frozen.fingerprint
    short_id = full_id[:12]
    target = 1500 if f["order_ids"] or len(f["news"]) > 3 else 1000 if f["held"] else 800
    system = f["system"]
    style, style_size = style_message(f["style"], count)
    sizes = {"system": count(system), "style": style_size} if count else None
    mode = "full"
    body, market_span = _body(f, short_id, mode)
    total = None
    if count:
        sizes["dynamic"] = count(body)
        total = sum(sizes.values())
        if max_input is not None and total + reserve > max_input and f["news_short"] != f["news"]:
            mode = "brief_news"
            body, market_span = _body(f, short_id, mode)
            sizes["dynamic"] = count(body)
            total = sum(sizes.values())
    blocked = max_input is not None and total + reserve > max_input
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": style},
        {"role": "user", "content": body},
    ]
    return dict(
        id=short_id,
        snapshot_hash=full_id,
        **({"review_gate": f["review_gate"]["id"]} if not blocked and "review_gate" in f else {}),
        schema=f["schema"],
        **(
            {"strategy": f["protocol"]["strategy"]} if f.get("protocol", {}).get("strategy") else {}
        ),
        **({"execution_plan": 1} if f.get("protocol", {}).get("execution_plan") == 1 else {}),
        **({"position_targets": 1} if f.get("protocol", {}).get("position_targets") == 1 else {}),
        **({"market_close": 1} if f.get("protocol", {}).get("market_close") == 1 else {}),
        **({"management": mgmt} if (mgmt := f.get("protocol", {}).get("management")) else {}),
        **({"held_wait_timer": 1} if f.get("protocol", {}).get("held_wait_timer") == 1 else {}),
        **({"program_budget": 1} if f.get("protocol", {}).get("program_budget") == 1 else {}),
        **({"dynamic_add": True} if supports_policy(f.get("protocol", {}), 10) else {}),
        **({"max_leverage": f["protocol"]["max_leverage"]}
           if supports_policy(f.get("protocol", {}), 6) and "max_leverage" in f["protocol"] else {}),
        **({"single_entry": True} if supports_policy(f.get("protocol", {}), 3) else {}),
        **({"entry_trigger": 1} if f.get("protocol", {}).get("entry_trigger") == 1 else {}),
        **({"range_plan": ranges} if (ranges := offered(f.get("protocol", {}))) else {}),
        **({"defensive_trim": 1} if f.get("protocol", {}).get("defensive_trim") == 1 else {}),
        as_of=f["utc"],
        cut=f["cut"],
        previous=f["previous"],
        account_version=f["account_version"],
        config_version=f["config_version"],
        template_hash=digest(system),
        style_hash=digest(style),
        held=f["held"],
        min_minutes=f["policy"]["min_minutes"],
        max_minutes=f["policy"]["max_minutes"],
        **({"idle_wait": f["idle_wait"]} if "idle_wait" in f else {}),
        **({"default_ttl_ms": ttl} if (ttl := f.get("protocol", {}).get("default_ttl_ms")) else {}),
        **(
            dict(
                default_minutes=f["policy"]["default_minutes"],
                timeout_ms=f["protocol"]["deadline_ms"] - f["now"],
            )
            if "protocol" in f
            else {}
        ),
        market_id=f["market_id"],
        market_span=market_span if not blocked else None,
        **({"calendar": f["calendar"]} if (f.get("calendar") or {}).get("lines") else {}),
        news_id=f["news_id"],
        session=f["session"],
        message_hash=digest(messages),
        mode=mode,
        actions=[] if blocked else f["ledger"]["actions"],
        target=target,
        local_tokens=sizes,
        body_tokens=total,
        reserve=reserve,
        max_input=max_input,
        blocked="INPUT_LIMIT" if blocked else None,
        messages=[] if blocked else messages,
    )
