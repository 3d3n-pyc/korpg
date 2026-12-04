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
mod copy;
mod error;
mod framing;
mod frontend;

use pyo3::exceptions::{PyOverflowError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::pybacked::{PyBackedBytes, PyBackedStr};
use pyo3::types::{
    PyBool, PyByteArray, PyBytes, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple,
};
use pyo3::{ffi, intern};

use std::collections::HashMap;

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
    uuid_unknown: Py<PyAny>,
    timedelta: Py<PyAny>,
    datetime: Py<PyAny>,
    epoch: Py<PyAny>,
    dt_max: Py<PyAny>,
    dt_min: Py<PyAny>,
    epoch_naive: Py<PyAny>,
    naive_max: Py<PyAny>,
    naive_min: Py<PyAny>,
    date: Py<PyAny>,
    time: Py<PyAny>,
    decimal: Py<PyAny>,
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
        let uuid_mod = py.import("uuid")?;
        let uuid = uuid_mod.getattr("UUID")?;
        Ok(Self {
            uuid_unknown: uuid_mod.getattr("SafeUUID")?.getattr("unknown")?.unbind(),
            uuid: uuid.unbind(),
            epoch_naive: datetime.call1((2000, 1, 1))?.unbind(),
            naive_max: datetime.getattr("max")?.unbind(),
            naive_min: datetime.getattr("min")?.unbind(),
            timedelta: dt.getattr("timedelta")?.unbind(),
            dt_max: limit("max")?,
            dt_min: limit("min")?,
            epoch: epoch.unbind(),
            datetime: datetime.unbind(),
            date: dt.getattr("date")?.unbind(),
            time: dt.getattr("time")?.unbind(),
            decimal: py.import("decimal")?.getattr("Decimal")?.unbind(),
        })
    }

    /// A `uuid.UUID` built without running `UUID.__init__`: allocate the
    /// object and fill its two slots with `object.__setattr__` semantics.
    fn make_uuid<'py>(&self, py: Python<'py>, u: [u8; 16]) -> PyResult<Bound<'py, PyAny>> {
        let int = u128::from_be_bytes(u).into_pyobject(py)?;
        let tp = self.uuid.bind(py).as_ptr().cast::<ffi::PyTypeObject>();
        // SAFETY: `tp` is the live `uuid.UUID` class; the allocation, the
        // owned pointer and the generic setattr calls follow the C-API
        // contracts, and every failure is turned into a Python error.
        unsafe {
            let raw = ffi::PyType_GenericAlloc(tp, 0);
            let obj = Bound::from_owned_ptr_or_err(py, raw)?;
            let slots = [
                (intern!(py, "int").as_ptr(), int.as_ptr()),
                (intern!(py, "is_safe").as_ptr(), self.uuid_unknown.as_ptr()),
            ];
            for (name, value) in slots {
                if ffi::PyObject_GenericSetAttr(raw, name, value) < 0 {
                    return Err(PyErr::fetch(py));
                }
            }
            Ok(obj)
        }
    }

    /// A `datetime.date` from days since 2000-01-01; infinity is `date.max` or `date.min`.
    fn date<'py>(&self, py: Python<'py>, days: i32) -> PyResult<Bound<'py, PyAny>> {
        let date = self.date.bind(py);
        match days {
            i32::MAX => date.getattr("max"),
            i32::MIN => date.getattr("min"),
            // 2000-01-01 is proleptic Gregorian ordinal 730120.
            _ => date.call_method1("fromordinal", (730_120 + i64::from(days),)),
        }
    }

    /// A `datetime.time` from microseconds since midnight.
    fn time<'py>(&self, py: Python<'py>, micros: i64) -> PyResult<Bound<'py, PyAny>> {
        let (secs, us) = (micros.div_euclid(1_000_000), micros.rem_euclid(1_000_000));
        self.time
            .bind(py)
            .call1((secs / 3600, secs / 60 % 60, secs % 60, us))
    }

    /// A timestamp as an aware UTC datetime, or a naive one.
    fn timestamp<'py>(
        &self,
        py: Python<'py>,
        micros: i64,
        aware: bool,
    ) -> PyResult<Bound<'py, PyAny>> {
        let (max, min, epoch) = if aware {
            (&self.dt_max, &self.dt_min, &self.epoch)
        } else {
            (&self.naive_max, &self.naive_min, &self.epoch_naive)
        };
        match micros {
            i64::MAX => Ok(max.bind(py).clone()),
            i64::MIN => Ok(min.bind(py).clone()),
            _ => {
                let delta = self.timedelta.bind(py).call1((0, 0, micros))?;
                epoch.bind(py).add(delta)
            }
        }
    }

    /// Microseconds since the epoch of a datetime, and whether it is aware.
    /// `datetime.max` and `datetime.min` become infinity.
    fn micros(&self, py: Python<'_>, obj: &Bound<'_, PyAny>) -> PyResult<(i64, bool)> {
        let aware = !obj.call_method0("utcoffset")?.is_none();
        let (max, min, epoch) = if aware {
            (&self.dt_max, &self.dt_min, &self.epoch)
        } else {
            (&self.naive_max, &self.naive_min, &self.epoch_naive)
        };
        if obj.eq(max.bind(py))? {
            return Ok((i64::MAX, aware));
        }
        if obj.eq(min.bind(py))? {
            return Ok((i64::MIN, aware));
        }
        let d = obj.sub(epoch.bind(py))?;
        let days: i128 = d.getattr("days")?.extract()?;
        let secs: i128 = d.getattr("seconds")?.extract()?;
        let us: i128 = d.getattr("microseconds")?.extract()?;
        let v = i64::try_from((days * 86_400 + secs) * 1_000_000 + us)
            .map_err(|_| PyOverflowError::new_err("datetime out of range"))?;
        Ok((v, aware))
    }
}

