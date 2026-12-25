-- Copyright (c) 2026 Michael Denyer
-- SPDX-License-Identifier: GPL-3.0-only
-- Read Lean's own record of a model, through the target project's pinned Lake environment.
--   audit [--freeze] <sources> <project-modules> <module-list>
--       Import the built modules and report declaration records (STATEMENT), added axioms (AXIOMS),
--       witnesses (WITNESS), the count (AUDITED) and the sorry-warning source check (SORRY_OPTION,
--       SORRY_SCAN). Report definitions that run other code (REPLACED) in every project module imported.
--   analyze <source.lean>           elaborate one source without building it and print its declarations,
--                                   checks and errors as one AFV_LEAN JSON line, for the mutation runner
-- Both describe a statement in the same position-free form, so a frozen record and a mutation agree on
-- whether a statement changed.
import Lean

open Lean in
private def hasTheoremParent (env : Environment) : Name → Bool
  | .anonymous => false
  | .str parent _ | .num parent _ =>
    (match env.find? parent with | some (.thmInfo _) => true | _ => false) || hasTheoremParent env parent

private def body? : Lean.ConstantInfo → Option Lean.Expr
  | .defnInfo v => some v.value
  | .opaqueInfo v => some v.value
  | _ => none

-- Lean 4.20 numbers hygienic names (binders, universe parameters, the helpers that deriving
-- adds) and abstracted proofs across the whole module, so each type and value is recorded
-- without those numbers: adding a declaration above it must not change it.
private def unhygienic (n : Lean.Name) : Lean.Name :=
  if n.hasMacroScopes then .anonymous else n

-- A name keeps its macro scopes in a prefix when Lean adds a suffix to a hygienic name, as in a helper's match_1.
private def erased (n : Lean.Name) : Lean.Name :=
  if n.hasMacroScopes then n.eraseMacroScopes else match n with
  | .str p s => .str (erased p) s
  | .num p i => .num (erased p) i
  | n => n

private local instance : Lean.MonadEnv (StateM Lean.Environment) where
  getEnv := get
  modifyEnv := modify

-- The general range lookup assigns generated recursors their parent's source range.
open Lean in
private def directRanges? (env : Environment) (name : Name) : Option DeclarationRanges :=
  (findDeclarationRangesCore? name : StateM Environment _).run' env

open Lean in
private def sourceRanges? (env : Environment) (moduleName name : Name) : Option DeclarationRanges := do
  if erased name != name then failure
  let ranges ← directRanges? env name
  -- Lean's aux_def (used by macro_rules and elab_rules) invents a module-specific name
  -- and gives it the source range of the whole command as its selection range.
  if let .str _ part := name then
    if part.startsWith "_aux_" && ranges.selectionRange.pos == ranges.range.pos &&
        ranges.selectionRange.endPos == ranges.range.endPos then
      let auxPrefix := "_aux_" ++ String.intercalate "_" (moduleName.components.map (·.toString (escape := false))) ++ "__"
      if part.startsWith auxPrefix then failure
  return ranges

private def levelFree : Lean.Level → Lean.Level
  | .succ l => .succ (levelFree l)
  | .max a b => .max (levelFree a) (levelFree b)
  | .imax a b => .imax (levelFree a) (levelFree b)
  | .param n => .param n.eraseMacroScopes
  | l => l

-- Lean shares one match helper among the matches of the same shape in a module, so a declaration added
-- above can change which helper a match uses, and the splitter that the split tactic uses with it. A record
-- names every helper alike, and each declaration Lean derives from a helper by its suffix, and carries
-- their content.
private def shown (env : Lean.Environment) (n : Lean.Name) : Lean.Name :=
  if Lean.Meta.isMatcherCore env n then `_match else match n with
  | .str p s => if Lean.Meta.isMatcherCore env ((Lean.privateToUserName? p).getD p) then .str `_match s else erased n
  | _ => erased n

private def abstractedProof (env : Lean.Environment) (name : Lean.Name) : Bool :=
  match erased name with
  | .str _ s => s.startsWith "_proof_" && s.length > 7 && (s.drop 7).all Char.isDigit &&
    (directRanges? env name).isNone
  | _ => false

-- A shared match helper takes its binder names from whichever match Lean made it for, and Lean 4.20 passes
-- them on to the alternatives of a match that uses it, so neither records binder names.
private partial def nameless : Lean.Expr → Lean.Expr
  | .lam _ t b i => .lam .anonymous (nameless t) (nameless b) i
  | .forallE _ t b i => .forallE .anonymous (nameless t) (nameless b) i
  | .letE _ t v b d => .letE .anonymous (nameless t) (nameless v) (nameless b) d
  | .app f a => .app (nameless f) (nameless a)
  | .mdata m e => .mdata m (nameless e)
  | .proj s i e => .proj s i (nameless e)
  | e => e

