/* Optional CPython accelerator for confirmed, immutable replay market rows.
 * Copy bounded primitive columns under the GIL. No Python pointers, broker
 * state, SQLite handles or callbacks are touched during the parallel fold.
 * Unsupported schemas, spellings and ranges use the Python implementation.
 */
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#if defined(_WIN32)
# include <windows.h>
# include <bcrypt.h>
static int digest(const char *bytes, size_t size, unsigned char *out) {
    return BCryptHash(BCRYPT_SHA256_ALG_HANDLE, NULL, 0,
                      (PUCHAR)bytes, (ULONG)size, out, 32) == 0;
}
#elif defined(__APPLE__)
# include <CommonCrypto/CommonDigest.h>
static int digest(const char *bytes, size_t size, unsigned char *out) {
    return CC_SHA256(bytes, (CC_LONG)size, out) != NULL;
}
#else
# include <openssl/sha.h>
static int digest(const char *bytes, size_t size, unsigned char *out) {
    return SHA256((const unsigned char *)bytes, size, out) != NULL;
}
#endif

#define MAX_TRADES 8192
#define MAX_PARTS 16
#define MAX_EXACT 9007199254740991ULL
#define CAP 1024
#define HASH_LEN 71
#define ID_LEN 128

typedef struct { char data[CAP]; size_t used; } Buffer;
static void put(Buffer *b, const char *s, size_t n) {
    if (n > CAP - b->used) { b->used = CAP; return; }
    memcpy(b->data + b->used, s, n);
    b->used += n;
}
#define LIT(b, value) put((b), (value), sizeof(value)-1)

static void number(Buffer *b, uint64_t value) {
    char digits[20];
    size_t i = sizeof(digits);
    do { digits[--i] = (char)('0' + value % 10); value /= 10; } while (value);
    put(b, digits+i, sizeof(digits)-i);
}

static int finish(Buffer *b, char *hash) {
    static const char hex[] = "0123456789abcdef";
    unsigned char raw[32];
    if (b->used == CAP || !digest(b->data, b->used, raw)) return 0;
    memcpy(hash, "sha256:", 7);
    for (int i=0; i<32; ++i) {
        hash[7+2*i] = hex[raw[i] >> 4];
        hash[8+2*i] = hex[raw[i] & 15];
    }
    return 1;
}

/* JSON strings without escaping only. Do not truncate or substitute text. */
static int text(PyObject *obj, char *dest, Py_ssize_t max) {
    if (!PyUnicode_CheckExact(obj) || !PyUnicode_IS_ASCII(obj)) return 0;
    Py_ssize_t n = PyUnicode_GET_LENGTH(obj);
    if (n < 1 || n > max) return 0;
    const Py_UCS1 *s = PyUnicode_1BYTE_DATA(obj);
    for (Py_ssize_t i=0; i<n; ++i)
        if (s[i] < 32 || s[i] == '"' || s[i] == '\\' || s[i] == 127) return 0;
    memcpy(dest, s, (size_t)n);
    dest[n] = 0;
    return 1;
}

static int integer(PyObject *obj, uint64_t *out) {
    if (!PyLong_CheckExact(obj)) return 0;
    int overflow = 0;
    long long value = PyLong_AsLongLongAndOverflow(obj, &overflow);
    if (overflow || value < 0 || (uint64_t)value > MAX_EXACT) return 0;
    *out = (uint64_t)value;
    return 1;
}

/* Split whole and fractional parts rather than scaling the largest
 * quote by the most precise trade. At most 8192 positive values below
 * 10^13 sum to less than 8.2*10^16. Each fractional carry is < 2*10^12.
 * Keeping both limbs in uint64_t also works on MSVC without __int128. */
