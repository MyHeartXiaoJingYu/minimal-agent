import argparse
import asyncio
import sqlite3
import sys
from datetime import date
from pathlib import Path

from .model import ChatModel, ModelConfig, ModelError
from .examples import default_registry, example_runtime, example_store
from .storage import SessionError, encode


def parser():
    cli = argparse.ArgumentParser(prog="minimal-agent", description="最小可用 Agent")
    cli.add_argument("--db", type=Path, default=Path(".agent/agent.sqlite3"))
    cli.add_argument("--env", type=Path, default=Path(".env"))
    cli.add_argument("--user", default="local")
    commands = cli.add_subparsers(dest="command", required=True)
    new = commands.add_parser("new", help="新建会话")
    new.add_argument("title")
    commands.add_parser("list", help="列出会话")
    session_commands = {
        "history": "查看对话历史",
        "trace": "查看工具调用和回执",
        "chat": "继续会话并进入交互模式",
        "ask": "在会话中发送一条消息",
    }
    for command, help_text in session_commands.items():
        cmd = commands.add_parser(command, help=help_text)
        cmd.add_argument("session")
        if command == "trace":
            cmd.add_argument("--turn")
        if command == "ask":
            cmd.add_argument("question")
        if command in ("chat", "ask"):
            cmd.add_argument("--weather", choices=("rain", "clear", "missing"), default="rain")
            cmd.add_argument("--today", type=date.fromisoformat)
            cmd.add_argument("--budget", type=int, default=18_000)
            cmd.add_argument("--recent-turns", type=int, default=2, choices=range(0, 11))
    return cli


async def chat(args, runtime):
    while True:
        try:
            line = input("你 > ").strip()
        except EOFError:
            break
        if line == "/exit":
            break
        if line:
            try:
                reply = await runtime.run(args.user, args.session, line)
                print(reply.text)
            except (ValueError, SessionError) as error:
                print(error, file=sys.stderr)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        store = example_store(args.db)
        if args.command == "new":
            print(store.new_session(args.user, args.title))
        elif args.command == "list":
            for session in store.sessions(args.user):
                print(f"{session['id']}  {session['title']}")
        elif args.command == "history":
            for message in store.user_history(args.user, args.session):
                print(f"{message['role']}: {message['content']}")
        elif args.command == "trace":
            for event in store.trace(args.user, args.session, args.turn):
                print(encode(event))
        else:
            with store.connect() as db:
                store.verify(db, args.user, args.session)
            config = ModelConfig.load(args.env)
            runtime = example_runtime(store, ChatModel(config), default_registry(args.weather, args.today),
                              budget=args.budget, recent_turns=args.recent_turns, secrets=(config.key,))
            if args.command == "ask":
                reply = asyncio.run(runtime.run(args.user, args.session, args.question))
                print(reply.text)
                return 1 if reply.reason == "model_error" else 0
            asyncio.run(chat(args, runtime))
    except (ModelError, SessionError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    except sqlite3.Error:
        print("本地会话数据库暂时不可用。", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