private partial def positionFree (env : Lean.Environment) : Lean.Expr → Lean.Expr
  | .lam n t b i => .lam (unhygienic n) (positionFree env t) (positionFree env b) i
  | .forallE n t b i => .forallE (unhygienic n) (positionFree env t) (positionFree env b) i
  | .letE n t v b d => .letE (unhygienic n) (positionFree env t) (positionFree env v) (positionFree env b) d
  | e@(.app f a) => match e.getAppFn with
    | head@(.const n _) =>
      -- Lean labels a sorry with a name that holds its line and column: sorryAx (Lean.Name → α) b label.
      if n == ``sorryAx && e.getAppNumArgs ≥ 3 && e.getArg! 0 matches .forallE _ (.const ``Lean.Name []) _ _
          && (e.getArg! 2).name?.any (·.eraseMacroScopes matches .str _ "_sorry") then
        Lean.mkAppN (positionFree env head) ((e.getAppArgs.map (positionFree env)).set! 2 (.const `_sorry []))
      else if (shown env n).getRoot == `_match then
        Lean.mkAppN (positionFree env head) (e.getAppArgs.map (positionFree env ∘ nameless))
      else .app (positionFree env f) (positionFree env a)
    | _ => .app (positionFree env f) (positionFree env a)
  | .mdata m e => .mdata m (positionFree env e)
  | .proj s i e => .proj s i (positionFree env e)
  | .sort l => .sort (levelFree l)
  | .const n ls => if abstractedProof env n then .const `_proof [] else .const (shown env n) (ls.map levelFree)
  | e => e

-- A recursive body can sit in an auxiliary: _f for structural recursion, _unary or _mutual
-- for well-founded recursion, and _unsafe_rec for the code that runs, the only body a partial def has.
-- Lean appends the suffix after a hygienic name's macro scopes, where ++ would put it before them.
private def auxBodies (env : Lean.Environment) (name : Lean.Name) : List (String × Lean.Expr) :=
  ["_f", "_unary", "_mutual", "_unsafe_rec"].filterMap fun aux => ((env.find? (.str name aux)).bind body?).map (aux, ·)

-- The constants an expression uses that keep selects, one per use, in the order they occur.
private partial def usesOf (keep : Lean.Name → Bool) : Lean.Expr → Array Lean.Name
  | .const n _ => if keep n then #[n] else #[]
  | .app f a => usesOf keep f ++ usesOf keep a
  | .lam _ t b _ | .forallE _ t b _ => usesOf keep t ++ usesOf keep b
  | .letE _ t v b _ => usesOf keep t ++ usesOf keep v ++ usesOf keep b
  | .mdata _ e | .proj _ _ e => usesOf keep e
  | _ => #[]

-- What a record shows of a constant with no record of its own: its type, its value and its auxiliaries' bodies.
private def parts (env : Lean.Environment) (n : Lean.Name) (info : Lean.ConstantInfo) : List Lean.Expr :=
  info.type :: (body? info).toList ++ (auxBodies env n).map (·.2)

private def content (env : Lean.Environment) (n : Lean.Name) : String :=
  match env.find? n with
  | some info =>
    let shape := if (shown env n).getRoot == `_match then nameless else id
    reprStr ((parts env n info).map (positionFree env ∘ shape))
  | none => ""

-- A record names every match helper alike and lists each helper's content once, so it adds the content of the
-- helper at each use, in order: two expressions that use the same helpers at different places then differ,
-- while a helper renamed differs not. Expressions that use no match helper get nothing added.
private def atUses (env : Lean.Environment) (exprs : List Lean.Expr) : String :=
  let uses := exprs.foldl (fun acc e => acc ++ usesOf (fun n => (shown env n).getRoot == `_match) e) #[]
  if uses.isEmpty then "" else reprStr (uses.toList.map (content env))

private partial def levelUses : Lean.Level → Array Lean.Name
  | .succ l => levelUses l
  | .max a b | .imax a b => levelUses a ++ levelUses b
  | .param n => #[n]
  | _ => #[]

private partial def paramUses : Lean.Expr → Array Lean.Name
  | .sort l => levelUses l
  | .const _ ls => ls.foldl (· ++ levelUses ·) #[]
  | .app f a => paramUses f ++ paramUses a
  | .lam _ t b _ | .forallE _ t b _ => paramUses t ++ paramUses b
  | .letE _ t v b _ => paramUses t ++ paramUses v ++ paramUses b
  | .mdata _ e | .proj _ _ e => paramUses e
  | _ => #[]

-- Two universe parameters look alike in a record when their names differ only in macro scopes, as a macro-made
-- `u` and the user's own `u` do. When a declaration has two such parameters, its record adds which one sits at
-- each use in the expressions it shows, in order, by its place in the declaration's parameter list.
-- A declaration whose parameters all look different gets nothing added.
private def levelsAlike (levels : List Lean.Name) (exprs : List Lean.Expr) : String :=
  let alike := levels.filter fun l => (levels.filter (·.eraseMacroScopes == l.eraseMacroScopes)).length > 1
  if alike.isEmpty then "" else
  let uses := exprs.foldl (fun acc e => acc ++ (paramUses e).filter alike.contains) #[]
  s!"\nlevels alike: {reprStr (uses.toList.map fun n => (levels.findIdx? (· == n)).getD 0)}"

-- A hygienic constant or a match helper has no record of its own, so a record that refers to one carries its
-- type and value, and those of the hygienic constants and helpers they refer to in turn, each once.
-- Proofs stay out, as in every record.
-- Two constants look alike in a record when their names differ only in macro scopes, as two macro-made `a`s do,
-- or a macro-made `a` and the user's own. When the expressions a record shows use two such constants, it adds
-- which one sits at each use, in order: its place among the constants the record carries, or the name of one with
-- a record of its own.
-- A record that uses no two constants alike gets nothing added.
open Lean in
private def followed (env : Environment) (roots : List Expr) : String := Id.run do
  let unrecorded (e : Expr) := e.getUsedConstants.filter fun c => shown env c != c && !abstractedProof env c
  let named (c : Name) := (shown env c).getRoot != `_match && !abstractedProof env c
  let mut queue := roots.foldl (fun acc e => acc ++ unrecorded e) #[]
  let mut uses := roots.foldl (fun acc e => acc ++ usesOf named e) #[]
  let mut seen : Array Name := #[]
  let mut out := atUses env roots
  let mut i := 0
  while i < queue.size do
    let n := queue[i]!
    i := i + 1
    if seen.contains n then continue
    seen := seen.push n
    let some info := env.find? n | continue
    out := out ++ s!"\n{shown env n}: {content env n}" ++ atUses env (parts env n info)
      ++ levelsAlike info.levelParams (parts env n info)
    for e in parts env n info do
      queue := queue ++ unrecorded e
      uses := uses ++ usesOf named e
  let distinct := uses.foldl (fun acc c => if acc.contains c then acc else acc.push c) #[]
  let alike := distinct.filter fun c => distinct.any fun d => d != c && shown env d == shown env c
  if alike.isEmpty then return out
  let which (c : Name) := match seen.findIdx? (· == c) with
    | some k => toString k
    | none => c.toString
  return out ++ s!"\nalike: {reprStr ((uses.filter alike.contains).toList.map which)}"

-- A statement's identity when the mutation runner compares an original theorem, example or #guard with its
-- mutated copy: the frozen record's form of its type, without binder names, which change no statement.
private def statementKey (env : Lean.Environment) (levels : List Lean.Name) (type : Lean.Expr) : String :=
  reprStr (levels.map (·.eraseMacroScopes), nameless (positionFree env type)) ++ followed env [type] ++ levelsAlike levels [type]

private def oneLine (s : String) : String :=
  (s.foldl (fun (acc, gap) c =>
    if c.isWhitespace then (acc, true) else ((if gap then acc.push ' ' else acc).push c, false)) ("", false)).1

open Lean in
private def witnessRecord (name : Name) (status : String) (reason := "") : String :=
  let record := Json.mkObj [("theorem", toJson name.toString), ("status", toJson status), ("reason", toJson reason)]
  s!"WITNESS {record.compress}"

open Lean Meta in
private def typedBinders (xs : Array Expr) : MetaM (Array (Expr × Expr)) :=
  xs.mapM fun x => return (x, ← inferType x)

open Lean Meta in
private def witnessLine (property : ConstantInfo) (witness? : Option ConstantInfo) : MetaM String :=
  forallTelescope property.type fun xs _ => do
    let name := property.name
    let binders ← typedBinders xs
    let hyps ← binders.filterM fun (_, type) => isProp type
    if hyps.isEmpty then return witnessRecord name "no-hypotheses"
    let proofs := hyps.map (·.1.fvarId!)
    for (x, type) in binders do
      if type.hasAnyFVar proofs.contains then
        return witnessRecord name "unavailable" s!"the type of {← ppExpr x} uses the proof of a hypothesis"
    let vars := binders.filter fun (x, _) => !proofs.contains x.fvarId!
    let all := hyps.pop.foldr (fun (_, hyp) rest => mkAnd hyp rest) hyps.back!.2
    -- Explicit binders printed with their types let the statement be copied into the model.
    let expected ← vars.foldrM (fun (x, type) body => do
      mkAppM ``Exists #[.lam (← x.fvarId!.getUserName) type (body.abstract #[x]) .default]) all
    let shown := oneLine (← withOptions (·.setBool `pp.funBinderTypes true) (ppExpr expected)).pretty
    let some witness := witness? | return witnessRecord name "absent" s!"no theorem {name}.witness states {shown}"
    let levels ← mkFreshLevelMVars property.levelParams.length
    if ← isDefEq witness.type (expected.instantiateLevelParams property.levelParams levels) then
      return witnessRecord name "checked"
    return witnessRecord name "failed" s!"{name}.witness must state {shown}"

-- The code that `#eval` and `#guard` run in place of a definition, which its proofs do not cover. Lean's own
-- replacements pass. They have no source range, and belong to an inductive type `T`. The one for `T.ctorIdx` ends in
-- `_impl`. When `T` has computed fields, Lean also makes a type `T._impl`, and those for the constructors, the `casesOn`
-- and the computed fields end in `_override`. A model's own code passes too when a command imitates all of that.
open Lean in
private def otherCode? (env : Environment) (info : ConstantInfo) : Option String :=
  let name := info.name
  if let some other := Compiler.getImplementedBy? env name then
    let isType (name : Name) := env.find? name matches some (.inductInfo _)
    let hasFields (type : Name) := isType type && isType (type ++ `_impl)
    let ofIndex := isType name.getPrefix && name == name.getPrefix ++ `ctorIdx && other == name ++ `_impl
    -- The name of a constructor or a computed field can have dots of its own, so its parent need not be the type.
    let ofFields := other == name ++ `_override && match info with
      | .ctorInfo ctor => hasFields ctor.induct
      | _ => (isCasesOnRecursor env name && hasFields name.getPrefix) ||
        (Elab.ComputedFields.computedFieldAttr.hasTag env name &&
          info.type.getUsedConstants.any fun type => hasFields type && type.isPrefixOf name)
    if (directRanges? env other).isNone && (ofIndex || ofFields) then none
    else some s!"{privateToUserName other} (implemented_by)"
  else if isExtern env name then some s!"{(getExternNameFor env `c name).getD "C code"} (extern)"
  else (getInitFnNameFor? env name).map fun other => s!"{privateToUserName other} (init)"

-- `deriving TypeName` makes an unsafe definition that gives a type its own name. `TypeName.mk` casts the name, so the
-- definition depends on `lcProof`, an axiom that Lean keeps out of proofs. With the name of another type, or one name
-- for a type at two universe levels, `Dynamic.get?` can return a value of the wrong type.
open Lean in
private def namesOwnType (info : ConstantInfo) : Bool := Id.run do
  let .app (.const ``TypeName _) (.const type []) := info.type | return false
  let some (mkApp2 (.const ``TypeName.mk _) _ name) := body? info | return false
  -- Only a quoted name and one that `deriving` wrote count. Code that computes a name can run in another way than the
  -- kernel reduces it.
  return name == toExpr type || name == quoted type
where
  -- The name of a type that is private or made by a macro, as `deriving` writes it.
  quoted : Name → Expr
    | .anonymous => mkConst ``Name.anonymous
    | .str parent part => mkApp2 (mkConst ``Name.mkStr) (quoted parent) (toExpr part)
    | .num parent part => mkApp2 (mkConst ``Name.mkNum) (quoted parent) (toExpr part)

open Lean Elab Command in
private def audit (freezing : Bool) (project : Array String) : CommandElabM Unit := do
  let env ← getEnv
  let modules := (env.imports.map (·.module)).erase `Lean
  let imported := env.header.moduleNames.map (·.toString (escape := false))
  for module in imported do IO.println s!"IMPORTED {module}"
  let ofProject := imported.map project.contains
  let standard : Array Name := #[``propext, ``Classical.choice, ``Quot.sound]
  let names := env.constants.fold (fun acc name _ => acc.push name) #[]
  let mut audited := 0
  let mut theorems : Array (Name × Name × ModuleIdx) := #[]
  for name in names do
    let some idx := env.getModuleIdxFor? name | continue
    unless ofProject[idx.toNat]! do continue
    let moduleName := env.header.moduleNames[idx.toNat]!
    let info := (env.find? name).get!
    let userName := (privateToUserName? name).getD name
    let internal := userName.isInternal
    let isAxiom := info.isAxiom
    -- Lean gives compiler-generated placeholders and internal auxiliaries no source range.
    -- An axiom or a leading-underscore declaration written in the model has one.
    if (isAxiom || internal) && (← findDeclarationRanges? name).isNone then continue
    -- Every project module, because a checked one's #guard can run imported code and leave no declaration of it.
    -- An opaque constant passes: a proof about it holds for any value, so also for the one that runs.
    unless info matches .opaqueInfo _ do
      if let some other := otherCode? env info then IO.println s!"REPLACED '{userName}' runs {other}"
    unless modules.contains moduleName do continue
    audited := audited + 1
    if isAxiom then
      IO.println s!"AXIOMS '{userName}' is a declared axiom"
      continue
    let extra := (← collectAxioms name).filter (!standard.contains ·)
    let extra := if freezing then extra.filter (· != ``sorryAx) else extra
    let extra := if namesOwnType info then extra.filter (· != ``lcProof) else extra
    unless extra.isEmpty do IO.println s!"AXIOMS '{name}' depends on axioms: {extra}"
    let ranged := (← findDeclarationRanges? name).isSome
    let matcherChild := match name with
      | .str parent _ => Meta.isMatcherCore env parent
      | _ => false
    -- Lean generates a reserved name, such as an equation lemma, only when a proof uses it.
    -- Its check misses the equations of a private definition's matcher.
    let formerlyExcluded := internal || isReservedName env name || Meta.isMatcherCore env name ||
      (!ranged && (matcherChild || (userName.isInternalDetail && hasTheoremParent env name)))
    if formerlyExcluded && (sourceRanges? env moduleName name).isNone then continue
    let kind := match info with
      | .thmInfo _ => "theorem"
      | .defnInfo _ => "definition"
      | .opaqueInfo _ => "opaque"
      | .inductInfo _ => "inductive"
      | .ctorInfo _ => "constructor"
      | .recInfo _ => "recursor"
      | .quotInfo _ => "quotient"
      | .axiomInfo _ => "axiom"
    let value := match body? info with
      | some v =>
        let auxes := auxBodies env name
        let bodies := auxes.foldl (init := reprStr (positionFree env v)) fun acc (aux, auxBody) =>
          acc ++ s!"\n{aux}: {reprStr (positionFree env auxBody)}"
        toJson (bodies ++ followed env (v :: auxes.map (·.2)) ++ levelsAlike info.levelParams (v :: auxes.map (·.2)))
      | none => Json.null
    let pp ← liftTermElabM <| Meta.ppExpr info.type
    let constructors := match info with
      | .inductInfo v => toJson (v.ctors.map fun ctor => (erased ((privateToUserName? ctor).getD ctor)).toString)
      | _ => Json.null
    let record := Json.mkObj [
      ("module", toJson moduleName.toString),
      ("name", toJson userName.toString), ("kind", toJson kind),
      ("formerlyExcluded", toJson formerlyExcluded),
      ("typeExpr", toJson (reprStr (info.levelParams.map (·.eraseMacroScopes), positionFree env info.type) ++ followed env [info.type]
        ++ levelsAlike info.levelParams [info.type])),
      ("valueExpr", value), ("constructors", constructors), ("type", toJson pp.pretty)]
    IO.println s!"STATEMENT {record.compress}"
    if info matches .thmInfo _ then theorems := theorems.push (name, userName, idx)
  for (name, userName, idx) in theorems.qsort (·.1.toString < ·.1.toString) do
    let pairedWitness := match userName with
      | .str parent "witness" => theorems.any fun (_, user, owner) => owner == idx && user == parent
      | _ => false
    if name != userName || pairedWitness then continue
    if env.isProjectionFn name || Meta.isInstanceCore env name then continue
    if (sourceRanges? env env.header.moduleNames[idx.toNat]! name).isNone then continue
    let witness? := theorems.find? fun (_, user, owner) => owner == idx && user == userName ++ `witness
    let line ← liftTermElabM <| tryCatchRuntimeEx
      (witnessLine (env.find? name).get! (witness?.bind (env.find? ·.1)))
      fun error => return witnessRecord name "unavailable" s!"{oneLine (← error.toMessageData.toString)}"
    IO.println line
  IO.println s!"AUDITED {audited} declarations"

open Lean Elab Command

private def point (p : Position) : Json := toJson (p.line, p.column)

-- An example's statement is the type of the local Lean binds for its header, and
-- a guard's is its term. Closing over the local context removes the ids of
-- section variables, which shift when an earlier command changes.
private def statement (trees : PersistentArray InfoTree) (check : Syntax) : IO Json := do
  let isExample := check.isOfKind ``Parser.Command.example
  let target := if isExample then check else check[1]
  let wanted (ti : TermInfo) := ti.stx.getPos? == target.getPos? &&
    (if isExample then ti.stx.isOfKind ``Parser.Command.declId && ti.expr.isFVar
     else ti.stx.getTailPos? == target.getTailPos?)
  let found := trees.foldl (init := none) fun found tree => found <|> tree.foldInfo (init := none)
    fun ctx info found => found <|> match info with
      | .ofTermInfo ti => if wanted ti then some (ctx, ti) else none
      | _ => none
  let some (ctx, ti) := found | return Json.null
  ctx.runMetaM ti.lctx do
    let e ← instantiateMVars (← if isExample then Meta.inferType ti.expr else pure ti.expr)
    let xs := ti.lctx.foldl (init := #[]) fun xs decl =>
      if decl.isImplementationDetail then xs else xs.push decl.toExpr
    let e ← Meta.mkLambdaFVars xs e
    let env ← getEnv
    return if e.hasFVar || e.hasMVar then Json.null else toJson (statementKey env [] e)

private def declarations (instances : Array (Nat × Nat)) : CommandElabM (Array Json) := do
  let env ← getEnv
  let fileMap ← getFileMap
  let names := env.constants.fold (fun acc name _ =>
    if env.isImportedConst name then acc else acc.push name) #[]
  let mut result := #[]
  for name in names do
    let some ranges := sourceRanges? env env.mainModule name | continue
    let pos := (fileMap.ofPosition ranges.selectionRange.pos).byteIdx
    -- Local and scoped instances may no longer be registered in the final environment.
    let instanceDecl := Meta.isInstanceCore env name || instances.any fun (start, tail) =>
      start ≤ pos && pos < tail
    let info := (env.find? name).get!
    result := result.push <| Json.mkObj [
      ("name", toJson ((privateToUserName? name).getD name).toString),
      ("private", toJson (privateToUserName? name).isSome),
      ("theorem", toJson ((info matches .thmInfo _) && !env.isProjectionFn name && !instanceDecl)),
      ("type", toJson (statementKey env info.levelParams info.type)),
      ("start", point ranges.range.pos), ("end", point ranges.range.endPos)]
  return result


-- Print the errors in a message log to stderr, and say whether there were any.
private def printErrors (log : Lean.MessageLog) : IO Bool := do
  let errors := log.toList.filter (·.severity == .error)
  for msg in errors do
    IO.eprint (← msg.toString)
  return !errors.isEmpty

private def tokenText : Lean.Syntax → String
  | .ident _ raw _ _ => raw.toString
  | stx => stx.getAtomVal

private def unquoteOptionParts (text : String) : String :=
  (text.replace "«warn»" "warn").replace "«sorry»" "sorry"

-- The warning is the only unfinished-proof signal for an example. A parser extension can change
-- the option's node kind, so look for its leading tokens, including inside quoted syntax.
open Lean in
private partial def sorryWarningSetting (isOptionContext : SyntaxNodeKind → Bool) : Syntax → Array Syntax × Option Syntax
  | .node _ kind children => Id.run do
    let mut leadingTokens := #[]
    let mut setting := none
    for child in children do
      let (tokens, nested) := sorryWarningSetting isOptionContext child
      if leadingTokens.size < 3 then
        leadingTokens := leadingTokens ++ tokens.extract 0 (3 - leadingTokens.size)
      if nested.isSome then
        setting := nested
        break
    if leadingTokens.size == 3 && tokenText leadingTokens[0]! == "set_option" &&
        unquoteOptionParts (tokenText leadingTokens[1]!) == "warn.sorry" && tokenText leadingTokens[2]! == "false" &&
        isOptionContext kind then
      return (leadingTokens, some leadingTokens[0]!)
    return (leadingTokens, setting)
  | stx@(.atom (.original ..) _) | stx@(.ident (.original ..) _ _ _) => (#[stx], none)
  | _ => (#[], none)

open Lean Parser in
private def auditSorryWarnings (env : Environment) (path : String) : IO Unit := do
  let source ← IO.FS.readFile path
  -- Only literal settings can match, including an identifier with either component escaped.
  let mentions (text word : String) := (text.splitOn word).length > 1
  unless mentions source "set_option" && mentions (unquoteOptionParts source) "warn.sorry" && mentions source "false" do return
  let inputCtx := mkInputContext source path
  let (_, parserState, headerMessages) ← parseHeader inputCtx
  -- Use the built modules' exported parser extensions without rerunning source commands.
  let categories := (parserExtension.getState env).categories
  let optionCategories := #[`command, `term, `tactic].filterMap fun name => categories.find? name
  let isOptionContext := fun kind => optionCategories.any (·.kinds.contains kind)
  let mut state := parserState
  let mut messages := headerMessages
  repeat
    let (stx, next, log) := parseCommand inputCtx { env, options := {} } state messages
    if let some pos := (sorryWarningSetting isOptionContext stx).2.bind Syntax.getPos? then
      let loc := inputCtx.fileMap.toPosition pos
      IO.println s!"SORRY_OPTION {path}:{loc.line}:{loc.column}: keep unfinished-proof warnings enabled (remove set_option warn.sorry false)"
      return
    state := next
    messages := log
    if isTerminalCommand stx then break
  -- Local extensions can be available only while elaborating the source. An incomplete parse
  -- cannot show that a candidate source left the warning enabled.
  if let some error := messages.toList.find? (·.severity == .error) then
    let detail ← error.data.toString
    IO.println s!"SORRY_SCAN {path}:{error.pos.line}:{error.pos.column}: could not check unfinished-proof warnings without elaborating the source ({oneLine detail})"

open Lean Elab in
unsafe def runAudit (freezing : Bool) (sourceList projectList moduleList : String) : IO UInt32 := do
  let .ok (sources : Array String) := Json.parse (← IO.FS.readFile sourceList) >>= fromJson?
    | throw <| IO.userError s!"cannot read the list of model sources: {sourceList}"
  let modules ← IO.FS.lines moduleList
  let project ← IO.FS.lines projectList
  -- Types print as they would in a file that opens these namespaces, which the frozen records keep.
  let text := String.join ((#["Lean"] ++ modules).toList.map (s!"import {·}\n")) ++ "open Lean Elab Command\n"
  let inputCtx := Parser.mkInputContext text "<audit>"
  let (header, parserState, messages) ← Parser.parseHeader inputCtx
  let (env, messages) ← processHeader header {} messages inputCtx
  -- An import that fails, such as two modules that declare one name, stops the audit with Lean's error.
  if ← printErrors messages then return 1
  let state ← IO.processCommands inputCtx parserState (Command.mkState env messages {})
  if ← printErrors state.commandState.messages then return 1
  for path in sources do
    auditSorryWarnings env path
  let (_, state) ← (Frontend.runCommandElabM (audit freezing project)).run { inputCtx } |>.run state
  return if ← printErrors state.commandState.messages then 1 else 0

open Lean Elab Command in
unsafe def analyze (path : String) : IO UInt32 := do
  let inputCtx := Parser.mkInputContext (← IO.FS.readFile path) path
  let (header, parserState, messages) ← Parser.parseHeader inputCtx
  let (env, messages) ← processHeader header {} messages inputCtx
  let state ← IO.processCommands inputCtx parserState (Command.mkState env messages {})
  let mut commands := #[]
  let mut instances := #[]
  for stx in state.commands do
    if let some instanceStx := stx.find? (·.isOfKind ``Parser.Command.instance) then
      if let (some start, some tail) := (instanceStx.getPos?, instanceStx.getTailPos?) then
        instances := instances.push (start.byteIdx, tail.byteIdx)
    let some start := stx.getPos? | continue
    let some tail := stx.getTailPos? | continue
    let propertyStx := stx.find? fun cmd =>
      cmd.isOfKind ``Parser.Command.guardCmd || cmd.isOfKind ``Parser.Command.example
    let property := match propertyStx with
      | some cmd => if cmd.isOfKind ``Parser.Command.guardCmd then "#guard" else "example"
      | none => ""
    let propertyStart := (propertyStx.bind Syntax.getPos?).getD start
    let propertyEnd := (propertyStx.bind Syntax.getTailPos?).getD tail
    commands := commands.push <| Json.mkObj [
      ("property", toJson property),
      ("statement", toJson (← propertyStx.mapM (statement state.commandState.infoState.trees))),
      ("start", point (inputCtx.fileMap.toPosition propertyStart)),
      ("end", point (inputCtx.fileMap.toPosition propertyEnd))]
  let (decls, _) ← (Frontend.runCommandElabM (declarations instances)).run { inputCtx } |>.run state
  let mut errors := #[]
  for msg in state.commandState.messages.toList do
    if msg.severity == .error then errors := errors.push (← msg.toJson)
  IO.println <| "AFV_LEAN " ++ (Json.mkObj [
    ("declarations", toJson decls), ("commands", toJson commands),
    ("errors", toJson errors)]).compress
  return 0

namespace Refutation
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
  if (command.find? (·.isOfKind ``Parser.Term.attributes)).isSome then
    fail "declaration attributes are outside the refutation fragment"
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
  -- Inspect syntax before processing imports, using the parser shared by both supported pins.
  if (header.raw.find? fun stx =>
      [``Parser.Module.import, ``Parser.Module.prelude, ``Parser.Module.moduleTk].contains stx.getKind).isSome then
    fail "explicit imports are outside the supported fragment, as are prelude and module headers"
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

private def candidateValue (type : Expr) (value : Json) : MetaM Expr := do
  if type.isConstOf ``Nat then
    let .ok number := value.getNat? | throwError "expected one natural number"
    return mkNatLit number
  let .ok (values : Array Nat) := fromJson? value | throwError "expected an array of natural record fields"
  let .const name [] := type | throwError "expected a flat record of naturals"
  let env ← getEnv
  let some info := getStructureInfo? env name | throwError "expected a flat record of naturals"
  let ctor := getStructureCtor env name
  unless info.fieldNames.size == values.size do throwError "wrong record field count"
  forallTelescope ctor.type fun fields result => do
    unless result == type && fields.size == values.size do throwError "unsupported record constructor"
    unless ← fields.allM (fun field => return (← inferType field).isConstOf ``Nat) do
      throwError "record fields must be naturals"
    return mkAppN (.const ctor.name []) (values.map mkNatLit)

private def candidateParts (property : ConstantInfo) (values : Array Json) : MetaM (Array Expr) := do
  unless property.levelParams.isEmpty do throwError "universe parameters are unsupported"
  forallTelescope property.type fun binders conclusion => do
    let mut data := #[]
    let mut actual := #[]
    let mut hypotheses := #[]
    for (binder, type) in ← typedBinders binders do
      let localDecl ← binder.fvarId!.getDecl
      unless localDecl.binderInfo.isExplicit do throwError "implicit binders are unsupported"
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
    return instantiated.push (mkNot conclusion)

private partial def expressionKey (term : Expr) : String :=
  reprStr (nameless (term.replace fun e => match e with
    | .mdata _ inner => some inner
    | _ => none))

-- Compare the elaborated objects, not their retained source or final dependency names.
private def declarationBody (info : ConstantInfo) : String × Array Expr × Array Name :=
  match info with
  | .defnInfo v => (reprStr ("definition", v.safety), #[v.value], v.all.toArray)
  | .thmInfo v => ("theorem", #[v.value], #[])
  | .opaqueInfo v => ("opaque " ++ toString v.isUnsafe, #[v.value], #[])
  | .ctorInfo v => (reprStr ("constructor", v.induct, v.cidx, v.numParams, v.numFields, v.isUnsafe), #[], #[v.induct])
  | .inductInfo v => (reprStr ("inductive", v.numParams, v.numIndices, v.numNested, v.isRec, v.isUnsafe, v.isReflexive), #[],
      (v.all ++ v.ctors).toArray)
  | .recInfo v => (reprStr ("recursor", v.numParams, v.numIndices, v.numMotives, v.numMinors, v.k, v.isUnsafe,
      v.rules.map fun rule => (rule.ctor, rule.nfields)), (v.rules.map (·.rhs)).toArray, v.all.toArray)
  | .axiomInfo v => ("axiom " ++ toString v.isUnsafe, #[], #[])
  | .quotInfo _ => ("quotient", #[], #[])

private def errorCount (messages : MessageLog) : Nat :=
  (messages.toList.filter (·.severity == .error)).length

private def retainedNames : Frontend.FrontendM (Array Name) := do
  let mut roots := #[]
  repeat
    let before ← Frontend.getCommandState
    if ← Frontend.processCommand then break
    let command := (← get).commands.back!
    if !(← keepCommand command) then continue
    let after ← Frontend.getCommandState
    if errorCount after.messages > errorCount before.messages then
      fail "a retained command did not elaborate cleanly"
    let names := after.env.constants.map₂.toList.filterMap fun (name, _) =>
      if before.env.constants.map₂.contains name then none else some name
    if command.isOfKind ``Parser.Command.declaration && names.isEmpty then
      fail "a retained declaration added no elaborated constants"
    roots := roots ++ names.toArray
  return roots

private def environmentRecord (env : Environment) (roots : Array Name)
    (inModel : Name → Bool) : IO Json := do
  let mut pending := roots
  let mut seen : NameSet := {}
  let mut records : Array Json := #[]
  let mut index := 0
  while index < pending.size do
    let name := pending[index]!
    index := index + 1
    if seen.contains name || !inModel name then continue
    seen := seen.insert name
    let some info := env.find? name | fail s!"missing retained dependency {name}"
    let (kind, bodies, dependencies) := declarationBody info
    let terms := #[info.type] ++ bodies
    if terms.any (fun term => term.hasSorry || term.hasMVar || term.hasFVar) then
      fail s!"retained declaration {name} contains an unresolved term"
    records := records.push (Json.mkObj [("name", toJson (reprStr name)), ("kind", toJson kind),
      ("levels", toJson (info.levelParams.map reprStr)), ("terms", toJson (terms.map expressionKey))])
    pending := pending ++ dependencies
    for term in terms do pending := pending ++ term.getUsedConstants
  return Json.mkObj [("roots", toJson (roots.map reprStr)), ("declarations", toJson records)]

private unsafe def sourceEnvironment (path moduleName : String) (requireClean : Bool) : IO Unit := do
  let input := Parser.mkInputContext (← IO.FS.readFile path) (moduleName.replace "." "/" ++ ".lean")
  let (header, parserState, messages) ← Parser.parseHeader input
  let opts := ({} : Options).setBool `Elab.async true
  let (env, messages) ← processHeader header opts messages input
  let (roots, state) ← (retainedNames { inputCtx := input }).run {
    commandState := Command.mkState (env.setMainModule moduleName.toName) messages opts
    parserState
    cmdPos := parserState.pos
  }
  if requireClean && state.commandState.messages.hasErrors then
    fail "the original model did not elaborate cleanly"
  let env := state.commandState.env
  let record ← environmentRecord env roots (fun name => !env.isImportedConst name)
  IO.println record.compress

private unsafe def compiledEnvironment (moduleName expected : String) : IO Unit := do
  let input ← IO.ofExcept (Json.parse (← IO.FS.readFile expected))
  let names : Array String ← IO.ofExcept (input.getObjVal? "roots" >>= fromJson?)
  let env ← importModules #[{ module := moduleName.toName }] {} (loadExts := true)
  let some index := env.getModuleIdx? moduleName.toName | fail "expected compiled module is missing"
  let inModel := fun name => env.getModuleIdxFor? name == some index
  let roots := env.constants.toList.filterMap fun (name, _) =>
    if inModel name && names.contains (reprStr name) then some name else none
  let record ← environmentRecord env roots.toArray inModel
  IO.println record.compress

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
  let values : Array Json ← IO.ofExcept (Json.parse input >>= fromJson?)
  withTheorem moduleName propertyName fun property => do
    let parts ← candidateParts property values
    let goal := parts.pop.foldr mkAnd parts.back!
    return (toJson #[← display (mkNot goal), ← display goal]).compress

private unsafe def parts (moduleName propertyName input : String) : IO Unit := do
  let values : Array Json ← IO.ofExcept (Json.parse input >>= fromJson?)
  withTheorem moduleName propertyName fun property => do
    let parts ← (← candidateParts property values).mapM fun part => do
      return #[← display part, ← display (mkNot part)]
    return (toJson parts).compress

private unsafe def keys (moduleName propertyName input : String) : IO Unit := do
  let values : Array Json ← IO.ofExcept (Json.parse input >>= fromJson?)
  withTheorem moduleName propertyName fun property => do
    let parts ← candidateParts property values
    let goal := parts.pop.foldr mkAnd parts.back!
    return (toJson (#[expressionKey (mkNot goal), expressionKey goal] ++
      parts.map (fun part => expressionKey (mkNot part)))).compress

private def naturals (raw : Json) : Except String (Array Json) := do
  let bounds ← raw.getArr?
  let [start, stop] := bounds.toList | throw "expected a pair of inclusive bounds"
  let first ← start.getNat?
  let last ← stop.getNat?
  if last < first || last - first >= 4096 then
    throw "invalid or excessive finite range"
  return (List.range (last - first + 1)).toArray.map fun offset => toJson (first + offset)

private def product (choices : Array (Array Json)) : Except String (Array (Array Json)) := do
  let mut rows := #[#[]]
  for values in choices do
    if rows.size * values.size > 4096 then throw "finite domain exceeds 4096 rows"
    rows := rows.flatMap fun row => values.map row.push
  return rows

private def arguments (raw : Json) : Except String (Array Json) := do
  let bounds ← raw.getArr?
  match bounds.toList with
  | [] => return #[Json.arr #[]]
  | Json.arr _ :: _ =>
    let choices ← bounds.mapM naturals
    return (← product choices).map Json.arr
  | _ => naturals raw

private def candidateGoal (property : ConstantInfo) (row : Array Json) : MetaM Expr := do
  let parts ← candidateParts property row
  return parts.pop.foldr mkAnd parts.back!

private unsafe def searchSignature (moduleName propertyName : String) : IO Unit := do
  withTheorem moduleName propertyName fun property => do
    unless property.levelParams.isEmpty do throwError "universe parameters are unsupported"
    forallTelescope property.type fun binders _ => do
      let mut shapes : Array Json := #[]
      for (binder, type) in ← typedBinders binders do
        let localDecl ← binder.fvarId!.getDecl
        unless localDecl.binderInfo.isExplicit do throwError "implicit binders are unsupported"
        if ← isProp type then continue
        if type.isConstOf ``Nat then
          shapes := shapes.push Json.null
        else
          let .const name [] := type | throwError "expected a flat record of naturals"
          let some info := getStructureInfo? (← getEnv) name | throwError "expected a flat record of naturals"
          let count := info.fieldNames.size
          let _ ← candidateValue type (Json.arr (Array.replicate count (toJson (0 : Nat))))
          shapes := shapes.push (toJson count)
      return (Json.arr shapes).compress

private def readSearchInput : IO Json := do
  IO.ofExcept (Json.parse (← (← IO.getStdin).getLine))

private unsafe def searchScreenTerms (moduleName propertyName : String) : IO Unit := do
  let request ← IO.ofExcept ((← readSearchInput).getArr?)
  let rows ← IO.ofExcept (request.mapM arguments >>= product)
  withTheorem moduleName propertyName fun property => do
    let result ← rows.mapM fun row => do
      return Json.arr #[Json.arr row, Json.str (← display (← candidateGoal property row))]
    return (Json.arr result).compress

private unsafe def searchNegativeTerms (moduleName propertyName : String) : IO Unit := do
  let rows : Array (Array Json) ← IO.ofExcept (fromJson? (← readSearchInput))
  if rows.size > 4096 then fail "finite domain exceeds 4096 rows"
  withTheorem moduleName propertyName fun property => do
    let result ← rows.mapM fun row => do
      let negative := mkNot (← candidateGoal property row)
      return Json.arr #[Json.arr row, Json.str (← display negative), Json.str (expressionKey negative)]
    return (Json.arr result).compress

private unsafe def searchKeys (moduleName : String) : IO Unit := do
  let names : Array String ← IO.ofExcept (fromJson? (← readSearchInput))
  let env ← importModules #[{ module := moduleName.toName }] {} (loadExts := true)
  let some index := env.getModuleIdx? moduleName.toName | fail "expected module is missing"
  let keys ← names.mapM fun name => do
    let name := name.toName
    unless env.getModuleIdxFor? name == some index && !isPrivateName name do
      fail "expected public certificate theorem from the selected module"
    let some (.thmInfo property) := env.find? name | fail "expected a certificate theorem"
    return expressionKey property.type
  IO.println (toJson keys).compress

end Refutation

unsafe def main (args : List String) : IO UInt32 := do
  enableInitializersExecution
  Lean.initSearchPath (← Lean.findSysroot)
  match args with
  | ["audit", sourceList, projectList, moduleList] => runAudit false sourceList projectList moduleList
  | ["audit", "--freeze", sourceList, projectList, moduleList] => runAudit true sourceList projectList moduleList
  | ["analyze", path] => analyze path
  | ["refute-environment", path, moduleName, mode] =>
    Refutation.sourceEnvironment path moduleName (mode == "original"); return 0
  | ["refute-compiled-environment", moduleName, expected] =>
    Refutation.compiledEnvironment moduleName expected; return 0
  | ["refute-keys", moduleName, property, candidate] => Refutation.keys moduleName property candidate; return 0
  | ["refute-key", moduleName, certificate] =>
    Refutation.withTheorem moduleName certificate (fun property => pure (Refutation.expressionKey property.type))
    return 0
  | ["refute-search-screen-terms", moduleName, property] =>
    Refutation.searchScreenTerms moduleName property; return 0
  | ["refute-search-signature", moduleName, property] =>
    Refutation.searchSignature moduleName property; return 0
  | ["refute-search-statement-key", moduleName, name] =>
    Refutation.withTheorem moduleName name (fun property => do
      return statementKey (← getEnv) property.levelParams property.type)
    return 0
  | ["refute-search-negative-terms", moduleName, property] =>
    Refutation.searchNegativeTerms moduleName property; return 0
  | ["refute-search-keys", moduleName] => Refutation.searchKeys moduleName; return 0
  | ["refute-retain", path] => Refutation.retain path; return 0
  | ["refute-derive", moduleName, property, candidate] => Refutation.derive moduleName property candidate; return 0
  | ["refute-parts", moduleName, property, candidate] => Refutation.parts moduleName property candidate; return 0
  | ["refute-type", moduleName, certificate] =>
    Refutation.withTheorem moduleName certificate (fun property => Refutation.display property.type)
    return 0
  | _ => throw <| IO.userError "usage: lean-analysis.lean audit [--freeze] <sources> <project-modules> <module-list> | analyze <source.lean>"
