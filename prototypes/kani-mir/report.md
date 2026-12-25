# Leave the comparison of MIR out of the Kani checker

**Recommendation.** Leave it out. The compiler can say where Kani's build differs from the builds that ship, but that answer cannot replace the text reader and adds little beside it.

I tested two versions. The full comparison sets Kani's build against all four builds that ship. The small comparison looks only for what `cfg(kani)` changes.

- **Neither can replace the reader.** They see one target, one set of features and no types. Of the reader's 247 lines in 770 published packages, 37 are about code that they do not see.
- **The full comparison is noisy.** In the same packages it lists 82 places that the reader does not. 41 of them are noise.
- **The small comparison is quiet, but it found nothing new in real code.** Four of the tested packages use `cfg(kani)`, and the reader already lists the cause of each line there. The comparison costs about 540 lines of Python and two more compiler runs for each package.

The tests did show a gap in the reader, and a text rule can close most of it.

## Items of Kani's own can make a check pass wrongly

The reader takes an item that only Kani's build has for harmless ([`kani_swaps.py`](../../skills/formal-verify/scripts/kani_swaps.py), line 502). That is not always right. `gaps.py` builds 14 harnesses that claim something false about the shipped code. The checker prints `PASS` for all of them and no line about the cause.

The most plausible form is a stand-in that a crate gives Kani because the real code is slow to check:

```rust
#[cfg(kani)]
use crate::model::Vec;
```

The shipped code gets `Vec` from the prelude, so nothing in the crate says `cfg(not(kani))`.

| | Trial rule, `own_items.py` | Small comparison, `kani_only.py` | Both |
| --- | --- | --- | --- |
| Gaps that get a line, of 14 | 10 | 9 | 13 |
| New causes in the four packages that use `cfg(kani)` | 0 | 0 | 0 |
| Lines of Python | 316 | about 540 | about 860 |
| Added compiler runs for each package | none | 2 | 2 |

No package tested here has one of the 14 gaps. A wrong `PASS` is still the worst result that a checker can give, and the rule adds no compiler run. So I would add the rule and not the comparison.

**What speaks for the comparison.** It resolves names as the compiler does, and a name can mislead the rule. But it reads text as well. While this prototype was tested, it left out whole programs and constants without a message.

**Three decisions are open:**

1. Add the trial rule to the reader, so that it prints a `DIFFERS` line for 10 of the 14 gaps.
2. Teach the reader that a `?` inside `debug_assert!` can leave the function in debug builds only. That adds 13 lines in 1,049 published packages. 11 of them are real, 8 by their MIR and 3 by reading the code, and 2 are false.
3. Keep this folder as a test of the reader, or drop the branch. The checker does not use it.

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
- A name that a build script sets for Kani shows up only when Cargo runs once more without `cfg(kani)`. None of the 168 build scripts among the published packages reads `CARGO_CFG_KANI`.

### 2. Modules that need the `kani` crate compile, and only shipped functions count

The repeated call keeps Kani's library and the `kani` crate, so a harness module compiles in Kani's build. The other builds do not have that module. The comparison ignores a function that only Kani's build has, and it compares every function that ships. A package that does not compile without `cfg(kani)` gives a `NOT COMPARED` line and exit status 1.

### 3. The small comparison does 11 to 13 times the reader's work on large packages

| Billions of instructions | Two small packages, 39 lines | A project, 40,998 lines | `regex-automata`, 65,228 lines |
| --- | --- | --- | --- |
| The reader | 0.02 | 5.9 | 2.3 |
| The small comparison and its 2 compiler runs | 1.6 | 63.6 | 29.2 |
| The full comparison and its 5 compiler runs | 4.0 | 265.0 | 118.8 |

The table counts instructions because the computer was busy. The load average was 18 to 28 on 18 cores when the last run ended. In three runs the counts of the compiler moved by less than 2%, while its CPU time for the small comparison of `regex-automata` ranged from 2.0 to 5.3 seconds.

