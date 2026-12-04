//! Frontend messages: encodes the client messages sent to the server.

use bytes::BytesMut;
use postgres_protocol::IsNull;
use postgres_protocol::message::frontend::{self, BindError};

use crate::error::{WireError, wire_error};

/// One bound parameter: type oid, format code (0 text, 1 binary), value (None is NULL).
pub type Param<'a> = (u32, i16, Option<&'a [u8]>);

/// Turns an `io::Error` from the encoder into a `WireError`.
fn enc(e: impl std::fmt::Display) -> WireError {
    wire_error(format!("cannot encode message: {e}"))
}

/// The SSLRequest packet.
#[must_use]
pub fn ssl_request() -> Vec<u8> {
    let mut buf = BytesMut::new();
    frontend::ssl_request(&mut buf);
    buf.to_vec()
}

/// The startup packet (protocol 3.0); always asks for `client_encoding=UTF8`.
///
/// # Errors
/// Fails if a name or value contains a NUL byte.
pub fn startup(user: &str, database: &str, extra: &[(&str, &str)]) -> Result<Vec<u8>, WireError> {
    let mut buf = BytesMut::new();
    let base = [
        ("user", user),
        ("database", database),
        ("client_encoding", "UTF8"),
    ];
    let all = base.iter().copied().chain(extra.iter().copied());
    frontend::startup_message(all, &mut buf).map_err(enc)?;
    Ok(buf.to_vec())
}

/// A PasswordMessage.
///
/// # Errors
/// Fails if the password contains a NUL byte.
pub fn password(p: &str) -> Result<Vec<u8>, WireError> {
    let mut buf = BytesMut::new();
    frontend::password_message(p.as_bytes(), &mut buf).map_err(enc)?;
    Ok(buf.to_vec())
}

/// A SASLInitialResponse for the given mechanism.
///
/// # Errors
/// Fails if the mechanism contains a NUL byte or the data is too large.
pub fn sasl_initial(mechanism: &str, data: &[u8]) -> Result<Vec<u8>, WireError> {
    let mut buf = BytesMut::new();
    frontend::sasl_initial_response(mechanism, data, &mut buf).map_err(enc)?;
    Ok(buf.to_vec())
}

/// A SASLResponse.
///
/// # Errors
/// Fails if the data is too large.
pub fn sasl_response(data: &[u8]) -> Result<Vec<u8>, WireError> {
    let mut buf = BytesMut::new();
    frontend::sasl_response(data, &mut buf).map_err(enc)?;
    Ok(buf.to_vec())
}

/// The Terminate message.
#[must_use]
pub fn terminate() -> Vec<u8> {
    let mut buf = BytesMut::new();
    frontend::terminate(&mut buf);
    buf.to_vec()
}

/// Builds a message: tag, then a length that counts itself and the body.
#[allow(dead_code)] // used from lib.rs once COPY is wired
fn message(tag: u8, body: &[u8]) -> Result<Vec<u8>, WireError> {
    let len = i32::try_from(body.len() + 4).map_err(|_| wire_error("message too large"))?;
    let mut out = Vec::with_capacity(body.len() + 5);
    out.push(tag);
    out.extend_from_slice(&len.to_be_bytes());
    out.extend_from_slice(body);
    Ok(out)
}

/// A CopyData message carrying `data`.
///
/// # Errors
/// Fails if the data is too large.
#[allow(dead_code)] // used from lib.rs once COPY is wired
pub fn copy_data(data: &[u8]) -> Result<Vec<u8>, WireError> {
    message(b'd', data)
}

/// The CopyDone message.
#[must_use]
#[allow(dead_code)] // used from lib.rs once COPY is wired
pub fn copy_done() -> Vec<u8> {
    vec![b'c', 0, 0, 0, 4]
}

/// A CopyFail message with the given error text.
///
/// # Errors
/// Fails if the message contains a NUL byte.
#[allow(dead_code)] // used from lib.rs once COPY is wired
pub fn copy_fail(text: &str) -> Result<Vec<u8>, WireError> {
    if text.as_bytes().contains(&0) {
        return Err(wire_error("CopyFail message contains a NUL byte"));
    }
    let mut body = text.as_bytes().to_vec();
    body.push(0);
    message(b'f', &body)
}

/// Which statement a query runs, and whether it is parsed and described first.
pub struct Target<'a> {
    /// Statement name; empty is the unnamed statement.
    pub name: &'a str,
    /// Send Parse and Describe (false: reuse a statement parsed earlier).
    pub parse: bool,
    /// Statements to close first.
    pub close: &'a [String],
}

