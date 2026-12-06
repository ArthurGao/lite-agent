"""Stuck detection (design §5 rule 12): a pure reading of the log that tells when the model keeps
making the same call to the same end, and the loop's answer to it — one nudge, then the run ends
with `stop="stuck"`. Off unless the agent asks for it."""

from collections.abc import Mapping, Sequence
from typing import Any

from lite_model.testing import AsyncFakeModel

from lite_agent.events import (
    Event,
    ModelTurn,
    RunFinished,
    RunStarted,
    ToolCallBlock,
    ToolResultEvent,
    UserMessage,
    provenance_data,
)
from lite_agent.stuck import Hit, detect
from tests.helpers import T0, WHO, Recording, agent, call, events_of, kinds, say

LOOKUP_17 = {"id": 17}


class Log:
    """Builds a session's events by hand: a run, then turns of calls and their results."""

    def __init__(self) -> None:
        self.events: list[Event] = []
        self.n = 0
        self.run()

    def envelope(self) -> dict[str, Any]:
        self.n += 1
        return {"session_id": "s", "seq": self.n, "time": T0, "run_id": "r"}

    def run(self) -> "Log":
        self.events.append(RunStarted(**self.envelope(), role="agent", system="", tools=()))
        self.events.append(UserMessage(**self.envelope(), text="Find order 17."))
        return self

    def turn(
        self, *calls: tuple[str, str, Mapping[str, Any]], results: Sequence[tuple[str, bool]]
    ) -> "Log":
        """`results`: per call, its content and whether it is an error."""
        blocks = tuple(ToolCallBlock(id=i, name=n, arguments=dict(a)) for i, n, a in calls)
        self.events.append(
            ModelTurn(
                **self.envelope(),
                blocks=blocks,
                stop="tool_calls",
                role="agent",
                provenance=provenance_data(WHO),
                usage={},
            )
        )
        for (call_id, _, _), (content, error) in zip(calls, results, strict=True):
            self.events.append(
                ToolResultEvent(
                    **self.envelope(),
                    call_id=call_id,
                    content=content,
                    is_error=error,
                    error_kind="exception" if error else None,
                    executed=True,
                    original_chars=len(content),
                )
            )
        return self

    def same(self, times: int, args: Mapping[str, Any], content: str, *, error: bool) -> "Log":
        for _ in range(times):
            self.turn((f"c{self.n}", "lookup", args), results=[(content, error)])
        return self


# --- the pure rule ---


def test_the_same_call_failing_the_same_way_three_times_is_a_hit_whatever_the_call_ids() -> None:
    log = Log().same(3, LOOKUP_17, "no order 17", error=True)
    ids = [
        b.id
        for e in log.events
        if isinstance(e, ModelTurn)
        for b in e.blocks
        if isinstance(b, ToolCallBlock)
    ]
    assert len(set(ids)) == 3  # three different call ids

    hit = detect(log.events)

    assert hit is not None
    assert (hit.rule, hit.count) == ("same_error", 3)
    assert hit.calls == ('lookup {"id": 17}',)


def test_two_failures_are_not_yet_a_hit() -> None:
    assert detect(Log().same(2, LOOKUP_17, "no order 17", error=True).events) is None


def test_the_order_of_argument_keys_does_not_matter() -> None:
    log = Log()
    log.turn(("a", "lookup", {"id": 17, "shop": "x"}), results=[("no order 17", True)])
    log.turn(("b", "lookup", {"shop": "x", "id": 17}), results=[("no order 17", True)])
    log.turn(("c", "lookup", {"id": 17, "shop": "x"}), results=[("no order 17", True)])
    hit = detect(log.events)
    assert hit is not None and hit.rule == "same_error"


def test_a_different_error_breaks_the_streak() -> None:
    log = Log().same(2, LOOKUP_17, "no order 17", error=True)
    log.same(1, LOOKUP_17, "timeout", error=True)
    assert detect(log.events) is None


def test_the_same_successful_result_needs_four() -> None:
    assert detect(Log().same(3, LOOKUP_17, "pending", error=False).events) is None
    hit = detect(Log().same(4, LOOKUP_17, "pending", error=False).events)
    assert hit is not None and (hit.rule, hit.count) == ("same_result", 4)


def test_two_calls_alternating_six_times_is_a_hit() -> None:
    log = Log()
    for i in range(6):
        name = "open" if i % 2 == 0 else "close"
        log.turn((f"c{i}", name, {"door": 1}), results=[("ok", False)])
    hit = detect(log.events)
    assert hit is not None
    assert (hit.rule, hit.count, hit.calls) == (
        "alternating",
        6,
        ('open {"door": 1}', 'close {"door": 1}'),
    )