/// Decoding state: the column types, the row type and the Python cache.
struct Decoder {
    oids: Vec<u32>,
    /// Result column oids of each named statement, learned from its first Describe.
    stmts: HashMap<String, Vec<u32>>,
    /// Name of the statement whose description is expected next.
    pending: Option<String>,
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
            Value::Uuid(u) => self.cache.make_uuid(py, u)?,
            Value::TsMicros(t) => self.cache.timestamp(py, t, true)?,
            Value::TsNaive(t) => self.cache.timestamp(py, t, false)?,
            Value::Date(d) => self.cache.date(py, d)?,
            Value::Time(t) => self.cache.time(py, t)?,
            Value::NumericOwned(s) => self.cache.decimal.bind(py).call1((s,))?,
            Value::Interval { days, micros } => {
                self.cache.timedelta.bind(py).call1((days, 0, micros))?
            }
            Value::TimeTz { .. } | Value::Inet { .. } | Value::MacAddr(_) | Value::MacAddr8(_) => {
                return Err(WireError::new_err("type not supported yet"));
            }
            Value::Array(items) => {
                let out = PyList::empty(py);
                for item in items {
                    out.append(self.value(py, item)?)?;
                }
                out.into_any()
            }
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
            Backend::NoData => {
                self.set_oids(Vec::new());
                (NODATA, none())
            }
            Backend::EmptyQueryResponse => (EMPTY, none()),
            Backend::ParameterDescription(_) => (PARAMDESC, none()),
            Backend::CloseComplete => (CLOSED, none()),
            Backend::NotificationResponse { .. }
            | Backend::CopyInResponse(_)
            | Backend::CopyOutResponse(_)
            | Backend::CopyBothResponse(_)
            | Backend::CopyData(_)
            | Backend::CopyDone => return Err(PyValueError::new_err("unsupported message")),
            Backend::DataRow(_) => unreachable!("rows are handled by the caller"),
        })
    }

    /// Sets the current column types and remembers them for the pending statement.
    fn set_oids(&mut self, oids: Vec<u32>) {
        if let Some(name) = self.pending.take() {
            self.stmts.insert(name, oids.clone());
        }
        self.oids = oids;
    }

    /// Stores the column types and returns ((name, oid), ...).
    fn rowdesc<'py>(
        &mut self,
        py: Python<'py>,
        cols: &[(&str, u32, i16)],
    ) -> PyResult<Bound<'py, PyAny>> {
        self.set_oids(cols.iter().map(|c| c.1).collect());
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
    skip_rows: bool,
}

