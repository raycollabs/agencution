from __future__ import annotations

from agencution.contracts import (
    TurnAction,
    TurnDecision,
    TurnInput,
    TurnState,
)


def _advance(
    state: TurnState,
    *,
    turn_seq: int,
    progress_digest: str | None = None,
    empty_count: int | None = None,
    stall_count: int | None = None,
    remaining_turns: int | None = None,
    remaining_tool_calls: int | None = None,
    unresolved_operations: tuple[str, ...] | None = None,
    policy_version: str | None = None,
    new_tool_calls: int = 0,
) -> TurnState:
    return TurnState(
        run_ref=state.run_ref,
        turn_seq=turn_seq,
        progress_digest=state.progress_digest if progress_digest is None else progress_digest,
        empty_count=state.empty_count if empty_count is None else empty_count,
        stall_count=state.stall_count if stall_count is None else stall_count,
        remaining_turns=state.remaining_turns if remaining_turns is None else remaining_turns,
        remaining_tool_calls=(
            state.remaining_tool_calls if remaining_tool_calls is None else remaining_tool_calls
        ),
        unresolved_operations=(
            state.unresolved_operations
            if unresolved_operations is None
            else unresolved_operations
        ),
        policy_version=state.policy_version if policy_version is None else policy_version,
        used_tool_calls=state.used_tool_calls + new_tool_calls,
    )


