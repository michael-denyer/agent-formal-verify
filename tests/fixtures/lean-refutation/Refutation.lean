-- Copyright (c) 2026 Michael Denyer
-- SPDX-License-Identifier: GPL-3.0-only
import Lean

open Lean Elab Meta

private def fail (message : String) : IO α := throw (IO.userError message)

private structure Span where
  definition : Bool
  start : Nat
  stop : Nat
  deriving ToJson

-- Project a restricted source using Lean's parser without running any commands.
private def keepCommand (command : Syntax) : IO Bool := do
  let kind := command.getKind
  if [``Parser.Command.moduleDoc, ``Parser.Command.eval, ``Parser.Command.guardCmd,
      ``Parser.Command.example].contains kind then return false
  if [``Parser.Command.namespace, ``Parser.Command.end].contains kind then return true
  if kind == ``Parser.Command.declaration then
    let declaration := command[1].getKind
    if [``Parser.Command.theorem, ``Parser.Command.example].contains declaration then return false
    if [``Parser.Command.definition, ``Parser.Command.structure,
        ``Parser.Command.instance].contains declaration then return true
  fail s!"unsupported command: {kind}"

private unsafe def retain (path : String) : IO Unit := do
  let source ← IO.FS.readFile path
  let input := Parser.mkInputContext source path
  let (header, initial, diagnostics) ← Parser.parseHeader input
  -- The two feasibility fixtures use only the implicit Init import.
  unless (HeaderSyntax.imports header (includeInit := false)).isEmpty do
    fail "explicit imports are outside the feasibility fragment"
  let (env, diagnostics) ← processHeader header {} diagnostics input
  let mut messages := diagnostics
  let mut state := initial
  let mut spans : Array Span := #[]
  repeat
    let (command, next, diagnostics) := Parser.parseCommand input { env, options := {} } state messages
    state := next
    messages := diagnostics
    if messages.hasErrors then fail "could not parse the restricted source"
    if Parser.isTerminalCommand command then break
    if ← keepCommand command then
      let some start := command.getPos? | fail "command start is missing"
      let some stop := command.getTailPos? | fail "command end is missing"
      let definition := command.isOfKind ``Parser.Command.declaration &&
        command[1].isOfKind ``Parser.Command.definition
      spans := spans.push { definition, start := start.byteIdx, stop := stop.byteIdx }
  IO.println (toJson spans).compress

private def candidateValue (type : Expr) (values : List Nat) : MetaM Expr := do
  if type.isConstOf ``Nat then
    let [value] := values | throwError "expected one natural number"
    return mkNatLit value
  let .const name [] := type | throwError "expected a flat record of naturals"
  let env ← getEnv
  let some info := getStructureInfo? env name | throwError "expected a flat record of naturals"
  let ctor := getStructureCtor env name
  unless info.fieldNames.size == values.length do throwError "wrong record field count"
  forallTelescope ctor.type fun fields result => do
    unless result == type && fields.size == values.length do throwError "unsupported record constructor"
    unless ← fields.allM (fun field => return (← inferType field).isConstOf ``Nat) do
      throwError "record fields must be naturals"
    return mkAppN (.const ctor.name []) (values.toArray.map mkNatLit)

private def counterexample (property : ConstantInfo) (values : Array (List Nat)) : MetaM Expr := do
  unless property.levelParams.isEmpty do throwError "universe parameters are unsupported"
  forallTelescope property.type fun binders conclusion => do
    let mut data := #[]
    let mut actual := #[]
    let mut hypotheses := #[]
    for binder in binders do
      let localDecl ← binder.fvarId!.getDecl
      unless localDecl.binderInfo.isExplicit do throwError "implicit binders are unsupported"
      let type := localDecl.type
      if ← isProp type then
        hypotheses := hypotheses.push type
      else
        let some value := values[data.size]? | throwError "candidate has too few arguments"
        data := data.push binder
        actual := actual.push (← candidateValue type value)
    unless data.size == values.size do throwError "candidate has too many arguments"
    let conclusion := conclusion.replaceFVars data actual
    let instantiated := hypotheses.map (·.replaceFVars data actual)
    unless (← isProp conclusion) && !(conclusion.hasFVar || instantiated.any (·.hasFVar)) do
      throwError "proof-dependent binders or conclusion are unsupported"
    return instantiated.foldr mkAnd (mkNot conclusion)

private def display (term : Expr) : MetaM String := do
  let format ← withOptions (·.setBool `pp.fullNames true) (ppExpr term)
  return format.pretty 1000

private unsafe def withTheorem (moduleName propertyName : String)
    (use : ConstantInfo → MetaM String) : IO Unit := do
  let env ← importModules #[{ module := moduleName.toName }] {} (loadExts := true)
  let some index := env.getModuleIdx? moduleName.toName | fail "expected module is missing"
  let name := propertyName.toName
  unless env.getModuleIdxFor? name == some index && !isPrivateName name do
    fail "expected public theorem from the selected module"
  let some (property@(.thmInfo _)) := env.find? name | fail "expected a theorem"
  let (result, _) ← (use property).run'.toIO { fileName := "<candidate>", fileMap := default } { env }
  IO.println result

private unsafe def derive (moduleName propertyName input : String) : IO Unit := do
  let values : Array (List Nat) ← IO.ofExcept (Json.parse input >>= fromJson?)
  withTheorem moduleName propertyName fun property => do
    let goal ← counterexample property values
    return (toJson #[← display (mkNot goal), ← display goal]).compress

unsafe def main (args : List String) : IO Unit := do
  enableInitializersExecution
  initSearchPath (← findSysroot)
  match args with
  | ["retain", path] => retain path
  | ["derive", moduleName, property, candidate] => derive moduleName property candidate
  | ["type", moduleName, certificate] => withTheorem moduleName certificate (fun property => display property.type)
  | _ => fail "expected retain or derive"
