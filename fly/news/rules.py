"""Offline headline rules. OCCURRED describes the claim, not independent verification.

The caller owns identity, timestamps, evidence, deduplication and event revisions.
Only allowlisted labels leave this module. Never copy free text into the facts.
"""

import re
import unicodedata
from dataclasses import dataclass


RULE_VERSION = "headline-v3"

_OFFICIAL = {"fed", "bls", "sec", "bea", "official"}
_WIRE = {"reuters", "ap"}
_MILITARY = {"MILITARY", "CEASEFIRE", "SHIPPING"}
_FINANCE = {"SECURITY", "WITHDRAWAL", "INFRASTRUCTURE", "FOMC", "REGULATION", "INSTITUTION"}
_LOCAL = {"HISTORICAL", "HYPOTHETICAL", "COMMENTARY", "UNKNOWN"}
_UPDATES = {"DENIED", "RETRACTED", "ESCALATED", "RESOLVED", "BROKEN"}
_ACTUAL = {"OCCURRED", "ESCALATED", "RESOLVED", "SIGNED", "EFFECTIVE", "BROKEN"}

_VENUES = {
    "HYPERLIQUID": r"\bhyperliquid\b",
    "BINANCE": r"\bbinance\b|币安|幣安",
    "COINBASE": r"\bcoinbase\b",
    "BYBIT": r"\bbybit\b",
    "OKX": r"\bokx\b|欧易",
    "KRAKEN": r"\bkraken\b",
    "BITGO": r"\bbitgo\b",
    "BITFINEX": r"\bbitfinex\b",
    "BITSTAMP": r"\bbitstamp\b",
}
_PARTIES = {
    "US": r"\b(?:u\.s\.?|usa|united states|american)\b|美国|美军",
    "ISRAEL": r"\bisrael(?:i)?\b|以色列|以军",
    "IRAN": r"\biran(?:ian)?\b|伊朗",
    "RUSSIA": r"\brussia(?:n)?\b|俄罗斯|俄军",
    "UKRAINE": r"\bukrain(?:e|ian)\b|乌克兰|乌军",
    "CUBA": r"\b(?:cuba(?:n)?|havana)\b|古巴|哈瓦那",
    "CHINA": r"\bchin(?:a|ese)\b|中国",
    "TAIWAN": r"\btaiwan(?:ese)?\b|台湾",
    "HAMAS": r"\bhamas\b|哈马斯",
    "LEBANON": r"\bleban(?:on|ese)\b|黎巴嫩",
    "HEZBOLLAH": r"\bhezbollah\b|真主党",
    "PAKISTAN": r"\bpakistan(?:i)?\b|巴基斯坦",
    "INDIA": r"\bindia(?:n)?\b|印度(?!洋)",
    "NORTH_KOREA": r"\bnorth korean?\b|朝鲜",
    "SOUTH_KOREA": r"\bsouth korean?\b|韩国",
}
_CHANNELS = {
    "HORMUZ": r"\bhormuz\b|霍尔木兹",
    "SUEZ": r"\bsuez canal\b|苏伊士运河",
    "RED_SEA": r"\bred sea\b|红海",
}
_BTC = r"(?:\b(?:btc|bitcoins?)\b|比特币|比特幣)"
_HACK = (
    r"\b(?:hack(?:ed|s|ing)?|stolen|theft|breach(?:ed)?|exploit(?:ed)?|stole|steals?)\b"
    r"|被盗|被窃|遭窃|失窃|遭盗|被黑|黑客攻击|遭入侵|盗走|窃取"
)
_PAUSE = (
    r"\b(?:suspend(?:ed|s)?|halt(?:ed|s)?|pause[sd]?|freezes?|frozen|stops?|stopped|blocks?|blocked)\b"
    r"|暂停|停止|冻结|中断|关闭|无法"
)
_RESTORE = r"\b(?:resume[sd]?|restore[sd]?|reopen(?:s|ed)?|back online|resolved)\b|恢复|重启|修复"
_WITHDRAWAL = r"(?:\bwithdrawals?\b|提现|提币)"
_PLATFORM_WIDE = rf"(?:\ball |platform-wide |全平台|所有|全部|全币种){_WITHDRAWAL}"
_OPERATIONS = r"\b(?:trading|settlement|platform|services?|network)\b(?! (?:volume|activity|fees))|交易(?!所|量)|结算|服务|网络"
_DISRUPTION = rf"{_PAUSE}|\b(?:outage|offline|disruption|failure)\b|宕机|故障|异常"
_CEASE = r"\b(?:cease[ -]?fire|truce)\b|停火|休战"
_PROPOSAL = r"\b(?:propos\w+|plans?|seeks?|talks|negotiat\w+|discuss\w*|calls? for|draft|urges?)\b|提议|提案|谈判|呼吁|草案|拟议|讨论"
_RETRACT = (
    r"\b(?:retract\w*|withdraws? (?:its |the )?(?:story|report|claim|proposal)|"
    r"(?:story|claim|proposal|report) (?:was |is )?withdrawn|kills? story)\b|撤回|撤稿|撤销报道"
)
_DENIAL = (
    r"\b(?:den(?:y|ies|ied|ial)|refut\w*|debunk\w*|false|fake|hoax|untrue|unfounded|never"
    r"|not|no (?:evidence|sign|theft|hack|breach|attack)|\w+n't)\b"
    r"|否认|辟谣|不实|造谣|假消息|并非|没有|未(?:曾)?(?:被|遭|发生|受|失窃|暂停|达成|签署|生效|发动|空袭|袭击|攻击|入侵|轰炸|宣战|开战)"
)


