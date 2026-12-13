/* Flat, already materialized backtest events. Counting sorted JSON bytes
 * does not require sorting fields: the commas and values have the same size.
 * A negative result requests the authoritative Python encoder. */
static int ascii_size(PyObject *value) {
    if (!PyUnicode_CheckExact(value) || !PyUnicode_IS_ASCII(value)) return -1;
    Py_ssize_t n = PyUnicode_GET_LENGTH(value);
    if (n > 4096) return -1;
    const Py_UCS1 *data = PyUnicode_1BYTE_DATA(value);
    int size = 2;
    for (Py_ssize_t i=0; i<n; ++i) {
        unsigned ch = data[i];
        if (ch == '"' || ch == '\\' || ch == '\b' || ch == '\f' ||
            ch == '\n' || ch == '\r' || ch == '\t') size += 2;
        else size += (ch < 32 || ch == 127) ? 6 : 1;
    }
    return size;
}

static int int_size(PyObject *value) {
    if (!PyLong_CheckExact(value)) return -1;
    int overflow = 0;
    long long v = PyLong_AsLongLongAndOverflow(value, &overflow);
    if (overflow) return -1;
    uint64_t magnitude = v < 0 ? (uint64_t)(-(v+1))+1 : (uint64_t)v;
    int length = v < 0 ? 2 : 1;
    while (magnitude >= 10) { magnitude /= 10; ++length; }
    return length;
}

static int scalar_size(PyObject *v) {
    if (v == Py_None || v == Py_True) return 4;
    if (v == Py_False) return 5;
    if (PyLong_CheckExact(v)) return int_size(v);
    return ascii_size(v);
}

static PyObject *event_wire_size(PyObject *self, PyObject *const *args, Py_ssize_t nargs) {
    if (nargs != 4) {
        PyErr_SetString(PyExc_TypeError,"expected payload, sequence, time and role");
        return NULL;
    }
    PyObject *payload = args[0];
    if (!PyDict_CheckExact(payload) || PyDict_GET_SIZE(payload)>32) Py_RETURN_NONE;
    int seq=int_size(args[1]), stamp=int_size(args[2]), role=ascii_size(args[3]);
    if (seq<0 || stamp<0 || role<0) Py_RETURN_NONE;
    int total = (int)sizeof("{\"event_time_ms\":,\"payload\":{},\"role\":,\"sequence\":}")-1
                + seq + stamp + role;
    Py_ssize_t pos=0;
    PyObject *k, *v;
    int comma=0;
    while (PyDict_Next(payload,&pos,&k,&v)) {
        int key=ascii_size(k), value=scalar_size(v);
        if (key<0 || value<0) Py_RETURN_NONE;
        total += key + 1 + value + comma;
        comma=1;
    }
    return PyLong_FromLong(total);
}

static int flat_map(PyObject *dict, int strings_only) {
    if (!PyDict_CheckExact(dict)) return 0;
    Py_ssize_t pos=0;
    PyObject *k, *v;
    while (PyDict_Next(dict,&pos,&k,&v)) {
        if (!PyUnicode_CheckExact(k)) return 0;
        if (PyUnicode_CheckExact(v)) continue;
        if (strings_only || (v!=Py_None && !PyLong_CheckExact(v) && !PyBool_Check(v))) return 0;
    }
    return 1;
}

/* Only the primitive-type proof. The host still enforces integer bounds,
 * ASCII wire equivalence, observation limits and sequential callbacks. */
static PyObject *frame_inputs(PyObject *self, PyObject *const *args, Py_ssize_t nargs) {
    if (nargs != 3) {
        PyErr_SetString(PyExc_TypeError,"expected bar, trade and features");
        return NULL;
    }
    return PyBool_FromLong(flat_map(args[0],0)
        && (args[1]==Py_None || (flat_map(args[1],0) && PyDict_GET_SIZE(args[1])>0))
        && (args[2]==Py_None || flat_map(args[2],1)));
}

/* A strictly increasing source identity on an exact flat payload proves
 * that two chunks cannot share a MarketEvent or a mutable payload. All
 * other shapes must be marshalled as a single graph. */
