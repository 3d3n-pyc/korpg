//! The Rust core of korpg: it does no I/O.
#![allow(
    clippy::doc_markdown,
    clippy::enum_variant_names,
    clippy::byte_char_slices
)]
#![cfg_attr(test, allow(clippy::needless_pass_by_value))]

mod auth;
mod backend;
mod codecs;
mod error;
mod framing;
mod frontend;

use pyo3::exceptions::{PyOverflowError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::pybacked::{PyBackedBytes, PyBackedStr};
use pyo3::types::{
    PyBool, PyByteArray, PyBytes, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple,
};

use backend::Backend;
use codecs::{Param, Value};
use error::WireError as RustWireError;

pyo3::create_exception!(_core, WireError, PyValueError);

/// The Postgres wire protocol version this driver speaks (3.0).
const PROTOCOL_VERSION: u32 = 196_608;

const AUTH: u8 = 0;
const PARAM: u8 = 1;
const KEY: u8 = 2;
const READY: u8 = 3;
const ROWDESC: u8 = 4;
const ROWS: u8 = 5;
const DONE: u8 = 6;
const ERROR: u8 = 7;
const NOTICE: u8 = 8;
const PARSED: u8 = 9;
const BOUND: u8 = 10;
const NODATA: u8 = 11;
const EMPTY: u8 = 12;
const PARAMDESC: u8 = 13;
const CLOSED: u8 = 14;

/// Return the Postgres protocol version as sent in the startup message.
#[pyfunction]
fn protocol_version() -> u32 {
    PROTOCOL_VERSION
}

/// Turns a plain-Rust error into the Python `WireError`.
fn werr(e: RustWireError) -> PyErr {
    WireError::new_err(e.0)
}

/// Wraps bytes into a Python `bytes` object.
fn out_bytes(py: Python<'_>, v: &[u8]) -> Py<PyBytes> {
    PyBytes::new(py, v).unbind()
}

/// Python classes and objects used to build values, looked up once.
struct Cache {
    uuid: Py<PyAny>,
    timedelta: Py<PyAny>,
    datetime: Py<PyAny>,
    epoch: Py<PyAny>,
    dt_max: Py<PyAny>,
    dt_min: Py<PyAny>,
}

impl Cache {
    /// Looks up `uuid.UUID`, `datetime` and builds the epoch and the limits.
    fn new(py: Python<'_>) -> PyResult<Self> {
        let dt = py.import("datetime")?;
        let utc = dt.getattr("timezone")?.getattr("utc")?;
        let datetime = dt.getattr("datetime")?;
        let epoch = datetime.call1((2000, 1, 1, 0, 0, 0, 0, &utc))?;
        let kw = PyDict::new(py);
        kw.set_item("tzinfo", &utc)?;
        let limit = |name: &str| -> PyResult<Py<PyAny>> {
            Ok(datetime
                .getattr(name)?
                .call_method("replace", (), Some(&kw))?
                .unbind())
        };
        Ok(Self {
            uuid: py.import("uuid")?.getattr("UUID")?.unbind(),
            timedelta: dt.getattr("timedelta")?.unbind(),
            dt_max: limit("max")?,
            dt_min: limit("min")?,
            epoch: epoch.unbind(),
            datetime: datetime.unbind(),
        })
    }

    /// A timestamp as an aware UTC datetime.
    fn timestamp<'py>(&self, py: Python<'py>, micros: i64) -> PyResult<Bound<'py, PyAny>> {
        match micros {
            i64::MAX => Ok(self.dt_max.bind(py).clone()),
            i64::MIN => Ok(self.dt_min.bind(py).clone()),
            _ => {
                let delta = self.timedelta.bind(py).call1((0, 0, micros))?;
                self.epoch.bind(py).add(delta)
            }
        }
    }

    /// Microseconds since the epoch of an aware datetime.
    fn micros(&self, py: Python<'_>, obj: &Bound<'_, PyAny>) -> PyResult<i64> {
        if obj.call_method0("utcoffset")?.is_none() {
            return Err(PyTypeError::new_err(
                "naive datetime is not supported, give it a timezone",
            ));
        }
        let d = obj.sub(self.epoch.bind(py))?;
        let days: i128 = d.getattr("days")?.extract()?;
        let secs: i128 = d.getattr("seconds")?.extract()?;
        let us: i128 = d.getattr("microseconds")?.extract()?;
        i64::try_from((days * 86_400 + secs) * 1_000_000 + us)
            .map_err(|_| PyOverflowError::new_err("datetime out of range"))
    }
}

/// Decoding state: the column types, the row type and the Python cache.
struct Decoder {
    oids: Vec<u32>,
    row_type: Option<Py<PyAny>>,
    cache: Cache,
}

