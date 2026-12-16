---- MODULE QueueProjection ----
(* Copyright (c) 2026 Michael Denyer
   SPDX-License-Identifier: GPL-3.0-only *)
EXTENDS Naturals, Sequences, QueueVectors

CONSTANT Window
VARIABLES cursor, next, consumed, slot, out, wpc, item, cpc, parked, closed

Worker == "worker"
ItemCount == 7
Queue == INSTANCE BoundedQueue WITH Items <- ItemCount, Workers <- {Worker}, FailAt <- {}
Rows == Vectors(Window)
LastRow == cursor = Len(Rows)
vars == <<cursor, next, consumed, slot, out, wpc, item, cpc, parked, closed>>

\* Place the worker at claim and the consumer at next(). All pending slots are ready.
ReadyState(row) ==
    LET claimed == row[1][1]
        taken == row[1][2]
    IN [next |-> claimed, consumed |-> taken,
        slot |-> [i \in 0..(ItemCount - 1) |->
                   IF i < taken THEN "taken" ELSE IF i < claimed THEN "ready" ELSE "free"],
        out |-> [i \in 1..taken |-> i - 1], wpc |-> [w \in {Worker} |-> "claim"],
        item |-> [w \in {Worker} |-> IF claimed = 0 THEN 0 ELSE claimed - 1],
        cpc |-> "next", parked |-> {}, closed |-> FALSE]

Init ==
    LET initial == ReadyState(Rows[1])
    IN /\ cursor = 1
       /\ next = initial.next /\ consumed = initial.consumed
       /\ slot = initial.slot /\ out = initial.out /\ wpc = initial.wpc
       /\ item = initial.item /\ cpc = initial.cpc /\ parked = initial.parked
       /\ closed = initial.closed

\* Visit inputs in order. The next input is independent of the previous observation.
Advance ==
    /\ cursor < Len(Rows)
    /\ cursor' = cursor + 1
    /\ LET following == ReadyState(Rows[cursor + 1])
       IN /\ next' = following.next /\ consumed' = following.consumed
          /\ slot' = following.slot /\ out' = following.out /\ wpc' = following.wpc
          /\ item' = following.item /\ cpc' = following.cpc /\ parked' = following.parked
          /\ closed' = following.closed

Hold == LastRow /\ UNCHANGED vars
Spec == Init /\ [][Advance \/ Hold]_vars

\* Check that an agreeing successor exists and that every enabled successor agrees.
Agrees(action, expected, phaseMatches) ==
    /\ ENABLED (action /\ <<next', consumed'>> = expected /\ phaseMatches)
    /\ ~ENABLED (action /\ (<<next', consumed'>> # expected \/ ~phaseMatches))

ProjectionOK ==
    LET row == Rows[cursor]
        phase == IF row[3] = "accepted"
                 THEN IF row[2] = "claim" THEN "publish" ELSE "idle"
                 ELSE "wait"
    IN IF row[2] = "claim"
       THEN Agrees(Queue!Claim(Worker), row[4], wpc'[Worker] = phase)
       ELSE Agrees(Queue!TakeNext, row[4], cpc' = phase)
====
