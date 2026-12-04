//! PostgreSQL binary COPY file format: plain Rust, pure functions.

use crate::error::{WireError, wire_error};

/// The 11-byte signature that opens every binary COPY stream.
const SIGNATURE: &[u8; 11] = b"PGCOPY\n\xff\r\n\0";
/// Header flag bit meaning every tuple carries an OID (unsupported).
const FLAG_OIDS: i32 = 1 << 16;
/// Largest header extension we agree to skip.
const MAX_EXTENSION: usize = 64 * 1024;

/// One decoded tuple: each field is its raw bytes, or `None` for NULL.
pub type Tuple = Vec<Option<Vec<u8>>>;

/// Writes the stream header: signature, flags 0, extension length 0.
#[allow(dead_code)]
pub fn write_header(out: &mut Vec<u8>) {
    out.extend_from_slice(SIGNATURE);
    out.extend_from_slice(&0_i32.to_be_bytes());
    out.extend_from_slice(&0_i32.to_be_bytes());
}

/// Writes one tuple from already-encoded fields (`None` is NULL).
#[allow(dead_code)]
pub fn write_tuple(out: &mut Vec<u8>, fields: &[Option<&[u8]>]) -> Result<(), WireError> {
    let count = i16::try_from(fields.len()).map_err(|_| wire_error("too many COPY columns"))?;
    out.extend_from_slice(&count.to_be_bytes());
    for field in fields {
        match field {
            None => out.extend_from_slice(&(-1_i32).to_be_bytes()),
            Some(bytes) => {
                let len =
                    i32::try_from(bytes.len()).map_err(|_| wire_error("COPY field too large"))?;
                out.extend_from_slice(&len.to_be_bytes());
                out.extend_from_slice(bytes);
            }
        }
    }
    Ok(())
}

/// Writes the trailer: a field count of -1.
#[allow(dead_code)]
pub fn write_trailer(out: &mut Vec<u8>) {
    out.extend_from_slice(&(-1_i16).to_be_bytes());
}

/// Reads a big-endian i32 at `pos`, if enough bytes are there.
fn read_i32(buf: &[u8], pos: usize) -> Option<i32> {
    let bytes = buf.get(pos..pos.checked_add(4)?)?;
    Some(i32::from_be_bytes(bytes.try_into().ok()?))
}

/// Reads a big-endian i16 at `pos`, if enough bytes are there.
fn read_i16(buf: &[u8], pos: usize) -> Option<i16> {
    let bytes = buf.get(pos..pos.checked_add(2)?)?;
    Some(i16::from_be_bytes(bytes.try_into().ok()?))
}

/// Parses the header at the start of `buf`.
/// Returns the bytes it takes, or `None` when more data is needed.
fn parse_header(buf: &[u8]) -> Result<Option<usize>, WireError> {
    let sig_len = SIGNATURE.len();
    let common = buf.len().min(sig_len);
    if buf[..common] != SIGNATURE[..common] {
        return Err(wire_error("bad COPY signature"));
    }
    let (Some(flags), Some(ext)) = (read_i32(buf, sig_len), read_i32(buf, sig_len + 4)) else {
        return Ok(None);
    };
    if flags & FLAG_OIDS != 0 {
        return Err(wire_error("COPY with OIDs is not supported"));
    }
    let ext = usize::try_from(ext).map_err(|_| wire_error("negative COPY extension length"))?;
    if ext > MAX_EXTENSION {
        return Err(wire_error("COPY header extension too large"));
    }
    let total = sig_len + 8 + ext;
    Ok((buf.len() >= total).then_some(total))
}

/// What the start of the buffer holds after the header.
enum Parsed {
    /// More bytes are needed.
    Incomplete,
    /// The -1 trailer, taking this many bytes.
    Trailer(usize),
    /// A full tuple, taking this many bytes.
    Tuple(Tuple, usize),
}

/// Parses one tuple or the trailer from the start of `buf`.
fn parse_tuple(buf: &[u8], ncols: usize) -> Result<Parsed, WireError> {
    let Some(count) = read_i16(buf, 0) else {
        return Ok(Parsed::Incomplete);
    };
    if count == -1 {
        return Ok(Parsed::Trailer(2));
    }
    if usize::try_from(count).ok() != Some(ncols) {
        return Err(wire_error("COPY tuple has the wrong number of fields"));
    }
    let mut fields = Vec::with_capacity(ncols);
    let mut pos = 2;
    for _ in 0..ncols {
        let Some(len) = read_i32(buf, pos) else {
            return Ok(Parsed::Incomplete);
        };
        pos += 4;
        if len == -1 {
            fields.push(None);
            continue;
        }
        let len = usize::try_from(len).map_err(|_| wire_error("negative COPY field length"))?;
        let Some(data) = pos.checked_add(len).and_then(|end| buf.get(pos..end)) else {
            return Ok(Parsed::Incomplete);
        };
        fields.push(Some(data.to_vec()));
        pos += len;
    }
    Ok(Parsed::Tuple(fields, pos))
}

/// Incremental reader for a binary COPY stream fed in chunks.
#[derive(Debug)]
pub struct CopyReader {
    /// Expected number of columns per tuple.
    ncols: usize,
    /// Bytes received but not yet consumed.
    buf: Vec<u8>,
    /// Whether the header has been read.
    header_done: bool,
    /// Whether the trailer has been read.
    finished: bool,
}

impl CopyReader {
    /// Starts a reader expecting `ncols` fields per tuple.
    #[allow(dead_code)]
    pub fn new(ncols: usize) -> Self {
        Self {
            ncols,
            buf: Vec::new(),
            header_done: false,
            finished: false,
        }
    }

