// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
#include <stdio.h>
#include <unistd.h>

#include "concurrent.h"
#include "mailbox.h"

enum { items = 2 };
static struct mailbox mailbox;
static pthread_mutex_t gate = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t progress = PTHREAD_COND_INITIALIZER;
static int waiting_take;
static int returned_take;
static int sequence;
static _Thread_local int operation_id;

void history_commit(void)
{
    // Both updates call this while holding the mailbox lock.
    printf("committed %d %d\n", ++sequence, operation_id);
}

void history_wait_for_item(void)
{
    pthread_mutex_lock(&gate);
    if (waiting_take != operation_id) {
        printf("waiting %d\n", operation_id);
        waiting_take = operation_id;
        pthread_cond_signal(&progress);
    }
    pthread_mutex_unlock(&gate);
}

void history_wait_for_take_return(void)
{
    pthread_mutex_lock(&gate);
    while (returned_take < operation_id - 1)
        pthread_cond_wait(&progress, &gate);
    pthread_mutex_unlock(&gate);
}

static void *produce(void *unused)
{
    (void)unused;
    for (int value = 1; value <= items; ++value) {
        operation_id = 2 * value;
        pthread_mutex_lock(&gate);
        while (waiting_take < operation_id - 1)
            pthread_cond_wait(&progress, &gate);
        pthread_mutex_unlock(&gate);
        // The consumer still holds the mailbox lock until its condvar wait.
        printf("issued %d put %d\n", operation_id, value);
        mailbox_put(&mailbox, value);
        printf("observed %d put %d\n", operation_id, value);
    }
    return NULL;
}

static void *consume(void *unused)
{
    (void)unused;
    for (int index = 0; index < items; ++index) {
        operation_id = 2 * index + 1;
        printf("issued %d take\n", operation_id);
        int value = mailbox_take(&mailbox);
        printf("observed %d take %d\n", operation_id, value);
        pthread_mutex_lock(&gate);
        returned_take = operation_id;
        pthread_cond_signal(&progress);
        pthread_mutex_unlock(&gate);
    }
    return NULL;
}

int main(void)
{
    // Bound failures in the fixture without using time to schedule either thread.
    alarm(30);
    mailbox_init(&mailbox);
    printf("items %d\n", items);
    pthread_t producer, consumer;
    if (pthread_create(&consumer, NULL, consume, NULL) != 0 ||
        pthread_create(&producer, NULL, produce, NULL) != 0 ||
        pthread_join(producer, NULL) != 0 || pthread_join(consumer, NULL) != 0)
        return 1;
    mailbox_destroy(&mailbox);
    printf("done %d\n", 2 * items);
    return fflush(stdout) == EOF || ferror(stdout);
}