impl Decoder {
    /// Converts one decoded value to Python.
    #[allow(clippy::needless_pass_by_value)]
    fn value<'py>(&self, py: Python<'py>, v: Value<'_>) -> PyResult<Bound<'py, PyAny>> {
        Ok(match v {
            Value::Null => py.None().into_bound(py),
            Value::I64(i) => i.into_pyobject(py)?.into_any(),
            Value::F64(f) => f.into_pyobject(py)?.into_any(),
            Value::Bool(b) => PyBool::new(py, b).to_owned().into_any(),
            Value::Str(s) => PyString::new(py, s).into_any(),
            Value::Bytes(b) | Value::Raw(b) => PyBytes::new(py, b).into_any(),
            Value::Uuid(u) => self
                .cache
                .uuid
                .bind(py)
                .call1((py.None(), PyBytes::new(py, &u)))?,
            Value::TsMicros(t) => self.cache.timestamp(py, t)?,
        })
    }

    /// Builds one row: a tuple, or `row_type(*values)`.
    fn row<'py>(&self, py: Python<'py>, cols: &[Option<&[u8]>]) -> PyResult<Bound<'py, PyAny>> {
        if cols.len() != self.oids.len() {
            return Err(WireError::new_err("row does not match the row description"));
        }
        let mut values = Vec::with_capacity(cols.len());
        for (oid, data) in self.oids.iter().zip(cols) {
            let v = codecs::decode(*oid, *data).map_err(werr)?;
            values.push(self.value(py, v)?);
        }
        let args = PyTuple::new(py, values)?;
        match &self.row_type {
            Some(t) => t.bind(py).call1(args),
            None => Ok(args.into_any()),
        }
    }

    /// Converts a non-row message to its (kind, payload) pair.
    fn payload<'py>(
        &mut self,
        py: Python<'py>,
        msg: Backend<'_>,
    ) -> PyResult<(u8, Bound<'py, PyAny>)> {
        let none = || py.None().into_bound(py);
        Ok(match msg {
            Backend::Authentication { code, data } => (
                AUTH,
                (code, PyBytes::new(py, data)).into_pyobject(py)?.into_any(),
            ),
            Backend::ParameterStatus { name, value } => {
                (PARAM, (name, value).into_pyobject(py)?.into_any())
            }
            Backend::BackendKeyData { pid, secret } => (
                KEY,
                (pid, PyBytes::new(py, secret))
                    .into_pyobject(py)?
                    .into_any(),
            ),
            Backend::ReadyForQuery(b) => (
                READY,
                PyString::new(py, &char::from(b).to_string()).into_any(),
            ),
            Backend::RowDescription(cols) => (ROWDESC, self.rowdesc(py, &cols)?),
            Backend::CommandComplete(tag) => (DONE, PyString::new(py, tag).into_any()),
            Backend::ErrorResponse(f) => (ERROR, fields(py, &f)?),
            Backend::NoticeResponse(f) => (NOTICE, fields(py, &f)?),
            Backend::ParseComplete => (PARSED, none()),
            Backend::BindComplete => (BOUND, none()),
            Backend::NoData => (NODATA, none()),
            Backend::EmptyQueryResponse => (EMPTY, none()),
            Backend::ParameterDescription(_) => (PARAMDESC, none()),
            Backend::CloseComplete => (CLOSED, none()),
            Backend::DataRow(_) => unreachable!("rows are handled by the caller"),
        })
    }

    /// Stores the column types and returns ((name, oid), ...).
    fn rowdesc<'py>(
        &mut self,
        py: Python<'py>,
        cols: &[(&str, u32, i16)],
    ) -> PyResult<Bound<'py, PyAny>> {
        self.oids = cols.iter().map(|c| c.1).collect();
        let items = cols.iter().map(|c| (c.0, c.1));
        Ok(PyTuple::new(py, items)?.into_any())
    }
}

/// An error or notice as a dict keyed by the 1-character field code.
fn fields<'py>(py: Python<'py>, f: &[(u8, &str)]) -> PyResult<Bound<'py, PyAny>> {
    let d = PyDict::new(py);
    for (code, text) in f {
        d.set_item(char::from(*code).to_string(), text)?;
    }
    Ok(d.into_any())
}

/// One connection's wire state: it frames, parses and decodes bytes.
#[pyclass(module = "korpg._core")]
struct Wire {
    framer: framing::Framer,
    dec: Decoder,
}

#[pymethods]
impl Wire {
    #[new]
    fn new(py: Python<'_>, max_message: usize) -> PyResult<Self> {
        Ok(Self {
            framer: framing::Framer::new(max_message),
            dec: Decoder {
                oids: Vec::new(),
                row_type: None,
                cache: Cache::new(py)?,
            },
        })
    }

