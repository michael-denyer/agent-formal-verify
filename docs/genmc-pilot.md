# GenMC weak-memory pilot

**Decision. Defer integration.** GenMC v0.20.0 distinguished release/acquire publication from a relaxed store under RC11 on Ubuntu and macOS. The same version stopped at a `memcpy` call in the pinned C ring buffer before it could check the target's FIFO guarantee.

## Publication controls

The [fixture](../tests/fixtures/genmc-pilot/publication.c) starts a writer and a reader. The writer stores `42` into an atomic payload and publishes an atomic ready flag. The reader checks the payload only after reading `ready == 1`. The payload and flag start at zero. The reader tries once, so an execution where it sees no publication is valid. The source bounds the program to one publication and one reader attempt. Verification used one checker worker, with no schedule bound or estimation.

| Run | Ubuntu exit and elapsed | macOS exit and elapsed | Result |
| --- | --- | --- | --- |
| Release store and acquire load | 0, 0.051 s | 0, 0.10 s | Completed exploration of two executions. The reader never saw the old payload after publication. |
| Publication witness | 42, 0.039 s | 42, 0.06 s | Reached the deliberate witness assertion after the reader saw both `ready == 1` and `payload == 42`. |
| Weaken the ready store to relaxed | 42, 0.029 s | 42, 0.06 s | Failed `value == 42`. The reader acquired `ready == 1` from the relaxed store and read the initial `payload == 0`. |
| Interrupt the release run | 124, 0.003 s | 124, 0.01 s | GNU `timeout` logged that it sent TERM after a 1 ms limit. GenMC printed no completion diagnostic. This run yields no verdict. |

The two deliberate failures share exit code 42. Use the assertion and the read values to identify which behavior the checker found. These results concern the fixture under RC11, the selected model of allowed concurrent reads and writes.

From the repository root, run the three GenMC commands individually. The second and third are expected to exit with code 42. Use GNU `gtimeout` in place of `timeout` on macOS if installed.

```sh
fixture=tests/fixtures/genmc-pilot/publication.c
genmc --rc11 --disable-mm-detector --disable-estimation --print-error-trace "$fixture"
genmc --rc11 --disable-mm-detector --disable-estimation --print-error-trace -- -DREACH_PUBLICATION "$fixture"
genmc --rc11 --disable-mm-detector --disable-estimation --print-error-trace -- -DWEAKEN_RELEASE "$fixture"
timeout --verbose --signal=TERM --kill-after=1 0.001 \
  genmc --rc11 --disable-mm-detector --disable-estimation --print-error-trace "$fixture"
```

## Clean install attempts

