# SPDX-License-Identifier: FSL-1.1-ALv2
"""Which Infisical folders hand a consumer a rotated value: the rotated location's own folder, every folder holding a
`${...}` reference to it (transitively), and every folder importing one of those,
transitively. Each of them is read by someone, so cutover needs a registry consumer or a Secret Sync for each.
"""

from collections import defaultdict

from .interfaces import Topology
from .model import Location

Folder = tuple[str, str]


def dependents_of(topology: Topology, rotated: set[Location]) -> set[Location]:
    return set().union(*(topology.reference_dependents(loc) for loc in sorted(rotated)))


def receiving_folders(
    dependents: set[Location], rotated: set[Location], edges: dict[Folder, list]
) -> set[Folder]:
    importers: dict[Folder, set[Folder]] = defaultdict(set)
    for importer, targets in edges.items():
        for target in targets:
            importers[tuple(target)].add(tuple(importer))
    seen = {(loc.env, loc.path) for loc in dependents | rotated}
    queue = sorted(seen)
    while queue:
        for importer in importers[queue.pop()]:
            if importer not in seen:
                seen.add(importer)
                queue.append(importer)
    return seen


def live_receiving_folders(topology: Topology, rotated: set[Location]) -> set[Folder]:
    return receiving_folders(
        dependents_of(topology, rotated), rotated, topology.import_edges()
    )