@dataclass(frozen=True)
class _Claim:
    topic: str
    subjects: list[str]
    action: str
    btc: bool = False
    status: str = "OCCURRED"


def _has(s, pattern):
    # ASCII boundaries let e.g. BTC提现 and 交易所Binance match, but not WBTC.
    return re.search(pattern, s, re.ASCII) is not None


def _names(s, aliases):
    positions = [(m.start(), name) for name, p in aliases.items() if (m := re.search(p, s, re.ASCII))]
    return [name for _, name in sorted(positions)]


def _venue_claim(s):
    venues = _names(s, _VENUES)
    if not venues and not _has(s, r"交易所|托管机构|\b(?:exchange|custodian)\b"):
        return None

    theft = _has(s, _HACK)
    # Do not infer theft from a pause, or BTC involvement from a price quote.
    btc = _has(
        s,
        rf"{_BTC}\s*(?:deposits and |充提)?{_WITHDRAWAL}|{_WITHDRAWAL}\s*(?:of |for |on )?{_BTC}",
    )
    platform = "|".join(_VENUES.values())
    broad = _has(
        s,
        rf"{_PLATFORM_WIDE}"
        rf"|(?:{_PAUSE}|{_RESTORE})\s*(?:its |temporarily )?{_WITHDRAWAL}(?! (?:for|of|on) [a-z]{{2,10}}\b)"
        rf"|(?:^|{platform}|交易所)\s*{_WITHDRAWAL}\s*(?:are |were |have been |服务)?(?:{_PAUSE}|{_RESTORE})",
    )
    if (btc or broad) and _has(s, rf"{_PAUSE}|{_RESTORE}") and not (theft and _has(s, _DENIAL)):
        if _has(s, _RESTORE):
            return _Claim("WITHDRAWAL", venues, "RESUME", btc, "RESOLVED")
        return _Claim("WITHDRAWAL", venues, "PAUSE", btc)
    if theft:
        btc = _has(
            s,
            rf"{_BTC}\s*(?:was |were |被)?(?:{_HACK})|(?:{_HACK})[ $\d,.万亿枚价值]{{0,24}}(?:in |of )?{_BTC}",
        )
        definite = _has(
            s,
            r"\b(?:hacked|stolen|breached|exploited|suffers?|suffered|hit by|confirms?|confirmed)\b"
            r"|被盗|被黑|失窃|遭窃|遭受|遭到|确认|证实",
        )
        return _Claim(
            "SECURITY", venues, "THEFT_OR_BREACH", btc, "OCCURRED" if definite else "REPORTED"
        )
    if _has(s, _WITHDRAWAL):
        # Unrelated token maintenance does not establish a platform incident.
        return None
    if _has(s, _OPERATIONS) or "HYPERLIQUID" in venues:
        if _has(s, _RESTORE):
            return _Claim("INFRASTRUCTURE", venues, "RESTORE", False, "RESOLVED")
        if _has(s, rf"{_DISRUPTION}|(?:{_OPERATIONS}|hyperliquid) (?:is )?down\b"):
            return _Claim("INFRASTRUCTURE", venues, "DISRUPTION")
    return None