#define BASE 1000000000000ULL
static const uint64_t pow10_u64[] = {
    1,10,100,1000,10000,100000,1000000,10000000,100000000,1000000000,
    10000000000ULL,100000000000ULL,BASE
};
typedef struct { uint64_t whole, fraction; } Units;
typedef struct { char literal[27]; Units units; } Amount;
typedef struct {
    uint64_t id, first, last, time;
    Amount price, qty, quote;
    int maker;
} Row;
typedef struct { char exchange[65], market[65], symbol[65], source[65]; } Identity;
typedef struct {
    uint64_t at, count;
    Units low, high, volume, quote, buy, buy_quote;
    int first, last;
} Candle;
typedef struct {
    int first, end, begin_candle, end_candle;
    Units low, high, fall, rise;
    char hash[HASH_LEN];
} Part;

static int amount(PyObject *obj, Amount *a, int *scale) {
    if (!text(obj, a->literal, 26)) return 0;
    int dot = 0, whole = 0, places = 0;
    Units value = {0};
    for (const char *p = a->literal; *p; ++p) {
        if (*p == '.' && !dot && whole) { dot = 1; continue; }
        if (*p < '0' || *p > '9') return 0;
        unsigned digit = (unsigned)(*p-'0');
        if (dot) {
            if (++places > 12) return 0;
            value.fraction = 10*value.fraction + digit;
        } else {
            if (++whole > 13) return 0;
            value.whole = 10*value.whole + digit;
        }
    }
    if ((!value.whole && !value.fraction) || (dot && !places)) return 0;
    value.fraction *= pow10_u64[12-places];
    a->units = value;
    if (*scale < places) *scale = places;
    return 1;
}

static int less(Units a, Units b) {
    return a.whole < b.whole || (a.whole == b.whole && a.fraction < b.fraction);
}

static void accumulate(Units *sum, Units value) {
    sum->whole += value.whole;
    sum->fraction += value.fraction;
    if (sum->fraction >= BASE) { ++sum->whole; sum->fraction -= BASE; }
}

static Units distance(Units high, Units low) {
    Units delta;
    int borrow = high.fraction < low.fraction;
    delta.whole = high.whole - low.whole - borrow;
    delta.fraction = high.fraction + (borrow ? BASE : 0) - low.fraction;
    return delta;
}

static int unpack(PyObject *row, Row *r, Identity *id, int *scales, const Row *prior) {
    if (!PyTuple_CheckExact(row) || PyTuple_GET_SIZE(row) != 12) return 0;
    Identity lane;
    #define FIELD(i) PyTuple_GET_ITEM(row, (i))
    if (!text(FIELD(0), lane.exchange, 64) || !text(FIELD(1), lane.market, 64)
        || !text(FIELD(2), lane.symbol, 64) || !text(FIELD(11), lane.source, 64)
        || !integer(FIELD(3), &r->id) || !integer(FIELD(4), &r->first)
        || !integer(FIELD(5), &r->last) || r->last < r->first
        || !amount(FIELD(6), &r->price, &scales[0])
        || !amount(FIELD(7), &r->qty, &scales[1])
        || !amount(FIELD(8), &r->quote, &scales[2])
        || !integer(FIELD(9), &r->time) || !PyBool_Check(FIELD(10))) return 0;
    r->maker = FIELD(10) == Py_True;
    #undef FIELD
    if (!prior) *id = lane;
    else if (r->id != prior->id+1 || r->time < prior->time
             || strcmp(id->exchange, lane.exchange) || strcmp(id->market, lane.market)
             || strcmp(id->symbol, lane.symbol) || strcmp(id->source, lane.source)) return 0;
    return 1;
}

