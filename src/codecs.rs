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
    /// date: days since 2000-01-01. `infinity` is `i32::MAX`, `-infinity` is `i32::MIN`.
    Date(i32),
    /// time (no time zone): microseconds since midnight.
    Time(i64),
    /// numeric, as text Python's `Decimal` parses (`NaN`, `Infinity` included).
    NumericOwned(String),
    /// interval with no months: days and microseconds, both exact.
    Interval { days: i32, micros: i64 },
    /// timetz: microseconds since midnight and the zone offset in seconds
    /// *west* of UTC (Postgres wire sign: UTC+02:00 is `-7200`).
    TimeTz { micros: i64, offset: i32 },
    /// inet (`is_cidr` false) or cidr (`is_cidr` true): address and prefix bits.
    Inet {
        addr: std::net::IpAddr,
        bits: u8,
        is_cidr: bool,
    },
    /// macaddr: 6 bytes.
    MacAddr([u8; 6]),
    /// macaddr8: 8 bytes.
    MacAddr8([u8; 8]),
    /// An array, nested one list per dimension (at most 6); NULL elements are `Value::Null`.
    Array(Vec<Value<'a>>),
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
    /// Sent as date, days since 2000-01-01 (`i32::MAX` and `i32::MIN` are infinity).
    Date(i32),
    /// Sent as time, microseconds since midnight.
    Time(i64),
    /// Sent as numeric: the binary form built by [`numeric_bytes`].
    Numeric(&'a [u8]),
    /// Sent as interval with no months.
    Interval { days: i32, micros: i64 },
    /// Sent as a one-dimensional array of the first non-null element's type.
    /// Items must share one type; an array with no items must not be sent this way.
    Array(Vec<Param<'a>>),
}

/// Returns the element oid of a supported array type oid.
fn array_elem(oid: u32) -> Option<u32> {
    Some(match oid {
        1000 => 16,
        1005 => 21,
        1007 => 23,
        1016 => 20,
        1021 => 700,
        1022 => 701,
        1003 => 19,
        1009 => 25,
        1014 => 1042,
        1015 => 1043,
        2951 => 2950,
        1115 => 1114,
        1185 => 1184,
        1182 => 1082,
        1231 => 1700,
        1270 => 1266,
        1041 => 869,
        651 => 650,
        1040 => 829,
        775 => 774,
        _ => return None,
    })
}

/// Reads a big-endian i32 at `*pos` and moves `*pos` past it.
fn be_i32(oid: u32, d: &[u8], pos: &mut usize) -> Result<i32, WireError> {
    let end = *pos + 4;
    let b = d
        .get(*pos..end)
        .ok_or_else(|| wire_error(format!("truncated array for type oid {oid}")))?;
    *pos = end;
    Ok(i32::from_be_bytes([b[0], b[1], b[2], b[3]]))
}

/// Most dimensions Postgres allows in an array.
const MAX_DIMS: usize = 6;

/// Reads the dimension sizes, checking their count, signs and total
/// against the bytes left (each element takes at least 4 bytes).
fn array_dims(oid: u32, d: &[u8], pos: &mut usize, ndim: i32) -> Result<Vec<usize>, WireError> {
    let ndim = usize::try_from(ndim)
        .ok()
        .filter(|n| *n <= MAX_DIMS)
        .ok_or_else(|| wire_error(format!("bad array dimension count {ndim}")))?;
    let mut dims = Vec::with_capacity(ndim);
    let mut total = 1usize;
    for _ in 0..ndim {
        let size = be_i32(oid, d, pos)?;
        let _lower_bound = be_i32(oid, d, pos)?;
        let n = usize::try_from(size)
            .ok()
            .filter(|n| *n > 0)
            .ok_or_else(|| wire_error("bad array size"))?;
        total = total
            .checked_mul(n)
            .ok_or_else(|| wire_error("array too large"))?;
        dims.push(n);
    }
    let room = d.len().saturating_sub(*pos) / 4;
    if total > room {
        return Err(wire_error(format!("truncated array for type oid {oid}")));
    }
    Ok(dims)
}

/// Decodes `n` flat array elements, each a length then its bytes.
fn array_items<'a>(
    elem: u32,
    d: &'a [u8],
    pos: &mut usize,
    n: usize,
) -> Result<Vec<Value<'a>>, WireError> {
    let mut items = Vec::with_capacity(n);
    for _ in 0..n {
        let len = be_i32(elem, d, pos)?;
        let data = match usize::try_from(len) {
            Ok(l) => {
                let end = pos.checked_add(l).filter(|e| *e <= d.len());
                let end = end.ok_or_else(|| wire_error("truncated array element"))?;
                let slice = &d[*pos..end];
                *pos = end;
                Some(slice)
            }
            Err(_) if len == -1 => None,
            Err(_) => return Err(wire_error("bad array element length")),
        };
        items.push(decode(elem, data)?);
    }
    Ok(items)
}

