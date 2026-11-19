//! The error every plain-Rust module returns: malformed data from the server,
//! a message over the size cap, or a failed authentication step.

use std::fmt;

/// Something in the wire data or the auth exchange is wrong.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WireError(pub String);

impl fmt::Display for WireError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for WireError {}

/// Shorthand for building a `WireError` from any message.
pub fn wire_error(message: impl Into<String>) -> WireError {
    WireError(message.into())
}