CPU time is therefore an upper limit. In the last run the small comparison took 0.2, 5.2 and 2.1 seconds. Kani's own discovery run, which the checker makes anyway, took 8.7, 37.3 and 3.2 seconds. The wrapper adds about 0.5 billion instructions for each crate that Cargo compiles, because it starts Python.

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
| Only the reader | 72 lines | 33 where Kani's build can only stop, 32 for another target or a feature that is off, 5 types, fields or imports, 2 parts of a listed difference |
| Only the full comparison | 82 places | 41 noise, 22 real effects of debug code, 17 uses of a swapped macro, 2 that follow from a listed line |

### Real code that uses Kani has none of the 14 gaps

Four of the tested packages use `cfg(kani)`: `half` 2.7.1, `zerocopy` 0.8.54 and 0.8.66, and a project that is not in the registry. What only Kani's build has there are modules and functions. One module stands in for `std::thread`, and the reader lists the shipped import beside it. The small comparison lists two lines in each `zerocopy` and four in the project. The trial rule lists nothing.

### A name can mislead the trial rule

Four packages say little about noise. As a harder test, `planted.py` replaces every feature condition in 1,002 published packages by `kani`. The rule then lists 384 of 49,806 items that only Kani's build has. I read 40 of these lines, at most one for each package and name:

| The rule says that the item | Lines read | Right |
| --- | --- | --- |
| replaces a default, is a destructor or moves the number of a variant | 22 | 22 |
| has a name that shipped code uses | 18 | 3 |

Most of the 15 wrong lines come from code about features. A macro hides the condition of a use, or a derive macro has the name of a trait. Items for Kani may mislead the rule less often, but this test cannot show that.

### The 14 gaps by form

| What only Kani's build has | Forms | Trial rule | Small comparison |
| --- | --- | --- | --- |
| A destructor | 1 | yes | yes |
| A macro or an import that hides a name of the prelude, the standard library or a glob import | 4 | yes | yes |
| A method that hides one of a trait | 1 | yes | yes |
| An import of a whole module, or a macro from one | 2 | no | yes |
| A method of another trait, which the compiler finds first | 1 | no | yes |
| A default method, a default constant, a variant or a `repr` | 4 | yes | no |
| A field that changes a size | 1 | no | no |

The full comparison finds the same nine as the small one. It also finds the seven differences of the probe that come from debug builds, of which the reader lists one.

Contracts, loop invariants, `Arbitrary` and `Invariant` change nothing that ships. The trial rule and the small comparison print nothing for them.

`forms.txt` has 53 cases, 52 of them from the reader's own tests. The full comparison agrees there with the reader wherever the compiler has code to compare, and it lists one line too many. The small comparison lists all 31 functions there that `cfg(kani)` changes.

## Limits

- Both comparisons see one target and one set of features. The reader and the trial rule see all of them.
- Neither comparison sees a type, a field, an import or an unused macro, unless a function changes with it.
- Kani also compiles packages from the registry with `cfg(kani)`. The reader, the trial rule and `kani_only.py` skip them. `compare.py --package NAME-VERSION` compares one.
- The full comparison takes a check for harmless when it calls a function through shared references. It misses a change through a type that hides a `Cell`.
- The trial rule looks for a use of a name in the file of the item only.
- The text of MIR can change with each toolchain. Both comparisons are written for the toolchain of Kani 0.68.0.

## Repeat the numbers

```shell
python3 prototypes/kani-mir/gaps.py                     # the 14 gaps and the other constructed crates, with every check
python3 prototypes/kani-mir/forms.py                    # the 53 cases
python3 prototypes/kani-mir/pool.py                     # the 21 packages, or NAME-VERSION for others
python3 prototypes/kani-mir/planted.py --draw 40        # the trial rule on packages with planted conditions
python3 prototypes/kani-mir/timing.py CRATE             # what each step costs, on macOS
python3 prototypes/kani-mir/compare.py CRATE            # the full comparison
python3 prototypes/kani-mir/kani_only.py CRATE          # the small comparison
python3 prototypes/kani-mir/own_items.py FOLDER         # the trial rule
```

The numbers are from 25 December 2026, with the reader of `main` at `c63c7171`. The computer is an Apple M5 Pro with 18 cores and 64 GB.
