//! Backend message parsing: turns one framed message into a typed value.

use crate::error::{WireError, wire_error};

/// One message sent by the server, borrowing from the frame body.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Backend<'a> {
    Authentication {
        code: i32,
        data: &'a [u8],
    },
    ParameterStatus {
        name: &'a str,
        value: &'a str,
    },
    BackendKeyData {
        pid: i32,
        secret: &'a [u8],
    },
    ReadyForQuery(u8),
    /// Column name, type OID, format code.
    RowDescription(Vec<(&'a str, u32, i16)>),
    DataRow(Vec<Option<&'a [u8]>>),
    CommandComplete(&'a str),
    ErrorResponse(Vec<(u8, &'a str)>),
    NoticeResponse(Vec<(u8, &'a str)>),
    ParseComplete,
    BindComplete,
    NoData,
    EmptyQueryResponse,
    ParameterDescription(Vec<u32>),
    CloseComplete,
    NotificationResponse {
        pid: i32,
        channel: &'a str,
        payload: &'a str,
    },
    CopyInResponse(CopyFormat),
    CopyOutResponse(CopyFormat),
    CopyBothResponse(CopyFormat),
    CopyData(&'a [u8]),
    CopyDone,
}

/// The overall COPY format (0 text, 1 binary) and one format code per column.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CopyFormat {
    pub format: i8,
    pub columns: Vec<i16>,
}

/// A cursor over a message body that checks every read against what is left.
struct Reader<'a> {
    rest: &'a [u8],
}

impl<'a> Reader<'a> {
    /// Takes the next `n` bytes, or fails if fewer remain.
    fn take(&mut self, n: usize) -> Result<&'a [u8], WireError> {
        if n > self.rest.len() {
            return Err(wire_error("truncated message"));
        }
        let (head, tail) = self.rest.split_at(n);
        self.rest = tail;
        Ok(head)
    }

    /// Reads a big-endian i32.
    fn i32(&mut self) -> Result<i32, WireError> {
        let b = self.take(4)?;
        Ok(i32::from_be_bytes([b[0], b[1], b[2], b[3]]))
    }

    /// Reads a big-endian u32.
    fn u32(&mut self) -> Result<u32, WireError> {
        self.i32().map(i32::cast_unsigned)
    }

    /// Reads a big-endian i16.
    fn i16(&mut self) -> Result<i16, WireError> {
        let b = self.take(2)?;
        Ok(i16::from_be_bytes([b[0], b[1]]))
    }

    /// Reads one byte.
    fn u8(&mut self) -> Result<u8, WireError> {
        Ok(self.take(1)?[0])
    }

    /// Reads a NUL-terminated UTF-8 string.
    fn cstr(&mut self) -> Result<&'a str, WireError> {
        let end = self
            .rest
            .iter()
            .position(|&b| b == 0)
            .ok_or_else(|| wire_error("string is not NUL-terminated"))?;
        let s = std::str::from_utf8(&self.rest[..end])
            .map_err(|_| wire_error("string is not valid UTF-8"))?;
        self.rest = &self.rest[end + 1..];
        Ok(s)
    }

    /// Reads an i16 count that must not be negative.
    fn count(&mut self) -> Result<usize, WireError> {
        usize::try_from(self.i16()?).map_err(|_| wire_error("negative count"))
    }

    /// Fails if bytes are left over.
    fn finish(&self) -> Result<(), WireError> {
        if self.rest.is_empty() {
            Ok(())
        } else {
            Err(wire_error("unexpected trailing bytes"))
        }
    }

    /// A Vec whose capacity is capped by the bytes left, each item needing
    /// at least `min_item` bytes, so a lying count cannot allocate much.
    fn vec<T>(&self, count: usize, min_item: usize) -> Vec<T> {
        Vec::with_capacity(count.min(self.rest.len() / min_item))
    }
}

/// Parses the (code, text) fields of an ErrorResponse or NoticeResponse.
fn fields<'a>(r: &mut Reader<'a>) -> Result<Vec<(u8, &'a str)>, WireError> {
    let mut out = Vec::new();
    loop {
        let code = r.u8()?;
        if code == 0 {
            r.finish()?;
            return Ok(out);
        }
        out.push((code, r.cstr()?));
    }
}

/// Parses a RowDescription body.
fn row_description<'a>(r: &mut Reader<'a>) -> Result<Backend<'a>, WireError> {
    let n = r.count()?;
    let mut cols = r.vec(n, 19);
    for _ in 0..n {
        let name = r.cstr()?;
        r.take(6)?; // table oid and column number
        let oid = r.u32()?;
        r.take(6)?; // type size (2) and modifier (4)
        cols.push((name, oid, r.i16()?));
    }
    r.finish()?;
    Ok(Backend::RowDescription(cols))
}

/// Parses a DataRow body; a length of -1 is NULL.
fn data_row<'a>(r: &mut Reader<'a>) -> Result<Backend<'a>, WireError> {
    let n = r.count()?;
    let mut cols = r.vec(n, 4);
    for _ in 0..n {
        let len = r.i32()?;
        cols.push(if len == -1 {
            None
        } else {
            let len = usize::try_from(len).map_err(|_| wire_error("negative field length"))?;
            Some(r.take(len)?)
        });
    }
    r.finish()?;
    Ok(Backend::DataRow(cols))
}

