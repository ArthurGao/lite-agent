"""Invalid calls (design §5 rule 13): a turn whose every call was refused for its arguments is
hidden from the model once a later turn gets its calls right, recorded as a `turns_elided`
event so the projection stays a pure function of the log; and a run that keeps making invalid
calls ends with `stop="mistakes"`."""

from typing import Any

import pytest
from lite_model import AssistantTurn, Message, Opaque, ToolCall, ToolResult, ToolResults
from lite_model.testing import AsyncFakeModel
from pydantic import BaseModel, ValidationError

from lite_agent import Budget, ToolContext, tool
from lite_agent.events import ModelTurn, TurnsElided
from lite_agent.invalid import corrected
from lite_agent.projection import derive
from tests.helpers import T0, THINKING, agent, call, events_of, results_of, say


class Order(BaseModel):
    qty: int


def order_tool(ran: list[int]) -> Any:
    @tool(description="Order some.")
    async def order(args: Order, ctx: ToolContext) -> str:
        ran.append(args.qty)
        return f"ordered {args.qty}"

    return order


BAD, GOOD = {"qty": "x"}, {"qty": 2}


async def test_a_corrected_invalid_turn_is_hidden_from_the_next_request_but_kept_in_the_log() -> (
    None
):
    ran: list[int] = []
    model = AsyncFakeModel(
        agent=[call(("c1", "order", BAD)), call(("c2", "order", GOOD)), say("Done.")]
    )
    a = agent(model, order_tool(ran), elide_invalid=True)

    result = await a.run("Order two.")

    assert (result.outcome, result.text) == ("completed", "Done.")
    assert ran == [2]
    # the second request still shows the mistake: the model needs it to correct itself
    second = model.turn_calls[1].messages
    assert second[-2] == AssistantTurn((ToolCall("c1", "order", BAD),))
    assert isinstance(second[-1], ToolResults) and second[-1].results[0].is_error
    # the third does not: only the task and the corrected call with its result
    third = model.turn_calls[2].messages
    assert third == (
        Message("user", "Order two."),
        AssistantTurn((ToolCall("c2", "order", GOOD),)),
        ToolResults((ToolResult("c2", "ordered 2"),)),
    )
    events = await events_of(a, "id1")
    bad_turn = next(e for e in events if isinstance(e, ModelTurn))
    bad_result = results_of(events)[0]
    assert (bad_result.call_id, bad_result.error_kind, bad_result.executed) == (
        "c1",
        "invalid_args",
        False,
    )
    (elided,) = [e for e in events if isinstance(e, TurnsElided)]
    assert elided.seqs == (bad_turn.seq, bad_result.seq)
    assert elided.v == 3
    # written after the corrected call's result, before the next request
    assert events[events.index(elided) - 1] == results_of(events)[1]
    assert derive(events[: events.index(elided) + 1]).messages == third


async def test_without_the_option_nothing_is_hidden() -> None:
    model = AsyncFakeModel(
        agent=[call(("c1", "order", BAD)), call(("c2", "order", GOOD)), say("Done.")]
    )
    a = agent(model, order_tool([]))

    await a.run("Order two.")

    assert len(model.turn_calls[2].messages) == 5  # task, bad pair, good pair
    assert not any(isinstance(e, TurnsElided) for e in await events_of(a, "id1"))


async def test_a_turn_with_one_valid_call_is_not_hidden() -> None:
    model = AsyncFakeModel(
        agent=[
            call(("c1", "order", BAD), ("c2", "order", GOOD)),
            call(("c3", "order", GOOD)),
            say("Done."),
        ]
    )
    a = agent(model, order_tool([]), elide_invalid=True)

    await a.run("Order.")

    assert len(model.turn_calls[2].messages) == 5
    assert not any(isinstance(e, TurnsElided) for e in await events_of(a, "id1"))


async def test_an_invalid_turn_is_hidden_only_once_a_later_turn_is_clean() -> None:
    model = AsyncFakeModel(
        agent=[call(("c1", "order", BAD)), call(("c2", "order", BAD)), say("Giving up.")]
    )
    a = agent(model, order_tool([]), elide_invalid=True)

    await a.run("Order.")

    assert len(model.turn_calls[2].messages) == 5  # both mistakes still shown
    assert not any(isinstance(e, TurnsElided) for e in await events_of(a, "id1"))


