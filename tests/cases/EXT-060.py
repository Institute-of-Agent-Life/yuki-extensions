import sys


def prepare(root, output):
    if not __debug__:
        raise RuntimeError("assertions required")
    sys.path[:0] = [str(root / "ci/v4"), str(root / "plugins/memory-maintenance/python"),
                    str(root / "tests/peers")]
    from case_kit import held_slot
    from maintenance_workflow import exercise
    slot = held_slot(root, "EXT-060")
    result = exercise("EXT-060")
    result.update(slot=slot, card_status="BLOCKED")
    return "retired-queue-check.json", result


def run(root, output):
    name, result = prepare(root, output)
    from maintenance_workflow import accept
    return name, accept(root, output, result)