    /// Push received bytes; return the (kind, payload) of each whole message.
    fn feed<'py>(&mut self, py: Python<'py>, data: &[u8]) -> PyResult<Bound<'py, PyList>> {
        self.framer.push(data);
        let out = PyList::empty(py);
        let mut rows: Option<Bound<'py, PyList>> = None;
        while let Some((tag, body)) = self.framer.next_frame().map_err(werr)? {
            let msg = backend::parse(tag, body).map_err(werr)?;
            if let Backend::DataRow(cols) = &msg {
                let row = self.dec.row(py, cols)?;
                rows.get_or_insert_with(|| PyList::empty(py)).append(row)?;
                continue;
            }
            if let Some(r) = rows.take() {
                out.append((ROWS, r))?;
            }
            out.append(self.dec.payload(py, msg)?)?;
        }
        if let Some(r) = rows {
            out.append((ROWS, r))?;
        }
        Ok(out)
    }

    /// Build a Parse/Bind/Execute/Sync batch; remember the row type.
    fn query(
        &mut self,
        py: Python<'_>,
        sql: &str,
        params: &Bound<'_, PyTuple>,
        row_type: Option<Py<PyAny>>,
    ) -> PyResult<Py<PyBytes>> {
        let mut buf = Vec::new();
        let mut meta = Vec::with_capacity(params.len());
        for (i, obj) in params.iter().enumerate() {
            let owned = self.owned_param(py, &obj, i)?;
            let start = buf.len();
            let (oid, fmt, null) = codecs::encode(&owned.as_param(), &mut buf);
            meta.push((oid, fmt, null, start, buf.len()));
        }
        let ps: Vec<frontend::Param<'_>> = meta
            .iter()
            .map(|&(oid, fmt, null, s, e)| (oid, fmt, (!null).then(|| &buf[s..e])))
            .collect();
        let msg = frontend::query(sql, &ps).map_err(werr)?;
        self.dec.row_type = row_type;
        Ok(out_bytes(py, &msg))
    }
}

/// A converted query parameter that owns its data.
enum Owned {
    Null,
    I64(i64),
    F64(f64),
    Bool(bool),
    Text(PyBackedStr),
    Bytes(PyBackedBytes),
    Uuid([u8; 16]),
    Ts(i64),
}

impl Owned {
    /// Borrows this value as a codec parameter.
    fn as_param(&self) -> Param<'_> {
        match self {
            Owned::Null => Param::Null,
            Owned::I64(v) => Param::I64(*v),
            Owned::F64(v) => Param::F64(*v),
            Owned::Bool(v) => Param::Bool(*v),
            Owned::Text(s) => Param::Text(s),
            Owned::Bytes(b) => Param::Bytes(b),
            Owned::Uuid(u) => Param::Uuid(*u),
            Owned::Ts(t) => Param::TsMicros(*t),
        }
    }
}

impl Wire {
    /// Converts the Python parameter at index `i`.
    fn owned_param(&self, py: Python<'_>, obj: &Bound<'_, PyAny>, i: usize) -> PyResult<Owned> {
        if obj.is_none() {
            Ok(Owned::Null)
        } else if obj.is_instance_of::<PyBool>() {
            Ok(Owned::Bool(obj.extract()?))
        } else if obj.is_instance_of::<PyInt>() {
            Ok(Owned::I64(obj.extract()?))
        } else if obj.is_instance_of::<PyFloat>() {
            Ok(Owned::F64(obj.extract()?))
        } else if obj.is_instance_of::<PyString>() {
            Ok(Owned::Text(obj.extract()?))
        } else if obj.is_instance_of::<PyBytes>() || obj.is_instance_of::<PyByteArray>() {
            Ok(Owned::Bytes(obj.extract()?))
        } else {
            self.owned_other(py, obj, i)
        }
    }

    /// Converts memoryview, UUID and datetime parameters; rejects the rest.
    fn owned_other(&self, py: Python<'_>, obj: &Bound<'_, PyAny>, i: usize) -> PyResult<Owned> {
        let c = &self.dec.cache;
        if obj.is_instance(c.uuid.bind(py))? {
            let b: PyBackedBytes = obj.getattr("bytes")?.extract()?;
            return Ok(Owned::Uuid((*b).try_into().expect("a UUID has 16 bytes")));
        }
        if obj.is_instance(c.datetime.bind(py))? {
            return Ok(Owned::Ts(c.micros(py, obj)?));
        }
        if obj.get_type().name()? == "memoryview" {
            let b = py.get_type::<PyBytes>().call1((obj,))?;
            return Ok(Owned::Bytes(b.extract()?));
        }
        let name = obj.get_type().name()?;
        Err(PyTypeError::new_err(format!(
            "unsupported type {name} for parameter ${}",
            i + 1
        )))
    }
}