/// Groups flat items into nested lists, one level per dimension.
fn nest<'a>(dims: &[usize], items: &mut impl Iterator<Item = Value<'a>>) -> Vec<Value<'a>> {
    match dims {
        [] => Vec::new(),
        [n] => items.take(*n).collect(),
        [n, rest @ ..] => (0..*n).map(|_| Value::Array(nest(rest, items))).collect(),
    }
}

/// Decodes a binary array of up to 6 dimensions.
fn array(oid: u32, d: &[u8]) -> Result<Value<'_>, WireError> {
    let mut pos = 0;
    let ndim = be_i32(oid, d, &mut pos)?;
    let _has_null = be_i32(oid, d, &mut pos)?;
    let elem = u32::from_be_bytes(be_i32(oid, d, &mut pos)?.to_be_bytes());
    let dims = array_dims(oid, d, &mut pos, ndim)?;
    let total: usize = dims.iter().product();
    let items = array_items(elem, d, &mut pos, total)?;
    if dims.len() <= 1 {
        return Ok(Value::Array(items));
    }
    Ok(Value::Array(nest(&dims, &mut items.into_iter())))
}

/// Decodes a timetz: microseconds since midnight, then the zone in seconds west of UTC.
fn timetz(oid: u32, d: &[u8]) -> Result<Value<'static>, WireError> {
    let b: [u8; 12] = fixed(oid, d)?;
    let micros = i64::from_be_bytes(b[..8].try_into().unwrap_or_default());
    let offset = i32::from_be_bytes(b[8..].try_into().unwrap_or_default());
    if !(0..=86_400_000_000).contains(&micros) || offset.unsigned_abs() > 57_600 {
        return Err(wire_error(format!("timetz out of range for oid {oid}")));
    }
    Ok(Value::TimeTz { micros, offset })
}

/// Decodes inet or cidr: family, prefix bits, is_cidr, length, address.
fn inet(oid: u32, d: &[u8]) -> Result<Value<'static>, WireError> {
    let bad = || wire_error(format!("bad network address for type oid {oid}"));
    let [family, bits, is_cidr, len, addr @ ..] = d else {
        return Err(bad());
    };
    let (max_bits, ip) = match (*family, *len, addr) {
        (2, 4, a) if a.len() == 4 => (
            32,
            std::net::IpAddr::from(<[u8; 4]>::try_from(a).map_err(|_| bad())?),
        ),
        (3, 16, a) if a.len() == 16 => (
            128,
            std::net::IpAddr::from(<[u8; 16]>::try_from(a).map_err(|_| bad())?),
        ),
        _ => return Err(bad()),
    };
    if *bits > max_bits || *is_cidr > 1 {
        return Err(bad());
    }
    Ok(Value::Inet {
        addr: ip,
        bits: *bits,
        is_cidr: *is_cidr == 1,
    })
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

/// Returns the numeric digit group at `idx`, or 0 outside the stored groups.
fn numeric_group(digits: &[u8], idx: i32) -> i16 {
    usize::try_from(idx)
        .ok()
        .and_then(|i| digits.get(i * 2..i * 2 + 2))
        .map_or(0, |b| i16::from_be_bytes([b[0], b[1]]))
}

/// Writes the digit group `g` as 4 digits, or as is when `first`.
fn push_group(out: &mut String, g: i16, first: bool) {
    use std::fmt::Write;
    let _ = if first {
        write!(out, "{g}")
    } else {
        write!(out, "{g:04}")
    };
}

