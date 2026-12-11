// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only

#include <assert.h>
#include "mailbox.h"

static pthread_mutex_t entering = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t ready = PTHREAD_COND_INITIALIZER;
static pthread_cond_t *waiting_on;
static pthread_mutex_t *waiting_with;

int probe_cond_wait(pthread_cond_t *condition, pthread_mutex_t *mutex)
{
    pthread_mutex_lock(&entering);
    waiting_on = condition;
    waiting_with = mutex;
    pthread_cond_signal(&ready);
    pthread_mutex_unlock(&entering);
    return pthread_cond_wait(condition, mutex);
}

static void *put(void *arg)
{
    assert(mailbox_put(arg, 7) == -1);
    return NULL;
}

static void *take(void *arg)
{
    int value;
    assert(mailbox_take(arg, &value) == -1);
    return NULL;
}

static void check_close(void *(*waiter)(void *), bool full)
{
    struct mailbox mailbox;
    mailbox_init(&mailbox);
    if (full)
        assert(mailbox_put(&mailbox, 5) == 0);

    waiting_on = NULL;
    pthread_t thread;
    assert(pthread_create(&thread, NULL, waiter, &mailbox) == 0);
    pthread_mutex_lock(&entering);
    while (!waiting_on)
        pthread_cond_wait(&ready, &entering);
    assert(waiting_on == &mailbox.changed && waiting_with == &mailbox.lock);
    pthread_mutex_unlock(&entering);

    /* The waiter still owns mailbox.lock until pthread_cond_wait parks it. */
    mailbox_close(&mailbox);
    assert(pthread_join(thread, NULL) == 0);
    assert(mailbox_put(&mailbox, 9) == -1);
    int value;
    if (full) {
        assert(mailbox_take(&mailbox, &value) == 0);
        assert(value == 5);
    }
    assert(mailbox_take(&mailbox, &value) == -1);
    mailbox_destroy(&mailbox);
}

int main(void)
{
    check_close(take, false);
    check_close(put, true);
}