#[pymethods]
impl Wire {
    #[new]
    fn new(py: Python<'_>, max_message: usize) -> PyResult<Self> {
        Ok(Self {
            framer: framing::Framer::new(max_message),
            dec: Decoder {
                oids: Vec::new(),
                stmts: HashMap::new(),
                pending: None,
                row_type: None,
                cache: Cache::new(py)?,
            },
            skip_rows: false,
        })
    }

    /// Ignore row descriptions and rows until the next ReadyForQuery (for scripts).
    fn skip_rows(&mut self) {
        self.skip_rows = true;
    }

    /// Push received bytes; return the (kind, payload) of each whole message.
    fn feed<'py>(&mut self, py: Python<'py>, data: &[u8]) -> PyResult<Bound<'py, PyList>> {
        self.framer.push(data);
        let out = PyList::empty(py);
        let mut rows: Option<Bound<'py, PyList>> = None;
        while let Some((tag, body)) = self.framer.next_frame().map_err(werr)? {
            let msg = backend::parse(tag, body).map_err(werr)?;
            if self.skip_rows {
                match msg {
                    Backend::DataRow(_) | Backend::RowDescription(_) => continue,
                    Backend::ReadyForQuery(_) => self.skip_rows = false,
                    _ => {}
                }
            }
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
    #[allow(clippy::needless_pass_by_value, clippy::too_many_arguments)]
    #[pyo3(signature = (sql, params, row_type, statement=None, parse=true, close=Vec::new()))]
    fn query(
        &mut self,
        py: Python<'_>,
        sql: &str,
        params: &Bound<'_, PyTuple>,
        row_type: Option<Py<PyAny>>,
        statement: Option<String>,
        parse: bool,
        close: Vec<String>,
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
        let name = statement.as_deref().unwrap_or("");
        let reused = if parse {
            None
        } else {
            let oids = self.dec.stmts.get(name);
            Some(oids.ok_or_else(|| WireError::new_err("unknown prepared statement"))?)
        };
        let target = frontend::Target {
            name,
            parse,
            close: &close,
        };
        let msg = frontend::query(sql, &ps, &target).map_err(werr)?;
        let reused = reused.cloned();
        for gone in &close {
            self.dec.stmts.remove(gone);
        }
        self.dec.pending = (parse && !name.is_empty()).then(|| name.to_owned());
        if let Some(oids) = reused {
            self.dec.oids = oids;
        }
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
    TsNaive(i64),
    Date(i32),
    Time(i64),
    /// A numeric in its binary form.
    Numeric(Vec<u8>),
    Interval {
        days: i32,
        micros: i64,
    },
    /// Text sent with an inferred type: an array with no typed element.
    Literal(String),
    Array(Vec<Owned>),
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
            Owned::TsNaive(t) => Param::TsNaive(*t),
            Owned::Date(d) => Param::Date(*d),
            Owned::Time(t) => Param::Time(*t),
            Owned::Numeric(b) => Param::Numeric(b),
            Owned::Interval { days, micros } => Param::Interval {
                days: *days,
                micros: *micros,
            },
            Owned::Literal(s) => Param::Text(s),
            Owned::Array(items) => Param::Array(items.iter().map(Owned::as_param).collect()),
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
        } else if obj.is_instance_of::<PyList>() || obj.is_instance_of::<PyTuple>() {
            self.owned_array(py, obj, i)
        } else {
            self.owned_other(py, obj, i)
        }
    }

    /// Converts a list or tuple to an array parameter of one element type.
    fn owned_array(&self, py: Python<'_>, obj: &Bound<'_, PyAny>, i: usize) -> PyResult<Owned> {
        let mut items = Vec::new();
        for item in obj.try_iter()? {
            items.push(self.owned_param(py, &item?, i)?);
        }
        let Some(first) = items.iter().find(|o| !matches!(o, Owned::Null)) else {
            let nulls = vec!["NULL"; items.len()].join(",");
            return Ok(Owned::Literal(format!("{{{nulls}}}")));
        };
        let kind = std::mem::discriminant(first);
        let bad = |o: &Owned| !matches!(o, Owned::Null) && std::mem::discriminant(o) != kind;
        let unsupported = |o: &Owned| matches!(o, Owned::Bytes(_) | Owned::Array(_));
        if items.iter().any(bad) || items.iter().any(unsupported) {
            return Err(PyTypeError::new_err(format!(
                "parameter ${} must be a list of one supported element type",
                i + 1
            )));
        }
        Ok(Owned::Array(items))
    }

    /// Converts a `date`, a naive `time` or a `timedelta`; `None` for other objects.
    fn owned_temporal(&self, py: Python<'_>, obj: &Bound<'_, PyAny>) -> PyResult<Option<Owned>> {
        let c = &self.dec.cache;
        if obj.is_instance(c.date.bind(py))? {
            if obj.eq(c.date.bind(py).getattr("max")?)? {
                return Ok(Some(Owned::Date(i32::MAX)));
            }
            if obj.eq(c.date.bind(py).getattr("min")?)? {
                return Ok(Some(Owned::Date(i32::MIN)));
            }
            let ordinal: i64 = obj.call_method0("toordinal")?.extract()?;
            return Ok(Some(Owned::Date(
                i32::try_from(ordinal - 730_120).expect("date range"),
            )));
        }
        if obj.is_instance(c.time.bind(py))? {
            if !obj.getattr("tzinfo")?.is_none() {
                return Err(PyTypeError::new_err(
                    "time with a time zone is not supported",
                ));
            }
            let part = |n: &str| obj.getattr(n)?.extract::<i64>();
            let secs = part("hour")? * 3600 + part("minute")? * 60 + part("second")?;
            return Ok(Some(Owned::Time(secs * 1_000_000 + part("microsecond")?)));
        }
        if obj.is_instance(c.timedelta.bind(py))? {
            let mut days: i32 = obj.getattr("days")?.extract()?;
            let secs: i64 = obj.getattr("seconds")?.extract()?;
            let us: i64 = obj.getattr("microseconds")?.extract()?;
            let mut micros = secs * 1_000_000 + us;
            if days < 0 && micros != 0 {
                // Python keeps the time part positive; Postgres wants one sign.
                days += 1;
                micros -= 86_400_000_000;
            }
            return Ok(Some(Owned::Interval { days, micros }));
        }
        Ok(None)
    }

    /// Converts a `Decimal` to a binary numeric.
    fn owned_decimal(obj: &Bound<'_, PyAny>, i: usize) -> PyResult<Owned> {
        let text: String = obj.str()?.extract()?;
        codecs::numeric_bytes(&text)
            .map(Owned::Numeric)
            .ok_or_else(|| {
                PyValueError::new_err(format!("parameter ${} is not a valid numeric", i + 1))
            })
    }

    /// Converts memoryview, UUID and datetime parameters; rejects the rest.
    fn owned_other(&self, py: Python<'_>, obj: &Bound<'_, PyAny>, i: usize) -> PyResult<Owned> {
        let c = &self.dec.cache;
        if obj.is_instance(c.uuid.bind(py))? {
            let b: PyBackedBytes = obj.getattr("bytes")?.extract()?;
            return Ok(Owned::Uuid((*b).try_into().expect("a UUID has 16 bytes")));
        }
        if obj.is_instance(c.datetime.bind(py))? {
            let (t, aware) = c.micros(py, obj)?;
            return Ok(if aware {
                Owned::Ts(t)
            } else {
                Owned::TsNaive(t)
            });
        }
        if let Some(p) = self.owned_temporal(py, obj)? {
            return Ok(p);
        }
        if obj.is_instance(c.decimal.bind(py))? {
            return Self::owned_decimal(obj, i);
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