def _geopolitical_claim(s):
    channels = _names(s, _CHANNELS)
    if channels:
        if _has(s, _RESTORE):
            return _Claim("SHIPPING", channels, "REOPEN", False, "RESOLVED")
        if _has(
            s,
            r"\b(?:closed|closes?|blocks?|blocked|blockades?|blockaded|shuts?|disrupted)\b|封锁|关闭|中断|受阻",
        ) and not _has(s, r"\bcloses? (?:higher|lower|up|down)\b"):
            return _Claim("SHIPPING", channels, "BLOCKED")
    parties = _names(s, _PARTIES)
    if _has(s, _CEASE):
        parties.sort()  # A ceasefire has no attack direction.
        if _has(
            s,
            r"\b(?:talks|negotiations|proposal)\b.{0,20}(?:collapse|fail|rejected|begin|end|start)"
            r"|\b(?:agrees?|agreed) to (?:hold )?(?:talks|negotiate|discuss)\b"
            r"|谈判(?:破裂|开始|结束)|拒绝.{0,6}提案|同意.{0,6}谈判",
        ):
            return _Claim("CEASEFIRE", parties, "NEGOTIATE", False, "PROPOSED")
        if _has(
            s,
            r"\b(?:broken|breaks? down|breaks? (?:the )?ceasefire|violat\w*|breach\w*|collaps\w*|ends?|ended|resumes? fighting)\b|破裂|违反|撕毁|重启战火|恢复交火|再度开战|重新开战",
        ):
            return _Claim("CEASEFIRE", parties, "BREAK", False, "BROKEN")
        effective = _has(
            s,
            r"\b(?:takes? effect|took effect|in effect|comes? into force|begins?|began|started)\b|生效|开始执行",
        )
        scheduled = _has(
            s, r"\b(?:will|set to|due to) (?:take effect|begin|come into force)\b|将.{0,12}生效"
        )
        if effective and not scheduled:
            return _Claim("CEASEFIRE", parties, "START", False, "EFFECTIVE")
        if _has(s, r"\b(?:sign(?:s|ed)?|agree(?:s|d)?|reach(?:es|ed)?)\b|达成|签署|同意"):
            return _Claim("CEASEFIRE", parties, "AGREE", False, "SIGNED")
        if scheduled or _has(s, _PROPOSAL):
            return _Claim("CEASEFIRE", parties, "NEGOTIATE", False, "PROPOSED")
        return _Claim("CEASEFIRE", parties, "CEASEFIRE", False, "REPORTED")
    armed = _has(
        s,
        r"\b(?:air[ -]?strikes?|military strikes?|missile attacks?|bombed|invad\w*|declares? war|"
        r"launch\w* (?:\w+ ){0,3}(?:strikes?|missiles?|attack|invasion|offensive)|strikes? (?:on|against))\b"
        r"|空袭|军事打击|轰炸|入侵|宣战|开战|军事行动|发射导弹|袭击|突袭|发动进攻",
    )
    if len(parties) >= 2 and _has(
        s, r"\b(?:attack(?:s|ed|ing)?|struck|strikes|bombs)\b|攻击|开火|攻打|突然打了|动武"
    ):
        armed = not _has(
            s,
            r"\b(?:verbal|cyber|labor|union|strikes? (?:a |an )?(?:deal|agreement))\b|言论|罢工|网络攻击",
        )
    if armed and len(parties) == 2:
        # The reporting party may be mentioned before the actual actor.
        if _directed(s, parties[1], parties[0]) and not _directed(s, *parties):
            parties.reverse()
    if armed or _has(s, r"\b(?:war breaks out|fighting erupts)\b|爆发战争|爆发冲突"):
        if _has(
            s,
            r"\b(?:escalat\w*|intensif\w*|expand\w*|widen\w*|new wave|another wave|second wave|further strikes|renewed strikes)\b|扩大|升级|新一轮|第二轮|再次空袭",
        ):
            return _Claim("MILITARY", parties, "ATTACK", False, "ESCALATED")
        return _Claim("MILITARY", parties, "ATTACK")
    return None