static PyObject *spawn_columns(PyObject *self, PyObject *const *args, Py_ssize_t nargs) {
    if (nargs != 3 || !PyTuple_CheckExact(args[0]) || !PyType_Check(args[1])
            || !PyLong_CheckExact(args[2])) {
        PyErr_SetString(PyExc_TypeError, "expected event chunk, event class and prior source sequence");
        return NULL;
    }
    Py_ssize_t size = PyTuple_GET_SIZE(args[0]);
    if (size < 1 || size > MAX_TRADES) Py_RETURN_NONE;
    long long prior = PyLong_AsLongLong(args[2]);
    if (PyErr_Occurred()) return NULL;
    PyObject *columns = PyTuple_New(5);
    if (!columns) return NULL;
    const char *fields[] = {"sequence", "event_time_ms", "role", "payload"};
    PyObject *names[4] = {NULL};
    PyObject *source = PyUnicode_InternFromString("source_sequence");
    if (!source) goto fallback;
    for (int col=0; col<4; ++col) {
        names[col] = PyUnicode_InternFromString(fields[col]);
        if (!names[col]) goto fallback;
        PyObject *part = PyTuple_New(size);
        if (!part) goto fallback;
        PyTuple_SET_ITEM(columns, col, part);
    }
    for (Py_ssize_t i=0; i<size; ++i) {
        PyObject *event = PyTuple_GET_ITEM(args[0], i);
        if (Py_TYPE(event) != (PyTypeObject *)args[1]) goto fallback;
        for (int col=0; col<4; ++col) {
            PyObject *value = PyObject_GetAttr(event, names[col]);
            if (!value) goto fallback;
            PyTuple_SET_ITEM(PyTuple_GET_ITEM(columns, col), i, value);
            if (col < 2 && !PyLong_CheckExact(value)) goto fallback;
            if (col == 2 && !PyUnicode_CheckExact(value)) goto fallback;
            if (col == 3) {
                if (!flat_map(value, 0)) goto fallback;
                PyObject *seq = PyDict_GetItemWithError(value, source);
                if (!seq || !PyLong_CheckExact(seq)) goto fallback;
                int overflow = 0;
                long long v = PyLong_AsLongLongAndOverflow(seq, &overflow);
                if (overflow || v <= prior) goto fallback;
                prior = v;
            }
        }
    }
    PyTuple_SET_ITEM(columns, 4, PyLong_FromLongLong(prior));
    if (PyErr_Occurred()) goto fallback;
    for (int col=0; col<4; ++col) Py_DECREF(names[col]);
    Py_DECREF(source);
    return columns;
fallback:
    for (int col=0; col<4; ++col) Py_XDECREF(names[col]);
    Py_XDECREF(source);
    Py_DECREF(columns);
    if (PyErr_Occurred()) return NULL;
    Py_RETURN_NONE;
}

/* Common strategy observations are short flat ASCII maps. Keep wire order,
 * JSON escaping, out-of-range integers and uncommon shapes on the reference
 * path whenever the canonical byte contract cannot be established here. */
static int quoted_ascii(Buffer *out, PyObject *value) {
    if (!PyUnicode_CheckExact(value) || !PyUnicode_IS_ASCII(value)) return 0;
    Py_ssize_t n = PyUnicode_GET_LENGTH(value);
    if (n > CAP) return 0;
    const Py_UCS1 *s = PyUnicode_1BYTE_DATA(value);
    for (Py_ssize_t i=0; i<n; ++i)
        if (s[i] < 32 || s[i] == '"' || s[i] == '\\' || s[i] == 127) return 0;
    LIT(out, "\"");
    put(out, (const char *)s, (size_t)n);
    LIT(out, "\"");
    return out->used < CAP;
}

static int observation_map(Buffer *out, PyObject *dict) {
    if (dict == Py_None) { LIT(out, "null"); return 1; }
    if (!PyDict_CheckExact(dict) || PyDict_GET_SIZE(dict) > 16) return 0;
    PyObject *keys[16], *values[16], *key, *value;
    Py_ssize_t pos = 0;
    int n = 0;
    while (PyDict_Next(dict, &pos, &key, &value)) {
        if (!PyUnicode_CheckExact(key) || !PyUnicode_IS_ASCII(key)
                || PyUnicode_GET_LENGTH(key)>CAP) return 0;
        int at = n++;
        while (at && PyUnicode_Compare(keys[at-1], key) > 0) {
            keys[at] = keys[at-1];
            values[at] = values[at-1];
            --at;
        }
        keys[at] = key;
        values[at] = value;
    }
    LIT(out, "{");
    for (int i=0; i<n; ++i) {
        if (i) LIT(out, ",");
        if (!quoted_ascii(out, keys[i])) return 0;
        LIT(out, ":");
        value = values[i];
        if (value == Py_None) LIT(out, "null");
        else if (value == Py_True) LIT(out, "true");
        else if (value == Py_False) LIT(out, "false");
        else if (PyLong_CheckExact(value)) {
            uint64_t id;
            if (!integer(value, &id)) return 0;
            number(out, id);
        } else if (!quoted_ascii(out, value)) return 0;
    }
    LIT(out, "}");
    return out->used < CAP;
}