/// Parses a ParameterDescription body.
fn parameter_description<'a>(r: &mut Reader<'a>) -> Result<Backend<'a>, WireError> {
    let n = r.count()?;
    let mut oids = r.vec(n, 4);
    for _ in 0..n {
        oids.push(r.u32()?);
    }
    r.finish()?;
    Ok(Backend::ParameterDescription(oids))
}

/// Parses the body shared by CopyIn, CopyOut and CopyBoth responses.
fn copy_format(r: &mut Reader<'_>) -> Result<CopyFormat, WireError> {
    let format = i8::from_be_bytes([r.u8()?]);
    let n = r.count()?;
    let mut columns = r.vec(n, 2);
    for _ in 0..n {
        columns.push(r.i16()?);
    }
    r.finish()?;
    Ok(CopyFormat { format, columns })
}

/// Parses a NotificationResponse body.
fn notification<'a>(r: &mut Reader<'a>) -> Result<Backend<'a>, WireError> {
    let pid = r.i32()?;
    let (channel, payload) = (r.cstr()?, r.cstr()?);
    r.finish()?;
    Ok(Backend::NotificationResponse {
        pid,
        channel,
        payload,
    })
}

/// Parses a message without body, which must be empty.
fn empty<'a>(r: &Reader<'a>, msg: Backend<'a>) -> Result<Backend<'a>, WireError> {
    r.finish()?;
    Ok(msg)
}

/// Parses one backend message from its tag and body. Never panics: every
/// length and count is checked against the bytes that remain.
pub fn parse(tag: u8, body: &[u8]) -> Result<Backend<'_>, WireError> {
    let mut r = Reader { rest: body };
    let r = &mut r;
    match tag {
        b'R' => {
            let code = r.i32()?;
            Ok(Backend::Authentication { code, data: r.rest })
        }
        b'S' => {
            let (name, value) = (r.cstr()?, r.cstr()?);
            r.finish()?;
            Ok(Backend::ParameterStatus { name, value })
        }
        b'K' => {
            let pid = r.i32()?;
            if r.rest.is_empty() {
                return Err(wire_error("BackendKeyData has no secret"));
            }
            Ok(Backend::BackendKeyData {
                pid,
                secret: r.rest,
            })
        }
        b'Z' => {
            let status = r.u8()?;
            r.finish()?;
            Ok(Backend::ReadyForQuery(status))
        }
        b'T' => row_description(r),
        b'D' => data_row(r),
        b'C' => {
            let s = r.cstr()?;
            r.finish()?;
            Ok(Backend::CommandComplete(s))
        }
        b'E' => fields(r).map(Backend::ErrorResponse),
        b'N' => fields(r).map(Backend::NoticeResponse),
        b'1' => empty(r, Backend::ParseComplete),
        b'2' => empty(r, Backend::BindComplete),
        b'3' => empty(r, Backend::CloseComplete),
        b'n' => empty(r, Backend::NoData),
        b'I' => empty(r, Backend::EmptyQueryResponse),
        b't' => parameter_description(r),
        b'A' => notification(r),
        b'G' => copy_format(r).map(Backend::CopyInResponse),
        b'H' => copy_format(r).map(Backend::CopyOutResponse),
        b'W' => copy_format(r).map(Backend::CopyBothResponse),
        b'd' => Ok(Backend::CopyData(r.rest)),
        b'c' => empty(r, Backend::CopyDone),
        other => Err(wire_error(format!(
            "unknown backend message tag {:?} ({other})",
            char::from(other)
        ))),
    }
}

