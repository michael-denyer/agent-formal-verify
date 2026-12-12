---- MODULE QueueProjection ----
(* Copyright (c) 2026 Michael Denyer
   SPDX-License-Identifier: GPL-3.0-only *)
EXTENDS Naturals, QueueVectors

CONSTANT Window
VARIABLES next, consumed, slot, out, wpc, item, cpc, parked, closed

Worker == "worker"
ItemCount == 7
Queue == INSTANCE BoundedQueue WITH Items <- ItemCount, Workers <- {Worker}, FailAt <- {}
vars == <<next, consumed, slot, out, wpc, item, cpc, parked, closed>>

\* Start each comparison with a worker at claim and a consumer in next(),
\* both unparked, with the queue open and every pending item published.
Init ==
  /\ next \in 0..6
  /\ consumed \in 0..next
  /\ next - consumed <= Window
  /\ slot = [i \in 0..(ItemCount - 1) |->
               IF i < consumed THEN "taken" ELSE IF i < next THEN "ready" ELSE "free"]
  /\ out = [i \in 1..consumed |-> i - 1]
  /\ wpc = [w \in {Worker} |-> "claim"]
  /\ item = [w \in {Worker} |-> IF next = 0 THEN 0 ELSE next - 1]
  /\ cpc = "next"
  /\ parked = {}
  /\ closed = FALSE

Stay == UNCHANGED vars
Spec == Init /\ [][Stay]_vars

\* Evaluate the actual concurrent action. An unapplied sequential operation
\* projects to unchanged counters, even if the thread parks.
Agrees(action, expected) ==
  /\ ENABLED (action /\ <<next', consumed'>> = expected)
  /\ ~ENABLED (action /\ <<next', consumed'>> # expected)

ProjectionOK ==
  LET row == CHOOSE row \in Vectors : row[1] = Window /\ row[2] = <<next, consumed>>
  IN /\ Agrees(Queue!Claim(Worker), row[3])
     /\ Agrees(Queue!TakeNext, row[4])
====
