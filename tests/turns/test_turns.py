from agencution.contracts import TurnAction, TurnInput, TurnLimits, TurnState, canonical_digest
from agencution.turns import decide


class E1ContractTests:
    def test_empty_limit(self) -> None:
        # Sample: Set two nudges. Supply three empty replies. Check two nudges and STOP_STALLED.
        limits = TurnLimits(max_nudges=2, max_stall_turns=5)
        state = TurnState(run_ref="R-1", remaining_turns=10)
        actions: list[TurnAction] = []
        for seq in range(1, 4):
            dec = decide(
                TurnInput(
                    run_ref="R-1",
                    turn_seq=seq,
                    reply_text="   ",
                    state=state,
                    limits=limits,
                    now_iso="2026-12-21T12:00:00Z",
                )
            )
            actions.append(dec.action)
            state = dec.next_state
        assert actions == [TurnAction.NUDGE, TurnAction.NUDGE, TurnAction.STOP_STALLED]

    def test_no_false_progress(self) -> None:
        # Sample: Return the same read result three times. Check no new progress digest.
        limits = TurnLimits(max_nudges=2, max_stall_turns=3)
        same = canonical_digest({"item": "A", "value": 1})
        state = TurnState(run_ref="R-1", progress_digest=same, remaining_turns=10)
        last = None
        for seq in range(1, 4):
            last = decide(
                TurnInput(
                    run_ref="R-1",
                    turn_seq=seq,
                    reply_text="checking again",
                    claimed_progress=True,
                    observation_digest=same,
                    state=state,
                    limits=limits,
                    now_iso="2026-12-21T12:00:00Z",
                )
            )
            state = last.next_state
            assert state.progress_digest == same
        assert last is not None and last.action is TurnAction.STOP_STALLED

    def test_finish_is_proposal(self) -> None:
        # Sample: Request finish with no checks. Check FINISH_REQUESTED and no approval.
        limits = TurnLimits()
        state = TurnState(run_ref="R-1", remaining_turns=5)
        dec = decide(
            TurnInput(
                run_ref="R-1",
                turn_seq=1,
                reply_text="done",
                finish_requested=True,
                state=state,
                limits=limits,
                now_iso="2026-12-21T12:00:00Z",
            )
        )
        assert dec.action is TurnAction.FINISH_REQUESTED
        assert dec.approved is False

    def test_deterministic_replay(self) -> None:
        # Sample: Replay turn 3 twice with the same inputs and clock. Check equal decisions.
        inp = TurnInput(
            run_ref="R-1",
            turn_seq=3,
            reply_text="reading",
            requested_tools=("read_item",),
            observation_digest=canonical_digest({"seq": 3}),
            state=TurnState(run_ref="R-1", turn_seq=2, remaining_turns=8, remaining_tool_calls=5),
            limits=TurnLimits(),
            now_iso="2026-12-21T12:03:00Z",
        )
        assert decide(inp) == decide(inp)

    def test_budget_boundary(self) -> None:
        # Sample: Set remaining calls to zero. Request another turn. Check STOP_BUDGET.
        state = TurnState(run_ref="R-1", remaining_turns=0, remaining_tool_calls=0)
        dec = decide(
            TurnInput(
                run_ref="R-1",
                turn_seq=1,
                reply_text="next",
                requested_tools=("read_item",),
                state=state,
                limits=TurnLimits(),
                now_iso="2026-12-21T12:00:00Z",
            )
        )
        assert dec.action is TurnAction.STOP_BUDGET

    def test_limits_have_effect(self) -> None:
        # Sample: Set max_turns 3 and max_tool_calls 3, with large remaining values. Check a stop at turn 4 and at tool call 4.
        def turn(state, seq, tools=(), **limits):
            return decide(TurnInput("R-1", seq, "work", state, TurnLimits(max_stall_turns=99, **limits),
                                    "2026-12-24T12:00:00Z", requested_tools=tools))

        state = TurnState("R-1", remaining_turns=50, remaining_tool_calls=50)
        for seq in (1, 2, 3):
            last = turn(state, seq, max_turns=3)
            assert last.action is TurnAction.CONTINUE
            state = last.next_state
        assert turn(state, 4, max_turns=3).reason_code == "TURN_BUDGET_EXHAUSTED"
        first = turn(state, 4, ("a", "b"), max_tool_calls=3)
        assert first.action is TurnAction.REQUEST_TOOLS
        assert turn(first.next_state, 5, ("a", "b"), max_tool_calls=3).reason_code == "TOOL_BUDGET_EXHAUSTED"
        assert turn(first.next_state, 5, ("a",), max_tool_calls=3).action is TurnAction.REQUEST_TOOLS