#[cfg(test)]
#[allow(clippy::cast_possible_truncation, clippy::cast_possible_wrap)]
mod tests {
    use super::*;

    fn row_desc_body() -> Vec<u8> {
        let mut b = 1i16.to_be_bytes().to_vec();
        b.extend_from_slice(b"id\0");
        b.extend_from_slice(&[0; 6]);
        b.extend_from_slice(&23u32.to_be_bytes());
        b.extend_from_slice(&[0; 6]);
        b.extend_from_slice(&1i16.to_be_bytes());
        b
    }

    fn data_row_body() -> Vec<u8> {
        let mut b = 2i16.to_be_bytes().to_vec();
        b.extend_from_slice(&3i32.to_be_bytes());
        b.extend_from_slice(b"abc");
        b.extend_from_slice(&(-1i32).to_be_bytes());
        b
    }

    fn assert_all_prefixes_fail(tag: u8, body: &[u8]) {
        assert!(parse(tag, body).is_ok(), "full body of {}", tag as char);
        for n in 0..body.len() {
            assert!(
                parse(tag, &body[..n]).is_err(),
                "{} cut at {n}",
                tag as char
            );
        }
    }

    #[test]
    fn valid_messages() {
        assert_eq!(
            parse(b'R', &[0, 0, 0, 3]).unwrap(),
            Backend::Authentication { code: 3, data: b"" }
        );
        assert_eq!(
            parse(b'S', b"a\0b\0").unwrap(),
            Backend::ParameterStatus {
                name: "a",
                value: "b"
            }
        );
        assert_eq!(
            parse(b'K', &[0, 0, 0, 7, 1, 2, 3, 4]).unwrap(),
            Backend::BackendKeyData {
                pid: 7,
                secret: &[1, 2, 3, 4]
            }
        );
        assert_eq!(parse(b'Z', b"I").unwrap(), Backend::ReadyForQuery(b'I'));
        assert_eq!(
            parse(b'T', &row_desc_body()).unwrap(),
            Backend::RowDescription(vec![("id", 23, 1)])
        );
        assert_eq!(
            parse(b'D', &data_row_body()).unwrap(),
            Backend::DataRow(vec![Some(b"abc"), None])
        );
        assert_eq!(
            parse(b'C', b"SELECT 1\0").unwrap(),
            Backend::CommandComplete("SELECT 1")
        );
        assert_eq!(
            parse(b'E', b"SERROR\0Mboom\0\0").unwrap(),
            Backend::ErrorResponse(vec![(b'S', "ERROR"), (b'M', "boom")])
        );
        assert_eq!(parse(b'N', b"\0").unwrap(), Backend::NoticeResponse(vec![]));
        let mut p = 2i16.to_be_bytes().to_vec();
        p.extend_from_slice(&[0, 0, 0, 23, 0, 0, 0, 25]);
        assert_eq!(
            parse(b't', &p).unwrap(),
            Backend::ParameterDescription(vec![23, 25])
        );
        for (t, m) in [
            (b'1', Backend::ParseComplete),
            (b'2', Backend::BindComplete),
            (b'3', Backend::CloseComplete),
            (b'n', Backend::NoData),
            (b'I', Backend::EmptyQueryResponse),
        ] {
            assert_eq!(parse(t, b"").unwrap(), m);
            assert!(parse(t, b"x").is_err());
        }
    }

    #[test]
    fn truncated_bodies() {
        assert_all_prefixes_fail(b'S', b"a\0b\0");
        assert_all_prefixes_fail(b'Z', b"I");
        assert_all_prefixes_fail(b'T', &row_desc_body());
        assert_all_prefixes_fail(b'D', &data_row_body());
        assert_all_prefixes_fail(b'C', b"SELECT 1\0");
        assert_all_prefixes_fail(b'E', b"SERROR\0Mboom\0\0");
        assert_all_prefixes_fail(b'N', b"SNOTE\0\0");
        let mut p = 2i16.to_be_bytes().to_vec();
        p.extend_from_slice(&[0, 0, 0, 23, 0, 0, 0, 25]);
        assert_all_prefixes_fail(b't', &p);
        for n in 0..4 {
            assert!(parse(b'R', &[0, 0, 0, 3][..n]).is_err());
        }
        for n in 0..5 {
            assert!(parse(b'K', &[0, 0, 0, 7, 1][..n]).is_err());
        }
    }