def test_five_alternations_are_not_yet_a_hit() -> None:
    log = Log()
    for i in range(5):
        log.turn((f"c{i}", "open" if i % 2 == 0 else "close", {}), results=[("ok", False)])
    assert detect(log.events) is None


def test_the_window_starts_at_the_latest_run() -> None:
    log = Log().same(3, LOOKUP_17, "no order 17", error=True)
    assert detect(log.events) is not None
    log.run()  # a resume
    assert detect(log.events) is None
    log.same(2, LOOKUP_17, "no order 17", error=True)
    assert detect(log.events) is None


def test_hit_says_what_was_repeated() -> None:
    hit = Hit("same_error", ('lookup {"id": 17}',), 3)
    assert "lookup" in hit.nudge and "3" in hit.nudge


# --- the loop ---


def stuck_agent(enabled: bool, times: int = 5, after: Sequence[Any] = ()) -> tuple[Any, Recording]:
    tools = Recording()
    turns = [call((f"call_{i}", "lookup", LOOKUP_17)) for i in range(times)]
    model = AsyncFakeModel(agent=[*turns, *after])
    a = agent(model, tools.tool("lookup", LookupError("no order 17")), stuck=enabled)
    return a, tools


async def test_a_stuck_run_is_nudged_once_then_ends_as_stuck() -> None:
    a, tools = stuck_agent(True)

    result = await a.run("Find order 17.")

    assert (result.outcome, result.stop) == ("failed", "stuck")
    events = await events_of(a, "id1")
    nudges = [e for e in events if isinstance(e, UserMessage) and e.origin == "stuck"]
    assert len(nudges) == 1
    assert "lookup" in nudges[0].text
    assert len(tools.ran) == 4  # three failures, the nudge, one more: stuck
    assert kinds(events)[-4:] == ["model_turn", "tool_started", "tool_result", "run_finished"]
    # the nudge follows the third result and is what the model is shown next
    third = [e for e in events if isinstance(e, ToolResultEvent)][2]
    assert events[events.index(third) + 1] is nudges[0]
    assert a.model.turn_calls[3].messages[-1].content == nudges[0].text
    finished = events[-1]
    assert isinstance(finished, RunFinished) and finished.stop == "stuck"
    assert (nudges[0].v, finished.v) == (3, 3)  # written with the version that has them


async def test_after_resume_a_stuck_session_is_not_stuck_at_once() -> None:
    a, _ = stuck_agent(True, times=4, after=[say("I could not find order 17.")])
    stuck = await a.run("Find order 17.")
    assert stuck.stop == "stuck"

    result = await a.resume(stuck.session_id)

    assert (result.outcome, result.stop) == ("completed", "end_turn")
    assert result.text == "I could not find order 17."
    events = await events_of(a, "id1")
    run = max(i for i, e in enumerate(events) if isinstance(e, RunStarted))
    assert not any(isinstance(e, UserMessage) and e.origin == "stuck" for e in events[run:])


async def test_without_the_option_there_is_no_nudge() -> None:
    a, tools = stuck_agent(False, after=[say("Giving up.")])

    result = await a.run("Find order 17.")

    assert (result.outcome, result.stop) == ("completed", "end_turn")
    events = await events_of(a, "id1")
    assert [e.origin for e in events if isinstance(e, UserMessage)] == ["task"]
    assert len(tools.ran) == 5


# --- the vocabulary (V=3) ---


def test_the_v3_values_are_written_with_v3_and_refused_under_an_older_version() -> None:
    import pytest
    from pydantic import ValidationError

    from lite_agent.events import dump, load

    env = {"session_id": "s", "seq": 3, "time": T0, "run_id": "r"}
    nudge = UserMessage(**env, text="You keep repeating.", origin="stuck")
    finished = RunFinished(**env, outcome="failed", stop="stuck", usage={})
    assert (nudge.v, finished.v) == (3, 3)
    assert load(dump(nudge)) == nudge and load(dump(finished)) == finished
    # the values that existed before keep their version, so older readers still read them
    assert UserMessage(**env, text="Go.").v == 1
    assert RunFinished(**env, outcome="completed", stop="end_turn", usage={}).v == 1
    with pytest.raises(ValidationError):
        UserMessage(**env, text="x", origin="stuck", v=2)
    with pytest.raises(ValidationError):
        RunFinished(**env, outcome="failed", stop="mistakes", usage={}, v=1)
