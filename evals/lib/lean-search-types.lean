-- Copyright (c) 2026 Michael Denyer
-- SPDX-License-Identifier: GPL-3.0-only
import Lean

open Lean Elab Meta

unsafe def main (args : List String) : IO UInt32 := do
  let [count] := args | throw (IO.userError "expected the number of checked declarations")
  let some count := count.toNat? | throw (IO.userError "invalid declaration count")
  enableInitializersExecution
  Lean.initSearchPath (← Lean.findSysroot)
  let moduleName := `Model.Gauge
  let env ← importModules #[{ module := moduleName }] {} (loadExts := true)
  let some moduleIndex := env.getModuleIdx? moduleName | throw (IO.userError "missing Gauge module")
  let display : MetaM (List String) := (List.range count).mapM fun index => do
    let name := s!"search_no_refutation_{index}".toName
    unless env.getModuleIdxFor? name == some moduleIndex do
      throwError "missing checked proposition {name}"
    let some (.thmInfo theoremInfo) := env.find? name | throwError "expected a checked theorem"
    let format ← withOptions (·.setBool `pp.fullNames true) (ppExpr theoremInfo.type)
    return format.pretty 1000
  let (types, _) ← display.run'.toIO { fileName := "<reference>", fileMap := default } { env }
  IO.println (toJson types).compress
  return 0