def _financial_claim(s, source):
    if source == "fed" or _has(s, r"\b(?:fed|federal reserve|fomc)\b|美联储"):
        if _has(s, r"\b(?:rates?|target range|fomc statement)\b|利率|加息|降息|议息声明"):
            for pattern, action in [
                (r"\b(?:cut|cuts|lowers?|lowered|reduc\w+)\b|降息|下调", "CUT"),
                (r"\b(?:rais\w+|hik\w+)\b|加息|上调", "HIKE"),
                (r"\b(?:holds?|keeps?|unchanged|steady|maintain\w+)\b|维持|不变", "HOLD"),
                (r"\b(?:issue[sd]?|releases?) (?:the )?fomc statement\b|发布议息声明", "STATEMENT"),
            ]:
                if _has(s, pattern):
                    return _Claim("FOMC", ["FED"], action)
    if not _has(s, _BTC):
        return None
    regulator = _names(s, {"SEC": r"\bsec\b|美国证监会", "CFTC": r"\bcftc\b"})
    if source == "sec" and not regulator:
        regulator = ["SEC"]
    if regulator:
        for pattern, action in [
            (r"\b(?:approv\w+|authoriz\w+|allows?)\b|批准|通过", "APPROVE"),
            (r"\b(?:reject\w*|bans?|banned|prohibit\w*|revok\w*)\b|驳回|拒绝|禁止|撤销", "RESTRICT"),
        ]:
            if _has(s, pattern) and _has(
                s,
                rf"{_BTC}\s*(?:(?:etfs?|fund|trading)\b|交易|基金)"
                rf"|(?:{pattern})\s*(?:spot |trading in |the use of )?{_BTC}",
            ):
                return _Claim("REGULATION", regulator, action, True)
    if _has(s, rf"{_BTC}\s*(?:network|blockchain|chain|网络|区块链)"):
        if _has(s, _RESTORE):
            return _Claim("INFRASTRUCTURE", ["BTC"], "RESTORE", True, "RESOLVED")
        if _has(s, rf"{_PAUSE}|\b(?:outage|offline|down|disruption)\b|宕机|故障"):
            return _Claim("INFRASTRUCTURE", ["BTC"], "DISRUPTION", True)
    institution = _names(
        s,
        {
            "BLACKROCK": r"\bblackrock\b|贝莱德",
            "STRATEGY": r"\b(?:microstrategy|strategy inc)\b|微策略",
        },
    )
    if institution:
        for verb, action in [
            (r"\b(?:buys?|bought|purchas\w+|acquir\w+)\b|买入|购入|增持", "ACQUIRE"),
            (r"\b(?:sells?|sold|divest\w*)\b|卖出|减持", "SELL"),
        ]:
            if _has(s, rf"(?:{verb})[ $\d,.万亿枚价值]{{0,24}}{_BTC}"):
                return _Claim("INSTITUTION", institution, action, True)
    return None


