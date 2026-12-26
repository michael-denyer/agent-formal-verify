# Leave the comparison of MIR out of the Kani checker

**Recommendation.** Leave it out. The compiler can say where Kani's build differs from the builds that ship, but that answer cannot replace the text reader and adds little beside it.

I tested two versions. The full comparison sets Kani's build against all four builds that ship. The small comparison looks only for what `cfg(kani)` changes.

- **Neither can replace the reader.** They see one target, one set of features and no types. Of the reader's 247 lines in 770 published packages, 37 are about code that they do not see.
- **The full comparison is noisy.** In the same packages it lists 82 places that the reader does not. 41 of them are noise.
- **The small comparison is quiet, but it found nothing new in real code.** Four of the tested packages use `cfg(kani)`, and the reader already lists the cause of each line there. The comparison costs about 540 lines of Python and two more compiler runs for each package. To see names from build scripts, it also needs one more `cargo check`, which takes longer than the comparison itself.

The tests did show two gaps in the reader. In both, a harness passes although its claim about the shipped code is false. Both are rare. [Pull request 760](https://github.com/michael-denyer/agent-formal-verify/pull/760) and [pull request 761](https://github.com/michael-denyer/agent-formal-verify/pull/761) give the reader a small text rule for each. This report describes the reader before those rules.

## Items of Kani's own can make a check pass wrongly

The reader takes an item that only Kani's build has for harmless ([`kani_swaps.py`](../../skills/formal-verify/scripts/kani_swaps.py), line 502). That is not always right. `gaps.py` builds 14 harnesses that claim something false about the shipped code. The checker prints `PASS` for all of them and no line about the cause. No package tested here has one of these gaps.

The most plausible form is a stand-in that a crate gives Kani because the real code is slow to check:

```rust
#[cfg(kani)]
use crate::model::Vec;
```

The shipped code gets `Vec` from the prelude, so nothing in the crate says `cfg(not(kani))`. The [Rust guide](../../skills/formal-verify/references/rust-helpers.md) tells an agent to name such a stand-in as an assumption. It does not mention the other forms.

`own_items.py` is a trial of a text rule for such items, and it has three parts. To see its noise, I replaced every feature condition in 1,002 published packages by `kani` and read 40 of the 384 lines that the rule then prints. A line is new when it is right and the reader does not list the difference already. The small comparison has no such count, because it would have to compile the changed packages.

| Check | Gaps found, of 14 | Lines in those packages | New | Listed already | Wrong |
| --- | --- | --- | --- | --- | --- |
| Rule for destructors, replaced defaults and a `repr` | 4 | 120 | 12 | 2 | 1 |
| Rule for variants of an `enum` | 1 | 116 | 1 | 0 | 6 |
| Rule for names | 5 | 148 | 0 | 2 | 16 |
| Small comparison, `kani_only.py` | 9 | not measured | | | |

- **The first part of the rule is worth adding.** It is precise and runs no compiler. It takes about 90 of the trial's 316 lines.
- **Names need the compiler.** The rule for names finds the stand-in above, but most of its lines are wrong. The small comparison finds the stand-in too. It printed 4 lines in 770 unchanged packages, and all 4 are right. Together with the first part of the rule it finds 12 of the 14 gaps.

The gap counts favour the rule, because I wrote and corrected it with these 14 forms at hand. The small comparison has faults of its own. While this prototype was tested, it left out whole programs and constants without a message.

## A debug assertion can return from the function

The reader does not read the argument of a `debug_assert!`. Nearly every debug assertion can only stop the program. One with a `?` can also return from the function, and only debug builds have that return. This line is from `object` 0.40.0:

```rust
debug_assert!(self.symbol(index)?.has_aux_file());
```

For a null symbol, Kani's build returns an error there and a release build goes on. `gaps.py` has a small crate of this form. The checker prints `PASS` for a harness that claims the error. The guide mentions a value that a debug check changes, but no early return.

The reader's own function `leaves` already recognizes such code, so a rule needs little more than a search for `debug_assert!`. The local registry has 7,970 debug assertions in 1,064 packages, and the rule adds 12 lines:

| Lines | What the `?` does | Packages |
| --- | --- | --- |
| 4 | It can return | `object` (2), `tokio`, `zip` |
| 6 | It never returns, because earlier code has ruled out the error | `wasmparser` (4), `der` (2) |
| 2 | It is part of a macro pattern and no operator, which a rule can tell apart | two versions of `zerocopy` |

In the packages here that use Kani, the rule adds only the two wrong lines of `zerocopy`.

## Two decisions are open

The rule for debug assertions is in [pull request 760](https://github.com/michael-denyer/agent-formal-verify/pull/760), and the first part of the rule for items of Kani's own is in [pull request 761](https://github.com/michael-denyer/agent-formal-verify/pull/761). With them the checker prints a `DIFFERS` line for the early return and for 4 of the 14 gaps. The harnesses still get `PASS`.

1. Add the small comparison as an extra check after all. That is worth its cost only if you expect stand-ins like `Vec` above and the sentence in the guide is not enough.
2. Keep this folder as a test of the reader, or drop the branch. The checker does not use it.

## How the comparison works

`compare.py` runs Cargo with a `RUSTC_WRAPPER` that logs each call of the compiler. It then repeats the call of each local package with the `rustc` of Kani's toolchain and `-Zunpretty=mir`, once for each build. MIR is the compiler's simplified form of a function, and each statement in it carries a file, a line and a column.

There are two comparisons:

- **The full comparison**, `compare.py`, compares Kani's build with all four builds that ship. It pairs statements that have the same place in the source and has rules for harmless differences. It takes 1,549 lines.
- **The small comparison**, `kani_only.py`, compares the text of each function in Kani's build and in one debug build. Only `cfg(kani)` separates the two builds, so this shows what `cfg(kani)` changes and nothing else.

## The five answers

### 1. The MIR of the crate alone is one compiler call away

The logged call holds all that the repetition needs: the options, the features, the variables of Cargo and the names from the build script. The dependencies are those that Kani has just compiled. Nothing is downloaded, and a package with dependencies and a build script works like any other.

- `--emit=mir` prints the same bytes for 29% more instructions (`regex-automata`). After a plain `cargo check` it fails with `missing optimized MIR`.
- `kani-compiler` prints the same bytes as `rustc`, so it is not needed.
- A name that a build script sets for Kani shows up only when Cargo runs once more without `cfg(kani)`. `--from builds` makes that run. Without it, both sides get the names of Kani's run, and the comparison misses the difference without a message. `gaps.py` has two such build scripts, one of them with `cfg_aliases!`.
- None of the 171 build scripts in the local registry reads `CARGO_CFG_KANI`, but three public ones do. [cralloc](https://github.com/bpowers/cralloc) sets a name for Linux only, and [osiris](https://github.com/OsirisRTOS/osiris) sets one for targets without an operating system. [alkahest](https://github.com/alkahest-cas/alkahest) needs a variable of its own and then adds loop invariants. As I read these scripts, a comparison on this Mac would show none of the three, even with the extra run. The reader lists the line about Kani in each.

### 2. Modules that need the `kani` crate compile, and only shipped functions count

The repeated call keeps Kani's library and the `kani` crate, so a harness module compiles in Kani's build. The other builds do not have that module, so there is nothing to compare it with. A package that does not compile without `cfg(kani)` gives a `NOT COMPARED` line and exit status 1.

| Functions in 770 published packages | Count | What happens to them |
| --- | --- | --- |
| In Kani's build and in the debug build | 419,066 | Both comparisons compare them |
| Only in Kani's build | 1,275, all in the three packages that use `cfg(kani)` | The small comparison skips them, and the full one lists only destructors and members of a shipped trait `impl` |
| Only in the debug build | 2, one in each `zerocopy` | Both comparisons list them |

### 3. The small comparison does 11 to 13 times the reader's work on large packages

| Billions of instructions | Two small packages, 39 lines | A project, 40,998 lines | `regex-automata` 0.4.19, 65,228 lines |
| --- | --- | --- | --- |
| The reader | 0.02 | 5.9 | 2.3 |
| The small comparison and its 2 compiler runs | 1.6 | 63.6 | 29.3 |
| The full comparison and its 5 compiler runs | 4.0 | 264.9 | 119.0 |

The table counts instructions because the computer was busy. The load average was 9 to 13 on 18 cores during this run, and higher in earlier ones. Between runs the counts of the compiler moved by less than 2%, while its CPU time for the small comparison of `regex-automata` ranged from 2.0 to 5.3 seconds.

CPU time is therefore an upper limit. In this run the reader took 0.00, 0.23 and 0.09 seconds, and the small comparison took 0.1, 4.8 and 2.1 seconds. Kani's own discovery run, which the checker makes anyway, took 5.9, 28.4 and 2.9 seconds. The wrapper adds about 0.5 billion instructions for each crate that Cargo compiles, because it starts Python.

The table leaves out the extra `cargo check` that names from build scripts need. From an empty target folder it took 5.7, 15.3 and 2.3 CPU seconds, each time more than the small comparison. I did not count its instructions, because build scripts start other programs too.

### 4. Two of three functions differ in text, and five rules remove almost all of the noise

The table counts the functions of 21 published packages whose code in Kani's build differs from the default release build. `pool.txt` names the packages. Eleven are among the twelve with at least 7 lines from the reader. Ten are among the twelve with at least 44 debug assertions and no line from the reader.

| After this rule | Functions that differ, of 25,829 |
| --- | --- |
| None, the text alone | 17,570 |
| Pair statements by their place in the source | 5,645 |
| Ignore the clean-up after a panic | 808 |
| Put in the values that the compiler knows | 779 |
| Ignore checks that call nothing | 653 |
| Ignore checks that only call functions which read | 119 |

110 of the last 119 have a real difference and 9 are noise.

Kani's build and the debug build that aborts on a panic need almost no rules. In 767 of 770 packages every function that ships has the same text in both. The small comparison uses this pair.

### 5. A difference has a file and a line

The output keeps the form `DIFFERS <file>:<line> under Kani: <code>`. Of 315 places in the published packages, 303 name the line of the code itself. The other 12 name the line of the function, because the code comes from a macro or a derive elsewhere.

The comparison names the statement, and the reader names the attribute above it or the code. Of the reader's 247 lines, 34 have a place on the same line and 117 more have one within three lines.

## What each check finds

### In published packages, half of what only the full comparison lists is noise

The local registry has 1,064 packages. 770 of the 774 that Cargo could resolve offline compile here. They have 5,049,691 lines, and 419,066 functions are in both Kani's build and a debug build. The target is `aarch64-apple-darwin`, with the features that Cargo picks.

| Listed by | Count | What they are |
| --- | --- | --- |
| Both | 175 lines of the reader, 233 places of the comparison | The same differences |
| Only the reader | 72 lines | 33 where Kani's build can only stop, 31 for another target or a feature that is off, 6 types, fields, imports or unused macros, 2 parts of a listed difference |
| Only the full comparison | 82 places | 41 noise, 22 where debug code does more than check, 17 uses of a swapped macro, 2 that follow from a listed line |

`only-one.txt` names the lines and places of the last two rows, each with the class that I gave it by hand. In 6 of the 22, debug code has a `?` that never returns.

### Real code that uses Kani has none of the 14 gaps

Four of the tested packages use `cfg(kani)`: `half` 2.7.1, `zerocopy` 0.8.54 and 0.8.66, and a project that is not in the registry. What only Kani's build has there are modules and functions. One module stands in for `std::thread`, and the reader lists the shipped import beside it. The small comparison lists two lines in each `zerocopy` and four in the project. The trial rule lists nothing.

### Most lines of the trial rule about names are wrong

Four packages say little about noise. `planted.py` therefore replaces every feature condition in 1,002 published packages by `kani`, which gives 49,806 items that only Kani's build has. The rule lists 384 of them. I read 40 of these lines, at most one for each package and name, and `planted.txt` has the verdicts.

- **Destructors and replaced defaults.** 14 of 15 lines are right. The reader lists 2 of those already, because the trial does not recognize the shipped version beside them. No line is about a `repr`.
- **Variants.** An added variant moves the numbers of those after it, but in 6 of 7 cases no code reads the number, or only a derived `Hash` does.
- **Names.** 16 of 18 lines are wrong, and the reader lists the other 2 already. In 7 of the 16 a macro hides the condition of the use. Code for Kani may mislead the rule less often, but this test cannot show that.

### The 14 gaps by form

| What only Kani's build has | Forms | Part of the rule that finds it | Small comparison |
| --- | --- | --- | --- |
| A destructor | 1 | first | yes |
| A default method, a default constant or a `repr` | 3 | first | no |
| A variant that moves the numbers of others | 1 | variants | no |
| A macro or an import that hides a name of the prelude, the standard library or a glob import | 4 | names | yes |
| A method that hides one of a trait | 1 | names | yes |
| An import of a whole module, or a macro from one | 2 | none | yes |
| A method of another trait, which the compiler finds first | 1 | none | yes |
| A field that changes a size | 1 | none | no |

The full comparison finds the same nine as the small one. It also finds the seven differences of the probe that come from debug builds, of which the reader lists one.

Contracts, loop invariants, `Arbitrary` and `Invariant` change nothing that ships. The trial rule and the small comparison print nothing for them.

`forms.txt` has 57 cases, 56 of them from the reader's own tests. The full comparison agrees there with the reader wherever the compiler has code to compare, and it lists one line too many. The small comparison lists all 36 functions there that `cfg(kani)` changes.

## Limits

- Both comparisons see one target and one set of features. The reader and the trial rule see all of them.
- Neither comparison sees a type, a field, an import or an unused macro, unless a function changes with it.
- Kani also compiles packages from the registry with `cfg(kani)`. The reader, the trial rule and `kani_only.py` skip them. `compare.py --package NAME-VERSION` compares one.
- The full comparison takes a check for harmless when it calls a function through shared references. It misses a change through a type that hides a `Cell`.
- The trial rule looks for a use of a name in the file of the item only.
- The text of MIR can change with each toolchain. Both comparisons are written for the toolchain of Kani 0.68.0.

## Repeat the numbers

```shell
python3 prototypes/kani-mir/gaps.py                     # the gaps and the other constructed crates, with every check
python3 prototypes/kani-mir/forms.py                    # the 57 cases
python3 prototypes/kani-mir/pool.py                     # the 21 packages, or NAME-VERSION for others
python3 prototypes/kani-mir/planted.py --draw 40        # the trial rule on packages with planted conditions
python3 prototypes/kani-mir/timing.py CRATE             # what each step costs, on macOS
python3 prototypes/kani-mir/compare.py CRATE            # the full comparison
python3 prototypes/kani-mir/kani_only.py CRATE          # the small comparison
python3 prototypes/kani-mir/own_items.py FOLDER         # the trial rule
```

No script here repeats three things:

- The run over 770 packages, which used a driver of its own. `pool.py` prints the same columns for any package of the registry that you name.
- The judgment which differences are noise and which are real. I made it by hand.
- The 12 lines about `?`. They come from the reader's own function `leaves`, which I ran on the arguments of `debug_assert!`. I read the code around each.

The numbers are from 25 December 2026. The cost table and the 57 cases used the reader of `main` at `b06daf0d`, and all other numbers come from the one at `c63c7171`. Both list the same lines for all 1,064 packages and for the crates of `gaps.py`. The older one stops with an error on one of the 57 cases, the one with a setting named `path`. The computer is an Apple M5 Pro with 18 cores and 64 GB.
