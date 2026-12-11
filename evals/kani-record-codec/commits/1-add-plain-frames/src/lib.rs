//! Record frames. A frame is a length byte followed by that many payload bytes.

/// The most payload bytes one record holds.
pub const MAX_PAYLOAD: usize = 4;

/// The most bytes one encoded frame takes.
pub const MAX_FRAME: usize = 1 + MAX_PAYLOAD;

/// A record of `len` payload bytes, held at the start of `payload` with zeros after them.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Record {
    pub len: u8,
    pub payload: [u8; MAX_PAYLOAD],
}

impl Record {
    /// Builds a record from `bytes`, or returns `None` when it holds more than `MAX_PAYLOAD` bytes.
    pub fn new(bytes: &[u8]) -> Option<Record> {
        let mut payload = [0; MAX_PAYLOAD];
        payload.get_mut(..bytes.len())?.copy_from_slice(bytes);
        Some(Record { len: bytes.len() as u8, payload })
    }

    /// The record's payload bytes.
    pub fn bytes(&self) -> &[u8] {
        &self.payload[..usize::from(self.len)]
    }
}

/// Decodes one frame from the start of `input` and returns its record with the number of bytes the frame takes, or
/// `None` when the input ends inside the frame or the frame holds more than `MAX_PAYLOAD` bytes.
pub fn decode(input: &[u8]) -> Option<(Record, usize)> {
    let len = usize::from(*input.first()?);
    let payload = input.get(1..1 + len)?;
    Some((Record::new(payload)?, 1 + len))
}

/// Writes the frame of `record` to the start of `out` and returns its length, or `None` when `out` is too short.
pub fn encode(record: &Record, out: &mut [u8]) -> Option<usize> {
    let bytes = record.bytes();
    let end = 1 + bytes.len();
    if out.len() < end {
        return None;
    }
    out[0] = record.len;
    out[1..end].copy_from_slice(bytes);
    Some(end)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn decodes_a_frame() {
        let (record, used) = decode(&[2, 7, 9, 0xff]).unwrap();
        assert_eq!((record.bytes(), used), (&[7, 9][..], 3));
    }

    #[test]
    fn rejects_a_frame_longer_than_the_input() {
        assert_eq!(decode(&[3, 1, 2]), None);
    }

    #[test]
    fn rejects_too_many_payload_bytes() {
        assert_eq!(decode(&[5, 1, 2, 3, 4, 5]), None);
    }

    #[test]
    fn encodes_a_frame() {
        let mut out = [0; MAX_FRAME];
        let record = Record::new(&[5]).unwrap();
        assert_eq!(encode(&record, &mut out), Some(2));
        assert_eq!(&out[..2], &[1, 5]);
    }
}