def _status(s, claim):
    if _has(
        s,
        r"\b(?:last year|last month|years? ago|previously|anniversary|retrospective|recap|looking back)\b|去年|上月|年前|回顾|复盘|曾(?:经)?(?:被|遭|失窃)|旧闻",
    ):
        return "HISTORICAL"
    if _has(
        s,
        r"\b(?:if|would|could|might|hypothetical|in case|scenario)\b|如果|假如|一旦|假设|若(?:是|被|遭)|万一|倘若",
    ):
        return "HYPOTHETICAL"
    if _has(
        s,
        r"\b(?:military (?:exercise|drill)s?|war games?|opinion|commentary|outlook|forecast\w*|predict\w*|(?<!as )expect\w*|likely to)\b"
        r"|军演|军事演习|预测|预计|(?<!符合)预期|评论|观点",
    ):
        return "COMMENTARY"
    if claim.topic == "OTHER":
        return "UNKNOWN"
    if claim.topic in _MILITARY and _has(
        s, r"\b(?:drills?|exercises?|simulat\w*|war game|analysis)\b|演习|演练|模拟|推演"
    ):
        return "COMMENTARY"
    if (
        claim.topic == "MILITARY"
        and claim.status != "ESCALATED"
        and _has(
            s,
            r"\b(?:condemns?|reacts? to|voices? concern|what we know|in response to|in the wake of|"
            r"after (?:usa?|u\.s\.|russian|israeli|iranian) (?:military )?strikes?|stock futures|risk appetite)\b"
            r"|谴责|各方反应|表示关切|最新汇总",
        )
        and not _has(s, _DENIAL + "|" + _RETRACT)
    ):
        return "COMMENTARY"
    if claim.topic == "FOMC" and _has(
        s,
        r"\b(?:discuss\w*|speculat\w*|weigh\w*|pencils? in|odds|bets?|debates?|signals?)\b|讨论|猜测|押注|暗示",
    ):
        return "COMMENTARY"
    if _has(s, _RETRACT):
        return "RETRACTED"
    uncertain = _has(
        s, r"\b(?:not (?:yet )?confirm\w*|no confirmation|hasn't confirmed)\b|尚未确认|未证实"
    )
    if not uncertain and _has(s, _DENIAL):
        return "DENIED"
    if uncertain or _has(
        s,
        r"\b(?:rumou?r(?:s|ed)?|alleged(?:ly)?|reportedly|unconfirmed|unverified|claims?|sources? says?"
        r"|reports? of|social media posts?|possible|suspect\w*)\b"
        r"|据称|网传|据传|传闻|传言|疑似|未经证实|消息人士|有人称|某账号称",
    ):
        return "REPORTED"
    if claim.topic in _MILITARY and _has(
        s,
        r"\b(?:considers?|mulls?|weighs?|threatens?|prepares? to|proposes?|proposal|proposed|draft|"
        r"plans? (?:a |an |for )?|may (?:launch|strike|attack|close|block|invade)|"
        r"to (?:launch|strike|attack|invade|close|block|sign|agree|reach))\b"
        r"|拟议|提议|提案|威胁|考虑|可能|或将|计划|打算|准备|将(?:对|向|发动|空袭|袭击|封锁|攻击|开战)",
    ):
        return "PROPOSED"
    if claim.status == "SIGNED" and _has(
        s,
        r"\b(?:will|plan to|plans to|set to|proposes? to) (?:sign|agree|reach)\b|将签署|拟签署|计划签署",
    ):
        return "PROPOSED"
    if (
        claim.status in _ACTUAL
        and claim.status != "SIGNED"
        and _has(
            s,
            r"\b(?:will|set to|due to begin|intends? to|plans? to|proposes? to)\b|即将|计划|将于|将要|将生效|将签署",
        )
    ):
        return "PROPOSED"
    if "?" in s:
        return "HYPOTHETICAL"
    return claim.status


def _scope(s, claim):
    if claim.btc:
        return "BTC"
    if claim.topic == "WITHDRAWAL" and _has(s, rf"{_PLATFORM_WIDE}|across the platform"):
        return "PLATFORM"
    return "UNSPECIFIED"


def _directed(s, actor, target):
    """Only link explicit actions. Never infer who attacked from entity order."""
    return _has(
        s,
        rf"(?:{_PARTIES[actor]})\.?\s*(?:military |forces? )?(?:has |had |denies? )?"
        r"(?:突然|已|刚刚|否认|未|并未)?(?:"
        r"attack(?:s|ed|ing)?|struck(?: military targets in)?|invades?|bombs?|空袭|攻击|袭击|轰炸|打了|"
        r"对(?=.{1,10}发动空袭)|"
        r"(?:launch(?:es|ed) (?:a )?)?(?:military |precision |air)?strikes?(?: on| against)?)"
        rf"\s*(?:{_PARTIES[target]})",
    )


