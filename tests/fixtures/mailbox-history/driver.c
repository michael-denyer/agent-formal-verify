// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
#include <stdio.h>

#include "mailbox.h"

int main(void)
{
    enum { items = 2 };
    struct mailbox mailbox;
    mailbox_init(&mailbox);

    printf("items %d\n", items);
    for (int value = 1; value <= items; ++value) {
        int put_id = 2 * value - 1;
        printf("issued %d put %d\n", put_id, value);
        mailbox_put(&mailbox, value);
        printf("observed %d put %d\n", put_id, value);

        int take_id = put_id + 1;
        printf("issued %d take\n", take_id);
        int taken = mailbox_take(&mailbox);
        printf("observed %d take %d\n", take_id, taken);
    }

    mailbox_destroy(&mailbox);
    printf("done %d\n", 2 * items);
    return fflush(stdout) == EOF || ferror(stdout);
}