Both builds used GenMC v0.20.0 at commit `fab5bba7d9efaf76990227c2f59d62c11c7ea2a3`. [GenMC v0.20.0 build instructions](https://github.com/MPI-SWS/genmc/blob/v0.20.0/README.md#building-from-source)

Use a new scratch directory for the checkout, build and installation. On Ubuntu, install the prerequisites before cloning GenMC. The `curl` package is for downloading the real-target header later.

```sh
sudo apt-get update
sudo apt-get install --no-install-recommends ca-certificates curl git cmake ninja-build gcc-14 g++-14 libffi-dev \
  clang-19=1:19.1.1-1ubuntu1~24.04.2 llvm-19=1:19.1.1-1ubuntu1~24.04.2 llvm-19-dev=1:19.1.1-1ubuntu1~24.04.2
```

Clone and check the source pin on either platform.

```sh
git -c advice.detachedHead=false clone --depth 1 --branch v0.20.0 https://github.com/MPI-SWS/genmc genmc
test "$(git -C genmc rev-parse HEAD)" = fab5bba7d9efaf76990227c2f59d62c11c7ea2a3
```

### Ubuntu

Ubuntu 24.04.5 LTS on aarch64 in a clean VMPal guest with six virtual CPUs and 8 GiB of RAM. Ubuntu packages supplied LLVM and Clang 19.1.1, GCC 14.2.0, CMake 3.28.3 and Ninja 1.11.1. Installing the build prerequisites after updating the index took 32.7 seconds. Configuring and building GenMC with four jobs took about 90 seconds. No source or installation patches were needed.

```sh
cmake -S genmc -B build -G Ninja -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_C_COMPILER=gcc-14 -DCMAKE_CXX_COMPILER=g++-14 \
  -DCMAKE_PREFIX_PATH=/usr/lib/llvm-19 -DCMAKE_INSTALL_PREFIX="$PWD/install"
cmake --build build --parallel 4
cmake --install build
export PATH="$PWD/install/bin:$PATH"
genmc --version
```

### macOS

macOS 27.0.1 on arm64 with Xcode's Apple Clang 21.0.0 and SDK 27.2. The pilot unpacked the arm64 Golden Gate Homebrew LLVM 21.1.8_1 bottle and Kitware CMake 4.1.3 in the scratch directory. Download, checksum verification and unpacking took about 30 seconds with both downloads running concurrently. The host already had Homebrew zstd 1.6.0.

The raw LLVM bottle retains Homebrew's installation-path placeholder. With a shell-local `DYLD_LIBRARY_PATH` alone, the Clang subprocess failed to load a zstd symbol and GenMC exited 5. Relocating the zstd dependency in the scratch copy of `libLLVM.dylib` and applying an ad-hoc signature let the same checker commands complete. [Homebrew LLVM packages](https://formulae.brew.sh/formula/llvm@21) · [Kitware CMake release](https://github.com/Kitware/CMake/releases/tag/v4.1.3)

With the temporary library path, GenMC reported LLVM 21.1.8. A second clean configure and build with six jobs took about 33 seconds. The publication checks reproduced the Ubuntu outcomes.

```sh
curl -fsSL -o llvm.tar.gz -H 'Authorization: Bearer QQ==' \
  'https://ghcr.io/v2/homebrew/core/llvm/21/blobs/sha256:47ec474083c17dcd646723068669418c4cc2acc31162b16eebcf5cab47dbc055'
curl -fsSL -o cmake.tar.gz \
  https://github.com/Kitware/CMake/releases/download/v4.1.3/cmake-4.1.3-macos-universal.tar.gz
shasum -a 256 -c <<'CHECKSUMS'
47ec474083c17dcd646723068669418c4cc2acc31162b16eebcf5cab47dbc055  llvm.tar.gz
c49928ef376f563214902d0a9b5de619febc7d3cef9a42b8ce8e208911d3e50b  cmake.tar.gz
CHECKSUMS
tar -xzf llvm.tar.gz
tar -xzf cmake.tar.gz
zstd_prefix=$(brew --prefix zstd)
install_name_tool -change '@@HOMEBREW_PREFIX@@/opt/zstd/lib/libzstd.1.dylib' \
  "$zstd_prefix/lib/libzstd.1.dylib" ./llvm@21/21.1.8_1/lib/libLLVM.dylib
codesign --force --sign - ./llvm@21/21.1.8_1/lib/libLLVM.dylib
export DYLD_LIBRARY_PATH="$zstd_prefix/lib:$PWD/llvm@21/21.1.8_1/lib"
./cmake-4.1.3-macos-universal/CMake.app/Contents/bin/cmake -S genmc -B build \
  -DCMAKE_BUILD_TYPE=Release -DCMAKE_PREFIX_PATH="$PWD/llvm@21/21.1.8_1;$zstd_prefix" \
  -DCMAKE_INSTALL_PREFIX="$PWD/install"
./cmake-4.1.3-macos-universal/CMake.app/Contents/bin/cmake --build build --parallel 6
./cmake-4.1.3-macos-universal/CMake.app/Contents/bin/cmake --install build
export PATH="$PWD/install/bin:$PATH"
genmc --version
```

Run the controls from the repository root in the same shell to keep the temporary library path.

## Real target

The target was Angelo Haller's ISC-licensed C11 single-producer, single-consumer ring buffer, pinned to commit `3f00a990063332771e1e6380cbe2613ba09da862`. A caller needs successful reads to return the bytes the writer published, in order. The harness called the unmodified `ringbuf_new`, `ringbuf_write`, `ringbuf_read` and `ringbuf_free` functions. It used a two-byte queue, two single-byte writes of distinct values and two single-byte read attempts. It had no retries or slot reuse. [Upstream ring buffer](https://github.com/szanni/ringbuf/tree/3f00a990063332771e1e6380cbe2613ba09da862) · [ISC license](https://github.com/szanni/ringbuf/blob/3f00a990063332771e1e6380cbe2613ba09da862/LICENSE)

On Ubuntu the run took 0.042 seconds and exited 17. GenMC compiled the harness and warned it could not promote a variable-length memory intrinsic. After transformation it stopped with `ERROR: Invalid call to memcpy()!`. The run supplies no FIFO verdict. Replacing that call would require evidence that the replacement preserves the production memory accesses. This pilot leaves the header unmodified.

To reproduce, download the pinned header into a scratch directory and save the harness below there as `ringbuf-harness.c`. Verify the digest before using the header.

```sh
curl -fsSL -o ringbuf.h \
  https://raw.githubusercontent.com/szanni/ringbuf/3f00a990063332771e1e6380cbe2613ba09da862/ringbuf.h
printf '%s\n' '75f83044aa4c4da0def182b580ff7c35cb7fa58b9acf5f5ef7328f52f930fea6  ringbuf.h' |
  sha256sum -c
genmc --rc11 --disable-mm-detector --disable-estimation --print-error-trace ringbuf-harness.c
```

```c
#include <assert.h>
#include <pthread.h>

#include "ringbuf.h"

enum { ItemCount = 2 };
static const uint8_t expected[ItemCount] = {42, 73};

static void *writer(void *arg)
{
    struct ringbuf *ring = arg;
    for (size_t i = 0; i < ItemCount; ++i) {
        uint8_t byte = expected[i];
        assert(ringbuf_write(ring, &byte, 1) == 1);
    }
    return NULL;
}

static void *reader(void *arg)
{
    struct ringbuf *ring = arg;
    size_t received = 0;

    for (size_t attempt = 0; attempt < ItemCount; ++attempt) {
        uint8_t byte;
        if (ringbuf_read(ring, &byte, 1) == 1) {
            assert(byte == expected[received]);
            ++received;
        }
    }
#ifdef REACH_BOTH_READS
    assert(received != ItemCount);
#endif
    return NULL;
}

int main(void)
{
    struct ringbuf *ring = ringbuf_new(ItemCount);
    assert(ring != NULL);

    pthread_t producer, consumer;
    assert(pthread_create(&producer, NULL, writer, ring) == 0);
    assert(pthread_create(&consumer, NULL, reader, ring) == 0);
    assert(pthread_join(producer, NULL) == 0);
    assert(pthread_join(consumer, NULL) == 0);
    ringbuf_free(ring);
}
```
