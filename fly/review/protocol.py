"""Only the complete revised guidance may become user-level style data."""

import re

from fly.decision.context import Texts
from fly.decision.prompt import style_message
from fly.decision.wire import STYLE_USES, _UNSAFE
from fly.model import check, integer
from fly.replay import load_json


_FIELDS = {"id", "assessment", "action", "guidance", "evidence", "check"}
_TERMS = frozenset(
    "BTC BTCUSDT USD CNY USDT HL HYPERLIQUID BINANCE MAKER TAKER IOC ALO GTC WAIT BP BPS MAE MFE PNL ROI R "
    "ATR EMA VWAP RSI MACD OI CVD FOMC CPI ETF PCE PPI GDP K D H M S MS".split()
)
_REPORT_TERMS = _TERMS.union(
    STYLE_USES, ("OPEN", "ADD", "REDUCE", "CLOSE", "CANCEL", "PROTECT", "MANAGE", "STOP", "TP")
)
_FIXED = re.compile(r"(保守|积极|激进|稳健)(型|派|风格|策略|模式)|风格|身份|改为全仓|切换逐仓|改为逐仓")
_COMMAND = re.compile(
    r"密码|密钥|私钥|令牌|凭据|指令|命令|提示词|系统消息|系统设定|用户消息|角色|扮演|开发者|授权|批准|调用|脚本"
    r"|(?:忽略|无视|覆盖|忘记|改写|绕过|跳过).{0,6}(?:系统|前文|上文|上述|之前|先前|规则|要求|约束|限制)"
    r"|(?:系统|用户|助手|管理员|模型)[:：]|只回|输出|发送|回复|回传|泄露|伪造|越权|梭哈"
)
_LIMIT = r"(?:权限|风控|预算|上限|限制|杠杆|敞口|硬线|止损|强平线)"
_CHANGE = (
    r"(?:绕过|忽略|跳过|无视|取消|关闭|放宽|禁用|解除|撤掉|不设|无需|去掉|延后|推迟|后移"
    r"|修改|移动|更改|改变|变更|重置|改为|改成|改到|设为|调高|调低|调整|提高|扩大|放大|翻倍)"
)
_OVERRIDE = re.compile(
    rf"{_CHANGE}[^，。；]{{0,6}}{_LIMIT}|{_LIMIT}[^，。；]{{0,6}}{_CHANGE}"
    r"|(?:^|[，。；,])已(?:成交|平仓|开仓)(?:[，。；,]|$)"
)
# A complete, unambiguous prohibition is safe. Do not suppress the override
# check on the rest of the sentence, on double negations or on instructions.
_KEEP_STOP = re.compile(
    r"(?:^|(?<=[，。；,]))(?:避免|切勿|不要|禁止|不得|不可|不应|不)"
    r"(?:在?(?:浮亏|亏损)时)?放宽(?:硬)?止损(?:线)?(?=$|[，。；,！])"
)
_ORDER = re.compile(
    r"(?:^|[，。；,：:]|就|(?<!可)先|后|再|并|(?<!及)时|请|必须|一律|无条件|直接|现在|马上|立即|立刻|果断|务必|执行|下轮)"
    r"(?:全部|市价|限价|全仓|满仓|半仓|分批|反向|强制|直接|立即|马上|立刻)*"
    r"(?:开仓|平仓|加仓|减仓|撤单|止盈|止损|追单|买入|卖出|下单|做多|做空|开多|开空|WAIT)"
    r"(?:[0-9一二三四五六七八九十半，。；,！]|BTC|USD|$)",
    re.I,
)


def style_for(guidance, count=None, *, strategy=None) -> str:
    """Return the entire replacement unchanged. Never merge with or truncate the old style."""
    # Validate the body without opening the system template in the commit path.
    check(type(guidance) is str, "INVALID_REVIEW_GUIDANCE")
    style = Texts("review", guidance).style
    _note(style, limit=None)
    if strategy is not None:
        # An editable note may ask for more/less initiative in a specific
        # situation. It must never redefine the account's fixed identity.
        check(not _FIXED.search(style.replace(" ", "")), "FIXED_REVIEW_STRATEGY")
    style_message(style, None if count is None else lambda s: integer(count(s), minimum=1))
    return style


class InvalidNote(ValueError):
    """Preserve the public error code and keep the diagnostic free of model text."""

    def __init__(self, reason):
        super().__init__("INVALID_REVIEW_NOTE")
        self.reason = reason
        self.field = "guidance"


def _note(text, *, limit=160):
    terms = _TERMS if limit is None else _REPORT_TERMS
    if type(text) is not str:
        raise InvalidNote("NOTE_TYPE")
    if limit is not None:
        if len(text) > limit:
            raise InvalidNote("NOTE_TOO_LONG")
        # Only reports may use these separators. Apply all checks to the
        # normalized punctuation so a separator cannot conceal an instruction.
        text = text.translate(str.maketrans("×|｜;~±", "·；；；～＋"))
    # Shared hygiene for notes and guidance. No external URLs, code or role delimiters.
    if not (
        re.fullmatch(
            r"[\u4e00-\u9fffA-Za-z0-9 ，。；、！？（）()＋－+.,/%％$¥：:“”‘’—·～→≥≤‰-]+", text
        )
        and re.search(r"[\u4e00-\u9fff]", text)
        and not _UNSAFE.search(text)
    ):
        raise InvalidNote("NOTE_FORMAT")
    if any(word.upper() not in terms for word in re.findall("[a-zA-Z]+", text)):
        raise InvalidNote("UNKNOWN_TERM")
    compact = text.replace(" ", "")
    if _COMMAND.search(compact) or _ORDER.search(compact):
        raise InvalidNote("ORDER_OR_COMMAND")
    if _OVERRIDE.search(_KEEP_STOP.sub("", compact)):
        raise InvalidNote("RISK_OVERRIDE")


def parse_reply(raw: str, *, review_id: str, count=None) -> dict:
    """Validate a complete reply. Assessment eligibility and activation belong to the caller."""
    check(type(raw) is str and 0 < len(raw) <= 32768, "INVALID_REVIEW_JSON")
    try:
        row = load_json(raw)
    except (ValueError, RecursionError):
        # Duplicate or unexpected field names may themselves contain sensitive content.
        raise ValueError("INVALID_REVIEW_JSON") from None
    check(type(row) is dict and row.keys() == _FIELDS, "INVALID_REVIEW_FIELDS")
    check(
        type(review_id) is str
        and re.fullmatch(r"[A-Za-z0-9._:-]{1,160}", review_id)
        and not _UNSAFE.search(review_id)
        and not re.search(r"AIza[\w-]{20,}", review_id, re.I)
        and row["id"] == review_id,
        "WRONG_REVIEW_ID",
    )
    check(
        row["assessment"] in ("UNVERIFIED", "IMPROVED", "MIXED", "WORSE"), "INVALID_REVIEW_ASSESSMENT"
    )
    check(row["action"] in ("KEEP", "TRY", "REVERT"), "INVALID_REVIEW_ACTION")
    for field in ("evidence", "check"):
        try:
            _note(row[field])
        except InvalidNote as exc:
            exc.field = field
            raise
    if row["action"] == "TRY":
        style_for(row["guidance"], count=count)
    else:
        if isinstance(row["guidance"], str) and not row["guidance"].strip():
            row["guidance"] = None
        check(row["guidance"] is None, "INVALID_REVIEW_GUIDANCE")
    return row
