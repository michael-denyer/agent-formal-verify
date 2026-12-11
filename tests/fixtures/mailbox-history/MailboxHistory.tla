---- MODULE MailboxHistory ----
EXTENDS Naturals, Sequences, MailboxObservations

CONSTANTS Items, TraceLength
VARIABLES full, value, ppc, sent, cpc, got, parked, cursor

Model == INSTANCE Mailbox
TraceInit == Model!Init /\ cursor = 0

Expected(kind, result) ==
  /\ cursor < TraceLength
  /\ Observations[cursor + 1] = <<kind, result>>
  /\ cursor' = cursor + 1

TracePut ==
  /\ Model!Put
  /\ IF full
     THEN UNCHANGED cursor
     ELSE Expected("put", value')

TraceTake ==
  /\ Model!Take
  /\ IF ~full
     THEN UNCHANGED cursor
     ELSE Expected("take", got'[Len(got')])

TraceNext ==
  \/ TracePut
  \/ TraceTake
  \/ (\E t \in parked : Model!Spurious(t)) /\ UNCHANGED cursor
  \/ Model!Done /\ UNCHANGED cursor

TraceVars == <<Model!vars, cursor>>
Spec == TraceInit /\ [][TraceNext]_TraceVars
TraceConsumed == cursor = TraceLength
====
