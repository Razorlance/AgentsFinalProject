import argparse
import os
from pathlib import Path

from .domain import Shop, init_db
from .ollama_client import Ollama
from .retrieval import Retriever
from .session import Session


def main():
    parser = argparse.ArgumentParser(prog="pizza-knowledge")
    modes = parser.add_subparsers(dest="mode", required=True)
    for mode in ("init-db", "chat", "web", "smoke"):
        sub = modes.add_parser(mode)
        sub.add_argument("--db", type=Path, default=Path("var/shop.db"))
        if mode == "init-db":
            sub.add_argument("--seed", type=Path, default=Path("shop.sql"))
            continue
        sub.add_argument("--model", default=os.getenv("OLLAMA_MODEL", "qwen3:4b"))
        sub.add_argument("--docs", type=Path, default=Path("."))
        sub.add_argument("--traces", type=Path, default=Path("var/traces"))
        if mode == "chat":
            sub.add_argument("--theme", choices=("plain", "pizza"), default="plain")
        if mode == "web":
            sub.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    if args.mode == "init-db":
        try:
            init_db(args.db, args.seed)
        except (OSError, ValueError) as error:
            parser.exit(1, f"Не удалось создать БД: {error}\n")
        print(f"БД создана: {args.db}")
        return
    if not args.db.is_file():
        parser.exit(1, "БД не найдена. Сначала запустите init-db.\n")
    service = Shop(args.db)
    client = Ollama(args.model)
    retriever = Retriever(args.docs / name for name in ("rules.md", "courses.md"))
    if args.mode == "web":
        import uvicorn

        from .web import create_app

        app = create_app(service, client, retriever, args.traces)
        app.state.docs_dir = args.docs.resolve()
        uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)
        return
    session = Session(service, client, retriever, args.traces)
    if args.mode == "smoke":
        import json

        try:
            print(json.dumps(client.metadata(), ensure_ascii=False))
        except (OSError, ValueError) as error:
            parser.exit(1, f"Ollama: {error}\n")
        session.identify("boris.kovalev@example.com")
        results = [session.chat("Какой статус заказа A-102?"),
                   session.chat("Кто преподаёт курс Docker и Kubernetes и сколько часов в неделю он занимает?")]
        for result in results:
            print(json.dumps(result, ensure_ascii=False))
        trace_rows = [json.loads(line) for result in results for line in
                      (args.traces / f"{result['run_id']}.jsonl").read_text().splitlines()]
        if (results[0]["status"] != "order_found" or results[1]["status"] != "answered" or
                "Глеб Романов" not in results[1]["text"] or not results[1]["sources"] or
                not any(row.get("step", 0) >= 2 for row in trace_rows if row["event"] == "model") or
                not all(isinstance(row.get("input_tokens"), int) and isinstance(row.get("output_tokens"), int)
                        for row in trace_rows if row["event"] == "model")):
            parser.exit(1, "Проверка tool calling, продолжения или метрик не пройдена.\n")
        return
    print("Пицца знаний | Касса онлайн-курсов" if args.theme == "pizza" else "Поддержка магазина онлайн-курсов")
    print("Команды: /email <адрес>, /confirm <чек>, /reject <чек>, /quit")
    while True:
        try:
            line = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        command, _, value = line.partition(" ")
        if command == "/quit":
            return
        if command == "/email":
            result = session.identify(value)
        elif command in {"/confirm", "/reject"}:
            result = session.decide(value.strip(), command[1:])
        else:
            result = session.chat(line)
        print(result["text"])
        if pending := result.get("pending"):
            print(f"Чек {pending['order_id']}: /confirm {pending['id']} или /reject {pending['id']}")
        if result["sources"]:
            print("Источники:", ", ".join(source["id"] for source in result["sources"]))


if __name__ == "__main__":
    main()