/* Exactly the sorted, compact replay-source-chain.v1 wire. */
static int chain(const Identity *id, const Row *r, uint64_t sequence, char *hash) {
    Buffer b;
    b.used = 0;
    #define JSON_TEXT(value) put(&b, (value), strlen(value))
    LIT(&b, "{\"event\":{\"agg_trade_id\":"); number(&b, r->id);
    LIT(&b, ",\"exchange\":\""); JSON_TEXT(id->exchange);
    LIT(&b, "\",\"first_trade_id\":"); number(&b, r->first);
    LIT(&b, ",\"is_buyer_maker\":");
    if (r->maker) LIT(&b, "true"); else LIT(&b, "false");
    LIT(&b, ",\"last_trade_id\":"); number(&b, r->last);
    LIT(&b, ",\"market_type\":\""); JSON_TEXT(id->market);
    LIT(&b, "\",\"price\":\""); JSON_TEXT(r->price.literal);
    LIT(&b, "\",\"quantity\":\""); JSON_TEXT(r->qty.literal);
    LIT(&b, "\",\"quote_quantity\":\""); JSON_TEXT(r->quote.literal);
    LIT(&b, "\",\"source\":\""); JSON_TEXT(id->source);
    LIT(&b, "\",\"symbol\":\""); JSON_TEXT(id->symbol);
    LIT(&b, "\",\"trade_time_ms\":"); number(&b, r->time);
    LIT(&b, "},\"previous\":\""); put(&b, hash, HASH_LEN);
    LIT(&b, "\",\"schema_version\":\"replay-source-chain.v1\",\"source_sequence\":");
    number(&b, sequence); LIT(&b, "}");
    #undef JSON_TEXT
    return finish(&b, hash);
}

static int add(uint64_t *sum, uint64_t value) {
    if (value > UINT64_MAX-*sum) return 0;
    *sum += value;
    return 1;
}

static int fold(Row *rows, const Identity *id, Part *parts, int n, Candle *bars,
                uint64_t sequence, char *hash, uint64_t origin, uint64_t width) {
    int count = 0;
    for (int i=0; i<n; ++i) {
        Part *p = &parts[i];
        p->begin_candle = count;
        Candle *bar = NULL;
        for (int k=p->first; k<p->end; ++k) {
            Row *r = &rows[k];
            if (r->time < origin || !chain(id, r, ++sequence, hash)) return 0;
            Units price = r->price.units;
            if (k == p->first) p->low = p->high = price;
            if (less(price,p->low)) p->low = price;
            if (less(p->high,price)) p->high = price;
            Units fall = distance(p->high,price), rise = distance(price,p->low);
            if (less(p->fall,fall)) p->fall = fall;
            if (less(p->rise,rise)) p->rise = rise;
            uint64_t open = r->time - (r->time-origin)%width;
            if (!bar || bar->at != open) {
                bar = &bars[count++];
                bar->at = open;
                bar->first = k-p->first;
                bar->low = bar->high = price;
            }
            bar->last = k-p->first;
            if (less(price,bar->low)) bar->low = price;
            if (less(bar->high,price)) bar->high = price;
            if (!add(&bar->count,r->last-r->first+1)) return 0;
            accumulate(&bar->volume,r->qty.units);
            accumulate(&bar->quote,r->quote.units);
            if (!r->maker) {
                accumulate(&bar->buy,r->qty.units);
                accumulate(&bar->buy_quote,r->quote.units);
            }
        }
        memcpy(p->hash, hash, HASH_LEN);
        p->end_candle = count;
    }
    return 1;
}

#define U64(x) ((unsigned long long)(x))
static PyObject *scaled(Units value, int digits) {
    uint64_t factor = pow10_u64[digits];
    uint64_t tail = value.fraction / pow10_u64[12-digits];
    if (value.whole <= (UINT64_MAX-tail)/factor)
        return PyLong_FromUnsignedLongLong(value.whole * factor + tail);
    /* Only wide results need a Python big integer, once per candle. */
    char buf[40];
    int length = snprintf(buf, sizeof(buf), "%llu%0*llu", U64(value.whole), digits, U64(tail));
    if (length < 1 || (size_t)length >= sizeof(buf)) {
        PyErr_SetString(PyExc_OverflowError, "tape amount exceeds exact export bounds");
        return NULL;
    }
    return PyLong_FromString(buf, NULL, 10);
}

