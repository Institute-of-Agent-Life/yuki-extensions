"""Whether the real `yuki-core` would parse an argument list.

`core_commands.json` beside this file is what `yuki-core command-tree` prints. ci/v4/yuki_cli_check.py compares
it with the pinned Host's own output, so a stand-in core that asks `problem` accepts no command the core lacks.
"""

import json
from pathlib import Path

TREE = json.loads(Path(__file__).with_name("core_commands.json").read_text(encoding="utf-8"))


def problem(argv, tree=TREE):
    """What the core's parser would refuse in `argv`, or None."""
    node, path, words, given = tree, "yuki-core", [], set()
    rest, literal = list(argv), False
    while rest:
        item = rest.pop(0)
        if literal or not item.startswith("-") or item == "-":
            if not literal and not words and "commands" in node:
                if item not in node["commands"]:
                    return f"{path}: no command {item!r}"
                if missing := _missing(node, given, words):
                    return f"{path}: {missing}"
                node, path, given = node["commands"][item], f"{path} {item}", set()
            else:
                words.append(item)
            continue
        if item == "--":
            literal = True
            continue
        name, attached, value = item.partition("=")
        option = node.get("options", {}).get(name)
        if option is None:
            return f"{path}: no option {name}"
        if name in given:
            return f"{path}: {name} is repeated"
        given.add(name)
        if not option.get("value"):
            if attached:
                return f"{path}: {name} takes no value"
            continue
        if not attached:
            if not rest or rest[0].startswith("-"):
                return f"{path}: {name} needs a value"
            value = rest.pop(0)
        if value not in option.get("choices", [value]):
            return f"{path}: {name} does not take {value!r}"
    if "commands" in node:
        return f"{path}: a command is required"
    if missing := _missing(node, given, words):
        return f"{path}: {missing}"
    arguments = node.get("arguments", [])
    if len(words) > len(arguments):
        return f"{path}: unexpected {words[len(arguments)]!r}"
    for argument, word in zip(arguments, words, strict=False):
        if word not in argument.get("choices", [word]):
            return f"{path}: {argument['name']} does not take {word!r}"
    return None


def _missing(node, given, words):
    options = [name for name, option in node.get("options", {}).items() if option.get("required") and name not in given]
    arguments = [item["name"] for item in node.get("arguments", [])[len(words) :] if item.get("required")]
    return f"missing {', '.join(options + arguments)}" if options or arguments else None