/// Converts a binary numeric to the text form `Decimal` accepts.
fn numeric_text(oid: u32, d: &[u8]) -> Result<String, WireError> {
    let head: [u8; 8] = d
        .get(..8)
        .and_then(|h| h.try_into().ok())
        .ok_or_else(|| wire_error(format!("bad length {} for type oid {oid}", d.len())))?;
    let ndigits = i16::from_be_bytes([head[0], head[1]]);
    let weight = i32::from(i16::from_be_bytes([head[2], head[3]]));
    let sign = u16::from_be_bytes([head[4], head[5]]);
    let dscale = usize::from(u16::from_be_bytes([head[6], head[7]]));
    let digits = &d[8..];
    if usize::try_from(ndigits).ok().map(|n| n * 2) != Some(digits.len()) {
        return Err(wire_error(format!(
            "bad length {} for type oid {oid}",
            d.len()
        )));
    }
    let mut out = String::new();
    match sign {
        0 => {}
        0x4000 => out.push('-'),
        0xC000 => return Ok("NaN".into()),
        0xD000 => return Ok("Infinity".into()),
        0xF000 => return Ok("-Infinity".into()),
        s => return Err(wire_error(format!("bad numeric sign {s:#x} for oid {oid}"))),
    }
    if weight < 0 {
        out.push('0');
    }
    for w in 0..=weight {
        push_group(&mut out, numeric_group(digits, w), w == 0);
    }
    if dscale > 0 {
        out.push('.');
        let start = out.len();
        for k in 0..dscale.div_ceil(4) {
            let idx = weight + 1 + i32::try_from(k).unwrap_or(0);
            push_group(&mut out, numeric_group(digits, idx), false);
        }
        out.truncate(start + dscale);
    }
    Ok(out)
}

/// Decodes jsonb: a version byte (1), then the JSON text.
fn jsonb(oid: u32, d: &[u8]) -> Result<&str, WireError> {
    match d.split_first() {
        Some((1, rest)) => utf8(oid, rest),
        _ => Err(wire_error("bad jsonb version byte for oid 3802")),
    }
}

/// Decodes an interval, refusing a months field.
fn interval(oid: u32, d: &[u8]) -> Result<Value<'static>, WireError> {
    let b: [u8; 16] = fixed(oid, d)?;
    let micros = i64::from_be_bytes(b[..8].try_into().unwrap_or_default());
    let days = i32::from_be_bytes(b[8..12].try_into().unwrap_or_default());
    let months = i32::from_be_bytes(b[12..].try_into().unwrap_or_default());
    if months != 0 {
        return Err(wire_error(
            "interval has a months field, which a timedelta cannot hold",
        ));
    }
    Ok(Value::Interval { days, micros })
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
        19 | 25 | 114 | 1042 | 1043 => Value::Str(utf8(oid, d)?),
        3802 => Value::Str(jsonb(oid, d)?),
        1082 => Value::Date(i32::from_be_bytes(fixed(oid, d)?)),
        1083 => Value::Time(i64::from_be_bytes(fixed(oid, d)?)),
        1700 => Value::NumericOwned(numeric_text(oid, d)?),
        1186 => interval(oid, d)?,
        700 => Value::F64(f32::from_be_bytes(fixed(oid, d)?).into()),
        701 => Value::F64(f64::from_be_bytes(fixed(oid, d)?)),
        2950 => Value::Uuid(fixed(oid, d)?),
        1114 => Value::TsNaive(i64::from_be_bytes(fixed(oid, d)?)),
        1184 => Value::TsMicros(i64::from_be_bytes(fixed(oid, d)?)),
        1266 => timetz(oid, d)?,
        869 | 650 => inet(oid, d)?,
        829 => Value::MacAddr(fixed(oid, d)?),
        774 => Value::MacAddr8(fixed(oid, d)?),
        _ if array_elem(oid).is_some() => array(oid, d)?,
        _ => Value::Raw(d),
    })
}

/// Returns (element oid, array oid) for a parameter used as an array item.
fn item_oids(p: &Param) -> (u32, u32) {
    match p {
        Param::I64(_) => (20, 1016),
        Param::F64(_) => (701, 1022),
        Param::Bool(_) => (16, 1000),
        Param::Uuid(_) => (2950, 2951),
        Param::TsMicros(_) => (1184, 1185),
        Param::TsNaive(_) => (1114, 1115),
        Param::Date(_) => (1082, 1182),
        Param::Time(_) => (1083, 1183),
        Param::Numeric(_) => (1700, 1231),
        Param::Interval { .. } => (1186, 1187),
        _ => (25, 1009),
    }
}

