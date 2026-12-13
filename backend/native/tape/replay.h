/* Fast qualification for the same native JSON tree accepted in canonical.py.
 * Exact primitive types only. An unfamiliar or deep value uses the normal
 * Decimal/Enum/mapping conversion. Frozen containers already qualified their
 * children before publication. No references survive these calls. */
static int replay_tree(PyObject *v, PyObject *frozen_dict, PyObject *frozen_list, int depth) {
    if (v == Py_None || PyBool_Check(v) || PyLong_CheckExact(v) || PyUnicode_CheckExact(v)
            || (PyObject *)Py_TYPE(v) == frozen_dict || (PyObject *)Py_TYPE(v) == frozen_list)
        return 1;
    if (depth >= 64) return 0;
    if (PyDict_CheckExact(v)) {
        Py_ssize_t pos = 0;
        PyObject *key, *item;
        while (PyDict_Next(v, &pos, &key, &item)) {
            if (!PyUnicode_CheckExact(key) || !replay_tree(item, frozen_dict, frozen_list, depth+1))
                return 0;
        }
        return 1;
    }
    if (!PyList_CheckExact(v) && !PyTuple_CheckExact(v)) return 0;
    for (Py_ssize_t i=0; i<PySequence_Fast_GET_SIZE(v); ++i)
        if (!replay_tree(PySequence_Fast_GET_ITEM(v, i), frozen_dict, frozen_list, depth+1)) return 0;
    return 1;
}

static PyObject *canonical_tree(PyObject *self, PyObject *const *args, Py_ssize_t nargs) {
    if (nargs != 3) {
        PyErr_SetString(PyExc_TypeError, "expected tree and its two frozen container classes");
        return NULL;
    }
    return PyBool_FromLong(replay_tree(args[0], args[1], args[2], 0));
}

/* Shared closed candles can be skipped by identity. In particular, equality
 * would incorrectly merge a new JSON boolean with an old integer. */
static PyObject *shared_list_prefix(PyObject *self, PyObject *const *args, Py_ssize_t nargs) {
    if (nargs != 2 || !PyList_Check(args[0]) || !PyList_Check(args[1])) {
        PyErr_SetString(PyExc_TypeError, "expected two snapshot lists");
        return NULL;
    }
    Py_ssize_t i = 0, count = Py_MIN(PyList_GET_SIZE(args[0]), PyList_GET_SIZE(args[1]));
    while (i<count && PyList_GET_ITEM(args[0], i)==PyList_GET_ITEM(args[1], i)) ++i;
    return PyLong_FromSsize_t(i);
}
