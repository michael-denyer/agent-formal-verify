# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Decide action coverage across a module’s passing runs."""

from __future__ import annotations

from dataclasses import replace
from functools import partial

from tlc_engines import (
    completed_search,
    config,
    log_end,
    run_directory,
    stop_reason,
)
from tlc_results import ActionResult, Outcome


def _at(places, spec):
    """Say where places, which are (module, line) pairs, stand, naming each module but spec."""
    lines = {}
    for module, line in places:
        lines.setdefault("" if module == spec else module, set()).add(line)
    return " and ".join(
        f"line{'s' if len(found) > 1 else ''} {', '.join(map(str, sorted(found)))}"
        + (f" of {module}" if module else "")
        for module, found in sorted(lines.items())
    )


def _by_name(steps):
    """Return each action name among steps, in order, with its places."""
    places = {}
    for step in steps:
        places.setdefault(step.name, set()).add((step.module, step.line))
    return sorted(places.items())


def _named(steps, spec):
    return ", ".join(
        f"{name} ({_at(places, spec)})" for name, places in _by_name(steps)
    )


def _alike(steps):
    """Return the steps that an exploration cannot tell from another one among steps."""
    return frozenset(
        step
        for step in steps
        if sum(other.seen_as == step.seen_as for other in steps) > 1
    )


def _without_checks(explore, task, work, expected_modules):
    """Call explore on a copy of a run's modules with the run's cfg but none of its checks, none of which restricts the states."""
    name = task.module.name.removesuffix(".tla")
    with run_directory(task.module, work, "actions.") as directory:
        return explore(
            directory,
            name,
            config(replace(task, check_deadlock=False)),
            f"{name} actions {task.run.label}",
            expected_modules=expected_modules,
        )


def _without_empty_quantifiers(checker, ordered, listings, work, expected_modules):
    """Drop from each run's listing a step at a quantifier that only some runs list, where the run leaves its set empty.

    A quantifier over an empty set cannot fire, so the step listed for it there is none. It is dropped only if a run
    where no step was found to stand for an empty set holds a value in this one, so that run lists the steps under
    the quantifier and they are judged. A step that every run lists, and one whose set the checker cannot evaluate
    from the run's constants, stays.
    """
    in_every_run = frozenset.intersection(*listings)
    probed = {}

    def empty(step, run):
        if (step, run) not in probed:
            probed[step, run] = _without_checks(
                partial(checker.quantifier_empty, step),
                ordered[run][0],
                work,
                expected_modules,
            )
        return probed[step, run]

    found = [
        {
            step
            for step in listing - in_every_run
            if step.quantified and empty(step, run)
        }
        for run, listing in enumerate(listings)
    ]
    settled = [run for run, steps in enumerate(found) if not steps]
    return [
        listing
        - {
            step
            for step in steps
            if any(empty(step, other) is False for other in settled)
        }
        for listing, steps in zip(listings, found)
    ]