/// Appends a one-dimensional binary array. Returns (array oid, 1, false).
fn encode_array(items: &[Param], out: &mut Vec<u8>) -> (u32, i16, bool) {
    let first = items.iter().find(|p| !matches!(p, Param::Null));
    let (elem, array_oid) = first.map_or((25, 1009), item_oids);
    let ndim = i32::from(!items.is_empty());
    let has_null = i32::from(items.iter().any(|p| matches!(p, Param::Null)));
    out.extend_from_slice(&ndim.to_be_bytes());
    out.extend_from_slice(&has_null.to_be_bytes());
    out.extend_from_slice(&elem.to_be_bytes());
    if !items.is_empty() {
        out.extend_from_slice(&i32::try_from(items.len()).unwrap_or(i32::MAX).to_be_bytes());
        out.extend_from_slice(&1i32.to_be_bytes());
    }
    for item in items {
        let at = out.len();
        out.extend_from_slice(&[0; 4]);
        let (_, _, null) = encode(item, out);
        let len = if null {
            -1
        } else {
            i32::try_from(out.len() - at - 4).unwrap_or(i32::MAX)
        };
        out[at..at + 4].copy_from_slice(&len.to_be_bytes());
    }
    (array_oid, 1, false)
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
        Param::Date(v) => {
            out.extend_from_slice(&v.to_be_bytes());
            (1082, 1, false)
        }
        Param::Time(v) => {
            out.extend_from_slice(&v.to_be_bytes());
            (1083, 1, false)
        }
        Param::Numeric(b) => {
            out.extend_from_slice(b);
            (1700, 1, false)
        }
        Param::Interval { days, micros } => {
            out.extend_from_slice(&micros.to_be_bytes());
            out.extend_from_slice(&days.to_be_bytes());
            out.extend_from_slice(&0i32.to_be_bytes());
            (1186, 1, false)
        }
        Param::Array(items) => encode_array(items, out),
    }
}

/// Splits a decimal text into (negative, digits, scale): the value is
/// `digits` with `scale` digits after the point. Rejects anything else.
fn split_decimal(text: &str) -> Option<(bool, Vec<u8>, usize)> {
    let (neg, rest) = match text.strip_prefix('-') {
        Some(r) => (true, r),
        None => (false, text.strip_prefix('+').unwrap_or(text)),
    };
    let (mantissa, exp) = match rest.split_once(['E', 'e']) {
        Some((m, e)) => (m, e.parse::<i64>().ok()?),
        None => (rest, 0),
    };
    let (int, frac) = mantissa.split_once('.').unwrap_or((mantissa, ""));
    let mut digits: Vec<u8> = int.bytes().chain(frac.bytes()).collect();
    if digits.is_empty() || !digits.iter().all(u8::is_ascii_digit) {
        return None;
    }
    let scale = i64::try_from(frac.len()).ok()? - exp;
    if scale < 0 {
        let zeros = usize::try_from(-scale).ok()?;
        if zeros > NUMERIC_MAX_INT_DIGITS {
            return None;
        }
        digits.resize(digits.len() + zeros, b'0');
    }
    let scale = usize::try_from(scale.max(0)).ok()?;
    (scale <= NUMERIC_MAX_SCALE && digits.len() - scale.min(digits.len()) <= NUMERIC_MAX_INT_DIGITS)
        .then_some((neg, digits, scale))
}

/// Most digits Postgres keeps before the decimal point.
const NUMERIC_MAX_INT_DIGITS: usize = 131_072;
/// Most digits Postgres keeps after the decimal point.
const NUMERIC_MAX_SCALE: usize = 16_383;

/// Builds the binary numeric for the text of a `Decimal` (`NaN`,
/// `Infinity`, `-Infinity` and exponent forms included). `None` if the
/// text is not a number Postgres can hold, such as `sNaN`.
pub fn numeric_bytes(text: &str) -> Option<Vec<u8>> {
    let special = match text {
        "NaN" | "-NaN" => Some(0xC000u16),
        "Infinity" | "+Infinity" => Some(0xD000),
        "-Infinity" => Some(0xF000),
        _ => None,
    };
    let (neg, digits, scale) = match special {
        Some(sign) => return Some(numeric_header(0, 0, sign, 0, &[])),
        None => split_decimal(text)?,
    };
    // Pad so the integer part and the fraction both end on a group of 4.
    let mut padded = vec![b'0'; scale.saturating_sub(digits.len())];
    padded.extend_from_slice(&digits);
    let int_len = padded.len() - scale;
    let lead = (4 - int_len % 4) % 4;
    let mut full = vec![b'0'; lead];
    full.extend_from_slice(&padded);
    full.resize(full.len().div_ceil(4) * 4, b'0');
    let mut groups: Vec<i16> = full
        .chunks(4)
        .map(|c| c.iter().fold(0i16, |a, d| a * 10 + i16::from(d - b'0')))
        .collect();
    let mut weight = i16::try_from((int_len + lead) / 4).ok()? - 1;
    let skip = groups.iter().take_while(|g| **g == 0).count();
    groups.drain(..skip);
    weight -= i16::try_from(skip).ok()?;
    while groups.last() == Some(&0) {
        groups.pop();
    }
    let sign = if neg && !groups.is_empty() { 0x4000 } else { 0 };
    let weight = if groups.is_empty() { 0 } else { weight };
    Some(numeric_header(weight, groups.len(), sign, scale, &groups))
}