static PyObject *export_parts(const Part *parts, int n, const Candle *bars, const int *scales) {
    PyObject *result = PyTuple_New(n);
    if (!result) return NULL;
    for (int i=0; i<n; ++i) {
        const Part *p = &parts[i];
        PyObject *items = PyTuple_New(p->end_candle-p->begin_candle);
        if (!items) { Py_DECREF(result); return NULL; }
        for (int j=p->begin_candle; j<p->end_candle; ++j) {
            const Candle *c = &bars[j];
            PyObject *item = Py_BuildValue("(KiiNNNNKNN)", U64(c->at), c->first, c->last,
                scaled(c->high,scales[0]), scaled(c->low,scales[0]),
                scaled(c->volume,scales[1]), scaled(c->quote,scales[2]), U64(c->count),
                scaled(c->buy,scales[1]), scaled(c->buy_quote,scales[2]));
            if (!item) { Py_DECREF(items); Py_DECREF(result); return NULL; }
            PyTuple_SET_ITEM(items, j-p->begin_candle, item);
        }
        PyObject *part = Py_BuildValue("(s#NNNNN)", p->hash, (Py_ssize_t)HASH_LEN,
                             scaled(p->low,scales[0]), scaled(p->high,scales[0]),
                             scaled(p->fall,scales[0]), scaled(p->rise,scales[0]), items);
        if (!part) { Py_DECREF(result); return NULL; }
        PyTuple_SET_ITEM(result, i, part);
    }
    return Py_BuildValue("((iii)N)", scales[0], scales[1], scales[2], result);
}

static PyObject *source_blocks(PyObject *self, PyObject *args) {
    PyObject *previous, *start, *at, *step, *groups;
    if (!PyArg_ParseTuple(args, "OOOOO", &previous, &start, &at, &step, &groups)) return NULL;
    uint64_t sequence, origin, width;
    char hash[HASH_LEN+1];
    if (!text(previous, hash, HASH_LEN) || strlen(hash)!=HASH_LEN
        || !integer(start,&sequence) || !integer(at,&origin) || !integer(step,&width)
        || !width || !PyTuple_CheckExact(groups)) Py_RETURN_NONE;
    Py_ssize_t n = PyTuple_GET_SIZE(groups);
    if (n <= 0 || n > MAX_PARTS) Py_RETURN_NONE;
    Part parts[MAX_PARTS] = {0};
    int size = 0;
    for (int i=0; i<n; ++i) {
        PyObject *group = PyTuple_GET_ITEM(groups, i);
        if (!PyTuple_CheckExact(group) || PyTuple_GET_SIZE(group) > MAX_TRADES-size) Py_RETURN_NONE;
        parts[i].first = size;
        size += (int)PyTuple_GET_SIZE(group);
        parts[i].end = size;
    }
    if (!size || sequence + size > MAX_EXACT) Py_RETURN_NONE;
    Row *rows = PyMem_Malloc(sizeof(Row)*size);
    Candle *bars = PyMem_Calloc(size, sizeof(Candle));
    if (!rows || !bars) {
        PyMem_Free(rows); PyMem_Free(bars);
        return PyErr_NoMemory();
    }
    Identity id;
    int scales[3] = {0}, ok = 1;
    for (int i=0; i<n && ok; ++i) {
        PyObject *group = PyTuple_GET_ITEM(groups, i);
        for (int k=parts[i].first; k<parts[i].end; ++k) {
            if (!unpack(PyTuple_GET_ITEM(group, k-parts[i].first), &rows[k], &id,
                        scales, k ? &rows[k-1] : NULL)) {
                ok = 0;
                break;
            }
        }
    }
    if (ok) {
        Py_BEGIN_ALLOW_THREADS
        ok = fold(rows, &id, parts, (int)n, bars, sequence, hash, origin, width);
        Py_END_ALLOW_THREADS
    }
    PyMem_Free(rows);
    PyObject *result = ok ? export_parts(parts, (int)n, bars, scales) : Py_NewRef(Py_None);
    PyMem_Free(bars);
    return result;
}

typedef struct {
    uint64_t at, phase, sequence;
    char track[ID_LEN+1], hash[HASH_LEN];
} Event;

static int event_hash(Event *e) {
    Buffer b;
    b.used = 0;
    LIT(&b,"{\"events\":[{\"actual_event_time_ms\":"); number(&b,e->at);
    LIT(&b,",\"event_phase\":"); number(&b,e->phase);
    LIT(&b,",\"market_track_stable_id\":\""); put(&b,e->track,strlen(e->track));
    LIT(&b,"\",\"source_sequence\":"); number(&b,e->sequence);
    LIT(&b,"}],\"schema_version\":\"replay.global-order.v1\"}");
    return finish(&b,e->hash);
}