/// A SCRAM-SHA-256 client exchange.
#[pyclass(name = "Scram", module = "korpg._core")]
struct PyScram {
    inner: auth::Scram,
}

#[pymethods]
impl PyScram {
    #[new]
    fn new(password: &str) -> Self {
        Self {
            inner: auth::Scram::new(password),
        }
    }

    /// The client-first message.
    fn client_first(&self, py: Python<'_>) -> Py<PyBytes> {
        out_bytes(py, &self.inner.client_first())
    }

    /// Consume the server-first message; return the client-final message.
    fn client_final(&mut self, py: Python<'_>, server_first: &[u8]) -> PyResult<Py<PyBytes>> {
        let m = self.inner.client_final(server_first).map_err(werr)?;
        Ok(out_bytes(py, &m))
    }

    /// Check the server-final message and its signature.
    fn verify(&mut self, server_final: &[u8]) -> PyResult<()> {
        self.inner.verify(server_final).map_err(werr)
    }
}

/// Picks the SASL mechanism from the server's list.
#[pyfunction]
fn pick_mechanism(server_list: &[u8]) -> PyResult<&'static str> {
    auth::pick_mechanism(server_list).map_err(werr)
}

/// The startup message.
#[pyfunction]
fn startup(py: Python<'_>, user: &str, database: &str) -> PyResult<Py<PyBytes>> {
    let m = frontend::startup(user, database, &[]).map_err(werr)?;
    Ok(out_bytes(py, &m))
}

/// The SSLRequest message.
#[pyfunction]
fn ssl_request(py: Python<'_>) -> Py<PyBytes> {
    out_bytes(py, &frontend::ssl_request())
}

/// A cleartext PasswordMessage.
#[pyfunction]
fn password(py: Python<'_>, pw: &str) -> PyResult<Py<PyBytes>> {
    let m = frontend::password(pw).map_err(werr)?;
    Ok(out_bytes(py, &m))
}

/// A PasswordMessage answering an MD5 request.
#[pyfunction]
fn md5(py: Python<'_>, user: &str, pw: &str, salt: [u8; 4]) -> PyResult<Py<PyBytes>> {
    let m = frontend::password(&auth::md5_password(user, pw, salt)).map_err(werr)?;
    Ok(out_bytes(py, &m))
}

/// The SASLInitialResponse message.
#[pyfunction]
fn sasl_initial(py: Python<'_>, mechanism: &str, data: &[u8]) -> PyResult<Py<PyBytes>> {
    let m = frontend::sasl_initial(mechanism, data).map_err(werr)?;
    Ok(out_bytes(py, &m))
}

/// The SASLResponse message.
#[pyfunction]
fn sasl_response(py: Python<'_>, data: &[u8]) -> PyResult<Py<PyBytes>> {
    let m = frontend::sasl_response(data).map_err(werr)?;
    Ok(out_bytes(py, &m))
}

/// The Terminate message.
#[pyfunction]
fn terminate(py: Python<'_>) -> Py<PyBytes> {
    out_bytes(py, &frontend::terminate())
}

/// The `korpg._core` module.
#[pymodule(name = "_core", gil_used = false)]
fn init(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(protocol_version, m)?)?;
    m.add_function(wrap_pyfunction!(pick_mechanism, m)?)?;
    m.add_function(wrap_pyfunction!(startup, m)?)?;
    m.add_function(wrap_pyfunction!(ssl_request, m)?)?;
    m.add_function(wrap_pyfunction!(password, m)?)?;
    m.add_function(wrap_pyfunction!(md5, m)?)?;
    m.add_function(wrap_pyfunction!(sasl_initial, m)?)?;
    m.add_function(wrap_pyfunction!(sasl_response, m)?)?;
    m.add_function(wrap_pyfunction!(terminate, m)?)?;
    m.add_class::<Wire>()?;
    m.add_class::<PyScram>()?;
    m.add("WireError", m.py().get_type::<WireError>())?;
    let kinds = [
        ("AUTH", AUTH),
        ("PARAM", PARAM),
        ("KEY", KEY),
        ("READY", READY),
        ("ROWDESC", ROWDESC),
        ("ROWS", ROWS),
        ("DONE", DONE),
        ("ERROR", ERROR),
        ("NOTICE", NOTICE),
        ("PARSED", PARSED),
        ("BOUND", BOUND),
        ("NODATA", NODATA),
        ("EMPTY", EMPTY),
        ("PARAMDESC", PARAMDESC),
        ("CLOSED", CLOSED),
    ];
    for (name, value) in kinds {
        m.add(name, value)?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn protocol_is_3_0() {
        assert_eq!(protocol_version(), 196_608);
    }
}