/// Lays out a binary numeric: ndigits, weight, sign, dscale, digit groups.
fn numeric_header(
    weight: i16,
    ndigits: usize,
    sign: u16,
    dscale: usize,
    groups: &[i16],
) -> Vec<u8> {
    let mut out = Vec::with_capacity(8 + 2 * groups.len());
    out.extend_from_slice(&i16::try_from(ndigits).unwrap_or(0).to_be_bytes());
    out.extend_from_slice(&weight.to_be_bytes());
    out.extend_from_slice(&sign.to_be_bytes());
    out.extend_from_slice(&u16::try_from(dscale).unwrap_or(0).to_be_bytes());
    for g in groups {
        out.extend_from_slice(&g.to_be_bytes());
    }
    out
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

    fn numeric(ndigits: i16, weight: i16, sign: u16, dscale: u16, groups: &[i16]) -> Vec<u8> {
        let mut v = Vec::new();
        for x in [ndigits, weight, sign.cast_signed(), dscale.cast_signed()] {
            v.extend_from_slice(&x.to_be_bytes());
        }
        for g in groups {
            v.extend_from_slice(&g.to_be_bytes());
        }
        v
    }

    fn num_text(bytes: &[u8]) -> String {
        match decode(1700, Some(bytes)).unwrap() {
            Value::NumericOwned(s) => s,
            v => panic!("{v:?}"),
        }
    }

    #[test]
    fn numeric_values() {
        assert_eq!(num_text(&numeric(0, 0, 0, 0, &[])), "0");
        assert_eq!(num_text(&numeric(2, 1, 0, 0, &[1, 2345])), "12345");
        assert_eq!(num_text(&numeric(1, -1, 0x4000, 2, &[1200])), "-0.12");
        assert_eq!(num_text(&numeric(1, -1, 0, 4, &[5])), "0.0005");
        assert_eq!(num_text(&numeric(1, 1, 0, 0, &[3])), "30000");
        assert_eq!(num_text(&numeric(0, 0, 0xC000, 0, &[])), "NaN");
        assert_eq!(num_text(&numeric(0, 0, 0xF000, 0, &[])), "-Infinity");
        assert!(decode(1700, Some(&[0; 5])).is_err());
    }

    #[test]
    fn json_and_interval() {
        assert_eq!(decode(3802, Some(b"\x01{}")).unwrap(), Value::Str("{}"));
        assert!(decode(3802, Some(b"\x02{}")).is_err());
        assert_eq!(decode(114, Some(b"[]")).unwrap(), Value::Str("[]"));
        let mut iv = 5i64.to_be_bytes().to_vec();
        iv.extend_from_slice(&2i32.to_be_bytes());
        iv.extend_from_slice(&0i32.to_be_bytes());
        assert_eq!(
            decode(1186, Some(&iv)).unwrap(),
            Value::Interval { days: 2, micros: 5 }
        );
        iv[15] = 1;
        assert!(decode(1186, Some(&iv)).is_err());
    }

    fn arr(ndim: i32, elem: u32, dims: &[i32], items: &[&[u8]]) -> Vec<u8> {
        let mut v = Vec::new();
        v.extend_from_slice(&ndim.to_be_bytes());
        v.extend_from_slice(&0i32.to_be_bytes());
        v.extend_from_slice(&elem.to_be_bytes());
        for n in dims {
            v.extend_from_slice(&n.to_be_bytes());
            v.extend_from_slice(&1i32.to_be_bytes());
        }
        for it in items {
            v.extend_from_slice(&i32::try_from(it.len()).unwrap().to_be_bytes());
            v.extend_from_slice(it);
        }
        v
    }

    #[test]
    fn timetz_decodes_and_rejects() {
        let mut b = 3_600_000_000i64.to_be_bytes().to_vec();
        b.extend_from_slice(&(-7200i32).to_be_bytes());
        assert_eq!(
            decode(1266, Some(&b)).unwrap(),
            Value::TimeTz {
                micros: 3_600_000_000,
                offset: -7200
            }
        );
        assert!(decode(1266, Some(&b[..11])).is_err());
        b[8..].copy_from_slice(&100_000i32.to_be_bytes());
        assert!(decode(1266, Some(&b)).is_err());
        b[..8].copy_from_slice(&(-1i64).to_be_bytes());
        assert!(decode(1266, Some(&b)).is_err());
    }

    #[test]
    fn inet_decodes_and_rejects() {
        let v4 = [2, 24, 1, 4, 10, 0, 0, 0];
        assert_eq!(
            decode(650, Some(&v4)).unwrap(),
            Value::Inet {
                addr: "10.0.0.0".parse().unwrap(),
                bits: 24,
                is_cidr: true
            }
        );
        let mut v6 = vec![3, 128, 0, 16];
        v6.extend_from_slice(&[0; 15]);
        v6.push(1);
        assert_eq!(
            decode(869, Some(&v6)).unwrap(),
            Value::Inet {
                addr: "::1".parse().unwrap(),
                bits: 128,
                is_cidr: false
            }
        );
        assert!(decode(869, Some(&[4, 24, 0, 4, 1, 2, 3, 4])).is_err());
        assert!(decode(869, Some(&[2, 33, 0, 4, 1, 2, 3, 4])).is_err());
        assert!(decode(869, Some(&[2, 24, 2, 4, 1, 2, 3, 4])).is_err());
        assert!(decode(869, Some(&[2, 24, 0, 16, 1, 2, 3, 4])).is_err());
        assert!(decode(869, Some(&[2, 24, 0, 4, 1, 2, 3])).is_err());
        assert!(decode(869, Some(&[2, 24])).is_err());
        v6[1] = 129;
        assert!(decode(869, Some(&v6)).is_err());
    }

    #[test]
    fn macaddr_decodes() {
        assert_eq!(
            decode(829, Some(&[1, 2, 3, 4, 5, 6])).unwrap(),
            Value::MacAddr([1, 2, 3, 4, 5, 6])
        );
        assert_eq!(decode(774, Some(&[1; 8])).unwrap(), Value::MacAddr8([1; 8]));
        assert!(decode(829, Some(&[1; 8])).is_err());
        assert!(decode(774, Some(&[1; 6])).is_err());
    }

    #[test]
    fn two_dimensional_array_nests() {
        let one = 1i32.to_be_bytes();
        let items: Vec<&[u8]> = vec![&one; 6];
        let b = arr(2, 23, &[2, 3], &items);
        let row = Value::Array(vec![Value::I64(1); 3]);
        assert_eq!(
            decode(1007, Some(&b)).unwrap(),
            Value::Array(vec![row.clone(), row])
        );
    }

    #[test]
    fn new_type_arrays_decode() {
        let b = arr(1, 829, &[1], &[&[1, 2, 3, 4, 5, 6]]);
        assert_eq!(
            decode(1040, Some(&b)).unwrap(),
            Value::Array(vec![Value::MacAddr([1, 2, 3, 4, 5, 6])])
        );
        let b = arr(1, 869, &[1], &[&[2, 8, 0, 4, 1, 2, 3, 4]]);
        assert!(matches!(decode(1041, Some(&b)).unwrap(), Value::Array(v) if v.len() == 1));
    }

    #[test]
    fn hostile_arrays_are_rejected() {
        assert!(decode(1007, Some(&arr(7, 23, &[1; 7], &[]))).is_err());
        assert!(decode(1007, Some(&arr(-1, 23, &[], &[]))).is_err());
        assert!(decode(1007, Some(&arr(1, 23, &[i32::MAX], &[]))).is_err());
        assert!(decode(1007, Some(&arr(6, 23, &[i32::MAX; 6], &[]))).is_err());
        assert!(decode(1007, Some(&arr(2, 23, &[i32::MAX, 0], &[]))).is_err());
        assert!(decode(1007, Some(&arr(1, 23, &[-1], &[]))).is_err());
        assert!(decode(1007, Some(&arr(1, 23, &[2], &[&[0, 0, 0, 1]]))).is_err());
        let mut b = arr(1, 23, &[1], &[&[0, 0, 0, 1]]);
        let at = b.len() - 8;
        b[at..at + 4].copy_from_slice(&i32::MAX.to_be_bytes());
        assert!(decode(1007, Some(&b)).is_err());
    }
}
