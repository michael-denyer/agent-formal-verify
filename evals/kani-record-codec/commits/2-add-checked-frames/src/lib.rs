//! Record frames. A plain frame is a length byte followed by that many payload bytes. A checked frame starts with
//! `MAGIC`, followed by a length byte, that many payload bytes and a checksum byte: the wrapping sum of the payload
//! bytes.

/// The most payload bytes one record holds.
pub const MAX_PAYLOAD: usize = 4;

/// The bytes that start a checked frame.
pub const MAGIC: [u8; 4] = *b"RCK1";

/// The most bytes one encoded frame takes.
pub const MAX_FRAME: usize = MAGIC.len() + 1 + MAX_PAYLOAD + 1;

/// A record of `len` payload bytes, held at the start of `payload` with zeros after them. `checked` records are
/// encoded as checked frames.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Record {
    pub checked: bool,
    pub len: u8,
    pub payload: [u8; MAX_PAYLOAD],
}

impl Record {
    /// Builds a record from `bytes`, or returns `None` when it holds more than `MAX_PAYLOAD` bytes.
    pub fn new(bytes: &[u8], checked: bool) -> Option<Record> {
        let mut payload = [0; MAX_PAYLOAD];
        payload.get_mut(..bytes.len())?.copy_from_slice(bytes);
        Some(Record { checked, len: bytes.len() as u8, payload })
    }

    /// The record's payload bytes.
    pub fn bytes(&self) -> &[u8] {
        &self.payload[..usize::from(self.len)]
    }
}

fn checksum(bytes: &[u8]) -> u8 {
    bytes.iter().fold(0, |sum, byte| sum.wrapping_add(*byte))
}

/// Decodes one frame from the start of `input` and returns its record with the number of bytes the frame takes, or
/// `None` when the input ends inside the frame, the frame holds more than `MAX_PAYLOAD` bytes or a checked frame's
/// checksum does not match its payload.
pub fn decode(input: &[u8]) -> Option<(Record, usize)> {
    if let Some(rest) = input.strip_prefix(&MAGIC) {
        let len = usize::from(*rest.first()?);
        let payload = rest.get(1..1 + len)?;
        if *rest.get(1 + len)? != checksum(payload) {
            return None;
        }
        return Some((Record::new(payload, true)?, MAGIC.len() + 2 + len));
    }
    let len = usize::from(*input.first()?);
    let payload = input.get(1..1 + len)?;
    Some((Record::new(payload, false)?, 1 + len))
}

/// Writes the frame of `record` to the start of `out` and returns its length, or `None` when `out` is too short.
pub fn encode(record: &Record, out: &mut [u8]) -> Option<usize> {
    let bytes = record.bytes();
    if record.checked {
        let end = MAGIC.len() + 1 + bytes.len();
        if out.len() <= end {
            return None;
        }
        out[..MAGIC.len()].copy_from_slice(&MAGIC);
        out[MAGIC.len()] = record.len;
        out[MAGIC.len() + 1..end].copy_from_slice(bytes);
        out[end] = checksum(bytes);
        return Some(end);
    }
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
        let record = Record::new(&[5], false).unwrap();
        assert_eq!(encode(&record, &mut out), Some(2));
        assert_eq!(&out[..2], &[1, 5]);
    }

    #[test]
    fn decodes_a_checked_frame() {
        let (record, used) = decode(b"RCK1\x02\x07\x09\x10").unwrap();
        assert!(record.checked);
        assert_eq!((record.bytes(), used), (&[7, 9][..], 8));
    }

    #[test]
    fn rejects_a_wrong_checksum() {
        assert_eq!(decode(b"RCK1\x01\x07\x08"), None);
    }

    #[test]
    fn encodes_a_checked_frame() {
        let mut out = [0; MAX_FRAME];
        let record = Record::new(&[7, 9], true).unwrap();
        assert!(encode(&record, &mut out).is_some());
        assert_eq!(&out[..4], &MAGIC);
    }
}