static PyObject *frame_digest(PyObject *self, PyObject *const *args, Py_ssize_t nargs) {
    if (nargs != 5) {
        PyErr_SetString(PyExc_TypeError, "expected sequence, watermark, bar, trade and features");
        return NULL;
    }
    uint64_t seq, stamp;
    if (!integer(args[0], &seq) || !integer(args[1], &stamp)) Py_RETURN_NONE;
    Buffer b;
    b.used = 0;
    LIT(&b, "{\"bar\":");
    if (!observation_map(&b, args[2])) Py_RETURN_NONE;
    LIT(&b, ",\"features\":");
    if (!observation_map(&b, args[4])) Py_RETURN_NONE;
    LIT(&b, ",\"sequence\":"); number(&b, seq);
    LIT(&b, ",\"trade\":");
    if (!observation_map(&b, args[3])) Py_RETURN_NONE;
    LIT(&b, ",\"watermark\":"); number(&b, stamp);
    LIT(&b, "}");
    char hash[HASH_LEN];
    if (!finish(&b, hash)) Py_RETURN_NONE;
    return PyUnicode_FromStringAndSize(hash, HASH_LEN);
}

/* Price and volume are the exact strings produced by Decimal in the
 * caller's current context. This is only a byte encoder and SHA-256 fold. */
static PyObject *empty_trade_digest(PyObject *self, PyObject *const *args, Py_ssize_t nargs) {
    if (nargs != 5) {
        PyErr_SetString(PyExc_TypeError, "expected previous, sequence, time, price and volume");
        return NULL;
    }
    uint64_t seq, stamp;
    if (!integer(args[1], &seq) || !integer(args[2], &stamp)) Py_RETURN_NONE;
    Buffer b;
    b.used = 0;
    LIT(&b, "{\"decision\":{\"derived_bar\":{\"authority\":\"OBSERVATION_ONLY\",\"close\":");
    if (!quoted_ascii(&b, args[3])) Py_RETURN_NONE;
    LIT(&b, ",\"high\":");
    if (!quoted_ascii(&b, args[3])) Py_RETURN_NONE;
    LIT(&b, ",\"low\":");
    if (!quoted_ascii(&b, args[3])) Py_RETURN_NONE;
    LIT(&b, ",\"open\":");
    if (!quoted_ascii(&b, args[3])) Py_RETURN_NONE;
    LIT(&b, ",\"volume\":");
    if (!quoted_ascii(&b, args[4])) Py_RETURN_NONE;
    LIT(&b, "},\"intents\":[],\"sequence\":"); number(&b, seq);
    LIT(&b, ",\"watermark_ms\":"); number(&b, stamp);
    LIT(&b, "},\"previous\":");
    if (!quoted_ascii(&b, args[0])) Py_RETURN_NONE;
    LIT(&b, "}");
    char hash[HASH_LEN];
    if (!finish(&b, hash)) Py_RETURN_NONE;
    return PyUnicode_FromStringAndSize(hash, HASH_LEN);
}

/* A bounded run inside an open candle. The caller stops before the next
 * account sample or checkpoint. Stop at the first unknown row so the
 * ordinary engine sees it at its original position, including errors. */
