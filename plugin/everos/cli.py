"""检索 EverOS 记忆、按需抽取指定会话（纯标准库，配置与 MCP 共用）。"""
from __future__ import annotations

import argparse
import math
import sys


def _query(value: str) -> str:
    value = value.strip()
    if not value or len(value) > 500:
        raise argparse.ArgumentTypeError("检索问题须为 1–500 字")
    return value


def _top_k(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("top-k 须为 -1 或 1–100 的整数") from None
    if number != -1 and not 1 <= number <= 100:
        raise argparse.ArgumentTypeError("top-k 须为 -1 或 1–100 的整数")
    return number


def _timeout(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("timeout 须为正有限秒数") from None
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("timeout 须为正有限秒数")
    return seconds


def _reason(value: str) -> str:
    value = value.strip()
    if not value or len(value) > 500:
        raise argparse.ArgumentTypeError("flush reason 须为 1–500 字，说明本次抽取的必要性")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="everos", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    search = commands.add_parser("search", help="按问题检索长期记忆")
    search.add_argument("query", type=_query, help="检索问题；含空格时用引号包住（最多 500 字）")
    search.add_argument("--kind", choices=("all", "episodes", "practices"), default="all",
                        help="事件、做法或两者（默认 all）")
    search.add_argument("--top-k", type=_top_k, default=5, metavar="N",
                        help="每类记忆的召回上限：1–100；-1 由服务端决定（默认 5）")
    search.add_argument("--method", choices=("hybrid", "agentic", "context"), default="hybrid",
                        help="检索方法（默认 hybrid；agentic 与 context 默认总预算 180 秒，含回退；"
                             "context 调用 Cloud Context Retrieval，做法记忆直接路由 agentic）")
    search.add_argument("--timeout", type=_timeout, metavar="SECONDS",
                        help="本次检索总预算（秒，含回退），优先于 EVEROS_AGENTIC_TIMEOUT 配置")
    search.add_argument("--context", default="", help="当前任务的新线索（最多500字）")
    search.add_argument("--session-id", default="", help="可选的会话覆盖标识")
    read = commands.add_parser("open", help="按em_标识分段读取本机检索快照正文")
    read.add_argument("memory_id")
    read.add_argument("--offset", type=int, default=0)
    read.add_argument("--limit", type=int, default=4000)
    flush = commands.add_parser("flush", help="由agent判断必要后，显式抽取一个已写入会话")
    target = flush.add_mutually_exclusive_group(required=True)
    target.add_argument("--session-id", default="", help="写入回执中的EverOS会话ID")
    target.add_argument("--conversation-id", default="", help="hook中的原生会话ID，须已有本机采集账本")
    flush.add_argument("--reason", required=True, type=_reason, help="交接、完成、转题等本次抽取理由")
    flush.add_argument("--api-version", choices=("v1", "v2"), help="目标API版本，省略时按配置或账本")
    flush.add_argument("--kind", choices=("episodes", "practices"), default="episodes",
                       help="v1做法使用practices；conversation-id只支持episodes")
    limits = commands.add_parser("quota", help="查看本机硬配额熔断或在充值后允许单次恢复探测")
    actions = limits.add_subparsers(dest="quota_action", required=True)
    actions.add_parser("status", help="只读查看当前凭据的MCU及检索熔断状态")
    retry = actions.add_parser("retry", help="额度恢复后，允许下一次相关请求单次探测；不发送网络请求")
    retry.add_argument("--resource", choices=("mcu", "retrieval"), required=True)
    args = parser.parse_args(argv)
    if args.command == "flush" and args.conversation_id and args.kind != "episodes":
        parser.error("--conversation-id only supports --kind episodes")

    # Help and argument validation work without credentials or API access.
    import core

    try:
        if not core.ready():
            raise RuntimeError("未配置：设置 EVEROS_USER_ID 与 EVEROS_API_KEY，"
                               "或写入 $EVEROS_HOME/config.env（默认 ~/.everos/config.env）")
        if args.command == "quota":
            import json
            import quota
            if args.quota_action == "retry":
                changed = quota.Gate(core.STATE, core.cfg(), args.resource).retry()
                print("已允许下一次请求验证额度恢复。" if changed else "当前没有对应的本机配额熔断。")
            else:
                cfg = core.cfg()
                statuses = [quota.Gate(core.STATE, cfg, resource).status()
                            for resource in quota.RESOURCES]
                if statuses:
                    statuses[0] = {
                        **statuses[0],
                        "write_mode": core.write_mode(cfg),
                        "daily_budget": quota.DailyBudget(core.STATE, cfg).status(),
                    }
                print(json.dumps(statuses, ensure_ascii=False, indent=2))
            return 0
        if args.command == "open":
            import recall
            print(recall.open_memory(args.memory_id, args.offset, args.limit))
            return 0
        if args.command == "flush":
            core.ensure_writable()
            print(core.flush_memory(args.reason, session_id=args.session_id,
                                    conversation_id=args.conversation_id,
                                    api_version=args.api_version, kind=args.kind))
            return 0
        if len(args.context) > 500:
            raise ValueError("context 最多500字")
        options = {"method": args.method, "strict": True}
        if args.context:
            options["context"] = args.context
        if args.session_id:
            options["session_id"] = args.session_id
        if args.timeout is not None:
            options["budget"] = args.timeout
        text = core.search_text(args.query, args.top_k, args.kind, **options)
        print(text or "（没有相关记忆）")
    except KeyboardInterrupt:
        print("EverOS 操作已取消", file=sys.stderr)
        return 130
    except Exception as error:
        print(f"EverOS 调用失败：{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
