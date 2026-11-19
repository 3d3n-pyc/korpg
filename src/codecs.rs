//! Postgres binary-format codecs: plain Rust, no allocation on decode.

use crate::error::{WireError, wire_error};

/// A decoded column value. Borrows from the row buffer.
#[derive(Debug, Clone, PartialEq)]
pub enum Value<'a> {
    /// SQL NULL.
    Null,
    /// int2, int4 or int8, widened to 64 bits.
    I64(i64),
    /// float4 or float8, widened to 64 bits.
    F64(f64),
    /// boolean.
    Bool(bool),
    /// text, name, bpchar or varchar (checked UTF-8).
    Str(&'a str),
    /// bytea.
    Bytes(&'a [u8]),
    /// uuid, in network (big-endian) byte order.
    Uuid([u8; 16]),
    /// timestamptz: microseconds since 2000-01-01 UTC.
    /// `infinity` is `i64::MAX` and `-infinity` is `i64::MIN`.
    TsMicros(i64),
    /// timestamp (no time zone): microseconds since 2000-01-01, same limits.
    TsNaive(i64),
    /// A type without a codec: the raw binary bytes.
    Raw(&'a [u8]),
}

/// A query parameter to encode.
#[derive(Debug, Clone, PartialEq)]
pub enum Param<'a> {
    /// SQL NULL.
    Null,
    /// Sent as int8.
    I64(i64),
    /// Sent as float8.
    F64(f64),
    /// Sent as boolean.
    Bool(bool),
    /// Sent as text with an inferred type.
    Text(&'a str),
    /// Sent as bytea.
    Bytes(&'a [u8]),
    /// Sent as uuid.
    Uuid([u8; 16]),
    /// Sent as timestamptz, microseconds since 2000-01-01 UTC.
    TsMicros(i64),
    /// Sent as timestamp, microseconds since 2000-01-01.
    TsNaive(i64),
}

/// Checks that a fixed-size value has the expected length.
#[inline]
fn fixed<const N: usize>(oid: u32, data: &[u8]) -> Result<[u8; N], WireError> {
    data.try_into().map_err(|_| {
        wire_error(format!(
            "bad length {} for type oid {oid}, expected {N}",
            data.len()
        ))
    })
}

/// Checks UTF-8 and returns the string.
#[inline]
fn utf8(oid: u32, data: &[u8]) -> Result<&str, WireError> {
    std::str::from_utf8(data).map_err(|_| wire_error(format!("invalid UTF-8 for type oid {oid}")))
}

/// Decodes one binary-format column value. `None` is SQL NULL.
#[inline]
pub fn decode(oid: u32, data: Option<&[u8]>) -> Result<Value<'_>, WireError> {
    let Some(d) = data else {
        return Ok(Value::Null);
    };
    Ok(match oid {
        16 => match fixed::<1>(oid, d)?[0] {
            0 => Value::Bool(false),
            1 => Value::Bool(true),
            b => return Err(wire_error(format!("bad boolean byte {b} for oid 16"))),
        },
        17 => Value::Bytes(d),
        20 => Value::I64(i64::from_be_bytes(fixed(oid, d)?)),
        21 => Value::I64(i16::from_be_bytes(fixed(oid, d)?).into()),
        23 => Value::I64(i32::from_be_bytes(fixed(oid, d)?).into()),
        19 | 25 | 1042 | 1043 => Value::Str(utf8(oid, d)?),
        700 => Value::F64(f32::from_be_bytes(fixed(oid, d)?).into()),
        701 => Value::F64(f64::from_be_bytes(fixed(oid, d)?)),
        2950 => Value::Uuid(fixed(oid, d)?),
        1114 => Value::TsNaive(i64::from_be_bytes(fixed(oid, d)?)),
        1184 => Value::TsMicros(i64::from_be_bytes(fixed(oid, d)?)),
        _ => Value::Raw(d),
    })
}

/// Appends the binary value bytes of `param` to `out`.
/// Returns (type oid, format code, is_null). Oid 0 lets the server infer.
pub fn encode(param: &Param, out: &mut Vec<u8>) -> (u32, i16, bool) {
    match param {
        Param::Null => (0, 0, true),
        Param::I64(v) => {
            out.extend_from_slice(&v.to_be_bytes());
            (20, 1, false)
        }
        Param::F64(v) => {
            out.extend_from_slice(&v.to_be_bytes());
            (701, 1, false)
        }
        Param::Bool(v) => {
            out.push(u8::from(*v));
            (16, 1, false)
        }
        Param::Text(s) => {
            out.extend_from_slice(s.as_bytes());
            (0, 0, false)
        }
        Param::Bytes(b) => {
            out.extend_from_slice(b);
            (17, 1, false)
        }
        Param::Uuid(u) => {
            out.extend_from_slice(u);
            (2950, 1, false)
        }
        Param::TsMicros(v) => {
            out.extend_from_slice(&v.to_be_bytes());
            (1184, 1, false)
        }
        Param::TsNaive(v) => {
            out.extend_from_slice(&v.to_be_bytes());
            (1114, 1, false)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn round(p: Param) -> Value<'static> {
        let mut out = Vec::new();
        let (oid, fmt, null) = encode(&p, &mut out);
        let leaked: &'static [u8] = Box::leak(out.into_boxed_slice());
        if null {
            return decode(oid, None).unwrap();
        }
        assert!(fmt == 1 || oid == 0);
        if oid == 0 {
            return Value::Str(std::str::from_utf8(leaked).unwrap());
        }
        decode(oid, Some(leaked)).unwrap()
    }

    #[test]
    fn round_trips() {
        assert_eq!(round(Param::Null), Value::Null);
        assert_eq!(round(Param::I64(-5)), Value::I64(-5));
        assert_eq!(round(Param::F64(1.5)), Value::F64(1.5));
        assert_eq!(round(Param::Bool(true)), Value::Bool(true));
        assert_eq!(round(Param::Bool(false)), Value::Bool(false));
        assert_eq!(round(Param::Text("héllo")), Value::Str("héllo"));
        assert_eq!(
            round(Param::Bytes(&[0, 1, 255])),
            Value::Bytes(&[0, 1, 255])
        );
        let u: [u8; 16] = core::array::from_fn(|i| u8::try_from(i).unwrap());
        assert_eq!(round(Param::Uuid(u)), Value::Uuid(u));
        assert_eq!(round(Param::TsMicros(123)), Value::TsMicros(123));
        assert_eq!(round(Param::TsNaive(123)), Value::TsNaive(123));
    }

    #[test]
    fn text_like_oids() {
        for oid in [19, 25, 1042, 1043] {
            assert_eq!(decode(oid, Some(b"ab")).unwrap(), Value::Str("ab"));
        }
    }

    #[test]
    fn null_and_raw() {
        assert_eq!(decode(23, None).unwrap(), Value::Null);
        assert_eq!(decode(9999, Some(&[1, 2])).unwrap(), Value::Raw(&[1, 2]));
    }

    #[test]
    fn wrong_lengths() {
        for oid in [16, 20, 21, 23, 700, 701, 2950, 1114, 1184] {
            let err = decode(oid, Some(&[0, 0, 0])).unwrap_err();
            assert!(err.0.contains(&oid.to_string()) && err.0.contains('3'));
        }
        assert!(decode(16, Some(&[2])).is_err());
    }

    #[test]
    fn invalid_utf8() {
        for oid in [19, 25, 1042, 1043] {
            assert!(decode(oid, Some(&[0xff, 0xfe])).is_err());
        }
    }

    #[test]
    fn floats() {
        let b = f64::NAN.to_be_bytes();
        assert!(matches!(decode(701, Some(&b)).unwrap(), Value::F64(v) if v.is_nan()));
        let b = f32::INFINITY.to_be_bytes();
        assert_eq!(decode(700, Some(&b)).unwrap(), Value::F64(f64::INFINITY));
        let b = f64::NEG_INFINITY.to_be_bytes();
        assert_eq!(
            decode(701, Some(&b)).unwrap(),
            Value::F64(f64::NEG_INFINITY)
        );
        let b = 1.5f32.to_be_bytes();
        assert_eq!(decode(700, Some(&b)).unwrap(), Value::F64(1.5));
    }

    #[test]
    fn sign_extension() {
        assert_eq!(
            decode(21, Some(&(-2i16).to_be_bytes())).unwrap(),
            Value::I64(-2)
        );
        assert_eq!(
            decode(23, Some(&(-70000i32).to_be_bytes())).unwrap(),
            Value::I64(-70000)
        );
        assert_eq!(
            decode(20, Some(&i64::MIN.to_be_bytes())).unwrap(),
            Value::I64(i64::MIN)
        );
    }

    #[test]
    fn uuid_order() {
        let mut out = Vec::new();
        let u: [u8; 16] = core::array::from_fn(|i| u8::try_from(i).unwrap() + 1);
        encode(&Param::Uuid(u), &mut out);
        assert_eq!(out[0], 1);
        assert_eq!(out[15], 16);
    }

    #[test]
    fn timestamp_infinity() {
        for (oid, make) in [
            (1114, Value::TsNaive as fn(i64) -> Value<'static>),
            (1184, Value::TsMicros),
        ] {
            for v in [i64::MAX, i64::MIN] {
                assert_eq!(decode(oid, Some(&v.to_be_bytes())).unwrap(), make(v));
            }
        }
    }

    #[test]
    fn timestamp_oids_on_encode() {
        let mut out = Vec::new();
        assert_eq!(encode(&Param::TsNaive(i64::MAX), &mut out).0, 1114);
        assert_eq!(encode(&Param::TsMicros(i64::MIN), &mut out).0, 1184);
        assert_eq!(&out[..8], &i64::MAX.to_be_bytes());
    }
}