static PyObject *event_hashes(PyObject *self, PyObject *keys) {
    if (!PyTuple_CheckExact(keys)) Py_RETURN_NONE;
    Py_ssize_t n = PyTuple_GET_SIZE(keys);
    if (!n || n>MAX_TRADES) Py_RETURN_NONE;
    Event *events = PyMem_Malloc(n*sizeof(Event));
    if (!events) return PyErr_NoMemory();
    for (Py_ssize_t i=0; i<n; ++i) {
        PyObject *key = PyTuple_GET_ITEM(keys,i);
        if (!PyTuple_CheckExact(key) || PyTuple_GET_SIZE(key)!=4
            || !integer(PyTuple_GET_ITEM(key,0),&events[i].at)
            || !integer(PyTuple_GET_ITEM(key,1),&events[i].phase)
            || !text(PyTuple_GET_ITEM(key,2),events[i].track,ID_LEN)
            || !integer(PyTuple_GET_ITEM(key,3),&events[i].sequence)) {
            PyMem_Free(events);
            Py_RETURN_NONE;
        }
    }
    int ok = 1;
    Py_BEGIN_ALLOW_THREADS
    for (Py_ssize_t i=0; i<n; ++i) {
        if (!event_hash(&events[i])) { ok=0; break; }
    }
    Py_END_ALLOW_THREADS
    if (!ok) { PyMem_Free(events); Py_RETURN_NONE; }
    PyObject *hashes = PyTuple_New(n);
    if (hashes) {
        for (Py_ssize_t i=0; i<n; ++i) {
            PyObject *hash = PyUnicode_FromStringAndSize(events[i].hash,HASH_LEN);
            if (!hash) { Py_CLEAR(hashes); break; }
            PyTuple_SET_ITEM(hashes,i,hash);
        }
    }
    PyMem_Free(events);
    return hashes;
}

#include "backtest.h"
#include "replay.h"

static PyMethodDef methods[] = {
    {"canonical_tree", (PyCFunction)canonical_tree, METH_FASTCALL, "Check a native immutable JSON tree."},
    {"shared_list_prefix", (PyCFunction)shared_list_prefix, METH_FASTCALL, "Length of an identical object prefix."},
    {"frame_digest", (PyCFunction)frame_digest, METH_FASTCALL, "Canonical market observation digest."},
    {"empty_trade_digest", (PyCFunction)empty_trade_digest, METH_FASTCALL, "V2 empty trade decision digest."},
    {"spawn_columns", (PyCFunction)spawn_columns, METH_FASTCALL, "Extract independent flat event columns."},
    {"event_wire_size", (PyCFunction)event_wire_size, METH_FASTCALL, "Canonical size of a flat host event."},
    {"frame_inputs", (PyCFunction)frame_inputs, METH_FASTCALL, "Check a flat observation's primitive types."},
    {"record_fields", (PyCFunction)record_fields, METH_FASTCALL, "Detach a flat financial record."},
    {"idle_trade_span", (PyCFunction)idle_trade_span, METH_FASTCALL, "Summarize prints inside one unobserved bar segment."},
    {"source_blocks", source_blocks, METH_VARARGS, "Hash and summarize a bounded list of tape phases."},
    {"event_hashes", event_hashes, METH_O, "Compute the canonical v1 hash of each individual event."},
    {NULL, NULL, 0, NULL}
};
static struct PyModuleDef module = {
    PyModuleDef_HEAD_INIT, "_candlescope_tape", "Optional exact replay market calculations.", 0, methods
};
PyMODINIT_FUNC PyInit__candlescope_tape(void) {
    PyObject *m = PyModule_Create(&module);
    if (m && PyModule_AddIntConstant(m, "TAPE_ABI", 1) < 0) Py_CLEAR(m);
    return m;
}
