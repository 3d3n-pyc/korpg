//! Postgres message framing: splits the byte stream into whole messages.

use crate::error::{WireError, wire_error};

/// Bytes in a message header: the tag and the i32 length.
const HEADER: usize = 5;

/// Buffers incoming bytes and yields whole backend messages.
#[derive(Debug)]
pub struct Framer {
    buf: Vec<u8>,
    start: usize,
    max: usize,
}

impl Framer {
    /// A framer that rejects any message body larger than `max_message` bytes.
    pub fn new(max_message: usize) -> Self {
        Self {
            buf: Vec::new(),
            start: 0,
            max: max_message,
        }
    }

    /// Adds bytes read from the socket, dropping already consumed ones first.
    pub fn push(&mut self, data: &[u8]) {
        self.compact();
        self.buf.extend_from_slice(data);
    }

    /// Drops consumed bytes once they are at least half of the buffer, so the
    /// copying cost stays amortized and small messages never cost O(n^2).
    fn compact(&mut self) {
        if self.start == self.buf.len() {
            self.buf.clear();
            self.start = 0;
        } else if self.start > 0 && self.start >= self.buf.len() / 2 {
            self.buf.drain(..self.start);
            self.start = 0;
        }
    }

    /// The next whole message as (tag, body), or `None` if more bytes are
    /// needed. The size is checked from the header, before the body arrives.
    pub fn next_frame(&mut self) -> Result<Option<(u8, &[u8])>, WireError> {
        let avail = &self.buf[self.start..];
        if avail.len() < HEADER {
            return Ok(None);
        }
        let tag = avail[0];
        let len = i32::from_be_bytes([avail[1], avail[2], avail[3], avail[4]]);
        let body_len = usize::try_from(len)
            .ok()
            .and_then(|l| l.checked_sub(4))
            .ok_or_else(|| wire_error(format!("invalid message length {len}")))?;
        if body_len > self.max {
            return Err(wire_error(format!(
                "message of {body_len} bytes exceeds the {} byte limit",
                self.max
            )));
        }
        if avail.len() - HEADER < body_len {
            return Ok(None);
        }
        let from = self.start + HEADER;
        self.start = from + body_len;
        Ok(Some((tag, &self.buf[from..from + body_len])))
    }
}

#[cfg(test)]
#[allow(clippy::cast_possible_truncation, clippy::cast_possible_wrap)]
mod tests {
    use super::*;

    fn msg(tag: u8, body: &[u8]) -> Vec<u8> {
        let mut v = vec![tag];
        v.extend_from_slice(&(body.len() as i32 + 4).to_be_bytes());
        v.extend_from_slice(body);
        v
    }

    #[test]
    fn byte_by_byte() {
        let data = msg(b'D', b"hello");
        let mut f = Framer::new(100);
        for (i, b) in data.iter().enumerate() {
            assert_eq!(f.next_frame().unwrap(), None);
            f.push(&[*b]);
            if i + 1 < data.len() {
                assert_eq!(f.next_frame().unwrap(), None);
            }
        }
        assert_eq!(f.next_frame().unwrap(), Some((b'D', &b"hello"[..])));
        assert_eq!(f.next_frame().unwrap(), None);
    }

    #[test]
    fn several_in_one_chunk() {
        let mut data = msg(b'1', b"");
        data.extend(msg(b'Z', b"I"));
        data.extend(msg(b'C', b"x\0"));
        let mut f = Framer::new(100);
        f.push(&data);
        assert_eq!(f.next_frame().unwrap(), Some((b'1', &b""[..])));
        assert_eq!(f.next_frame().unwrap(), Some((b'Z', &b"I"[..])));
        assert_eq!(f.next_frame().unwrap(), Some((b'C', &b"x\0"[..])));
        assert_eq!(f.next_frame().unwrap(), None);
    }

    #[test]
    fn cap_rejected_from_header() {
        let mut f = Framer::new(10);
        f.push(&[b'D', 0, 0, 0, 100]);
        assert!(f.next_frame().is_err());
        let mut f = Framer::new(10);
        f.push(&[b'D', 0x7f, 0xff, 0xff, 0xff]);
        assert!(f.next_frame().is_err());
    }

    #[test]
    fn exact_cap_is_allowed() {
        let mut f = Framer::new(3);
        f.push(&msg(b'D', b"abc"));
        assert!(f.next_frame().unwrap().is_some());
    }

    #[test]
    fn length_below_four() {
        for len in [3i32, 0, -1, i32::MIN] {
            let mut f = Framer::new(10);
            f.push(b"D");
            f.push(&len.to_be_bytes());
            assert!(f.next_frame().is_err());
        }
    }

    #[test]
    fn many_small_messages_compact() {
        let mut f = Framer::new(10);
        for _ in 0..1000 {
            f.push(&msg(b'1', b""));
            f.push(&msg(b'2', b""));
            assert!(f.next_frame().unwrap().is_some());
        }
        assert!(f.buf.len() < 100 * 1000);
        let mut n = 0;
        while f.next_frame().unwrap().is_some() {
            n += 1;
        }
        assert_eq!(n, 1000);
    }
}
