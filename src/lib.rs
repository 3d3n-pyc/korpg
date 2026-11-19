//! The Rust core of korpg: it does no I/O.

use pyo3::prelude::*;

/// The Postgres wire protocol version this driver speaks (3.0).
const PROTOCOL_VERSION: u32 = 196_608;

/// Return the Postgres protocol version as sent in the startup message.
#[pyfunction]
fn protocol_version() -> u32 {
    PROTOCOL_VERSION
}

/// The `korpg._core` module.
#[pymodule(name = "_core")]
fn init(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(protocol_version, m)?)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn protocol_is_3_0() {
        assert_eq!(protocol_version(), 196_608);
    }
}