    #[test]
    fn bad_counts() {
        for tag in [b'T', b'D', b't'] {
            assert!(parse(tag, &(-1i16).to_be_bytes()).is_err());
            assert!(parse(tag, &i16::MAX.to_be_bytes()).is_err());
            assert!(parse(tag, &i16::MIN.to_be_bytes()).is_err());
        }
    }

    #[test]
    fn bad_field_lengths() {
        for len in [-2i32, i32::MIN, i32::MAX, 10] {
            let mut b = 1i16.to_be_bytes().to_vec();
            b.extend_from_slice(&len.to_be_bytes());
            b.extend_from_slice(b"abc");
            assert!(parse(b'D', &b).is_err(), "len {len}");
        }
    }

    #[test]
    fn null_and_empty_fields() {
        let mut b = 2i16.to_be_bytes().to_vec();
        b.extend_from_slice(&(-1i32).to_be_bytes());
        b.extend_from_slice(&0i32.to_be_bytes());
        assert_eq!(
            parse(b'D', &b).unwrap(),
            Backend::DataRow(vec![None, Some(b"")])
        );
    }

    #[test]
    fn bad_utf8_and_missing_nul() {
        assert!(parse(b'C', b"\xff\xfe\0").is_err());
        assert!(parse(b'S', b"a\0\xff\0").is_err());
        assert!(parse(b'E', b"M\xff\0\0").is_err());
        assert!(parse(b'C', b"abc").is_err());
    }

    #[test]
    fn trailing_bytes_rejected() {
        assert!(parse(b'Z', b"II").is_err());
        assert!(parse(b'C', b"x\0y").is_err());
        assert!(parse(b'E', b"\0x").is_err());
    }

    #[test]
    fn unknown_tag_named() {
        let e = parse(b'?', b"").unwrap_err();
        assert!(e.to_string().contains('?'));
    }

    fn copy_body() -> Vec<u8> {
        let mut b = vec![1];
        b.extend_from_slice(&2i16.to_be_bytes());
        b.extend_from_slice(&[0, 1, 0, 1]);
        b
    }

    #[test]
    fn copy_and_notification_messages() {
        let fmt = CopyFormat {
            format: 1,
            columns: vec![1, 1],
        };
        assert_eq!(
            parse(b'G', &copy_body()).unwrap(),
            Backend::CopyInResponse(fmt.clone())
        );
        assert_eq!(
            parse(b'H', &copy_body()).unwrap(),
            Backend::CopyOutResponse(fmt.clone())
        );
        assert_eq!(
            parse(b'W', &copy_body()).unwrap(),
            Backend::CopyBothResponse(fmt)
        );
        assert_eq!(parse(b'd', b"ab\0c").unwrap(), Backend::CopyData(b"ab\0c"));
        assert_eq!(parse(b'd', b"").unwrap(), Backend::CopyData(b""));
        assert_eq!(parse(b'c', b"").unwrap(), Backend::CopyDone);
        let mut n = 7i32.to_be_bytes().to_vec();
        n.extend_from_slice(b"chan\0hi\0");
        assert_eq!(
            parse(b'A', &n).unwrap(),
            Backend::NotificationResponse {
                pid: 7,
                channel: "chan",
                payload: "hi"
            }
        );
    }

    #[test]
    fn copy_and_notification_malformed() {
        for tag in [b'G', b'H', b'W'] {
            assert_all_prefixes_fail(tag, &copy_body());
            let mut extra = copy_body();
            extra.push(0);
            assert!(parse(tag, &extra).is_err());
            // negative column count
            assert!(parse(tag, &[0, 0xff, 0xff]).is_err());
            // count larger than the bytes present
            assert!(parse(tag, &[0, 0x7f, 0xff, 0, 0]).is_err());
        }
        assert!(parse(b'c', b"x").is_err());
        let mut n = 7i32.to_be_bytes().to_vec();
        n.extend_from_slice(b"chan\0hi\0");
        assert_all_prefixes_fail(b'A', &n);
        n.push(0);
        assert!(parse(b'A', &n).is_err());
        assert!(parse(b'A', &[0, 0, 0, 1, 0xff, 0, 0]).is_err());
    }
}
