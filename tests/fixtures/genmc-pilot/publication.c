#include <assert.h>
#include <pthread.h>
#include <stdatomic.h>

static atomic_int payload;
static atomic_int ready;

static void *writer(void *arg)
{
    (void)arg;
    atomic_store_explicit(&payload, 42, memory_order_relaxed);
#ifdef WEAKEN_RELEASE
    atomic_store_explicit(&ready, 1, memory_order_relaxed);
#else
    atomic_store_explicit(&ready, 1, memory_order_release);
#endif
    return NULL;
}

static void *reader(void *arg)
{
    (void)arg;
    if (atomic_load_explicit(&ready, memory_order_acquire) == 1) {
        int value = atomic_load_explicit(&payload, memory_order_relaxed);
        assert(value == 42);
#ifdef REACH_PUBLICATION
        assert(!"reader observed publication");
#endif
    }
    return NULL;
}

int main(void)
{
    pthread_t producer, consumer;
    assert(pthread_create(&producer, NULL, writer, NULL) == 0);
    assert(pthread_create(&consumer, NULL, reader, NULL) == 0);
    assert(pthread_join(producer, NULL) == 0);
    assert(pthread_join(consumer, NULL) == 0);
}