def _group(s, claim, status, scope):
    """A grouping hint only. The caller must enforce time, identity and version checks."""
    if status in _LOCAL:
        return ""
    topic, names = claim.topic, claim.subjects
    if topic in {"SECURITY", "WITHDRAWAL", "INFRASTRUCTURE"} and len(names) == 1:
        key = f"{topic}:{names[0]}"
        if topic == "WITHDRAWAL":
            key += ":" + scope
        return key
    if topic == "CEASEFIRE" and len(names) == 2:
        return ":".join([topic, *names])
    if topic == "MILITARY" and len(names) == 2:
        if _directed(s, *names) and not _directed(s, *reversed(names)):
            return ":".join([topic, *names])
    return ""


def _route(status, claim, source, independent):
    if status in _LOCAL:
        return "LOCAL"
    if status in _UPDATES:
        return "URGENT"
    if status == "PROPOSED":
        return "NEXT"
    if (source in _WIRE or source in _OFFICIAL) and "HYPERLIQUID" in claim.subjects:
        return "URGENT"
    if status in _ACTUAL and (
        source in _OFFICIAL or independent or (source in _WIRE and claim.topic in _MILITARY)
    ):
        return "URGENT"
    return "NEXT"


def classify(text: str, source: str, *, independent: bool = False) -> dict:
    """Return one conservative candidate per headline. Ignore URLs and tags.

    'independent' is an upstream evidence decision, never inferred from the text.
    """
    if not isinstance(text, str) or not isinstance(source, str) or type(independent) is not bool:
        raise ValueError("INVALID_NEWS_CLASSIFIER_INPUT")
    source = source.strip().casefold()
    s = unicodedata.normalize("NFKC", text).replace("’", "'")
    s = re.sub(r"(?i)https?://\S+|www\.\S+|#\w+", " ", s)
    # Preserve the uppercase country code without treating the pronoun "us" as an actor.
    s = re.sub(r"\bUS\b", "USA", s, flags=re.ASCII)
    s = " ".join(s.casefold().split())
    claim = (
        _venue_claim(s)
        or _geopolitical_claim(s)
        or _financial_claim(s, source)
        or _Claim("OTHER", [], "UNKNOWN", False, "UNKNOWN")
    )
    status = _status(s, claim)
    scope = _scope(s, claim)
    source_score = 30 if source in _OFFICIAL else 20 if source in _WIRE else 0
    active = status not in _LOCAL
    scored = active and status != "PROPOSED"
    factors = {
        "source": source_score,
        "finance": 35 if scored and claim.topic in _FINANCE else 0,
        "military": 40 if scored and claim.topic in _MILITARY else 0,
        "btc": 15 if active and claim.btc else 0,
        "independent": 20 if active and independent else 0,
        "occurred": 15 if status in _ACTUAL else 0,
    }
    disposition = _route(status, claim, source, independent)
    key = _group(s, claim, status, scope)
    details = {}
    if key.startswith("MILITARY:"):
        details["actor"], details["target"] = claim.subjects
    if _has(s, r"\btrump (?:says|said|announced)\b|特朗普(?:称|宣布|表示)"):
        details["attributed_to"] = "TRUMP"
    return {
        **details,
        "topic": claim.topic,
        "subjects": claim.subjects,
        "action": claim.action,
        "scope": scope,
        "status": status,
        "score": sum(factors.values()),
        "factors": factors,
        "disposition": disposition,
        "reasons": [
            f"topic:{claim.topic}",
            f"action:{claim.action}",
            f"scope:{scope}",
            f"status:{status}",
            f"source:{'official' if source_score == 30 else 'wire' if source_score else 'other'}",
            *[f"{key}:{'yes' if value else 'no'}" for key, value in factors.items() if key != "source"],
            f"route:{disposition}",
        ],
        "event_key": key,
    }
