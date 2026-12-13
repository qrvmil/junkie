"""Explicitly publish the three versioned system prompts. No user messages or documents."""
import argparse
import json
from langfuse import Langfuse
from .experiment import PROMPTS


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", action="store_true", required=True)
    parser.parse_args()
    client = Langfuse(tracing_enabled=False)
    versions = {name: client.create_prompt(name="junkie-" + name, type="text", prompt=text,
                                           labels=["kt4"]).version for name, text in PROMPTS.items()}
    print(json.dumps(versions))


if __name__ == "__main__":
    main()
