"""Stuck detection (design §5 rule 12): whether the model keeps making the same calls to the same
end. A pure reading of the log: the window is the latest run, so `resume()` starts it afresh.
Calls are compared by name and arguments (keys sorted), never by call id, which models make up
anew for every turn."""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from lite_agent.events import Event, RunStarted, ToolCallBlock
from lite_agent.projection import turns

SAME_RESULT = 4  # the same call with the same successful result, this many times in a row
SAME_ERROR = 3  # the same call failing the same way, this many times in a row
ALTERNATING = 6  # two calls taking turns, each with its same result, this many calls in a row

_SHOWN = 200  # how much of a call the nudge quotes

Rule = Literal["same_result", "same_error", "alternating"]


@dataclass(frozen=True)
class Hit:
    rule: Rule
    calls: tuple[str, ...]  # the repeated calls as `name {arguments}`, in the order first made
    count: int  # how many calls in a row the pattern covers

    @property
    def nudge(self) -> str:
        """What the model is told the first time (a `user_message` with origin `stuck`)."""
        shown = [c if len(c) <= _SHOWN else c[:_SHOWN] + "…" for c in self.calls]
        if self.rule == "alternating":
            what = (
                f"You have alternated between the same two calls ({shown[0]} and {shown[1]}) "
                f"{self.count} times in a row, with the same results each time."
            )
        else:
            ended = "failed the same way" if self.rule == "same_error" else "gave the same result"
            what = (
                f"You have made the same call ({shown[0]}) {self.count} times in a row and it "
                f"{ended} each time."
            )
        return (
            f"{what} Repeating it will not change anything: try a different approach, or stop "
            "and say what is blocking you."
        )


def signature(block: ToolCallBlock) -> str:
    """A call as compared here: its name and arguments, keys sorted; never its id."""
    if block.arguments is None:  # the JSON did not parse: compare what was sent
        return f"{block.name} {block.raw_arguments}"
    return f"{block.name} {json.dumps(block.arguments, sort_keys=True)}"


# One answered call: what was called, whether it failed, and what came back.
_Attempt = tuple[str, bool, str]


def _attempts(events: Sequence[Event]) -> list[_Attempt]:
    """The latest run's answered calls, in the order their results were written."""
    start = next((i for i in reversed(range(len(events))) if isinstance(events[i], RunStarted)), 0)
    return [
        (signature(a.calls[r.call_id]), r.is_error, r.content)
        for a in turns(events[start:])
        for r in a.results
    ]


def _streak(attempts: list[_Attempt], step: int) -> int:
    """How many attempts at the end repeat the one `step` places before them, plus `step`."""
    n = len(attempts)
    k = step
    while k < n and attempts[n - 1 - k] == attempts[n - 1 - k + step]:
        k += 1
    return k


def detect(events: Sequence[Event]) -> Hit | None:
    """The pattern the latest run's calls end in, if they end in one."""
    attempts = _attempts(events)
    if not attempts:
        return None
    last = attempts[-1]
    same = _streak(attempts, 1)
    if last[1] and same >= SAME_ERROR:
        return Hit("same_error", (last[0],), same)
    if not last[1] and same >= SAME_RESULT:
        return Hit("same_result", (last[0],), same)
    if len(attempts) >= 2 and attempts[-1] != attempts[-2]:
        pair = _streak(attempts, 2)
        if pair >= ALTERNATING:
            first, second = attempts[-pair], attempts[-pair + 1]
            return Hit("alternating", (first[0], second[0]), pair)
    return None
