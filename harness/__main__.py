"""Single foreground turn. No network listener, no automatic retries."""
import argparse
import asyncio
import os
import sys

from . import TurnError, run_turn
from .muse_model import muse_model
from .openai_model import openai_model


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", required=True, choices=("openai", "muse"))
    parser.add_argument("--model", required=True)
    parser.add_argument("--allow-metered", action="store_true")
    parser.add_argument("--allow-add", action="store_true")
    args = parser.parse_args()
    if not args.allow_metered:
        raise TurnError("metered_disabled")
    if os.environ.get("OPENAI_LOG"):
        raise TurnError("disable_sdk_logging")
    if os.environ.get("OPENAI_CUSTOM_HEADERS"):
        raise TurnError("disable_custom_headers")
    if args.provider == "muse":
        provider = muse_model(args.model, os.environ.get("MODEL_API_KEY", ""))
    else:
        provider = openai_model(args.model, os.environ.get("OPENAI_API_KEY", ""))
    try:
        prompt = sys.stdin.buffer.read(16385).decode()
    except UnicodeDecodeError:
        raise TurnError("invalid_turn") from None
    allowed = {"add_integers"} if args.allow_add else set()
    print(asyncio.run(run_turn(provider, prompt, allowed=allowed)))


if __name__ == "__main__":
    try:
        main()
    except TurnError as exc:
        raise SystemExit(str(exc)) from None
    except KeyboardInterrupt:
        raise SystemExit(130)
