"""Invalid calls (design §5 rule 13): calls refused for their arguments (`invalid_args`, never
executed). Two readings of the log: how many came in a row, and which turns of them a later,
correct turn has made safe to hide from the model."""

from collections.abc import Sequence

from lite_agent.events import Event, ModelTurn, OpaqueBlock, ToolResultEvent
from lite_agent.projection import compacted_to, elided, turns


def _invalid(r: ToolResultEvent) -> bool:
    return r.error_kind == "invalid_args" and not r.executed


def invalid_in_a_row(events: Sequence[Event]) -> int:
    """How many of the latest tool results were invalid calls, counting back to the first that
    was not: any other result, a valid call, resets the count."""
    count = 0
    for e in reversed(events):
        if isinstance(e, ToolResultEvent):
            if not _invalid(e):
                break
            count += 1
    return count


def corrected(events: Sequence[Event]) -> tuple[int, ...]:
    """The seqs to hide now: every earlier turn, not hidden yet, whose every call was invalid,
    with its results, provided the last turn's calls are all answered and none was invalid. A
    whole turn goes or stays, so each call keeps its result. A turn stays when a later one holds
    a thinking block: that block was made with the turn in its history and would no longer be
    accepted without it (design §4). Turns a compaction covers are already out of sight."""
    answered = turns(events)
    if not answered:
        return ()
    last = answered[-1]
    if not last.settled or any(_invalid(r) for r in last.results):
        return ()
    covered, hidden = compacted_to(events), elided(events)
    seqs: list[int] = []
    thinking_after = _thinks(last.turn)  # walking back: does a later turn hold one
    for a in reversed(answered[:-1]):
        seq = a.turn.seq
        mistaken = a.settled and all(_invalid(r) for r in a.results)
        if mistaken and not thinking_after and seq > covered and seq not in hidden:
            seqs += [seq, *(r.seq for r in a.results)]
        thinking_after = thinking_after or _thinks(a.turn)
    return tuple(sorted(seqs))


def _thinks(turn: ModelTurn) -> bool:
    return any(isinstance(b, OpaqueBlock) for b in turn.blocks)