    /// Feeds one chunk and returns every tuple it completes.
    #[allow(dead_code)]
    pub fn feed(&mut self, chunk: &[u8]) -> Result<Vec<Tuple>, WireError> {
        if self.finished && !chunk.is_empty() {
            return Err(wire_error("data after the COPY trailer"));
        }
        self.buf.extend_from_slice(chunk);
        let mut tuples = Vec::new();
        let mut start = 0;
        while !self.finished {
            let rest = &self.buf[start..];
            let step = if self.header_done {
                match parse_tuple(rest, self.ncols)? {
                    Parsed::Incomplete => break,
                    Parsed::Trailer(n) => {
                        self.finished = true;
                        n
                    }
                    Parsed::Tuple(tuple, n) => {
                        tuples.push(tuple);
                        n
                    }
                }
            } else {
                let Some(n) = parse_header(rest)? else { break };
                self.header_done = true;
                n
            };
            start += step;
        }
        self.buf.drain(..start);
        if self.finished && !self.buf.is_empty() {
            return Err(wire_error("data after the COPY trailer"));
        }
        Ok(tuples)
    }

    /// Checks the stream ended cleanly, after the trailer.
    #[allow(dead_code)]
    pub fn finish(&self) -> Result<(), WireError> {
        if self.finished {
            Ok(())
        } else {
            Err(wire_error("COPY data ended early"))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Builds a full stream of two 3-column tuples.
    fn sample() -> (Vec<u8>, Vec<Tuple>) {
        let mut out = Vec::new();
        write_header(&mut out);
        write_tuple(&mut out, &[Some(b"ab"), None, Some(b"")]).unwrap();
        write_tuple(&mut out, &[Some(b"xyz"), Some(b"1"), None]).unwrap();
        write_trailer(&mut out);
        let want = vec![
            vec![Some(b"ab".to_vec()), None, Some(Vec::new())],
            vec![Some(b"xyz".to_vec()), Some(b"1".to_vec()), None],
        ];
        (out, want)
    }

    #[test]
    fn round_trip() {
        let (data, want) = sample();
        let mut reader = CopyReader::new(3);
        assert_eq!(reader.feed(&data).unwrap(), want);
        reader.finish().unwrap();
    }

    #[test]
    fn split_at_every_offset() {
        let (data, want) = sample();
        for cut in 0..=data.len() {
            let mut reader = CopyReader::new(3);
            let mut got = reader.feed(&data[..cut]).unwrap();
            got.extend(reader.feed(&data[cut..]).unwrap());
            assert_eq!(got, want, "cut at {cut}");
            reader.finish().unwrap();
        }
    }

    #[test]
    fn byte_by_byte() {
        let (data, want) = sample();
        let mut reader = CopyReader::new(3);
        let mut got = Vec::new();
        for byte in &data {
            got.extend(reader.feed(&[*byte]).unwrap());
        }
        assert_eq!(got, want);
    }

    #[test]
    fn bad_signature() {
        let mut reader = CopyReader::new(1);
        assert!(reader.feed(b"NOTCOPY").is_err());
    }

    #[test]
    fn oids_rejected() {
        let mut data = SIGNATURE.to_vec();
        data.extend_from_slice(&FLAG_OIDS.to_be_bytes());
        data.extend_from_slice(&0_i32.to_be_bytes());
        assert!(CopyReader::new(1).feed(&data).is_err());
    }

    #[test]
    fn huge_or_negative_extension() {
        for ext in [i32::MAX, -1] {
            let mut data = SIGNATURE.to_vec();
            data.extend_from_slice(&0_i32.to_be_bytes());
            data.extend_from_slice(&ext.to_be_bytes());
            assert!(CopyReader::new(1).feed(&data).is_err());
        }
    }

    #[test]
    fn extension_is_skipped() {
        let mut data = SIGNATURE.to_vec();
        data.extend_from_slice(&0_i32.to_be_bytes());
        data.extend_from_slice(&2_i32.to_be_bytes());
        data.extend_from_slice(&[9, 9]);
        write_trailer(&mut data);
        let mut reader = CopyReader::new(1);
        assert_eq!(reader.feed(&data).unwrap().len(), 0);
        reader.finish().unwrap();
    }

    /// A header followed by `body`.
    fn with_header(body: &[u8]) -> Vec<u8> {
        let mut out = Vec::new();
        write_header(&mut out);
        out.extend_from_slice(body);
        out
    }

    #[test]
    fn negative_field_length() {
        let mut body = 1_i16.to_be_bytes().to_vec();
        body.extend_from_slice(&(-2_i32).to_be_bytes());
        assert!(CopyReader::new(1).feed(&with_header(&body)).is_err());
    }

    #[test]
    fn wrong_field_count() {
        let body = 2_i16.to_be_bytes();
        assert!(CopyReader::new(1).feed(&with_header(&body)).is_err());
    }

    #[test]
    fn huge_field_length_waits_for_data() {
        let mut body = 1_i16.to_be_bytes().to_vec();
        body.extend_from_slice(&i32::MAX.to_be_bytes());
        let mut reader = CopyReader::new(1);
        assert_eq!(reader.feed(&with_header(&body)).unwrap().len(), 0);
        assert!(reader.finish().is_err());
    }

    #[test]
    fn truncated_stream() {
        let (data, _) = sample();
        let mut reader = CopyReader::new(3);
        reader.feed(&data[..data.len() - 1]).unwrap();
        assert!(reader.finish().is_err());
    }

    #[test]
    fn data_after_trailer() {
        let (mut data, _) = sample();
        data.push(0);
        assert!(CopyReader::new(3).feed(&data).is_err());
    }
}