def action_verdicts(checker, runs, exempt, work, *, expected_modules=None):
    """Return the results on whether each step of one spec fired in some run, but for those whose names exempt holds.

    runs holds the spec's passing (task, distinct states) pairs. Each lists its steps first, since a step quantified
    over a constant set shows only in the runs whose set holds a value. The runs that list a step not yet seen to
    fire are then explored, smallest first. An exploration that ends with states on the queue still shows which
    steps fired. Other steps it lists can still be witnessed in later runs. everystate lists a quantifier over an
    empty set the same way it lists a real step at that quantifier. Where only some runs list such a step, a run
    whose constants leave the quantifier's set empty drops it. A step at a quantifier that never fired fails only
    when every run lists it, and otherwise gets a NOTE. A step that fired, but that the engine cannot tell from
    another, gets a NOTE in place of a PASS.
    """
    ordered = sorted(runs, key=lambda entry: entry[1])
    module = ordered[0][0].module
    name = ordered[0][0].name

    def verdict(outcome, detail, lines=()):
        return [ActionResult(module, outcome, detail, lines=lines)]

    def exploration_status(seen):
        """Return whether firings can be read and why the search is incomplete, if it is."""
        if seen.timed_out:
            return False, f"{checker.name} timed out after {checker.limit}"
        if seen.status == 0 and (search := completed_search(seen.log)) is not None:
            reason = (
                f"{checker.name} did not complete the search: {search.problem}"
                if search.problem
                else ""
            )
            # A final count, including 0 distinct states, confirms an engine summary is present.
            return search.states is not None, reason
        return False, stop_reason(checker.name, seen.status, seen.log)

    def failure(task, reason, log):
        return verdict(
            Outcome.FAIL,
            f"not collected in run '{task.run.label}': {reason}",
            log_end(log),
        )

    limit = checker.explore_limit
    if limit and ordered[0][1] > limit:
        return verdict(
            Outcome.NOTE,
            f"not checked, every run holds more than {limit} states; use TLC_ENGINE=tlc",
        )
    listings = []
    for task, _ in ordered:
        seen = _without_checks(checker.list_actions, task, work, expected_modules)
        _, reason = exploration_status(seen)
        if reason:
            return failure(task, reason, seen.log)
        listings.append(seen.listed)
    listings = _without_empty_quantifiers(
        checker, ordered, listings, work, expected_modules
    )
    listed = frozenset.union(*listings)
    if not listed:
        return verdict(Outcome.NOTE, f"not checked, {checker.name} listed none")
    in_every_run = frozenset.intersection(*listings)
    # A step at a quantifier that only some runs list may be real or may stand for a quantifier over an empty set.
    doubtful = frozenset(step for step in listed - in_every_run if step.quantified)
    judged = frozenset(step for step in listed - doubtful if step.name not in exempt)
    unseen = judged | doubtful
    stopped = []
    for listing, (task, states) in zip(listings, ordered):
        if limit and states > limit:
            break
        if not unseen & listing:
            continue
        seen = _without_checks(checker.fired_actions, task, work, expected_modules)
        usable, reason = exploration_status(seen)
        if not usable:
            return failure(task, reason, seen.log)
        if reason:
            stopped.append((listing, task.run.label, reason))
        unseen = frozenset(step for step in unseen if step.seen_as not in seen.fired)
    results = []
    unresolved = set()
    for listing, label, reason in stopped:
        pending = {step for step in unseen & listing if step.name not in exempt}
        if pending:
            unresolved.update(pending)
            results += verdict(
                Outcome.INCOMPLETE,
                f"could not decide {_named(pending, name)} in run '{label}': {reason}",
            )
    unproven = [
        step for step in (unseen & doubtful) - unresolved if step.name not in exempt
    ]
    failing = (unseen & judged) - unresolved
    capped = bool(failing and limit and ordered[-1][1] > limit)
    undecided = []
    if capped:
        undecided.append(
            f"{_named(failing, name)}; {checker.name} explores again only runs of up to {limit} states; use TLC_ENGINE=tlc"
        )
    if unproven:
        undecided.append(
            f"{_named(unproven, name)}, which only some runs list, as {checker.name} lists a quantifier over "
            "an empty set the same way; use TLC_ENGINE=tlc"
        )
    # An exempt step still hides the others that TLC counts with it.
    if merged := [step for step in listed - doubtful - unseen if step.merged]:
        undecided.append(
            f"the steps that TLC counts together as {_named(merged, name)}, as it does all that an INSTANCE brings in; "
            "use TLC_ENGINE=everystate"
        )
    if shared := [
        step
        for step in (_alike(listed) & (judged | doubtful)) - unseen
        if step.name not in exempt
    ]:
        undecided.append(
            f"each step named {_named(shared, name)}, as {checker.name} reports only the name; "
            "use TLC_ENGINE=tlc or give each step its own operator"
        )
    # A set empty for only some values of an outer quantifier leaves in every run a step that cannot fire.
    at_quantifier = {step.name for step in failing if step.quantified}
    hint = (
        f"; {checker.name} also lists a quantifier over an empty set as a step, "
        "so check with TLC_ENGINE=tlc if this set can be empty"
    )
    results += (
        []
        if capped
        else [
            ActionResult(
                module,
                Outcome.FAIL,
                operator=action,
                detail=f"never fired in any run ({_at(places, name)}){hint if action in at_quantifier else ''}",
            )
            for action, places in _by_name(failing)
        ]
    )
    results += [
        ActionResult(module, Outcome.NOTE, f"not decided for {reason}")
        for reason in undecided
    ]
    exempted = f"; unfired exempts {', '.join(sorted(exempt))}" if exempt else ""
    return results or verdict(
        Outcome.PASS, f"every action {checker.name} lists fired in some run{exempted}"
    )