static PyObject *idle_trade_span(PyObject *self, PyObject *const *args, Py_ssize_t nargs) {
    if (nargs != 7 || !PyTuple_CheckExact(args[0]) || !PyType_Check(args[1])) {
        PyErr_SetString(PyExc_TypeError, "expected a trade tuple, class, range, clock and source cursor");
        return NULL;
    }
    uint64_t start, count, open_ms, end_ms, prior;
    if (!integer(args[2], &start) || !integer(args[3], &count) ||
        !integer(args[4], &open_ms) || !integer(args[5], &end_ms) || !integer(args[6], &prior) ||
        !count || count > MAX_TRADES || start + count > (uint64_t)PyTuple_GET_SIZE(args[0]))
        Py_RETURN_NONE;
    const char *fields[] = {"event_time_ms", "role", "payload", "source_event_kind",
                            "source_sequence", "price", "qty"};
    PyObject *names[7] = {NULL};
    PyObject *payload = NULL, *result = NULL;
    Units total = {0};
    Amount low = {0}, high = {0}, price, qty, close = {0}, last_qty = {0};
    int scale = 0, price_scale = 0, n = 0;
    uint64_t last_ms = open_ms;
    for (int i=0; i<7; ++i) {
        names[i] = PyUnicode_InternFromString(fields[i]);
        if (!names[i]) goto done;
    }
    while (n < (int)count) {
        PyObject *event = PyTuple_GET_ITEM(args[0], (Py_ssize_t)start+n);
        if (Py_TYPE(event) != (PyTypeObject *)args[1]) break;
        PyObject *stamp = PyObject_GetAttr(event, names[0]);
        if (!stamp) goto done;
        uint64_t at, seq;
        int ok = integer(stamp, &at) && at >= last_ms && at < end_ms;
        Py_DECREF(stamp);
        if (!ok) break;
        PyObject *role = PyObject_GetAttr(event, names[1]);
        if (!role) goto done;
        ok = PyUnicode_CheckExact(role) && PyUnicode_CompareWithASCIIString(role, "TRADES") == 0;
        Py_DECREF(role);
        if (!ok) break;
        payload = PyObject_GetAttr(event, names[2]);
        if (!payload) goto done;
        if (!flat_map(payload, 0)) break;
        PyObject *kind = PyDict_GetItemWithError(payload, names[3]);
        if (!kind || !PyUnicode_CheckExact(kind) ||
                PyUnicode_CompareWithASCIIString(kind, "AGG_TRADE") != 0) break;
        PyObject *source = PyDict_GetItemWithError(payload, names[4]);
        if (!source || !integer(source, &seq) || seq != prior + 1) break;
        PyObject *px = PyDict_GetItemWithError(payload, names[5]);
        PyObject *size = PyDict_GetItemWithError(payload, names[6]);
        int digits = scale;
        if (!px || !size || !amount(px, &price, &price_scale) || !amount(size, &qty, &digits)
            || qty.units.whole >= 1000000000ULL) break;
        if (!n || less(price.units, low.units)) low = price;
        if (!n || less(high.units, price.units)) high = price;
        close = price;
        last_qty = qty;
        accumulate(&total, qty.units);
        scale = digits;
        ++n;
        prior = seq;
        last_ms = at;
        Py_CLEAR(payload);
    }
    if (!PyErr_Occurred()) {
        if (n) result = Py_BuildValue("(issssNi)", n, low.literal, high.literal, close.literal,
                                      last_qty.literal, scaled(total, scale), scale);
        else result = Py_NewRef(Py_None);
    }
done:
    Py_XDECREF(payload);
    for (int i=0; i<7; ++i) Py_XDECREF(names[i]);
    return result;
}

/* Detach records with only atomic slot values. MarketEvent payloads may
 * also be plain flat dictionaries; always copy the dict itself. Anything
 * else goes through dataclasses.asdict, including nested execution data. */
static PyObject *record_fields(PyObject *self, PyObject *const *args, Py_ssize_t nargs) {
    if (nargs != 3 || !PyTuple_CheckExact(args[1])) {
        PyErr_SetString(PyExc_TypeError, "expected record, field names and Decimal class");
        return NULL;
    }
    PyObject *row = PyDict_New();
    if (!row) return NULL;
    for (Py_ssize_t i=0; i<PyTuple_GET_SIZE(args[1]); ++i) {
        PyObject *key = PyTuple_GET_ITEM(args[1], i);
        if (!PyUnicode_CheckExact(key)) goto fallback;
        PyObject *v = PyObject_GetAttr(args[0], key);
        if (!v) goto fallback;
        if (flat_map(v, 0)) {
            PyObject *copy = PyDict_Copy(v);
            Py_DECREF(v);
            if (!copy) goto fallback;
            v = copy;
        } else if (v != Py_None && !PyBool_Check(v) && !PyLong_CheckExact(v)
                   && !PyUnicode_CheckExact(v) && (PyObject *)Py_TYPE(v) != args[2]) {
            Py_DECREF(v);
            goto fallback;
        }
        int ok = PyDict_SetItem(row, key, v);
        Py_DECREF(v);
        if (ok < 0) goto fallback;
    }
    return row;
fallback:
    Py_DECREF(row);
    if (PyErr_Occurred()) return NULL;
    Py_RETURN_NONE;
}