async def test_a_turn_is_not_hidden_when_a_later_thinking_block_was_made_with_it() -> None:
    # a thinking block is bound to the history it was produced after (design §4): hiding an
    # earlier turn would make the corrected turn's block invalid, so the mistake stays
    thinking = Opaque("anthropic", THINKING)
    corrected = AssistantTurn((thinking, ToolCall("c2", "order", GOOD)))
    model = AsyncFakeModel(agent=[call(("c1", "order", BAD)), corrected, say("Done.")])
    a = agent(model, order_tool([]), elide_invalid=True)

    await a.run("Order two.")

    third = model.turn_calls[2].messages
    assert len(third) == 5
    assert third[3] == corrected  # the block is sent back whole
    assert not any(isinstance(e, TurnsElided) for e in await events_of(a, "id1"))


# --- the limit on invalid calls in a row ---


async def test_six_invalid_calls_in_a_row_end_the_run() -> None:
    turns = [call((f"c{i}", "order", BAD)) for i in range(7)]
    model = AsyncFakeModel(agent=[*turns, say("never")])
    a = agent(model, order_tool([]), budget=Budget(mistakes=6))

    result = await a.run("Order.")

    assert (result.outcome, result.stop) == ("failed", "mistakes")
    assert len(model.turn_calls) == 6
    events = await events_of(a, "id1")
    assert [r.error_kind for r in results_of(events)] == ["invalid_args"] * 6
    assert events[-1].type == "run_finished" and events[-1].v == 3


async def test_invalid_calls_in_one_turn_count_one_by_one() -> None:
    turns = [call((f"a{i}", "order", BAD), (f"b{i}", "order", BAD)) for i in range(3)]
    model = AsyncFakeModel(agent=[*turns, say("never")])
    a = agent(model, order_tool([]), budget=Budget(mistakes=4))

    result = await a.run("Order.")

    assert result.stop == "mistakes"
    assert len(model.turn_calls) == 2


async def test_a_valid_call_resets_the_count() -> None:
    ran: list[int] = []
    bad = [call((f"c{i}", "order", BAD)) for i in range(5)]
    model = AsyncFakeModel(agent=[*bad, call(("ok", "order", GOOD)), *bad, say("Done after all.")])
    a = agent(model, order_tool(ran), budget=Budget(turns=30, mistakes=6))

    result = await a.run("Order.")

    assert (result.outcome, result.text) == ("completed", "Done after all.")
    assert ran == [2]
    assert sum(r.error_kind == "invalid_args" for r in results_of(await events_of(a, "id1"))) == 10


async def test_the_limit_is_off_by_default() -> None:
    turns = [call((f"c{i}", "order", BAD)) for i in range(7)]
    model = AsyncFakeModel(agent=[*turns, say("Stopped.")])
    a = agent(model, order_tool([]))  # the default Budget

    result = await a.run("Order.")

    assert (result.outcome, result.text) == ("completed", "Stopped.")
    assert Budget().mistakes is None


async def test_the_limit_can_be_turned_off() -> None:
    turns = [call((f"c{i}", "order", BAD)) for i in range(7)]
    model = AsyncFakeModel(agent=[*turns, say("Stopped.")])
    a = agent(model, order_tool([]), budget=Budget(mistakes=None))

    result = await a.run("Order.")

    assert (result.outcome, result.text) == ("completed", "Stopped.")


def test_the_limit_must_be_positive() -> None:
    with pytest.raises(ValueError, match="mistakes"):
        Budget(mistakes=0)


def test_turns_elided_names_each_seq_once_and_needs_v3() -> None:
    env = {"session_id": "s", "seq": 9, "time": T0, "run_id": "r"}
    assert TurnsElided(**env, seqs=(4, 5)).v == 3
    with pytest.raises(ValidationError):
        TurnsElided(**env, seqs=(4, 4))
    with pytest.raises(ValidationError):
        TurnsElided(**env, seqs=())
    with pytest.raises(ValidationError):
        TurnsElided(**env, seqs=(4,), v=2)


async def test_nothing_is_hidden_while_the_correcting_turn_still_waits_for_a_result() -> None:
    model = AsyncFakeModel(
        agent=[call(("c1", "order", BAD)), call(("c2", "order", GOOD), ("c3", "order", GOOD))]
    )
    a = agent(model, order_tool([]), budget=Budget(turns=2))
    await a.run("Order.")
    events = await events_of(a, "id1")
    last_result = results_of(events)[-1]
    upto = events[: events.index(last_result) + 1]
    bad_turn = next(e for e in events if isinstance(e, ModelTurn))

    assert corrected(upto) == (bad_turn.seq, results_of(events)[0].seq)
    assert corrected(upto[:-1]) == ()  # c3 has no result yet
