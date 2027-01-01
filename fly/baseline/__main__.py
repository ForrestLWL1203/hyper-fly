"""Run the fixed synthetic suite. Neither a provider nor an account is opened."""

from argparse import ArgumentParser
from hashlib import sha256
import json
from pathlib import Path

from fly.decision.prompt import tokenizer
from .examples import examples
from .report import Meter, compare


def main(argv=None):
    cli = ArgumentParser(description="BTC 模拟交易的离线合成对照", allow_abbrev=False)
    cli.add_argument("--json", action="store_true", help="输出完整 JSON 到标准输出")
    cli.add_argument("--waves", action="store_true", help="增加 C 波浪辅助、D 动态管理和对应的合成测试")
    cli.add_argument("--tokenizer", type=Path, help="本地 tokenizer.json，需已安装 tokenizers")
    cli.add_argument("--usd-per-million", nargs=2, metavar=("INPUT", "OUTPUT"),
                     help="每百万输入、输出文本 Token 的假设美元单价，须同时指定分词器")
    args = cli.parse_args(argv)
    if args.usd_per_million and not args.tokenizer:
        cli.error("计价需要本地分词器")
    meter = None
    if args.tokenizer:
        try:
            meter = Meter(tokenizer(args.tokenizer), sha256(args.tokenizer.read_bytes()).hexdigest(),
                          args.usd_per_million)
        except (ImportError, OSError, ValueError) as exc:
            cli.error(str(exc))
    results = {name: compare(tape, factory=factory, model_id="synthetic.1/" + name, meter=meter,
                             waves=args.waves) for name, tape, factory in examples(waves=args.waves)}
    if args.json:
        print(json.dumps(results, sort_keys=True, ensure_ascii=False, indent=2))
        return
    print("独立合成窗口 · 固定模型桩 · 零付费调用 · 各窗口不拼接")
    print("窗口\t组别\t请求\t授权\t触发\t首成\t已平\t净收益%\t最大回撤%\tPF\t输入字节\t文本Token"
          + ("\t波浪可用\t实际引用" if args.waves else ""))
    for name, result in results.items():
        for group, trial in result["groups"].items():
            a, e, c = trial["account"], trial["entries"], trial["cost"]
            measured = (c["input_text_tokens"] + c["returned_text_tokens"]
                        if meter and not c["pending_or_interrupted"] else None)
            values = (name, group, c["requests"], e["authorized"], e["triggered"], e["filled"],
                      a["closed"], a["return_pct"], a["max_drawdown_pct"], a["pf"],
                      c["input_bytes"], measured)
            if args.waves:
                values += (trial["wave"]["available"], trial["wave"]["referenced"])
            print("\t".join("—" if x is None else str(x) for x in values))
    if not meter:
        print("未指定本地分词器，文本 Token 未测。输入字节只表示文本长度。")


if __name__ == "__main__":
    main()