/// Close(statements), then Parse (if asked), Bind, Describe portal (if
/// parsed), Execute and Sync in one buffer, results all binary.
///
/// # Errors
/// Fails on more than 65535 parameters or a NUL byte in the SQL text.
pub fn query(sql: &str, params: &[Param<'_>], target: &Target<'_>) -> Result<Vec<u8>, WireError> {
    if params.len() > usize::from(u16::MAX) {
        return Err(wire_error("too many parameters (max 65535)"));
    }
    if sql.contains('\0') {
        return Err(wire_error("query contains a NUL byte"));
    }
    let mut buf = BytesMut::new();
    for name in target.close {
        frontend::close(b'S', name, &mut buf).map_err(enc)?;
    }
    if target.parse {
        frontend::parse(target.name, sql, params.iter().map(|p| p.0), &mut buf).map_err(enc)?;
    }
    frontend::bind(
        "",
        target.name,
        params.iter().map(|p| p.1),
        params.iter(),
        |p, out| {
            Ok(match p.2 {
                Some(v) => {
                    out.extend_from_slice(v);
                    IsNull::No
                }
                None => IsNull::Yes,
            })
        },
        Some(1),
        &mut buf,
    )
    .map_err(|e| match e {
        BindError::Conversion(e) => enc(e),
        BindError::Serialization(e) => enc(e),
    })?;
    if target.parse {
        frontend::describe(b'P', "", &mut buf).map_err(enc)?;
    }
    frontend::execute("", 0, &mut buf).map_err(enc)?;
    frontend::sync(&mut buf);
    Ok(buf.to_vec())
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The target of a plain one-shot query: unnamed, parsed, nothing to close.
    const ONE_SHOT: Target<'static> = Target {
        name: "",
        parse: true,
        close: &[],
    };

    #[test]
    fn ssl_and_terminate_are_exact() {
        assert_eq!(ssl_request(), [0, 0, 0, 8, 4, 210, 22, 47]);
        assert_eq!(terminate(), [b'X', 0, 0, 0, 4]);
    }

    #[test]
    fn startup_is_exact() {
        let got = startup("u", "d", &[("application_name", "a")]).unwrap();
        let mut body = vec![0, 3, 0, 0];
        for s in [
            "user",
            "u",
            "database",
            "d",
            "client_encoding",
            "UTF8",
            "application_name",
            "a",
        ] {
            body.extend_from_slice(s.as_bytes());
            body.push(0);
        }
        body.push(0);
        let mut want = u32::try_from(body.len() + 4)
            .unwrap()
            .to_be_bytes()
            .to_vec();
        want.extend(body);
        assert_eq!(got, want);
    }

    #[test]
    fn query_without_params_is_exact() {
        let got = query("SELECT 1", &[], &ONE_SHOT).unwrap();
        let mut want = vec![b'P', 0, 0, 0, 4 + 1 + 9 + 2, 0];
        want.extend_from_slice(b"SELECT 1\0");
        want.extend([0, 0]);
        want.extend([
            b'B',
            0,
            0,
            0,
            4 + 1 + 1 + 2 + 2 + 2 + 2,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            1,
            0,
            1,
        ]);
        want.extend([b'D', 0, 0, 0, 6, b'P', 0]);
        want.extend([b'E', 0, 0, 0, 9, 0, 0, 0, 0, 0]);
        want.extend([b'S', 0, 0, 0, 4]);
        assert_eq!(got, want);
    }

    #[test]
    fn query_with_two_params_is_exact() {
        let v = 7_i32.to_be_bytes();
        let got = query("S", &[(23, 1, Some(&v)), (25, 0, None)], &ONE_SHOT).unwrap();
        let mut want = vec![b'P', 0, 0, 0, 4 + 1 + 2 + 2 + 8, 0, b'S', 0, 0, 2];
        want.extend(23_u32.to_be_bytes());
        want.extend(25_u32.to_be_bytes());
        // Bind: portal, stmt, 2 formats, 2 values (4+4 and 4 for NULL), 1 result format.
        let blen = 4 + 1 + 1 + 2 + 4 + 2 + (4 + 4) + 4 + 2 + 2;
        want.extend([b'B', 0, 0, 0, blen, 0, 0, 0, 2, 0, 1, 0, 0, 0, 2]);
        want.extend([0, 0, 0, 4]);
        want.extend(v);
        want.extend([0xff, 0xff, 0xff, 0xff, 0, 1, 0, 1]);
        want.extend([b'D', 0, 0, 0, 6, b'P', 0]);
        want.extend([b'E', 0, 0, 0, 9, 0, 0, 0, 0, 0]);
        want.extend([b'S', 0, 0, 0, 4]);
        assert_eq!(got, want);
    }

    #[test]
    fn reused_statement_sends_close_bind_execute_sync() {
        let close = ["old".to_string()];
        let t = Target {
            name: "k_1",
            parse: false,
            close: &close,
        };
        let got = query("S", &[], &t).unwrap();
        assert_eq!(&got[..10], [b'C', 0, 0, 0, 9, b'S', b'o', b'l', b'd', 0]);
        assert_eq!(got[10], b'B');
    }

    #[test]
    fn query_rejects_bad_input() {
        assert!(query("a\0b", &[], &ONE_SHOT).is_err());
        let params = vec![(0, 0, None); 65536];
        assert!(query("S", &params, &ONE_SHOT).is_err());
    }

    #[test]
    fn copy_messages_are_exact() {
        assert_eq!(copy_data(b"ab").unwrap(), [b'd', 0, 0, 0, 6, b'a', b'b']);
        assert_eq!(copy_data(b"").unwrap(), [b'd', 0, 0, 0, 4]);
        assert_eq!(copy_done(), [b'c', 0, 0, 0, 4]);
        assert_eq!(copy_fail("x").unwrap(), [b'f', 0, 0, 0, 6, b'x', 0]);
        assert!(copy_fail("a\0b").is_err());
    }
}
