"""Which facts a Dream asks about together. Only numbers and their closeness come here, never a memory's text."""


def _closest(neighbors, changed):
    """Every similar pair with a changed fact in it once, the closest first."""
    return sorted(((score, left, right) for left, near in neighbors.items() for right, score in near.items()
                   if left < right and not changed.isdisjoint((left, right))),
                  key=lambda pair: (-pair[0], pair[1], pair[2]))


def _complete_link(left, right, neighbors, free, maximum):
    """The pair and the free facts closest to it that resemble every member, by number."""
    group = [left, right]
    for fact in sorted(free.intersection(neighbors[left], neighbors[right]),
                       key=lambda fact: (-neighbors[left][fact] - neighbors[right][fact], fact)):
        if len(group) >= maximum:
            break
        if all(member in neighbors[fact] for member in group):
            group.append(fact)
    return sorted(group)


def clusters(neighbors, changed, maximum):
    """Groups of similar facts of one partition with something new in them, and the new facts nothing resembles.

    A new fact whose neighbours all went into closer groups is in neither: it waits for the next plan.
    """
    free, groups = set(neighbors), []
    for score, left, right in _closest(neighbors, changed):
        if not free.issuperset((left, right)):
            continue
        group = _complete_link(left, right, neighbors, free, maximum)
        free.difference_update(group)
        groups.append((score, group))
    return groups, [fact for fact in sorted(changed) if not neighbors[fact]]


def plan(partitions, maximum):
    """The night's groups, those never asked about first, then those asked about longest ago, each the closest first."""
    found, reviewed = [], []
    for part in partitions:
        neighbors = {fact: {} for fact, _, _ in part["facts"]}
        for left, right, score in part["pairs"]:
            neighbors[left][right] = neighbors[right][left] = score
        changed = {fact for fact, new, _ in part["facts"] if new}
        tried = {fact: at or "" for fact, _, at in part["facts"]}
        groups, isolated = clusters(neighbors, changed, maximum)
        found += [(score, group, max(tried[fact] for fact in group)) for score, group in groups]
        # A page at its limit leaves pairs out, so there a fact without one is not known to be alone.
        if len(part["pairs"]) < 15000 and len(part["facts"]) < 1500:
            reviewed += isolated
    found.sort(key=lambda row: (-row[0], row[1]))
    found.sort(key=lambda row: row[2])
    return [group for _, group, _ in found], reviewed
