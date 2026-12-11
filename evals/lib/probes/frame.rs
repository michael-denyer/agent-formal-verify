// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only

use frame::{frame_size, record_offset};

fn main() {
    for count in [0u16, 1, 2, 3, 511, 512, 1023, 1024, 1025, u16::MAX] {
        for width in [0u16, 1, 63, 64, 65, 32768, u16::MAX] {
            let size = |records| 4 + u32::from(records) * u32::from(width);
            assert_eq!(frame_size(count, width), (count <= 1024).then(|| size(count)));
            for index in [0, 1, count.saturating_sub(1), count, count.saturating_add(1)] {
                let expected = (index < count && count <= 1024).then(|| size(index));
                assert_eq!(record_offset(index, count, width), expected);
            }
        }
    }
}