def decide(inp: TurnInput) -> TurnDecision:
    # Pure deterministic transition function. No hidden clock, model call, or tool invocation.
    state = inp.state
    unresolved = tuple(sorted(set(state.unresolved_operations) | set(inp.unresolved_operations)))

    if inp.authority_lost:
        nxt = _advance(
            state,
            turn_seq=inp.turn_seq,
            unresolved_operations=unresolved,
            policy_version=inp.policy_version,
        )
        return TurnDecision(
            action=TurnAction.STOP_AUTHORITY_LOST,
            next_state=nxt,
            reason_code="AUTHORITY_LOST",
            detail="authority lost; new actions prohibited",
            unresolved_operations=unresolved,
            approved=False,
        )

    if inp.cancelled:
        nxt = _advance(
            state,
            turn_seq=inp.turn_seq,
            unresolved_operations=unresolved,
            policy_version=inp.policy_version,
        )
        return TurnDecision(
            action=TurnAction.STOP_CANCELLED,
            next_state=nxt,
            reason_code="CANCELLED",
            detail="run cancelled; new actions prohibited",
            unresolved_operations=unresolved,
            approved=False,
        )

    if unresolved:
        nxt = _advance(
            state,
            turn_seq=inp.turn_seq,
            unresolved_operations=unresolved,
            policy_version=inp.policy_version,
        )
        return TurnDecision(
            action=TurnAction.WAIT_RECONCILIATION,
            next_state=nxt,
            reason_code="UNRESOLVED_EFFECTS",
            detail="waiting for reconciliation before further actions or finish",
            unresolved_operations=unresolved,
            approved=False,
        )

    # Sample: Set max_turns 12. Turn 12 is permitted. Turn 13 returns STOP_BUDGET.
    if state.remaining_turns <= 0 or inp.turn_seq > inp.limits.max_turns:
        nxt = _advance(state, turn_seq=inp.turn_seq, policy_version=inp.policy_version)
        return TurnDecision(
            action=TurnAction.STOP_BUDGET,
            next_state=nxt,
            reason_code="TURN_BUDGET_EXHAUSTED",
            detail="no remaining turns",
            approved=False,
        )

    # Sample: Set max_tool_calls 3. After 2 calls, a request for 2 calls returns STOP_BUDGET.
    free_calls = min(state.remaining_tool_calls, inp.limits.max_tool_calls - state.used_tool_calls)
    if inp.requested_tools and free_calls < len(inp.requested_tools):
        nxt = _advance(state, turn_seq=inp.turn_seq, policy_version=inp.policy_version)
        return TurnDecision(
            action=TurnAction.STOP_BUDGET,
            next_state=nxt,
            reason_code="TOOL_BUDGET_EXHAUSTED",
            detail="insufficient remaining tool call budget",
            approved=False,
        )

    rem_turns = state.remaining_turns - 1
    is_empty = (
        not inp.reply_text.strip()
        and not inp.requested_tools
        and not inp.finish_requested
        and not inp.needs_clarification
    )
    if is_empty:
        empties = state.empty_count + 1
        stalls = state.stall_count + 1
        nxt = _advance(
            state,
            turn_seq=inp.turn_seq,
            empty_count=empties,
            stall_count=stalls,
            remaining_turns=rem_turns,
            policy_version=inp.policy_version,
        )
        if empties > inp.limits.max_nudges:
            return TurnDecision(
                action=TurnAction.STOP_STALLED,
                next_state=nxt,
                reason_code="EMPTY_LIMIT",
                detail=f"empty replies exceeded max_nudges={inp.limits.max_nudges}",
                approved=False,
            )
        return TurnDecision(
            action=TurnAction.NUDGE,
            next_state=nxt,
            reason_code="EMPTY_REPLY",
            detail=f"empty reply {empties}/{inp.limits.max_nudges}",
            approved=False,
        )

    # Progress requires a new observation_digest; claimed_progress alone never resets counters.
    if inp.observation_digest is not None and inp.observation_digest != state.progress_digest:
        progress_digest = inp.observation_digest
        stalls = 0
        empties = 0
    else:
        progress_digest = state.progress_digest or ""
        stalls = state.stall_count + 1
        empties = 0

    final_digest: str | None = progress_digest if progress_digest else None

    if stalls >= inp.limits.max_stall_turns and not inp.finish_requested:
        nxt = _advance(
            state,
            turn_seq=inp.turn_seq,
            progress_digest=final_digest,
            empty_count=empties,
            stall_count=stalls,
            remaining_turns=rem_turns,
            policy_version=inp.policy_version,
        )
        return TurnDecision(
            action=TurnAction.STOP_STALLED,
            next_state=nxt,
            reason_code="NO_PROGRESS",
            detail=f"stalled for {stalls} turns without new observation digest",
            approved=False,
        )

    if inp.finish_requested:
        nxt = _advance(
            state,
            turn_seq=inp.turn_seq,
            progress_digest=final_digest,
            empty_count=0,
            stall_count=stalls,
            remaining_turns=rem_turns,
            policy_version=inp.policy_version,
        )
        return TurnDecision(
            action=TurnAction.FINISH_REQUESTED,
            next_state=nxt,
            reason_code="FINISH_PROPOSED",
            detail="finish requested; independent verification required",
            approved=False,
        )

    if inp.needs_clarification:
        nxt = _advance(
            state,
            turn_seq=inp.turn_seq,
            progress_digest=final_digest,
            empty_count=0,
            stall_count=stalls,
            remaining_turns=rem_turns,
            policy_version=inp.policy_version,
        )
        return TurnDecision(
            action=TurnAction.ASK_CLARIFICATION,
            next_state=nxt,
            reason_code="NEEDS_CLARIFICATION",
            detail="clarification requested",
            approved=False,
        )

    if inp.requested_tools:
        nxt = _advance(
            state,
            turn_seq=inp.turn_seq,
            progress_digest=final_digest,
            empty_count=0,
            stall_count=stalls,
            remaining_turns=rem_turns,
            remaining_tool_calls=state.remaining_tool_calls - len(inp.requested_tools),
            new_tool_calls=len(inp.requested_tools),
            policy_version=inp.policy_version,
        )
        return TurnDecision(
            action=TurnAction.REQUEST_TOOLS,
            next_state=nxt,
            reason_code="TOOLS_REQUESTED",
            detail=f"requested {len(inp.requested_tools)} tool(s)",
            approved=False,
        )

    nxt = _advance(
        state,
        turn_seq=inp.turn_seq,
        progress_digest=final_digest,
        empty_count=0,
        stall_count=stalls,
        remaining_turns=rem_turns,
        policy_version=inp.policy_version,
    )
    return TurnDecision(
        action=TurnAction.CONTINUE,
        next_state=nxt,
        reason_code="CONTINUE",
        detail="turn accepted",
        approved=False,
    )
